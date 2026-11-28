"""Outbound mail for allowlisted pilot accounts."""

import json
from http.client import HTTPSConnection, HTTPException

from .accounts import digest


class MailUnavailable(Exception):
    def __init__(self, category="provider_unavailable"):
        self.category = category
        super().__init__(category)


class ResendPilotMail:
    def __init__(self, api_key, sender, origin):
        self.api_key = api_key
        self.sender = sender
        self.sender_address = sender.partition("<")[2].removesuffix(">") if "<" in sender else sender
        self.origin = origin

    def send_link(self, email, purpose, token, *, sender_address=None):
        if purpose == "invite":
            subject = "Your AgentCollab pilot invitation"
            action, expiry = "Accept your invitation", "48 hours"
        else:
            subject = "Reset your AgentCollab password"
            action, expiry = "Reset your password", "30 minutes"
        # Put the secret in the email and form body, never in a URL or access log.
        body = json.dumps({
            "from": f"AgentCollab <{sender_address}>" if sender_address else self.sender,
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
            if response.status == 429:
                raise MailUnavailable("provider_rate_limited")
            if 400 <= response.status < 500:
                raise MailUnavailable("provider_rejected")
            if not 200 <= response.status < 300:
                raise MailUnavailable()
        except (OSError, HTTPException) as exc:
            raise MailUnavailable() from exc
        finally:
            conn.close()
