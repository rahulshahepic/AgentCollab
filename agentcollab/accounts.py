"""Shared helpers for staging browser sessions."""

import re
from hashlib import sha256
from urllib.parse import urlsplit

SESSION_COOKIE = "__Host-agentcollab-session"
SESSION_SECONDS = 8 * 60 * 60
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def digest(value):
    return sha256(value.encode()).hexdigest()


def return_path(value):
    if (not value.startswith("/") or value.startswith("//") or len(value) > 4096
            or any(ord(char) < 32 or char == "\\" for char in value)):
        return "/"
    try:
        target = urlsplit(value)
    except ValueError:
        return "/"
    if target.scheme or target.netloc or target.fragment or target.path not in {"/", "/agents", "/authorize", "/oauth/consent", "/oauth/admin-consent", "/settings"}:
        return "/"
    return value
