import asyncio
import base64
import hashlib
import hmac
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet
from starlette.testclient import TestClient

from agentcollab.app import LOCAL_WORKSPACE, create_app
from agentcollab.events import EVENT, MAX_ATTEMPTS, InboxEvents, retry_delay
from agentcollab.oauth import GRANT_SECONDS, MAX_FORM_BODY_BYTES, REFRESH_GRACE_SECONDS, BasicClientIdMiddleware, StagingOAuth
from agentcollab.staging import STAGING_WORKSPACE, StagingConfig
from agentcollab.store import Store


class StagingOAuthTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.origin = "https://agentcollab-staging.up.railway.app"
        self.resource = f"{self.origin}/mcp"
        self.redirect = "https://chatgpt.com/connector/oauth/synthetic"
        password = "synthetic-owner-test-password-only"
        self.owner = ("owner", password)
        database = Path(temporary) / "stage.sqlite3"
        self.config = StagingConfig(self.origin, 3000, database, hashlib.sha256(password.encode()).hexdigest())
        self.store = Store(database)
        self.app = create_app(database, 3000, staging=self.config)
        self.client = self.enterContext(TestClient(self.app, base_url=self.origin, follow_redirects=False))
        self.agent = self.store.add_agent(STAGING_WORKSPACE, "Cosworth")
        self.other = self.store.add_agent(STAGING_WORKSPACE, "Other agent")
        self.other_token = self.store.issue_token_for_agent(STAGING_WORKSPACE, self.other)
        self.verifier = "a" * 43
        self.challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")

    def register(self, redirect=None):
        return self.client.post("/register", json={
            "redirect_uris": [redirect or self.redirect], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        })

    def authorize(self, client_id, **changes):
        return self.client.get("/authorize", auth=self.owner, params={
            "client_id": client_id, "response_type": "code", "scope": "message", "resource": self.resource,
            "redirect_uri": self.redirect, "state": "client-state", "code_challenge": self.challenge,
            "code_challenge_method": "S256",
        } | changes)

    def consent(self, location, *, agent=None, decision="approve", origin=None):
        handle = parse_qs(urlsplit(location).query)["request"][0]
        return self.client.post("/oauth/consent", auth=self.owner, headers={"Origin": origin or self.origin}, data={
            "request": handle, "agent": agent or self.agent, "decision": decision,
        })

    def exchange(self, client_id, code, **changes):
        return self.client.post("/token", data={
            "grant_type": "authorization_code", "client_id": client_id, "redirect_uri": self.redirect,
            "code": code, "code_verifier": self.verifier, "resource": self.resource,
        } | changes)

    def refresh(self, client_id, token):
        return self.client.post("/token", data={
            "grant_type": "refresh_token", "client_id": client_id, "refresh_token": token, "resource": self.resource,
        })

    def rpc(self, token=None, name="list_agents", client=None, **arguments):
        headers = {"Accept": "application/json, text/event-stream"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return (client or self.client).post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        })

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()["result"]
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def test_callback_discovery_logs_only_hostname_without_sending(self):
        oauth_client = self.register().json()["client_id"]
        approved = self.consent(self.authorize(oauth_client).headers["location"])
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        token = self.exchange(oauth_client, code).json()["access_token"]
        callback = "https://receiver.example.com/synthetic-path?private=value"
        old_subscription_id = "sub_" + hashlib.sha256(f"{oauth_client}\n{self.agent}\n{callback}".encode()).hexdigest()
        with self.store.session(write=True) as db:
            db.execute("""
                INSERT INTO event_subscriptions (id, client_id, agent_id, url, secret, expires)
                VALUES (?, ?, ?, ?, ?, unixepoch() + 300)
            """, (old_subscription_id, oauth_client, self.agent, callback, b"sealed synthetic secret"))
        self.store.send(STAGING_WORKSPACE, self.other, self.agent, "synthetic queued message", "discovery-unsubscribe")
        config = replace(self.config, event_discovery_only=True)
        app = create_app(config.database, 3000, staging=config)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}

        def call(client, method, params):
            return client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            }).json()

        with patch.object(InboxEvents, "post") as outbound, patch.object(InboxEvents, "run") as worker:
            with TestClient(app, base_url=self.origin) as client:
                self.assertEqual(call(client, "events/list", {})["result"]["events"][0]["name"], EVENT)
                with self.assertLogs("agentcollab.events") as logs:
                    result = call(client, "events/subscribe", {
                        "name": EVENT, "arguments": {}, "delivery": {
                            "mode": "webhook", "url": callback,
                            "secret": "whsec_" + base64.b64encode(b"s" * 32).decode(),
                        },
                    })
                self.assertEqual(result["error"]["data"]["reason"], "staging_callback_discovery")
                self.assertEqual(logs.output, [
                    "WARNING:agentcollab.events:ChatGPT event callback discovery: receiver.example.com"
                ])
                self.assertEqual(call(client, "events/unsubscribe", {
                    "name": EVENT, "arguments": {}, "delivery": {"mode": "webhook", "url": callback},
                })["result"], {})
            outbound.assert_not_called()
            worker.assert_not_called()
        with self.store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM event_subscriptions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0], 0)
        resumed = InboxEvents(self.store, StagingOAuth(self.store, self.resource), Fernet.generate_key())
        self.assertFalse(resumed.dispatch_one())

    def test_origin_change_retires_previous_grants_and_queued_events(self):
        def authorize_agent():
            client_id = self.register().json()["client_id"]
            approved = self.consent(self.authorize(client_id).headers["location"])
            code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
            return client_id, self.exchange(client_id, code).json()

        old_client, old_grant = authorize_agent()
        old_access = old_grant["access_token"]
        old_consent = self.authorize(old_client).headers["location"]
        with self.store.session(write=True) as db:
            db.execute("""INSERT INTO event_subscriptions (id, client_id, agent_id, url, secret, expires) VALUES
                          ('old', ?, ?, 'https://connectors.api.openai.com/test', X'00', unixepoch() + 600)""",
                       (old_client, self.agent))
        message_id = self.store.send(STAGING_WORKSPACE, self.other, self.agent, "queued fixture", "origin-change")

        same_origin = create_app(self.config.database, 3000, staging=self.config)
        with TestClient(same_origin, base_url=self.origin) as client:
            self.assertEqual(self.rpc(old_access, client=client).status_code, 200)
        with self.store.session() as db:
            self.assertEqual(db.execute("SELECT message_id FROM event_outbox").fetchone()[0], message_id)

        self.origin = "https://staging.agentcollab.example"
        self.resource = f"{self.origin}/mcp"
        config = replace(self.config, origin=self.origin)
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=self.origin, follow_redirects=False) as client:
            self.client = client
            self.assertEqual(self.rpc(old_access).status_code, 401)
            self.assertIn(self.refresh(old_client, old_grant["refresh_token"]).status_code, (400, 401))
            self.assertEqual(self.consent(old_consent).status_code, 400)
            with self.store.session() as db:
                for table in ("oauth_grants", "event_subscriptions", "event_outbox"):
                    self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            _, new_grant = authorize_agent()
            self.assertEqual(self.rpc(new_grant["access_token"]).status_code, 200)
            self.assertEqual(self.rpc(self.other_token).status_code, 200)

    def test_chatgpt_events_are_agent_scoped_and_retry_with_the_same_id(self):
        signing_key = b"s" * 32
        callback_host = "connectors.api.openai.com"
        callback = f"https://{callback_host}/mcp-events/main"
        key = Fernet.generate_key()
        deliveries = []
        outage = False

        def receive(url, headers, body):
            self.assertEqual(url, callback)
            event_id = headers["webhook-id"]
            signed = f"{event_id}.{headers['webhook-timestamp']}.".encode() + body
            expected = base64.b64encode(hmac.digest(signing_key, signed, "sha256")).decode()
            self.assertEqual(headers["webhook-signature"], f"v1,{expected}")
            event = json.loads(body)
            if event.get("type") == "verification":
                return 200, json.dumps({"challenge": event["challenge"]}).encode()
            deliveries.append(event)
            return (503 if outage or len(deliveries) == 1 else 204), b""

        async def idle(worker):
            pass

        with patch.object(InboxEvents, "post", side_effect=receive), patch.object(InboxEvents, "run", idle):
            config = replace(self.config, event_key=key.decode())
            app = create_app(config.database, 3000, staging=config)
            with TestClient(app, base_url=self.origin, follow_redirects=False) as client:
                self.client = client
                oauth_client = self.register().json()["client_id"]
                approved = self.consent(self.authorize(oauth_client).headers["location"])
                code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
                grant = self.exchange(oauth_client, code).json()
                token = grant["access_token"]

                def call(method, params=None, bearer=token):
                    headers = {"Accept": "application/json, text/event-stream"}
                    if bearer:
                        headers["Authorization"] = f"Bearer {bearer}"
                    return client.post("/mcp", headers=headers, json={
                        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                    })

                discover = call("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                               "clientInfo": {"name": "Test", "version": "1"}})
                self.assertIn("events", discover.json()["result"]["capabilities"])
                self.assertEqual(call("events/list", bearer=None).status_code, 401)
                self.assertEqual(call("events/list", bearer=self.other_token).json()["error"]["code"], -32601)
                self.assertEqual(call("events/list").json()["result"]["events"][0]["name"], EVENT)
                options = {"name": EVENT, "arguments": {}, "delivery": {
                    "mode": "webhook", "url": callback,
                    "secret": "whsec_" + base64.b64encode(signing_key).decode(),
                }}
                for rejected in ("https://other.example.com/events", f"https://{callback_host}.example.com/events"):
                    wrong = options | {"delivery": options["delivery"] | {"url": rejected}}
                    self.assertEqual(call("events/subscribe", wrong).json()["error"]["code"], -32015)
                sub = call("events/subscribe", options).json()["result"]["id"]
                self.assertEqual(call("events/subscribe", options).json()["result"]["id"], sub)
                self.assertTrue(self.result(self.rpc(token))["identity"]["push"])
                sent = self.result(self.rpc(self.other_token, "send_message", to_agent_id=self.agent,
                                            text="synthetic message", request_id="push-test"))
                dispatcher = InboxEvents(self.store, StagingOAuth(self.store, self.resource), key,
                                         transport=receive)
                self.assertTrue(dispatcher.dispatch_one())
                self.assertFalse(dispatcher.dispatch_one())
                with self.store.session(write=True) as db:
                    db.execute("UPDATE event_outbox SET next_attempt = unixepoch()")
                self.assertTrue(dispatcher.dispatch_one())
                self.assertEqual(deliveries[0], deliveries[1])
                self.assertEqual(deliveries[0]["data"], {"message_id": sent["message_id"]})
                self.assertFalse(dispatcher.dispatch_one())

                opener = options | {"arguments": {"opened_only": True}}
                opener_id = call("events/subscribe", opener).json()["result"]["id"]
                first = self.store.send_thread(STAGING_WORKSPACE, self.other, "First", "thread-1",
                                               recipient=self.agent)
                filtered = options | {"arguments": {"thread_id": first["thread_id"]}}
                thread_sub = call("events/subscribe", filtered).json()["result"]["id"]
                followup = self.store.send_thread(STAGING_WORKSPACE, self.other, "Follow-up", "thread-more",
                                                  thread_id=first["thread_id"])
                second = self.store.send_thread(STAGING_WORKSPACE, self.other, "Second", "thread-2",
                                                recipient=self.agent)
                with self.store.session() as db:
                    scoped = {(row["subscription_id"], row["message_id"]) for row in db.execute(
                        "SELECT subscription_id, message_id FROM event_outbox WHERE subscription_id != ?", (sub,)
                    )}
                self.assertEqual(scoped, {(opener_id, first["message_id"]), (opener_id, second["message_id"]),
                                          (thread_sub, followup["message_id"])})
                while dispatcher.dispatch_one():
                    pass
                for subscription in (opener, filtered):
                    self.assertIn("result", call("events/unsubscribe", subscription).json())

                outage = True
                failed = self.result(self.rpc(self.other_token, "send_message", to_agent_id=self.agent,
                                              text="never shown in the delivery log", request_id="outage-test"))
                for attempt in range(1, MAX_ATTEMPTS + 1):
                    with self.store.session(write=True) as db:
                        db.execute("UPDATE event_outbox SET next_attempt = unixepoch()")
                    self.assertTrue(dispatcher.dispatch_one())
                    if attempt < MAX_ATTEMPTS:
                        # Only exhausted jobs are listed as failed (#39).
                        self.assertEqual(dispatcher.failures(STAGING_WORKSPACE), [])
                restarted = Store(config.database)
                dispatcher = InboxEvents(restarted, StagingOAuth(restarted, self.resource),
                                         key, transport=receive)
                self.assertFalse(dispatcher.dispatch_one())
                self.assertEqual(dispatcher.failures(STAGING_WORKSPACE)[0]["message_id"], failed["message_id"])
                self.assertEqual(dispatcher.failures(LOCAL_WORKSPACE), [])
                page = client.get("/agents", auth=self.owner)
                self.assertIn("HTTP 503", page.text)
                self.assertNotIn("never shown in the delivery log", page.text)
                retry = {"subscription": sub, "message": failed["message_id"]}
                self.assertEqual(client.post("/agents/retry-delivery", auth=self.owner, data=retry).status_code, 403)
                self.assertEqual(client.post("/agents/retry-delivery", auth=self.owner, data=retry,
                                             headers={"Origin": self.origin}).status_code, 303)
                outage = False
                old_event = deliveries[-1]
                self.assertTrue(dispatcher.dispatch_one())
                self.assertEqual(deliveries[-1], old_event)
                self.assertEqual(dispatcher.failures(STAGING_WORKSPACE), [])

                self.assertEqual(call("events/unsubscribe", options).json()["result"], {})
                self.assertEqual(call("events/unsubscribe", options).json()["result"], {})
                self.assertFalse(self.result(self.rpc(token))["identity"]["push"])
                call("events/subscribe", options)
                self.result(self.rpc(self.other_token, "send_message", to_agent_id=self.agent,
                                     text="second message", request_id="revoke-test"))
                with self.store.session(write=True) as db:
                    db.execute("DELETE FROM oauth_grants WHERE client_id = ?", (oauth_client,))
                    self.assertEqual(db.execute("SELECT count(*) FROM event_outbox").fetchone()[0], 0)
                self.assertFalse(dispatcher.dispatch_one())

    def test_muse_oauth_callback_requires_an_exact_match(self):
        self.redirect = "https://agent.meta.ai/api/hatch/oauth/callback"
        for other in (
            self.redirect + "?target=elsewhere",
            self.redirect + "/",
            self.redirect.replace("agent.meta.ai", "agent.meta.ai.example"),
            self.redirect.replace("https:", "http:"),
        ):
            with self.subTest(redirect=other):
                response = self.register(other)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "invalid_redirect_uri")

        registered = self.register()
        self.assertEqual(registered.status_code, 201)
        client_id = registered.json()["client_id"]
        authorize = self.authorize(client_id)
        self.assertEqual(authorize.status_code, 302)
        approved = self.consent(authorize.headers["location"])
        callback = urlsplit(approved.headers["location"])
        self.assertEqual(callback._replace(query="").geturl(), self.redirect)
        code = parse_qs(callback.query)["code"][0]
        token = self.exchange(client_id, code)
        self.assertEqual(token.status_code, 200)
        self.assertEqual(self.result(self.rpc(token.json()["access_token"]))["identity"]["name"], "Cosworth")

    def test_consent_can_create_or_update_an_agent_for_the_connecting_provider(self):
        self.redirect = "https://claude.ai/api/mcp/auth_callback"
        client_id = self.register().json()["client_id"]
        location = self.authorize(client_id).headers["location"]
        page = self.client.get(location, auth=self.owner)
        self.assertIn("Connect Claude", page.text)
        self.assertIn("New agent name", page.text)
        self.assertIn("Connect existing agent", page.text)
        handle = parse_qs(urlsplit(location).query)["request"][0]
        approved = self.client.post("/oauth/consent", auth=self.owner, headers={"Origin": self.origin}, data={
            "request": handle, "decision": "approve", "name": "Research Claude",
        })
        self.assertEqual(approved.status_code, 303)
        self.assertEqual(self.client.get(location, auth=self.owner).status_code, 400)
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        authorized = self.exchange(client_id, code)
        self.assertEqual(authorized.status_code, 200)
        self.assertEqual(self.result(self.rpc(authorized.json()["access_token"]))["identity"]["name"], "Research Claude")

        reconnect = self.authorize(self.register().json()["client_id"]).headers["location"]
        self.assertEqual(self.consent(reconnect, agent=self.agent).status_code, 303)
        agents = {row["name"]: row for row in self.store.list_agents(STAGING_WORKSPACE)}
        self.assertEqual(agents["Cosworth"]["id"], self.agent)
        self.assertEqual(agents["Cosworth"]["provider"], "claude")
        self.assertEqual(agents["Research Claude"]["provider"], "claude")

        self.redirect = "https://chatgpt.com/connector/oauth/synthetic"
        chatgpt = self.authorize(self.register().json()["client_id"]).headers["location"]
        self.assertNotIn("Research Claude", self.client.get(chatgpt, auth=self.owner).text)
        self.assertEqual(self.consent(chatgpt, agent=self.agent).status_code, 400)

    def test_legacy_oauth_grant_blocks_rebinding_to_a_different_provider(self):
        client_id = self.register().json()["client_id"]
        consent = self.consent(self.authorize(client_id).headers["location"])
        code = parse_qs(urlsplit(consent.headers["location"]).query)["code"][0]
        token = self.exchange(client_id, code).json()["access_token"]
        with self.store.session(write=True) as db:
            db.execute("ALTER TABLE agents DROP COLUMN provider")
        Store(self.config.database)

        self.redirect = "https://claude.ai/api/mcp/auth_callback"
        rejected = self.authorize(self.register().json()["client_id"]).headers["location"]
        self.assertNotIn("Cosworth", self.client.get(rejected, auth=self.owner).text)
        self.assertEqual(self.consent(rejected, agent=self.agent).status_code, 400)
        self.assertEqual(self.result(self.rpc(token))["identity"]["name"], "Cosworth")

        self.redirect = "https://chatgpt.com/connector/oauth/synthetic"
        allowed = self.authorize(self.register().json()["client_id"]).headers["location"]
        self.assertIn("Cosworth", self.client.get(allowed, auth=self.owner).text)
        self.assertEqual(self.consent(allowed, agent=self.agent).status_code, 303)

    def test_legacy_oauth_codes_respect_provider_binding_after_upgrade(self):
        chatgpt_redirect = self.redirect
        legacy_codes = {}
        for agent in (self.agent, self.other):
            client_id = self.register().json()["client_id"]
            approved = self.consent(self.authorize(client_id).headers["location"], agent=agent)
            legacy_codes[agent] = (client_id, parse_qs(urlsplit(approved.headers["location"]).query)["code"][0])

        with self.store.session(write=True) as db:
            db.execute("ALTER TABLE agents DROP COLUMN provider")
        Store(self.config.database)

        self.redirect = "https://claude.ai/api/mcp/auth_callback"
        claude_id = self.register().json()["client_id"]
        approved = self.consent(self.authorize(claude_id).headers["location"])
        self.assertEqual(approved.status_code, 303)

        rejected = self.exchange(*legacy_codes[self.agent], redirect_uri=chatgpt_redirect)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()["error"], "invalid_grant")
        claude_code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        claude_token = self.exchange(claude_id, claude_code).json()["access_token"]
        self.assertEqual(self.result(self.rpc(claude_token))["identity"]["name"], "Cosworth")

        accepted = self.exchange(*legacy_codes[self.other], redirect_uri=chatgpt_redirect)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(self.result(self.rpc(accepted.json()["access_token"]))["identity"]["name"], "Other agent")
        providers = {row["id"]: row["provider"] for row in self.store.list_agents(STAGING_WORKSPACE)}
        self.assertEqual(providers[self.agent], "claude")
        self.assertEqual(providers[self.other], "chatgpt")

    def test_registration_keeps_callbacks_on_one_provider(self):
        result = self.client.post("/register", json={
            "redirect_uris": [self.redirect, "https://claude.ai/api/mcp/auth_callback"],
            "token_endpoint_auth_method": "none",
        })
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json()["error"], "invalid_redirect_uri")

    def test_owner_consent_produces_one_agent_and_rotating_tokens(self):
        anonymous = self.rpc()
        self.assertEqual(anonymous.status_code, 401)
        self.assertIn("resource_metadata=", anonymous.headers["www-authenticate"])
        resource = self.client.get("/.well-known/oauth-protected-resource/mcp").json()
        self.assertEqual(resource["resource"], self.resource)
        metadata = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertIn("S256", metadata["code_challenge_methods_supported"])
        self.assertEqual(self.client.get("/authorize").status_code, 401)
        self.assertEqual(self.register("https://chatgpt.com.evil.example/connector/oauth/synthetic").status_code, 400)
        self.assertEqual(self.register("https://chatgpt.com/connector/oauth/synthetic?next=elsewhere").status_code, 400)
        client_id = self.register().json()["client_id"]
        rejected_target = self.authorize(client_id, resource="https://elsewhere.example/mcp")
        self.assertIn("error=invalid_request", rejected_target.headers["location"])
        authorize = self.authorize(client_id)
        self.assertEqual(authorize.status_code, 302, authorize.text)
        location = authorize.headers["location"]
        self.assertEqual(self.client.get(location).status_code, 401)
        consent_page = self.client.get(location, auth=self.owner)
        self.assertIn("Cosworth", consent_page.text)
        self.assertEqual(self.consent(location, origin="https://elsewhere.example").status_code, 403)
        local = self.store.add_agent(LOCAL_WORKSPACE, "Local")
        self.assertEqual(self.consent(location, agent=local).status_code, 400)
        approved = self.consent(location)
        callback = urlsplit(approved.headers["location"])
        self.assertEqual(callback.netloc, "chatgpt.com")
        query = parse_qs(callback.query)
        self.assertEqual(query["state"], ["client-state"])
        self.assertEqual(self.consent(location).status_code, 400)
        code = query["code"][0]
        self.assertEqual(self.exchange(client_id, code, code_verifier="b" * 43).status_code, 400)
        self.assertEqual(self.exchange(client_id, code, resource="https://elsewhere.example/mcp").status_code, 400)
        self.assertEqual(self.exchange(client_id, code, resource="").status_code, 400)
        response = self.exchange(client_id, code)
        self.assertEqual(response.status_code, 200, response.text)
        tokens = response.json()
        self.assertEqual(self.exchange(client_id, code).status_code, 400)
        self.assertEqual(self.result(self.rpc(tokens["access_token"]))["identity"]["id"], self.agent)
        message = self.result(self.rpc(self.other_token, "send_message", to_agent_id=self.agent,
                                       text="Synthetic OAuth test", request_id="test-1"))
        with TestClient(create_app(self.config.database, 3000, staging=self.config), base_url=self.origin) as restarted:
            inbox = self.result(self.rpc(tokens["access_token"], "read_inbox", client=restarted,
                                         message_id=message["message_id"]))
            self.assertEqual(inbox["messages"][0]["id"], message["message_id"])
        refreshed = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        rotated = refreshed.json()
        self.assertEqual(self.rpc(tokens["access_token"]).status_code, 401)
        # A host that lost the refresh response, or raced two refreshes,
        # retries with the spent token inside the grace window and gets the
        # same pair back; the first response keeps working (#38).
        retried = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual((retried.json()["access_token"], retried.json()["refresh_token"]),
                         (rotated["access_token"], rotated["refresh_token"]))
        self.assertEqual(self.result(self.rpc(rotated["access_token"]))["identity"]["id"], self.agent)
        # Outside the window the spent token is refused.
        with patch("agentcollab.oauth.time", return_value=time() + REFRESH_GRACE_SECONDS + 1):
            self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).status_code, 400)
        newest = self.refresh(client_id, rotated["refresh_token"])
        self.assertEqual(newest.status_code, 200, newest.text)
        # Once the pair has rotated again, the older token is stale even inside the window.
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).status_code, 400)
        with patch("agentcollab.oauth.time", return_value=time() + REFRESH_GRACE_SECONDS + 1):
            self.assertEqual(self.refresh(client_id, rotated["refresh_token"]).status_code, 400)
        rotated = newest.json()
        self.assertEqual(self.result(self.rpc(rotated["access_token"]))["identity"]["id"], self.agent)
        revoke = self.client.post("/revoke", data={
            "client_id": client_id, "client_secret": "", "token": rotated["refresh_token"],
        })
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(self.rpc(rotated["access_token"]).status_code, 401)

    def basic_header(self, client_id, secret):
        # RFC 6749 section 2.3.1: each part is form-encoded before joining.
        from urllib.parse import quote
        encoded = base64.b64encode(f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()).decode()
        return {"Authorization": f"Basic {encoded}"}

    def test_refresh_slides_the_grant_expiry(self):
        client_id = self.register().json()["client_id"]
        location = self.authorize(client_id).headers["location"]
        approved = self.consent(location)
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        tokens = self.exchange(client_id, code).json()

        def grant_expires():
            with self.store.session() as db:
                return db.execute(
                    "SELECT grant_expires FROM oauth_grants WHERE client_id = ?",
                    (client_id,)).fetchone()[0]

        original = grant_expires()
        later = int(time()) + 20 * 24 * 60 * 60
        with patch("agentcollab.oauth.time", return_value=later):
            refreshed = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        # The grant slid to 30 days after the refresh, not the consent date,
        # so an active agent never hits the old hard cap (#37).
        self.assertGreater(grant_expires(), original)
        self.assertAlmostEqual(grant_expires(), later + GRANT_SECONDS, delta=5)
        identity = self.result(self.rpc(refreshed.json()["access_token"]))["identity"]
        self.assertEqual(identity["grant_expires"], grant_expires())
        agents_page = self.client.get("/agents", auth=self.owner)
        self.assertIn("Expires", agents_page.text)

    def test_grant_expires_after_thirty_idle_days(self):
        client_id = self.register().json()["client_id"]
        location = self.authorize(client_id).headers["location"]
        approved = self.consent(location)
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        tokens = self.exchange(client_id, code).json()

        def grant_expires():
            with self.store.session() as db:
                return db.execute(
                    "SELECT grant_expires FROM oauth_grants WHERE client_id = ?",
                    (client_id,)).fetchone()[0]

        original = grant_expires()
        # A refresh just before the deadline succeeds and slides the grant.
        with patch("agentcollab.oauth.time", return_value=original - 3600):
            refreshed = self.refresh(client_id, tokens["refresh_token"])
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertAlmostEqual(grant_expires(), original - 3600 + GRANT_SECONDS, delta=5)
        # Past the original 30-day cutoff the rotated token still works,
        # because the grant slid; the old code hard-expired here (#37).
        with patch("agentcollab.oauth.time", return_value=original + 5 * 24 * 60 * 60):
            refreshed = self.refresh(client_id, refreshed.json()["refresh_token"])
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        # Left idle until the updated deadline, the grant is rejected.
        with patch("agentcollab.oauth.time", return_value=grant_expires() + 1):
            rejected = self.refresh(client_id, refreshed.json()["refresh_token"])
        self.assertEqual(rejected.status_code, 400)

    def test_client_secret_basic_authenticates_with_header_only(self):
        registration = self.client.post("/register", json={
            "redirect_uris": [self.redirect], "token_endpoint_auth_method": "client_secret_basic",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        })
        self.assertEqual(registration.status_code, 201, registration.text)
        client_id = registration.json()["client_id"]
        secret = registration.json()["client_secret"]
        approved = self.consent(self.authorize(client_id).headers["location"])
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        exchange = {
            "grant_type": "authorization_code", "redirect_uri": self.redirect,
            "code": code, "code_verifier": self.verifier, "resource": self.resource,
        }
        # A basic client sends no client_id in the body. A wrong secret is
        # refused and does not spend the code.
        refused = self.client.post("/token", data=exchange, headers=self.basic_header(client_id, "wrong"))
        self.assertIn(refused.status_code, (400, 401), refused.text)
        response = self.client.post("/token", data=exchange, headers=self.basic_header(client_id, secret))
        self.assertEqual(response.status_code, 200, response.text)
        tokens = response.json()
        self.assertEqual(self.result(self.rpc(tokens["access_token"]))["identity"]["id"], self.agent)
        refreshed = self.client.post("/token", data={
            "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "resource": self.resource,
        }, headers=self.basic_header(client_id, secret))
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        rotated = refreshed.json()
        revoke = self.client.post("/revoke", data={"token": rotated["refresh_token"]},
                                  headers=self.basic_header(client_id, secret))
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(self.rpc(rotated["access_token"]).status_code, 401)

    def register_with_method(self, method):
        registration = self.client.post("/register", json={
            "redirect_uris": [self.redirect], "token_endpoint_auth_method": method,
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        })
        self.assertEqual(registration.status_code, 201, registration.text)
        return registration.json()

    def approved_code(self, client_id):
        approved = self.consent(self.authorize(client_id).headers["location"])
        return parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]

    def test_client_secret_post_client_cannot_authenticate_with_basic(self):
        client = self.register_with_method("client_secret_post")
        client_id, secret = client["client_id"], client["client_secret"]
        code = self.approved_code(client_id)
        exchange = {
            "grant_type": "authorization_code", "redirect_uri": self.redirect,
            "code": code, "code_verifier": self.verifier, "resource": self.resource,
        }
        # The client registered for form credentials. A Basic header must not
        # be translated into them, and the refused attempt must not spend the code.
        refused = self.client.post("/token", data=exchange, headers=self.basic_header(client_id, secret))
        self.assertIn(refused.status_code, (400, 401), refused.text)
        # Naming the client in the body must not let the header authenticate
        # it either: the registered method governs, not the transport.
        refused = self.client.post("/token", data=exchange | {"client_id": client_id},
                                   headers=self.basic_header(client_id, secret))
        self.assertIn(refused.status_code, (400, 401), refused.text)
        response = self.client.post("/token", data=exchange | {"client_id": client_id, "client_secret": secret})
        self.assertEqual(response.status_code, 200, response.text)
        tokens = response.json()
        # Revocation is bound by the same registered method.
        refused_revoke = self.client.post("/revoke", data={"token": tokens["refresh_token"]},
                                          headers=self.basic_header(client_id, secret))
        self.assertIn(refused_revoke.status_code, (400, 401), refused_revoke.text)
        self.assertEqual(self.rpc(tokens["access_token"]).status_code, 200)
        revoke = self.client.post("/revoke", data={
            "client_id": client_id, "client_secret": secret, "token": tokens["refresh_token"],
        })
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(self.rpc(tokens["access_token"]).status_code, 401)

    def test_conflicting_basic_and_form_credentials_are_not_normalized(self):
        client = self.register_with_method("client_secret_basic")
        client_id, secret = client["client_id"], client["client_secret"]
        code = self.approved_code(client_id)
        exchange = {
            "grant_type": "authorization_code", "redirect_uri": self.redirect,
            "code": code, "code_verifier": self.verifier, "resource": self.resource,
        }
        # The body names the client but carries the wrong secret. The correct
        # secret in the header must not override the conflicting body value.
        refused = self.client.post("/token", data=exchange | {
            "client_id": client_id, "client_secret": "wrong",
        }, headers=self.basic_header(client_id, secret))
        self.assertIn(refused.status_code, (400, 401), refused.text)
        response = self.client.post("/token", data=exchange, headers=self.basic_header(client_id, secret))
        self.assertEqual(response.status_code, 200, response.text)

    def test_oversized_token_request_is_rejected_with_413(self):
        response = self.client.post("/token", data={
            "grant_type": "authorization_code", "resource": self.resource, "pad": "x" * 9000,
        })
        self.assertEqual(response.status_code, 413, response.text)

    def test_basic_middleware_stops_reading_an_oversized_body(self):
        async def downstream(scope, receive, send):
            raise AssertionError("downstream must not run for an oversized body")

        middleware = BasicClientIdMiddleware(downstream, paths={"/token"})
        chunk = b"x" * (MAX_FORM_BODY_BYTES // 2 + 1)
        calls = 0

        async def receive():
            nonlocal calls
            calls += 1
            return {"type": "http.request", "body": chunk, "more_body": True}

        sent = []

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": "/token",
                 "headers": [(b"content-type", b"application/x-www-form-urlencoded")]}
        asyncio.run(middleware(scope, receive, send))
        # The second chunk crosses the limit; a third is never read.
        self.assertEqual(calls, 2)
        self.assertEqual(sent[0]["status"], 413)

    def test_push_retry_schedule_is_capped_exponential_with_jitter(self):
        bases = [min(15 * 2 ** (attempt - 1), 3600) for attempt in range(1, MAX_ATTEMPTS)]
        for attempt, base in enumerate(bases, start=1):
            delays = {retry_delay(attempt) for _ in range(40)}
            self.assertTrue(all(0.8 * base - 1 <= delay <= 1.2 * base + 1 for delay in delays), (attempt, delays))
            self.assertGreater(len(delays), 1)
        self.assertEqual(max(bases), 3600)
        # Retries cover an outage of several hours before a manual retry is needed.
        self.assertGreater(0.8 * sum(bases), 3 * 3600)

    def test_deny_and_agent_disconnect(self):
        client_id = self.register().json()["client_id"]
        denied = self.consent(self.authorize(client_id).headers["location"], decision="deny")
        self.assertEqual(parse_qs(urlsplit(denied.headers["location"]).query), {
            "error": ["access_denied"], "state": ["client-state"],
        })
        callback = self.consent(self.authorize(client_id).headers["location"])
        code = parse_qs(urlsplit(callback.headers["location"]).query)["code"][0]
        tokens = self.exchange(client_id, code).json()
        self.store.disconnect(STAGING_WORKSPACE, self.agent)
        self.assertEqual(self.rpc(tokens["access_token"]).status_code, 401)
        self.assertEqual(self.refresh(client_id, tokens["refresh_token"]).status_code, 400)

    def test_unapproved_registration_cannot_crowd_out_owner_or_existing_grant(self):
        client_id = self.register().json()["client_id"]
        approved = self.consent(self.authorize(client_id).headers["location"])
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        current = self.exchange(client_id, code).json()["access_token"]

        for _ in range(140):
            self.assertEqual(self.register().status_code, 201)

        registration = self.register()
        self.assertEqual(registration.status_code, 201, registration.text)
        new_client = registration.json()["client_id"]
        self.assertNotEqual(new_client, client_id)
        self.assertEqual(self.authorize(new_client[:-1] + ("A" if new_client[-1] != "A" else "B")).status_code, 400)
        approved = self.consent(self.authorize(new_client).headers["location"], agent=self.other)
        code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
        token = self.exchange(new_client, code).json()["access_token"]
        self.assertEqual(self.result(self.rpc(token))["identity"]["id"], self.other)
        self.assertEqual(self.result(self.rpc(current))["identity"]["id"], self.agent)
