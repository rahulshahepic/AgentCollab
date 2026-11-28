"""Shared helpers for exercising the single sign-in page in tests."""

from pathlib import Path
from unittest.mock import patch

from agentcollab.staging import StagingConfig

ADMIN_EMAIL = "admin@example.test"


def staging_config(origin, directory, **changes):
    """A staging config with local accounts, a synthetic owner and sending key."""
    settings = {"local_accounts": True, "resend_api_key": "synthetic-key", "admin_email": ADMIN_EMAIL}
    return StagingConfig(origin, 3000, Path(directory) / "app.sqlite3", "", **(settings | changes))


def emailed_code(send, email, purpose):
    """The code from the most recent patched send_link call for this address."""
    for call in reversed(send.call_args_list):
        recipient, kind, token = call.args[:3]
        if (recipient, kind) == (email, purpose):
            return token
    raise AssertionError(f"No {purpose} email was sent to {email}")


def sign_in(client, origin, email, *, send=None, target="/"):
    """Complete the email step and the emailed code; returns the final response."""
    headers = {"Origin": origin}
    if send is None:
        with patch("agentcollab.pilot_mail.ResendPilotMail.send_link") as sender:
            return sign_in(client, origin, email, send=sender, target=target)
    step = client.post("/login", headers=headers, data={"email": email, "next": target})
    if step.status_code != 200 or "We emailed a sign-in link" not in step.text:
        return step
    code = emailed_code(send, email, "signin")
    return client.post("/login/code", headers=headers, data={"code": code, "next": target})


def accept_invite(client, origin, code):
    return client.post("/pilot/invite", headers={"Origin": origin}, data={"code": code})
