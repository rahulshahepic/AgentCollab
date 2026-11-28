"""Outbound mail for allowlisted pilot accounts."""

import json
from http.client import HTTPSConnection, HTTPException

from .accounts import digest


class MailUnavailable(Exception):
    pass


class ResendPilotMail:
    def __init__(self, api_key, sender, origin):
        self.api_key = api_key
        self.sender = sender
        self.origin = origin

    def send_link(self, email, purpose, token):
        if purpose == "invite":
            subject = "Your AgentCollab pilot invitation"
            action, expiry = "Accept your invitation", "48 hours"
        else:
            subject = "Reset your AgentCollab password"
            action, expiry = "Reset your password", "30 minutes"
        # Put the secret in the email and form body, never in a URL or access log.
        body = json.dumps({
            "from": self.sender,
            "to": [email],
            "subject": subject,
            "text": f"{action} at {self.origin}/pilot/{purpose}.\n\n"
                    f"Paste this one-time code: {token}\n\n"
                    f"It expires in {expiry}. If you did not expect this email, you can ignore it.",
        }).encode()
        conn = HTTPSConnection("api.resend.com", timeout=5)
        try:
            conn.request("POST", "/emails", body=body, headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Idempotency-Key": f"agentcollab/{purpose}/{digest(token)}",
            })
            response = conn.getresponse()
            if not 200 <= response.status < 300:
                raise MailUnavailable()
        except (OSError, HTTPException) as exc:
            raise MailUnavailable() from exc
        finally:
            conn.close()
