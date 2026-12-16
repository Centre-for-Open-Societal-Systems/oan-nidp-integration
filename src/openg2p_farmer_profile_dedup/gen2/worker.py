"""Retries the Gen 2 farmers by itself, every FARMER_DEDUP_GEN2_INTERVAL_SECONDS.

Started with the app when FARMER_DEDUP_GEN2_BACKGROUND_ENABLED is true. Each
cycle does what `python -m openg2p_farmer_profile_dedup.gen2 --write` does once,
under the same database lock, so a cycle and a manual run never overlap.

A cycle never stops the loop. Without partner API settings only pending farmers
are retried (approved ones wait until it is configured); without auto-approval
settings, change requests wait for staff.
"""

import asyncio
import logging
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from ..config import get_settings
from ..engine import get_service_session
from ..repositories import LockRepository
from .approver import ApprovalUnavailable, ChangeRequestApprover
from .attempts import AttemptRepository
from .candidates import PENDING
from .partner_client import PartnerApiClient, PartnerApiUnavailable
from .service import Gen2DedupService, summary

_logger = logging.getLogger(__name__)


class NotConfigured(Exception):
    """The Gen 2 registry database is not set."""


class Gen2Worker:
    def __init__(self, service_factory: Callable[[], Gen2DedupService] | None = None,
                 locks: LockRepository | None = None, attempts: AttemptRepository | None = None,
                 service_session=get_service_session):
        self.settings = get_settings()
        self.service_factory = service_factory or self._new_service
        self.locks = locks or LockRepository()
        self.attempts = attempts or AttemptRepository()
        self.service_session = service_session
        self.task: asyncio.Task | None = None
        self._engine: AsyncEngine | None = None
        self.last_summary: dict[str, int] = {}
        self.last_error: str | None = None

    # --- loop -----------------------------------------------------------------
    def start(self) -> None:
        if not self.settings.gen2_background_enabled:
            _logger.info("Gen 2 retry worker is disabled.")
            return
        if self.task and not self.task.done():
            return
        self.task = asyncio.create_task(self.run_loop())
        _logger.info("Gen 2 retry worker started; every %ss.", self.settings.gen2_interval_seconds)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self._engine is not None:
            await self._engine.dispose()
            self._engine = None

    async def run_loop(self) -> None:
        await asyncio.sleep(self.settings.gen2_initial_delay_seconds)
        while True:
            await self.run_cycle()
            await asyncio.sleep(self.settings.gen2_interval_seconds)

    # --- one cycle ------------------------------------------------------------
    async def run_cycle(self) -> list:
        """One retry run. Never raises; returns the outcomes ([] when nothing ran)."""
        self.last_error = None
        try:
            service = self.service_factory()
            self._prepare(service)
            async with self.service_session() as session:
                await self.attempts.migrate(session)
                await session.commit()
            async with self.service_session() as lock_session:
                if not await self.locks.acquire(lock_session, self.settings.gen2_lock_id):
                    _logger.info("Gen 2 retry skipped: another run holds the lock.")
                    return []
                try:
                    outcomes = await service.run(self.settings.gen2_batch_limit)
                finally:
                    await self.locks.release(lock_session, self.settings.gen2_lock_id)
        except (NotConfigured, PartnerApiUnavailable, ApprovalUnavailable) as error:
            self.last_error = str(error)
            _logger.error("Gen 2 retry stopped: %s", error)
            return []
        except Exception as error:  # noqa: BLE001 - the loop must keep going
            self.last_error = type(error).__name__
            _logger.exception("Gen 2 retry cycle failed.")
            return []
        self.last_summary = summary(outcomes)
        _logger.info("Gen 2 retry: %d farmers, %d written, %d exhausted; %s",
                     len(outcomes), sum(o.written for o in outcomes), service.exhausted,
                     self.last_summary)
        return outcomes

    def _prepare(self, service: Gen2DedupService) -> None:
        try:
            service.partner_client = PartnerApiClient()
        except PartnerApiUnavailable as error:
            _logger.warning("Gen 2 retry: approved farmers skipped (%s).", error)
            service.partner_client = None
            service.kinds = (PENDING,)
        if self.settings.gen2_auto_approve and service.partner_client is not None:
            try:
                service.approver = ChangeRequestApprover()
            except ApprovalUnavailable as error:
                _logger.error("Gen 2 retry: change requests will wait for staff (%s).", error)
                service.approver = None

    def _new_service(self) -> Gen2DedupService:
        if not self.settings.gen2_db_datasource:
            raise NotConfigured("FARMER_DEDUP_GEN2_DB_DATASOURCE is unset; nothing to retry")
        if self._engine is None:
            self._engine = create_async_engine(
                self.settings.gen2_db_datasource, pool_pre_ping=True,
                connect_args={"timeout": self.settings.db_connect_timeout_seconds})
        return Gen2DedupService(async_sessionmaker(self._engine),
                                service_session_maker=self.service_session)


_worker: Gen2Worker | None = None


def get_gen2_worker() -> Gen2Worker:
    global _worker
    if _worker is None:
        _worker = Gen2Worker()
    return _worker
