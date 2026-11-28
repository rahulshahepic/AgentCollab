from base64 import urlsafe_b64encode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from urllib.parse import parse_qs, urlsplit
import unittest

from starlette.testclient import TestClient

from agentcollab.admin_oauth import AdminRoles
from agentcollab.app import create_app
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.staging import StagingConfig, STAGING_WORKSPACE
from agentcollab.store import Store


class AdminOAuthTests(unittest.TestCase):
    def test_named_roles_and_resource_bound_oauth(self):
        origin = "https://pilot.example.test"
        resource = origin + "/admin-mcp"
        callback = "https://chatgpt.com/connector/oauth/admin-test"
        password = "synthetic-password"
        email = "pilot@example.test"
        verifier = "V" * 43
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        directory = self.enterContext(TemporaryDirectory())
        config = StagingConfig(origin, 3000, Path(directory) / "app.sqlite3", "", "S" * 43,
                               int(time()) + 60, True, pilot_emails=(email,), resend_api_key="fixture",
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
            self.assertEqual(post(owner, "/setup", username="owner", password=password, code="S" * 43).status_code, 303)
            store = Store(config.database)
            roles = AdminRoles(store, [email])
            roles.set_role("owner", True)
            test_pilot = PilotAccounts(store, [email])
            self.assertTrue(test_pilot.enroll(test_pilot.issue_invite(email), password))
            self.assertEqual(post(pilot, "/pilot/login", email=email, password=password).status_code, 303)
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

    def test_stale_role_does_not_count_as_a_replacement_admin(self):
        from agentcollab.accounts import OwnerAccounts
        from agentcollab.store import StoreError

        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "roles.sqlite3")
        OwnerAccounts(store, "", 0)
        first = "first@example.test"
        stale = "stale@example.test"
        both = PilotAccounts(store, [first, stale])
        roles = AdminRoles(store, both.allowed_emails)
        for email in (first, stale):
            self.assertTrue(both.enroll(both.issue_invite(email), "synthetic-password"))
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
