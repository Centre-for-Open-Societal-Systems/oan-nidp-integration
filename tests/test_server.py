import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import APIRouter, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from openg2p_farmer_profile_dedup import server
from openg2p_farmer_profile_dedup.server import ServerSettings, build_app, run_cli


class Item(BaseModel):
    count: int


def demo_router() -> APIRouter:
    router = APIRouter()

    @router.post("/items")
    async def create_item(item: Item):
        return item

    @router.get("/teapot")
    async def teapot():
        raise HTTPException(status_code=418, detail="I am a teapot")

    @router.get("/boom")
    async def boom():
        raise RuntimeError("secret detail")

    return router


def make_app(**settings):
    startup, shutdown = AsyncMock(), AsyncMock()
    app = build_app(
        title="t",
        description="d",
        version="1",
        routers=[demo_router()],
        on_startup=startup,
        on_shutdown=shutdown,
        settings=ServerSettings(**settings),
    )
    return app, startup, shutdown


class TestServerResponses(unittest.TestCase):
    def setUp(self):
        app, _, _ = make_app()
        self.client = TestClient(app, raise_server_exceptions=False)

    def test_ping_returns_pong(self):
        response = self.client.get("/ping")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), "pong")

    def test_security_headers_on_every_response(self):
        for path in ("/ping", "/does-not-exist"):
            headers = self.client.get(path).headers
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertEqual(headers["X-XSS-Protection"], "1; mode=block")

    def test_not_found_uses_g2p_error_format(self):
        response = self.client.get("/does-not-exist")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"errors": [{"code": "G2P-REQ-404", "message": "Not Found"}]})

    def test_method_not_allowed(self):
        response = self.client.delete("/ping")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["errors"][0]["code"], "G2P-REQ-405")

    def test_invalid_input_is_400_with_one_error_per_problem(self):
        response = self.client.post("/items", json={"count": "not a number"})
        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]
        self.assertEqual(errors[0]["code"], "G2P-REQ-102")
        self.assertTrue(errors[0]["message"].startswith("Invalid Input. "))

    def test_other_http_errors_keep_their_status_and_detail(self):
        response = self.client.get("/teapot")
        self.assertEqual(response.status_code, 418)
        self.assertEqual(
            response.json(), {"errors": [{"code": "G2P-REQ-100", "message": "I am a teapot"}]}
        )

    def test_unknown_errors_hide_details_by_default(self):
        response = self.client.get("/boom")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(), {"errors": [{"code": "G2P-REQ-100", "message": "Unknown Error."}]}
        )

    def test_unknown_error_details_only_in_debug_mode(self):
        app, _, _ = make_app(error_response_debug=True)
        response = TestClient(app, raise_server_exceptions=False).get("/boom")
        self.assertIn("secret detail", response.json()["errors"][0]["message"])

    def test_security_headers_can_be_disabled(self):
        app, _, _ = make_app(security_headers_enabled=False)
        headers = TestClient(app).get("/ping").headers
        self.assertNotIn("X-Frame-Options", headers)


class TestLifespanAndCli(unittest.TestCase):
    def test_startup_and_shutdown_hooks_run(self):
        app, startup, shutdown = make_app()
        with TestClient(app) as client:
            startup.assert_awaited_once()
            shutdown.assert_not_awaited()
            client.get("/ping")
        shutdown.assert_awaited_once()

    def test_migrate_command_does_not_start_the_server(self):
        migrate = MagicMock()
        with patch.object(server.uvicorn, "run") as run:
            run_cli(MagicMock(), migrate, ["migrate"], ServerSettings())
        migrate.assert_called_once()
        run.assert_not_called()

    def test_run_command_uses_common_host_and_port(self):
        app = MagicMock()
        settings = ServerSettings(app_host="127.0.0.1", app_port=8001)
        with patch.object(server.uvicorn, "run") as run:
            run_cli(app, MagicMock(), ["run"], settings)
        run.assert_called_once_with(app, host="127.0.0.1", port=8001, access_log=False)

    def test_default_port_matches_the_old_library(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(ServerSettings(_env_file=None).app_port, 8000)

    def test_env_names_are_unchanged(self):
        env = {"COMMON_APP_HOST": "10.0.0.1", "COMMON_APP_PORT": "9001", "COMMON_WORKER_TYPE": "local"}
        with patch.dict("os.environ", env, clear=True):
            settings = ServerSettings(_env_file=None)
        self.assertEqual((settings.app_host, settings.app_port), ("10.0.0.1", 9001))

    def test_non_local_worker_type_still_runs_one_local_server(self):
        settings = ServerSettings(worker_type="gunicorn")
        with patch.object(server.uvicorn, "run") as run, self.assertLogs(server._logger, "WARNING"):
            run_cli(MagicMock(), MagicMock(), ["run"], settings)
        run.assert_called_once()

    def test_unknown_command_is_rejected(self):
        with self.assertRaises(SystemExit):
            run_cli(MagicMock(), MagicMock(), ["serve"], ServerSettings())


class TestRealApp(unittest.TestCase):
    def test_service_routes_are_all_registered(self):
        from openg2p_farmer_profile_dedup.app import create_app

        app = create_app()
        paths = set(app.openapi()["paths"])
        for path in (
            "/ping",
            "/health",
            "/national-id-dedup/run-once",
            "/national-id-dedup/status",
            "/farmer-approval/run-once",
            "/farmer-approval/status",
        ):
            self.assertIn(path, paths)
        client = TestClient(app)
        self.assertEqual(client.get("/docs").status_code, 200)
        self.assertEqual(client.get("/openapi.json").status_code, 200)

    def test_health_responds_without_touching_the_database(self):
        from openg2p_farmer_profile_dedup.app import create_app

        # No context manager: lifespan (DB migration, workers) is not started.
        response = TestClient(create_app()).get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
