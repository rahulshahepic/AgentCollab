"""Outbound sign-in and invitation mail for allowlisted accounts."""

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
            subject = "Your Aigent Collab pilot invitation"
            action, path, expiry = "Accept your invitation", "/pilot/invite", "48 hours"
        else:
            subject = "Sign in to Aigent Collab"
            action, path, expiry = "Sign in", "/login/code", "15 minutes"
        # The code travels in the email, a URL fragment (never sent to the
        # server or its logs) and the form body; never in a query string.
        body = json.dumps({
            "from": f"Aigent Collab <{sender_address}>" if sender_address else self.sender,
            "to": [email],
            "subject": subject,
            "text": f"{action}: {self.origin}{path}#code={token}\n\n"
                    f"Or open {self.origin}{path} and paste this one-time code: {token}\n\n"
                    f"It expires in {expiry} and works once. If you did not expect this email, you can ignore it.",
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
