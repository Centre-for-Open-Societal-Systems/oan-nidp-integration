"""Bounded service-schema migration shared by startup and the CLI."""

import asyncio
import logging
from time import monotonic

from sqlalchemy import text

from .config import get_settings
from .engine import dispose_engines, get_service_session
from .repositories.log_repository import DedupLogRepository

_logger = logging.getLogger(__name__)


async def migrate_service_db(repository=None):
    settings = get_settings()
    repository = repository if repository is not None else DedupLogRepository()
    started = monotonic()
    _logger.info(
        "Service migration starting: lock_timeout=%ss statement_timeout=%ss total_timeout=%ss",
        settings.migration_lock_timeout_seconds,
        settings.migration_statement_timeout_seconds,
        settings.migration_timeout_seconds,
    )

    async def migrate():
        async with get_service_session() as session:
            _logger.info("Service migration acquiring database connection")
            await session.execute(text("SELECT set_config('lock_timeout', :value, true)"),
                                  {"value": f"{int(settings.migration_lock_timeout_seconds * 1000)}ms"})
            await session.execute(text("SELECT set_config('statement_timeout', :value, true)"),
                                  {"value": f"{int(settings.migration_statement_timeout_seconds * 1000)}ms"})
            _logger.info("Service migration executing schema statements")
            await repository.migrate(session)
            await session.commit()

    try:
        await asyncio.wait_for(migrate(), timeout=settings.migration_timeout_seconds)
    except Exception:
        _logger.exception("Service migration failed after %.2fs", monotonic() - started)
        raise
    _logger.info("Service migration completed in %.2fs", monotonic() - started)


async def run_migration_command():
    try:
        await migrate_service_db()
    finally:
        await dispose_engines()
