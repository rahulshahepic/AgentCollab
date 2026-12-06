"""Deliver identifier-only wake-ups to explicitly configured agent routines."""

import asyncio
import json
import logging
import re
import subprocess
from http.client import HTTPSConnection, HTTPException
from urllib.parse import quote, urlsplit

from starlette.concurrency import run_in_threadpool

LOGGER = logging.getLogger(__name__)
SESSION_ID = re.compile(r"(?:session|cse)_[A-Za-z0-9_-]{1,200}")


def routine_targets(raw):
    """Read operator-managed secrets keyed by stable recipient agent IDs."""
    targets = json.loads(raw)
    if not isinstance(targets, dict):
        raise ValueError("Routine targets must be a JSON object keyed by agent ID.")
    for target in targets.values():
        if not isinstance(target, dict) or not isinstance(target.get("token"), str) or not target["token"]:
            raise ValueError("Each routine target must have a bearer token.")
        if target.get("provider") == "claude":
            if not isinstance(target.get("routine_id"), str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,200}", target["routine_id"]
            ):
                raise ValueError("A Claude target needs a valid routine ID.")
        elif target.get("provider") == "grok":
            url = target.get("url")
            parsed = urlsplit(url if isinstance(url, str) else "")
            hostname = parsed.hostname or ""
            if (parsed.scheme != "https" or not hostname.endswith((".grok.com", ".x.ai"))
                    or parsed.username or parsed.password or parsed.port not in (None, 443)
                    or parsed.fragment or not parsed.path):
                raise ValueError("A Grok target needs an HTTPS Grok or xAI routine URL.")
        else:
            raise ValueError("Routine provider must be claude or grok.")
    return targets


def post(url, token, payload):
    parsed = urlsplit(url)
    connection = HTTPSConnection(parsed.hostname, timeout=10)
    path = parsed.path + ("?" + parsed.query if parsed.query else "")
    try:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
        if parsed.hostname == "api.anthropic.com":
            headers["anthropic-version"] = "2023-06-01"
        connection.request("POST", path, json.dumps(payload), headers)
        response = connection.getresponse()
        return response.status, response.read(16384)
    finally:
        connection.close()


def claude_followup(session_id, message):
    return subprocess.run(
        ["claude", "-p", message, "--cloud", session_id],
        timeout=30, capture_output=True, check=False,
    ).returncode


class RoutineWorker:
    def __init__(self, store, targets, *, permits_workspace, transport=post, followup=claude_followup):
        self.store = store
        self.targets = targets
        self.permits_workspace = permits_workspace
        self.transport = transport
        self.followup = followup

    def claim(self):
        with self.store.session(write=True) as db:
            # An interrupted request may have been accepted by the provider.
            # Keep the thread blocked until the delivery can be reconciled.
            db.execute("""UPDATE routine_deliveries SET state = 'held', status = 'interrupted'
                          WHERE state = 'sending' AND due <= unixepoch()""")
            job = db.execute("""
                SELECT d.message_id, d.attempts, m.thread_id, m.recipient, m.workspace,
                       a.provider, s.provider_session_id
                FROM routine_deliveries d JOIN messages m ON m.id = d.message_id
                JOIN agents a ON a.id = m.recipient
                LEFT JOIN routine_sessions s ON s.thread_id = m.thread_id AND s.agent_id = m.recipient
                WHERE d.state = 'queued' AND d.due <= unixepoch()
                  AND a.disconnected = 0 AND a.paused = 0
                  AND a.workspace = m.workspace
                  AND (a.token_hash IS NOT NULL OR EXISTS (
                      SELECT 1 FROM oauth_grants g
                      WHERE g.agent_id = a.id AND g.grant_expires > unixepoch()
                  ))
                  AND NOT EXISTS (SELECT 1 FROM delivery_control WHERE id = 1 AND paused = 1)
                  AND m.created > strftime('%Y-%m-%dT%H:%M:%fZ','now','-30 days')
                  AND NOT EXISTS (
                    SELECT 1 FROM routine_deliveries earlier JOIN messages prev ON prev.id = earlier.message_id
                    WHERE prev.thread_id = m.thread_id AND prev.recipient = m.recipient
                      AND prev.thread_sequence < m.thread_sequence AND earlier.state != 'delivered'
                  )
                ORDER BY d.due, m.created, m.thread_sequence LIMIT 1
            """).fetchone()
            if job:
                if not self.permits_workspace(db, job["workspace"]):
                    db.execute("""UPDATE routine_deliveries SET state = 'held', status = 'workspace_unavailable'
                                  WHERE message_id = ?""", (job["message_id"],))
                    return None
                db.execute("""UPDATE routine_deliveries SET state = 'sending', due = unixepoch() + 120,
                              attempts = attempts + 1 WHERE message_id = ?""", (job["message_id"],))
        return job

    def deliver(self, job, target):
        if not target or target["provider"] != job["provider"]:
            return "held", "target_unavailable", None
        ids = {key: job[key] for key in ("thread_id", "message_id")}
        ids["agent_id"] = job["recipient"]
        if job["provider"] == "grok":
            status, body = self.transport(target["url"], target["token"], ids)
        else:
            reference = json.dumps(ids)
            if job["provider_session_id"]:
                result = self.followup(job["provider_session_id"], reference)
                return ("held", "followup_failed", None) if result else ("delivered", None, None)
            routine_id = quote(target["routine_id"], safe="")
            url = f"https://api.anthropic.com/v1/claude_code/routines/{routine_id}/fire"
            status, body = self.transport(url, target["token"], {"text": reference})
            if 200 <= status < 300:
                result = json.loads(body)
                session = result.get("claude_code_session_id") if isinstance(result, dict) else None
                if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
                    return "held", "session_id_unavailable", None
                return "delivered", None, session
        if 200 <= status < 300:
            return "delivered", None, None
        if status == 429 and job["attempts"] < 5:
            return "queued", "rate_limited", None
        return "held", f"HTTP {status}", None

    def dispatch_one(self):
        job = self.claim()
        if not job:
            return False
        try:
            state, status, session = self.deliver(job, self.targets.get(job["recipient"]))
        except (ValueError, OSError, HTTPException, subprocess.TimeoutExpired):
            state, status, session = "held", "delivery_uncertain", None
        with self.store.session(write=True) as db:
            updated = db.execute(
                """UPDATE routine_deliveries SET state = ?, status = ?, due = unixepoch() + ?
                   WHERE message_id = ? AND state = 'sending'""",
                (state, status, 30 * 2 ** job["attempts"], job["message_id"]),
            )
            if updated.rowcount and session:
                db.execute("INSERT INTO routine_sessions VALUES (?, ?, ?)",
                           (job["thread_id"], job["recipient"], session))
        if state == "held":
            LOGGER.warning("Routine delivery needs reconciliation (%s)", status)
        return True

    async def run(self):
        while True:
            try:
                processed = await run_in_threadpool(self.dispatch_one)
            except Exception:
                LOGGER.error("Routine worker could not update delivery state")
                processed = False
            if not processed:
                await asyncio.sleep(2)
