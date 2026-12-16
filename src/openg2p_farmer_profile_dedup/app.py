import asyncio
import logging
from time import monotonic

from fastapi import FastAPI

from .config import get_settings
from .controllers.farmer_approval import FarmerApprovalController
from .controllers.health import HealthController
from .controllers.mock_nidp import MockNidpController
from .controllers.national_id_dedup import NationalIdDedupController
from .engine import dispose_engines
from .gen2.worker import get_gen2_worker
from .migration import run_migration_command
from .server import build_app
from .services import get_background_worker, get_farmer_approval_worker

_config = get_settings()
_logger = logging.getLogger(__name__)


def configure_logging() -> None:
    logging.basicConfig(level=_config.log_level)
    logging.getLogger("openg2p_farmer_profile_dedup").setLevel(_config.log_level)


async def startup(app: FastAPI) -> None:
    started = monotonic()
    _logger.info("Service startup beginning; auto_migrate=%s", _config.service_db_auto_migrate)
    try:
        worker = get_background_worker()
        if _config.service_db_auto_migrate:
            await worker.service.migrate_service_db()
        else:
            _logger.info("Startup migration disabled; schema must already be provisioned")
        if _config.background_enabled:
            await worker.service.check_ready()
        worker.start()
        get_farmer_approval_worker().start()
        get_gen2_worker().start()
    except Exception:
        _logger.exception("Service startup failed after %.2fs", monotonic() - started)
        await dispose_engines()
        raise
    _logger.info("Service startup completed in %.2fs", monotonic() - started)


async def shutdown(app: FastAPI) -> None:
    started = monotonic()
    _logger.info("Service shutdown beginning")
    try:
        await get_gen2_worker().stop()
        await get_farmer_approval_worker().stop()
        await get_background_worker().stop()
    finally:
        await dispose_engines()
    _logger.info("Service shutdown completed in %.2fs", monotonic() - started)


def create_app() -> FastAPI:
    configure_logging()
    routers = [
        HealthController().router,
        NationalIdDedupController().router,
        FarmerApprovalController().router,
    ]
    if _config.mock_nidp_enabled:
        routers.append(MockNidpController().router)
        _logger.warning("Internal mock NIDP endpoint is enabled.")

    app = build_app(
        title=_config.openapi_title,
        description=_config.openapi_description,
        version=_config.openapi_version,
        routers=routers,
        on_startup=startup,
        on_shutdown=shutdown,
    )
    _logger.info("%s initialized", _config.openapi_title)
    return app


def migrate() -> None:
    asyncio.run(run_migration_command())
