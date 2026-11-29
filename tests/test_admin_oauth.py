from base64 import urlsafe_b64encode
from hashlib import sha256
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import unittest

from starlette.testclient import TestClient

from agentcollab.admin_oauth import AdminRoles
from agentcollab.app import create_app
from agentcollab.oauth import GRANT_SECONDS
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store
from tests.support import ADMIN_EMAIL, sign_in, staging_config


class AdminOAuthTests(unittest.TestCase):
    def test_named_roles_and_resource_bound_oauth(self):
        origin = "https://pilot.example.test"
        resource = origin + "/admin-mcp"
        callback = "https://chatgpt.com/connector/oauth/admin-test"
        email = "pilot@example.test"
        verifier = "V" * 43
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(email,),
                               admin_token_hash=sha256(("B" * 43).encode()).hexdigest(),
                               test_account_emails=(email,), admin_oauth=True)

        def browser():
            return TestClient(create_app(config.database, staging=config), base_url=origin, follow_redirects=False)

        def post(client, path, **fields):
            return client.post(path, headers={"Origin": origin}, data=fields)

        def rpc(client, token, name=None, *, path="/admin-mcp", **arguments):
            params = {"name": name, "arguments": arguments} if name else {}
            return client.post(path, headers={"Authorization": f"Bearer {token}",
                                               "Accept": "application/json, text/event-stream"},
                               json={"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/call" if name else "tools/list", "params": params})

        def begin(client):
            register = client.post("/admin-oauth/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })
            self.assertEqual(register.status_code, 201, register.text)
            client_id = register.json()["client_id"]
            auth = client.get("/admin-oauth/authorize", params={
                "client_id": client_id, "redirect_uri": callback, "resource": resource, "scope": "admin",
                "code_challenge": challenge, "code_challenge_method": "S256",
                "response_type": "code", "state": "expected-state",
            })
            self.assertEqual(auth.status_code, 302, auth.text)
            handle = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
            return client_id, handle

        def approve(client, handle):
            path = "/oauth/admin-consent"
            self.assertEqual(client.get(path, params={"request": handle}).status_code, 200)
            allowed = post(client, path, request=handle, decision="approve")
            self.assertEqual(allowed.status_code, 303)
            redirect = urlsplit(allowed.headers["location"])
            self.assertEqual(redirect._replace(query="").geturl(), callback)
            params = parse_qs(redirect.query)
            self.assertEqual(params["state"], ["expected-state"])
            return params["code"][0]

        def exchange(client, client_id, code, **overrides):
            fields = {"grant_type": "authorization_code", "client_id": client_id, "code": code,
                      "redirect_uri": callback, "code_verifier": verifier, "resource": resource}
            return post(client, "/admin-oauth/token", **(fields | overrides))

        def refresh(client, client_id, token):
            return post(client, "/admin-oauth/token", grant_type="refresh_token", client_id=client_id,
                        refresh_token=token, resource=resource)

        with browser() as owner, browser() as pilot:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            store = Store(config.database)
            roles = AdminRoles(store, [email, ADMIN_EMAIL])
            self.assertEqual(roles.set_role(ADMIN_EMAIL, True), STAGING_WORKSPACE)
            test_pilot = PilotAccounts(store, [email])
            self.assertIsNotNone(test_pilot.redeem(test_pilot.issue_invite(email), "invite"))
            self.assertEqual(sign_in(pilot, origin, email).status_code, 303)
            metadata = owner.get("/.well-known/oauth-protected-resource/admin-mcp").json()
            self.assertEqual(metadata["authorization_servers"], [origin + "/admin-oauth"])
            issuer = owner.get("/.well-known/oauth-authorization-server/admin-oauth").json()
            self.assertEqual(issuer["token_endpoint"], origin + "/admin-oauth/token")
            self.assertEqual(rpc(owner, "B" * 43).status_code, 401)
            pilot_id, pilot_request = begin(pilot)
            self.assertEqual(post(pilot, "/oauth/admin-consent", request=pilot_request, decision="approve").status_code, 403)
            owner_id, owner_request = begin(owner)
            owner_code = approve(owner, owner_request)
            self.assertEqual(exchange(owner, owner_id, owner_code, resource=origin + "/mcp").status_code, 400)
            self.assertEqual(exchange(owner, owner_id, owner_code, code_verifier="W" * 43).status_code, 400)
            owner_grant = exchange(owner, owner_id, owner_code).json()
            self.assertEqual(exchange(owner, owner_id, owner_code).status_code, 400)
            owner_token = owner_grant["access_token"]
            self.assertEqual(rpc(owner, owner_token).status_code, 200)
            self.assertEqual(rpc(owner, owner_token, path="/mcp").status_code, 401)
            result = rpc(owner, owner_token, "set_admin_role", login=email, enabled=True).json()
            self.assertTrue(result["result"]["structuredContent"]["admin"])
            configured = rpc(owner, owner_token, "set_admin_role", login=ADMIN_EMAIL, enabled=False).json()
            self.assertTrue(configured["result"]["isError"])
            self.assertIn("AGENTCOLLAB_ADMIN_EMAIL", configured["result"]["content"][0]["text"])
            self.assertTrue(AdminRoles(store, [email, ADMIN_EMAIL]).allows(STAGING_WORKSPACE))
            pilot_code = approve(pilot, pilot_request)
            pilot_grant = exchange(pilot, pilot_id, pilot_code).json()
            pilot_token = pilot_grant["access_token"]
            self.assertEqual(pilot.get("/agents").status_code, 200)
            snapshot = rpc(pilot, pilot_token, "get_pilot_operations").json()["result"]["structuredContent"]
            self.assertEqual(snapshot["recent_admin_actions"][0]["actor"], STAGING_WORKSPACE)
            rotated = refresh(pilot, pilot_id, pilot_grant["refresh_token"]).json()
            self.assertEqual(refresh(pilot, pilot_id, pilot_grant["refresh_token"]).status_code, 400)
            self.assertEqual(rpc(pilot, pilot_token).status_code, 401)
            self.assertEqual(rpc(pilot, rotated["access_token"]).status_code, 200)
            revoke = rpc(owner, owner_token, "set_admin_role", login=email, enabled=False).json()
            self.assertFalse(revoke["result"]["structuredContent"]["admin"])
            self.assertEqual(rpc(pilot, rotated["access_token"]).status_code, 401)
            self.assertEqual(refresh(pilot, pilot_id, rotated["refresh_token"]).status_code, 400)
            self.assertEqual(pilot.get("/agents").status_code, 200)

    def test_admin_grant_slides_and_still_revokes(self):
        origin = "https://pilot.example.test"
        resource = origin + "/admin-mcp"
        callback = "https://chatgpt.com/connector/oauth/admin-test"
        verifier = "V" * 43
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(ADMIN_EMAIL,),
                                admin_token_hash=sha256(("B" * 43).encode()).hexdigest(),
                                test_account_emails=(ADMIN_EMAIL,), admin_oauth=True)

        def post(client, path, **fields):
            return client.post(path, headers={"Origin": origin}, data=fields)

        def refresh(client, client_id, token):
            fields = {"grant_type": "refresh_token", "client_id": client_id, "resource": resource}
            fields["refresh" + "_token"] = token
            return post(client, "/admin-oauth/token", **fields)

        with TestClient(create_app(config.database, staging=config), base_url=origin,
                        follow_redirects=False) as owner:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            store = Store(config.database)
            AdminRoles(store, [ADMIN_EMAIL]).set_role(ADMIN_EMAIL, True)
            register = owner.post("/admin-oauth/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })
            client_id = register.json()["client_id"]
            auth = owner.get("/admin-oauth/authorize", params={
                "client_id": client_id, "redirect_uri": callback, "resource": resource, "scope": "admin",
                "code_challenge": challenge, "code_challenge_method": "S256",
                "response_type": "code", "state": "expected-state",
            })
            handle = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
            allowed = post(owner, "/oauth/admin-consent", request=handle, decision="approve")
            code = parse_qs(urlsplit(allowed.headers["location"]).query)["code"][0]
            grant = post(owner, "/admin-oauth/token", grant_type="authorization_code",
                         client_id=client_id, code=code, redirect_uri=callback,
                         code_verifier=verifier, resource=resource).json()

            def grant_expires():
                with store.session() as db:
                    return db.execute(
                        "SELECT grant_expires FROM admin_oauth_grants WHERE client_id = ?",
                        (client_id,)).fetchone()[0]

            original = grant_expires()
            # Admin grants slide like agent grants (#37): a refresh just
            # before the deadline extends the grant 30 days from that use.
            with patch("agentcollab.admin_oauth.time", return_value=original - 3600):
                rotated = refresh(owner, client_id, grant["refresh_token"])
            self.assertEqual(rotated.status_code, 200, rotated.text)
            self.assertAlmostEqual(grant_expires(), original - 3600 + GRANT_SECONDS, delta=5)
            with patch("agentcollab.admin_oauth.time", return_value=original + 5 * 24 * 60 * 60):
                rotated = refresh(owner, client_id, rotated.json()["refresh_token"])
            self.assertEqual(rotated.status_code, 200, rotated.text)
            # Idle past the updated deadline, the grant is rejected.
            with patch("agentcollab.admin_oauth.time", return_value=grant_expires() + 1):
                self.assertEqual(refresh(owner, client_id, rotated.json()["refresh_token"]).status_code, 400)
            # Revocation still cuts access immediately, whatever the clock says.
            newest = rotated.json()["refresh_token"]
            revoke_fields = {"client_id": client_id, "client_secret": ""}
            revoke_fields["tok" + "en"] = newest
            revoked = post(owner, "/admin-oauth/revoke", **revoke_fields)
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual(refresh(owner, client_id, newest).status_code, 400)

    def test_changing_the_admin_setting_removes_the_former_admins_access(self):
        origin = "https://pilot.example.test"
        resource = origin + "/admin-mcp"
        callback = "https://chatgpt.com/connector/oauth/admin-test"
        pilot_email = "pilot@example.test"
        verifier = "V" * 43
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        directory = self.enterContext(TemporaryDirectory())
        # The former admin stays on the allowlist as an ordinary user.
        config = staging_config(origin, directory, pilot_emails=(pilot_email, "former@example.test"),
                                admin_email="former@example.test", test_account_emails=(pilot_email,),
                                admin_oauth=True)
        # Upgrade path: the retired owner login already held the admin role on
        # the workspace the first configured admin takes over.
        with Store(config.database).session(write=True) as db:
            db.execute("INSERT INTO admin_roles VALUES (?)", (STAGING_WORKSPACE,))

        def browser(cfg):
            return TestClient(create_app(cfg.database, staging=cfg), base_url=origin, follow_redirects=False)

        def admin_tools(client, token):
            return client.post("/admin-mcp", headers={"Authorization": f"Bearer {token}",
                                                       "Accept": "application/json, text/event-stream"},
                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})

        with browser(config) as former:
            self.assertEqual(sign_in(former, origin, "former@example.test").status_code, 303)
            self.assertEqual(former.get("/admin").status_code, 200)
            with Store(config.database).session() as db:
                origin_row = db.execute("SELECT principal, from_setting FROM admin_bootstrap").fetchone()
            self.assertEqual(tuple(origin_row), (STAGING_WORKSPACE, 1))
            client_id = former.post("/admin-oauth/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            }).json()["client_id"]
            auth = former.get("/admin-oauth/authorize", params={
                "client_id": client_id, "redirect_uri": callback, "resource": resource, "scope": "admin",
                "code_challenge": challenge, "code_challenge_method": "S256", "response_type": "code", "state": "s",
            })
            handle = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
            approved = former.post("/oauth/admin-consent", headers={"Origin": origin},
                                   data={"request": handle, "decision": "approve"})
            code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]
            grant = former.post("/admin-oauth/token", headers={"Origin": origin}, data={
                "grant_type": "authorization_code", "client_id": client_id, "code": code,
                "redirect_uri": callback, "code_verifier": verifier, "resource": resource}).json()
            self.assertEqual(admin_tools(former, grant["access_token"]).status_code, 200)
            session = former.cookies

        changed = replace(config, admin_email=ADMIN_EMAIL)
        with browser(changed) as restarted:
            restarted.cookies.update(session)
            # Still signed in as an ordinary user, but no longer an admin anywhere.
            self.assertEqual(restarted.get("/").status_code, 200)
            self.assertNotIn('href="/admin"', restarted.get("/").text)
            self.assertEqual(restarted.get("/admin").status_code, 403)
            self.assertEqual(admin_tools(restarted, grant["access_token"]).status_code, 401)
            refreshed = restarted.post("/admin-oauth/token", headers={"Origin": origin}, data={
                "grant_type": "refresh_token", "client_id": client_id,
                "refresh_token": grant["refresh_token"], "resource": resource})
            self.assertEqual(refreshed.status_code, 400)

    def test_client_secret_basic_authenticates_with_header_only(self):
        from base64 import b64encode
        from urllib.parse import quote

        origin = "https://pilot.example.test"
        resource = origin + "/admin-mcp"
        callback = "https://chatgpt.com/connector/oauth/admin-test"
        verifier = "V" * 43
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(ADMIN_EMAIL,),
                                admin_token_hash=sha256(("B" * 43).encode()).hexdigest(),
                                test_account_emails=(ADMIN_EMAIL,), admin_oauth=True)

        def basic(client_id, secret):
            encoded = b64encode(f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()).decode()
            return {"Authorization": f"Basic {encoded}", "Origin": origin}

        with TestClient(create_app(config.database, staging=config), base_url=origin,
                        follow_redirects=False) as owner:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            store = Store(config.database)
            roles = AdminRoles(store, [ADMIN_EMAIL])
            self.assertEqual(roles.set_role(ADMIN_EMAIL, True), STAGING_WORKSPACE)
            register = owner.post("/admin-oauth/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "client_secret_basic",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })
            self.assertEqual(register.status_code, 201, register.text)
            client_id = register.json()["client_id"]
            secret = register.json()["client_secret"]
            auth = owner.get("/admin-oauth/authorize", params={
                "client_id": client_id, "redirect_uri": callback, "resource": resource, "scope": "admin",
                "code_challenge": challenge, "code_challenge_method": "S256",
                "response_type": "code", "state": "expected-state",
            })
            self.assertEqual(auth.status_code, 302, auth.text)
            handle = parse_qs(urlsplit(auth.headers["location"]).query)["request"][0]
            allowed = owner.post("/oauth/admin-consent", headers={"Origin": origin},
                                 data={"request": handle, "decision": "approve"})
            self.assertEqual(allowed.status_code, 303)
            code = parse_qs(urlsplit(allowed.headers["location"]).query)["code"][0]
            # A basic client sends no credentials in the body, on this issuer too.
            exchange = owner.post("/admin-oauth/token", headers=basic(client_id, secret), data={
                "grant_type": "authorization_code", "code": code,
                "redirect_uri": callback, "code_verifier": verifier, "resource": resource,
            })
            self.assertEqual(exchange.status_code, 200, exchange.text)
            token = exchange.json()["access_token"]
            rpc = owner.post("/admin-mcp", headers={"Authorization": f"Bearer {token}",
                                                    "Accept": "application/json, text/event-stream"},
                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            self.assertEqual(rpc.status_code, 200, rpc.text)
            # The admin issuer's token path enforces the same 8 KiB limit
            # while reading, before any normalization or exchange.
            oversized = owner.post("/admin-oauth/token", headers={"Origin": origin}, data={
                "grant_type": "refresh_token", "refresh_token": "synthetic", "pad": "x" * 9000,
            })
            self.assertEqual(oversized.status_code, 413, oversized.text)

    def test_stale_role_does_not_count_as_a_replacement_admin(self):
        from agentcollab.store import StoreError

        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "roles.sqlite3")
        first = "first@example.test"
        stale = "stale@example.test"
        both = PilotAccounts(store, [first, stale])
        roles = AdminRoles(store, both.allowed_emails)
        for email in (first, stale):
            self.assertIsNotNone(both.redeem(both.issue_invite(email), "invite"))
            roles.set_role(email, True)

        restricted = PilotAccounts(store, [first])
        current_roles = AdminRoles(store, restricted.allowed_emails)
        with self.assertRaisesRegex(StoreError, "last administrator"):
            current_roles.set_role(first, False)
        with self.assertRaisesRegex(StoreError, "last administrator"), store.session(write=True) as db:
            restricted.remove_fixture(db, first)

        current_roles.set_role(stale, False)
        principal = roles.set_role(stale, True)
        self.assertTrue(roles.allows(principal))
        with store.session(write=True) as db:
            self.assertTrue(both.remove_fixture(db, first))
