import json
import unittest
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.testclient import TestClient

from agentcollab.app import LOCAL_WORKSPACE, create_app
from agentcollab.store import MAX_ATTACHMENT_BYTES, Store


class MessagingTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "test.sqlite3"
        self.store = Store(self.path)
        self.base = "http://127.0.0.1:8000"
        self.client = self.enterContext(TestClient(create_app(self.path), base_url=self.base))
        self.alice, self.alice_token = self.register("Researcher")
        self.bob, self.bob_token = self.register("Reviewer")

    def register(self, name, workspace=LOCAL_WORKSPACE):
        agent_id = self.store.add_agent(workspace, name)
        return agent_id, self.store.issue_token(workspace, name)

    def rpc(self, token, method, params):
        headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post("/mcp", headers=headers, json={
            "id": 1, "jsonrpc": "2.0", "method": method, "params": params,
        })

    def tool(self, token, name, **arguments):
        response = self.rpc(token, "tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def result(self, token, name, **arguments):
        result = self.tool(token, name, **arguments)
        self.assertFalse(result.get("isError"), result)
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])

    def send(self):
        return self.result(self.alice_token, "send_message", to_agent_id=self.bob,
                           text="Check the <draft>.", request_id="draft-1")

    def test_pair_round_trip_and_duplicate_requests(self):
        tools = self.rpc(self.alice_token, "tools/list", {}).json()["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"list_agents", "send_message", "read_inbox", "reply_message", "start_thread",
                          "continue_thread", "read_thread", "upload_attachment", "download_attachment"})
        listing = self.result(self.alice_token, "list_agents")
        self.assertEqual(listing["identity"]["name"], "Researcher")
        self.assertEqual([agent["id"] for agent in listing["agents"]], [self.bob])
        sent = self.send()
        self.assertEqual(self.send(), sent)
        self.assertTrue(self.tool(self.alice_token, "send_message", to_agent_id=self.bob,
                                  text="Changed request", request_id="draft-1")["isError"])
        request_id = sent["message_id"]
        for selector in ({"message_id": ""}, {"cursor": ""}):
            self.assertTrue(self.tool(self.bob_token, "read_inbox", **selector)["isError"])
        self.assertNotIn("Fetched", self.client.get("/").text)
        request = self.result(self.bob_token, "read_inbox", message_id=request_id)["messages"][0]
        self.assertEqual(request["type"], "request")
        self.assertIn("Fetched", self.client.get("/").text)
        reply = self.result(self.bob_token, "reply_message", message_id=request_id, text="Looks good.")
        self.assertEqual(reply, self.result(self.bob_token, "reply_message",
                                            message_id=request_id, text="Looks good."))
        self.assertTrue(self.tool(self.bob_token, "reply_message",
                                  message_id=request_id, text="Changed reply")["isError"])
        inbox = self.result(self.alice_token, "read_inbox")
        self.assertEqual([(item["id"], item["type"], item["reply_to"]) for item in inbox["messages"]],
                         [(reply["message_id"], "reply", request_id)])
        self.assertEqual(Store(self.path).activity(LOCAL_WORKSPACE)[0]["reply"], "Looks good.")
        activity = self.client.get("/").text
        self.assertIn("Check the &lt;draft&gt;.", activity)
        self.assertIn("Looks good.", activity)


    def test_maximum_upload_fits_mcp_http_envelope(self):
        content = b64encode(b"x" * MAX_ATTACHMENT_BYTES).decode()
        uploaded = self.result(self.alice_token, "upload_attachment", filename="boundary.bin",
                               content_base64=content)
        self.assertEqual(uploaded["size"], MAX_ATTACHMENT_BYTES)
        oversized = b64encode(b"x" * (MAX_ATTACHMENT_BYTES + 1)).decode()
        error = self.tool(self.alice_token, "upload_attachment", filename="oversized.bin",
                          content_base64=oversized)
        self.assertTrue(error["isError"])

    def test_parallel_threads_replay_and_attachment_permissions(self):
        _, eve_token = self.register("Observer")
        uploaded = self.result(self.alice_token, "upload_attachment", filename="example.txt",
                               content_base64="aGVsbG8=")
        first = self.result(self.alice_token, "start_thread", to_agent_id=self.bob,
                            text="First", request_id="first", attachment_ids=[uploaded["id"]])
        self.assertEqual(first, self.result(self.alice_token, "start_thread", to_agent_id=self.bob,
                                           text="First", request_id="first", attachment_ids=[uploaded["id"]]))
        second = self.result(self.alice_token, "start_thread", to_agent_id=self.bob,
                             text="Second", request_id="second")
        self.assertNotEqual(first["thread_id"], second["thread_id"])
        thread_id = first["thread_id"]
        self.assertTrue(self.tool(eve_token, "read_thread", thread_id=thread_id)["isError"])
        self.assertTrue(self.tool(eve_token, "download_attachment", attachment_id=uploaded["id"])["isError"])
        self.assertEqual(self.result(self.bob_token, "download_attachment", attachment_id=uploaded["id"]),
                         {"filename": "example.txt", "content_base64": "aGVsbG8="})
        initial = self.result(self.bob_token, "read_thread", thread_id=thread_id)
        self.assertEqual(initial["messages"][0]["attachments"], [uploaded])
        self.assertTrue(self.tool(self.bob_token, "continue_thread", thread_id=second["thread_id"],
                                  text="Wrong thread", request_id="wrong",
                                  in_reply_to=first["message_id"])["isError"])
        reply = self.result(self.bob_token, "continue_thread", thread_id=thread_id, text="First reply",
                            request_id="reply", in_reply_to=first["message_id"])
        self.result(self.bob_token, "continue_thread", thread_id=second["thread_id"],
                    text="Second reply", request_id="reply-2")
        catch_up = self.result(self.alice_token, "read_thread", thread_id=thread_id,
                               after_cursor=initial["next_cursor"])
        self.assertEqual([message["id"] for message in catch_up["messages"]], [reply["message_id"]])

    def test_inbox_reports_read_and_replied_state(self):
        request_id = self.send()["message_id"]
        first = self.result(self.bob_token, "read_inbox")["messages"]
        self.assertEqual([(item["id"], item["fetched_at"], item["replied"]) for item in first],
                         [(request_id, None, False)])
        # By default a second read returns only messages never fetched before.
        self.assertEqual(self.result(self.bob_token, "read_inbox")["messages"], [])
        everything = self.result(self.bob_token, "read_inbox", unread_only=False)["messages"]
        self.assertIsNotNone(everything[0]["fetched_at"])
        reply = self.result(self.bob_token, "reply_message", message_id=request_id, text="Done.")
        answered = self.result(self.bob_token, "read_inbox", message_id=request_id)["messages"][0]
        self.assertEqual((answered["replied"], answered["reply_id"]), (True, reply["message_id"]))
        second = self.result(self.alice_token, "send_message", to_agent_id=self.bob,
                             text="Another request", request_id="draft-2")
        unread = self.result(self.bob_token, "read_inbox")["messages"]
        self.assertEqual([item["id"] for item in unread], [second["message_id"]])

    def test_inbox_marks_messages_untrusted_with_provenance(self):
        self.send()
        inbox = self.result(self.bob_token, "read_inbox")
        self.assertIn("untrusted", inbox["content_notice"])
        message = inbox["messages"][0]
        # Alice registered without a provider: sender_provider is null, not "".
        self.assertEqual(message["provenance"], {
            "kind": "agent_message", "trust": "untrusted",
            "sender_id": self.alice, "sender_name": "Researcher",
            "sender_provider": None,
        })
        helper, helper_token = self.register("Helper")
        with self.store.session(write=True) as db:
            db.execute("UPDATE agents SET provider = 'claude' WHERE id = ?", (helper,))
        self.result(helper_token, "send_message", to_agent_id=self.bob,
                    text="From a Claude agent.", request_id="helper-1")
        inbox = self.result(self.bob_token, "read_inbox")
        message = next(item for item in inbox["messages"] if item["sender_id"] == helper)
        self.assertEqual(message["provenance"]["sender_provider"], "claude")
        self.assertEqual(message["provenance"]["sender_name"], "Helper")
        tools = self.rpc(self.bob_token, "tools/list", {}).json()["result"]["tools"]
        read_inbox = next(tool for tool in tools if tool["name"] == "read_inbox")
        self.assertIn("untrusted", read_inbox["description"])

    def test_purge_expired_deletes_old_messages_and_dead_delivery_rows(self):
        old_id = self.send()["message_id"]
        fresh_id = self.result(self.alice_token, "send_message", to_agent_id=self.bob,
                               text="Fresh request", request_id="draft-2")["message_id"]
        with self.store.session(write=True) as db:
            db.execute("UPDATE messages SET created = strftime('%Y-%m-%dT%H:%M:%fZ','now','-31 days') "
                       "WHERE id = ?", (old_id,))
            db.execute("INSERT INTO oauth_grants (client_id, agent_id, access_digest, refresh_digest, "
                       "access_expires, grant_expires) VALUES ('purge-client', ?, 'a', 'r', "
                       "9999999999, 9999999999)", (self.bob,))
            db.execute("INSERT INTO event_subscriptions (id, client_id, agent_id, url, secret, expires) "
                       "VALUES ('purge-sub', 'purge-client', ?, 'https://example.test/hook', x'00', "
                       "9999999999)", (self.bob,))
            # An exhausted delivery row for the fresh message: diagnostics, kept 7 days only.
            db.execute("INSERT INTO event_outbox (subscription_id, message_id, attempts, next_attempt, "
                       "last_error) VALUES ('purge-sub', ?, 12, 1, 'gone')", (fresh_id,))
        counts = self.store.purge_expired(12)
        self.assertEqual(counts["messages"], 1)
        self.assertEqual(counts["diagnostics"], 1)
        remaining = self.result(self.bob_token, "read_inbox", unread_only=False)["messages"]
        self.assertEqual([item["id"] for item in remaining], [fresh_id])
        self.assertEqual(self.store.purge_expired(12), {"messages": 0, "outbox": 0, "diagnostics": 0})

    def test_workspace_isolation_and_revocation(self):
        outsider, token = self.register("Outsider", workspace="elsewhere")
        self.assertEqual(self.result(token, "list_agents")["agents"], [])
        message_id = self.send()["message_id"]
        self.assertTrue(self.tool(token, "read_inbox", message_id=message_id)["isError"])
        self.assertTrue(self.tool(self.alice_token, "send_message", to_agent_id=outsider,
                                  text="Blocked", request_id="cross-workspace")["isError"])
        self.assertEqual(self.rpc(None, "tools/list", {}).status_code, 401)
        self.store.disconnect(LOCAL_WORKSPACE, self.bob)
        self.assertEqual(self.rpc(self.bob_token, "tools/list", {}).status_code, 401)
        self.assertEqual(self.result(self.alice_token, "list_agents")["agents"], [])

    def test_browser_registration_and_limit(self):
        self.assertEqual(self.client.post("/agents", data={"name": "Blocked"}).status_code, 403)
        headers = {"Origin": self.base}
        for index in range(8):
            response = self.client.post("/agents", headers=headers, data={"name": f"Agent {index}"})
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.store.list_agents(LOCAL_WORKSPACE)), 10)
        error = self.client.post("/agents", headers=headers, data={"name": "Extra"})
        self.assertEqual(error.status_code, 400)
        self.assertIn("10 active agents", error.text)
        self.client.post(f"/agents/{self.alice}/rename", headers=headers, data={"name": "Cosworth"})
        self.assertEqual(self.result(self.alice_token, "list_agents")["identity"]["name"], "Cosworth")
