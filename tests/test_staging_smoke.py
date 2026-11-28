import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from agentcollab.accounts import SESSION_COOKIE
from agentcollab.app import create_app
from scripts.staging_smoke import FIXTURE_ORIGIN, SmokeFailure, run_smoke
from tests.support import ADMIN_EMAIL, emailed_code, staging_config


class StagingSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_and_verify_after_restart(self):
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(FIXTURE_ORIGIN, directory)

        def new_app():
            return create_app(config.database, config.port, staging=config)

        app = new_app()
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(base_url=FIXTURE_ORIGIN, transport=transport) as web:
                with patch("agentcollab.pilot_mail.ResendPilotMail.send_link") as send:
                    step = await web.post("/login", headers={"Origin": FIXTURE_ORIGIN}, data={"email": ADMIN_EMAIL})
                    self.assertEqual(step.status_code, 200)
                response = await web.post("/login/code", headers={"Origin": FIXTURE_ORIGIN}, data={
                    "code": emailed_code(send, ADMIN_EMAIL, "signin"),
                })
                self.assertEqual(response.status_code, 303)
                session = response.cookies[SESSION_COOKIE]
            await run_smoke(FIXTURE_ORIGIN, session, "0123456789abcdef", transport=transport)

        restarted = new_app()
        async with restarted.router.lifespan_context(restarted):
            await run_smoke(
                FIXTURE_ORIGIN, session, "0123456789abcdef",
                activity_only=True, transport=httpx.ASGITransport(app=restarted),
            )

    async def test_refuses_shared_staging(self):
        async def record_request(request):
            self.fail("Smoke tried to connect to a non-fixture origin")

        with self.assertRaisesRegex(SmokeFailure, "isolated"):
            await run_smoke(
                "https://agentcollab-staging.up.railway.app", "unused", "0123456789abcdef",
                transport=httpx.MockTransport(record_request),
            )
