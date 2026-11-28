import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentcollab.pilot_accounts import INVITE_SECONDS, OWNER, PILOT, SIGN_IN_SECONDS, PilotAccounts, role_for
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store


class PilotAccountTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "pilot.sqlite3")
        self.addresses = ("one@example.test", "two@example.test", "three@example.test")
        self.owner = "owner@example.test"
        self.accounts = PilotAccounts(self.store, self.addresses, self.owner)

    def test_allowlist_one_time_links_and_workspace_isolation(self):
        self.assertIsNone(self.accounts.issue_invite("outsider@example.test"))
        self.assertIsNone(self.accounts.issue_sign_in(self.addresses[0]))
        workspaces = []
        for email in self.addresses:
            token = self.accounts.issue_invite(email)
            self.assertEqual(self.accounts.account_state(email), "invited")
            self.assertIsNone(self.accounts.redeem(token, "signin"))
            session = self.accounts.redeem(token, "invite")
            self.assertIsNotNone(session)
            self.assertIsNone(self.accounts.redeem(token, "invite"))
            self.assertIsNone(self.accounts.issue_invite(email))
            self.assertEqual(self.accounts.account_state(email), "account")
            workspaces.append(self.accounts.workspace(session))
        self.assertEqual(len(set(workspaces)), 3)
        self.assertTrue(all(workspace.startswith("pilot-") for workspace in workspaces))
        self.assertTrue(all(role_for(workspace) == PILOT for workspace in workspaces))
        for i, workspace in enumerate(workspaces):
            self.store.add_agent(workspace, f"Synthetic agent {i}")
        for i, workspace in enumerate(workspaces):
            self.assertEqual([agent["name"] for agent in self.store.list_agents(workspace)],
                             [f"Synthetic agent {i}"])

    def test_owner_is_an_account_on_the_staging_workspace(self):
        self.assertEqual(self.accounts.account_state(self.owner), "account")
        self.assertEqual(self.accounts.workspace_for_email(self.owner), STAGING_WORKSPACE)
        self.assertEqual(role_for(STAGING_WORKSPACE), OWNER)
        self.assertIsNone(self.accounts.issue_invite(self.owner))
        session = self.accounts.redeem(self.accounts.issue_sign_in(self.owner), "signin")
        self.assertEqual(self.accounts.workspace(session), STAGING_WORKSPACE)
        self.assertIsNone(self.accounts.account_state("stranger@example.test"))
        with self.store.session(write=True) as db:
            self.assertFalse(self.accounts.remove_fixture(db, self.owner))
        self.assertEqual(self.accounts.workspace(session), STAGING_WORKSPACE)

    def test_owner_email_change_moves_the_account_and_ends_its_sessions(self):
        session = self.accounts.redeem(self.accounts.issue_sign_in(self.owner), "signin")
        moved = PilotAccounts(self.store, self.addresses, "new-owner@example.test")
        self.assertIsNone(moved.workspace(session))
        self.assertEqual(moved.workspace_for_email("new-owner@example.test"), STAGING_WORKSPACE)
        self.assertIsNone(moved.workspace_for_email(self.owner))

    def test_owner_email_cannot_take_over_a_pilot_account(self):
        self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite")
        with self.assertLogs("agentcollab.pilot_accounts", "ERROR"):
            clash = PilotAccounts(self.store, self.addresses, self.addresses[0])
        self.assertEqual(clash.owner_email, "")
        self.assertNotEqual(clash.workspace_for_email(self.addresses[0]), STAGING_WORKSPACE)

    def test_sign_in_links_are_single_use_replaceable_and_expire(self):
        email = self.addresses[0]
        self.accounts.redeem(self.accounts.issue_invite(email), "invite")
        replaced = self.accounts.issue_sign_in(email)
        current = self.accounts.issue_sign_in(email)
        self.assertIsNone(self.accounts.redeem(replaced, "signin"))
        session = self.accounts.redeem(current, "signin")
        self.assertIsNotNone(session)
        self.assertIsNone(self.accounts.redeem(current, "signin"))
        self.assertIsNone(PilotAccounts(self.store, ()).workspace(session))
        self.accounts.logout(session)
        self.assertIsNone(self.accounts.workspace(session))
        with patch("agentcollab.pilot_accounts.time", return_value=100):
            token = self.accounts.issue_sign_in(email)
        with patch("agentcollab.pilot_accounts.time", return_value=100 + SIGN_IN_SECONDS):
            self.assertIsNone(self.accounts.redeem(token, "signin"))

    def test_invite_expires(self):
        with patch("agentcollab.pilot_accounts.time", return_value=100):
            token = self.accounts.issue_invite(self.addresses[0])
        with patch("agentcollab.pilot_accounts.time", return_value=100 + INVITE_SECONDS):
            self.assertIsNone(self.accounts.redeem(token, "invite"))
