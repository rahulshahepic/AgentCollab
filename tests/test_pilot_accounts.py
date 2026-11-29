import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentcollab.admin_oauth import AdminRoles
from agentcollab.pilot_accounts import INVITE_SECONDS, SIGN_IN_SECONDS, PilotAccounts
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store, StoreError


class PilotAccountTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "pilot.sqlite3")
        self.addresses = ("one@example.test", "two@example.test", "three@example.test")
        self.admin = "admin@example.test"
        self.accounts = PilotAccounts(self.store, self.addresses, self.admin)
        self.accounts.configure_admin()
        self.roles = AdminRoles(self.store, self.accounts.allowed_emails)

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
        self.assertFalse(any(self.roles.allows(workspace) for workspace in workspaces))
        for i, workspace in enumerate(workspaces):
            self.store.add_agent(workspace, f"Synthetic agent {i}")
        for i, workspace in enumerate(workspaces):
            self.assertEqual([agent["name"] for agent in self.store.list_agents(workspace)],
                             [f"Synthetic agent {i}"])

    def test_delete_account_purges_workspace_and_records_tombstone(self):
        session = self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite")
        workspace = self.accounts.workspace(session)
        agent = self.store.add_agent(workspace, "Doomed agent")
        peer = self.store.add_agent(workspace, "Doomed peer")
        self.store.issue_token(workspace, "Doomed agent")
        self.store.issue_token(workspace, "Doomed peer")
        self.store.send(workspace, agent, peer, "A secret worth purging", "req-1")
        self.assertTrue(self.accounts.delete_account(self.addresses[0]))
        # Access is gone with the account, and so is every trace of content.
        self.assertIsNone(self.accounts.workspace(session))
        self.assertIsNone(self.accounts.workspace_for_email(self.addresses[0]))
        self.assertEqual(self.store.list_agents(workspace), [])
        with self.store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages WHERE workspace = ?",
                                        (workspace,)).fetchone()[0], 0)
        self.assertTrue(self.accounts.deletion_recorded(self.addresses[0]))
        self.assertFalse(self.accounts.delete_account(self.addresses[0]))
        # The sole admin cannot delete until another admin exists.
        with self.assertRaises(StoreError):
            self.accounts.delete_account(self.admin)
        self.assertTrue(self.accounts.account_exists(self.admin))

    def test_configured_admin_cannot_delete_even_with_a_second_admin(self):
        configured = PilotAccounts(self.store, self.addresses, self.addresses[0])
        configured.configure_admin()
        roles = AdminRoles(self.store, configured.allowed_emails)
        session = configured.redeem(configured.issue_invite(self.addresses[1]), "invite")
        self.assertIsNotNone(session)
        roles.set_role(self.addresses[1], True)
        # A second admin exists, yet startup would recreate the configured
        # admin and regrant its role, so deletion stays blocked for it.
        with self.assertRaises(StoreError):
            configured.delete_account(self.addresses[0])
        self.assertTrue(configured.account_exists(self.addresses[0]))
        # The non-configured admin can delete; the configured one remains.
        self.assertTrue(configured.delete_account(self.addresses[1]))

    def test_delete_reenroll_and_delete_again(self):
        first = self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite")
        self.assertIsNotNone(first)
        self.assertTrue(self.accounts.delete_account(self.addresses[0]))
        second = self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite")
        self.assertIsNotNone(second)
        self.assertTrue(self.accounts.delete_account(self.addresses[0]))
        self.assertTrue(self.accounts.deletion_recorded(self.addresses[0]))
        self.assertFalse(self.accounts.account_exists(self.addresses[0]))

    def test_configured_admin_is_a_user_with_the_admin_role(self):
        self.assertEqual(self.accounts.account_state(self.admin), "account")
        # The first admin inherits the workspace used before accounts existed.
        self.assertEqual(self.accounts.workspace_for_email(self.admin), STAGING_WORKSPACE)
        self.assertTrue(self.roles.allows(STAGING_WORKSPACE))
        self.assertIsNone(self.accounts.issue_invite(self.admin))
        session = self.accounts.redeem(self.accounts.issue_sign_in(self.admin), "signin")
        self.assertEqual(self.accounts.workspace(session), STAGING_WORKSPACE)
        with self.store.session(write=True) as db:
            self.assertFalse(self.accounts.remove_fixture(db, self.admin))

    def test_configured_admin_can_be_an_existing_user(self):
        session = self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite")
        workspace = self.accounts.workspace(session)
        self.assertFalse(self.roles.allows(workspace))
        promoted = PilotAccounts(self.store, self.addresses, self.addresses[0])
        promoted.configure_admin()
        self.assertEqual(promoted.workspace(session), workspace)
        self.assertTrue(AdminRoles(self.store, promoted.allowed_emails).allows(workspace))
        # A second configured admin does not take the earlier admin's workspace.
        other = PilotAccounts(self.store, (), "new-admin@example.test")
        other.configure_admin()
        self.assertTrue(other.workspace_for_email("new-admin@example.test").startswith("pilot-"))

    def test_changing_the_setting_revokes_only_the_role_it_granted(self):
        everyone = (*self.addresses, self.admin)
        roles = AdminRoles(self.store, everyone)
        # admin@ got the role from the setting; one@ is granted explicitly.
        one = self.accounts.workspace(self.accounts.redeem(self.accounts.issue_invite(self.addresses[0]), "invite"))
        roles.set_role(self.addresses[0], True)
        moved = PilotAccounts(self.store, everyone, self.addresses[0])
        moved.configure_admin()
        self.assertFalse(roles.allows(STAGING_WORKSPACE))
        self.assertTrue(roles.allows(one))
        # one@ was an explicit admin first, so dropping the setting keeps that grant.
        PilotAccounts(self.store, everyone).configure_admin()
        self.assertTrue(roles.allows(one))
        # A configured admin who is later granted explicitly also keeps the role.
        PilotAccounts(self.store, everyone, self.admin).configure_admin()
        roles.set_role(self.admin, True)
        PilotAccounts(self.store, everyone).configure_admin()
        self.assertTrue(roles.allows(STAGING_WORKSPACE))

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
