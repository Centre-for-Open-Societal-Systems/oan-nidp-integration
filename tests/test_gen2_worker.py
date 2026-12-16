import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from openg2p_farmer_profile_dedup.config import Settings
from openg2p_farmer_profile_dedup.gen2 import worker as module
from openg2p_farmer_profile_dedup.gen2.candidates import PENDING, REGISTERED
from openg2p_farmer_profile_dedup.gen2.partner_client import PartnerApiUnavailable
from openg2p_farmer_profile_dedup.gen2.worker import Gen2Worker


class Session:
    async def commit(self):
        pass


@asynccontextmanager
async def session():
    yield Session()


class Locks:
    def __init__(self, free=True):
        self.free, self.calls = free, []

    async def acquire(self, _session, lock_id):
        self.calls.append(("acquire", lock_id))
        return self.free

    async def release(self, _session, lock_id):
        self.calls.append(("release", lock_id))


class Attempts:
    migrated = 0

    async def migrate(self, _session):
        self.migrated += 1


class Service:
    def __init__(self, outcomes=(), error=None):
        self.outcomes, self.error, self.limits = list(outcomes), error, []
        self.kinds, self.partner_client, self.approver, self.exhausted = (PENDING, REGISTERED), None, None, 0

    async def run(self, limit):
        self.limits.append(limit)
        if self.error:
            raise self.error
        return self.outcomes


def outcome(kind=PENDING, verdict="verified"):
    return SimpleNamespace(candidate=SimpleNamespace(kind=kind), verdict=verdict, written=True)


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    def worker(self, service, locks=None, partner=True, auto_approve=False, approver_ok=True, **settings):
        self.settings = module.get_settings().model_copy(update={
            "gen2_batch_limit": 7, "gen2_lock_id": 99, "gen2_auto_approve": auto_approve, **settings})
        for name, value in (("get_settings", lambda: self.settings),
                            ("PartnerApiClient", (lambda: "client") if partner else self._no_partner),
                            ("ChangeRequestApprover", (lambda: "approver") if approver_ok else self._no_approver)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.locks, self.attempts = locks or Locks(), Attempts()
        return Gen2Worker(lambda: service, self.locks, self.attempts, session)

    @staticmethod
    def _no_partner():
        raise PartnerApiUnavailable("not configured")

    @staticmethod
    def _no_approver():
        raise module.ApprovalUnavailable("not configured")

    async def test_cycle_runs_the_retry_under_the_lock(self):
        service = Service([outcome(), outcome(REGISTERED, "invalid")])
        worker = self.worker(service)
        self.assertEqual(len(await worker.run_cycle()), 2)
        self.assertEqual(service.limits, [7])
        self.assertEqual(self.locks.calls, [("acquire", 99), ("release", 99)])
        self.assertEqual(self.attempts.migrated, 1)
        self.assertEqual(service.partner_client, "client")
        self.assertEqual(worker.last_summary, {"pending/verified": 1, "registered/invalid": 1})

    async def test_without_partner_api_only_pending_farmers_are_retried(self):
        service = Service()
        await self.worker(service, partner=False, auto_approve=True).run_cycle()
        self.assertEqual((service.kinds, service.partner_client, service.approver), ((PENDING,), None, None))
        self.assertEqual(service.limits, [7])

    async def test_auto_approve(self):
        service = Service()
        await self.worker(service, auto_approve=True).run_cycle()
        self.assertEqual(service.approver, "approver")
        service = Service()
        await self.worker(service, auto_approve=True, approver_ok=False).run_cycle()
        self.assertIsNone(service.approver)  # change requests wait for staff
        self.assertEqual(service.limits, [7])

    async def test_lock_held_elsewhere_skips_the_cycle(self):
        service = Service()
        self.assertEqual(await self.worker(service, Locks(free=False)).run_cycle(), [])
        self.assertEqual(service.limits, [])

    async def test_failures_never_stop_the_loop(self):
        for error in (PartnerApiUnavailable("HTTP 404"), RuntimeError("boom")):
            worker = self.worker(Service(error=error))
            self.assertEqual(await worker.run_cycle(), [])
            self.assertTrue(worker.last_error)
            self.assertEqual(self.locks.calls[-1], ("release", 99))

    async def test_missing_database_setting_is_reported(self):
        worker = self.worker(Service(), gen2_db_datasource="")
        worker.service_factory = worker._new_service
        self.assertEqual(await worker.run_cycle(), [])
        self.assertIn("GEN2_DB_DATASOURCE", worker.last_error)

    def test_off_by_default(self):
        self.assertFalse(Settings.model_fields["gen2_background_enabled"].default)
        worker = self.worker(Service(), gen2_background_enabled=False)
        worker.start()
        self.assertIsNone(worker.task)
