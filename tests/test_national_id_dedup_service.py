import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from openg2p_farmer_profile_dedup.repositories.farmer_id_repository import RETRY, UNTRIED
from openg2p_farmer_profile_dedup.schemas import DedupRunResponse, NidpChunkResult, PendingId
from openg2p_farmer_profile_dedup.services import BackgroundWorker
from openg2p_farmer_profile_dedup.services import NationalIdDedupService
from openg2p_farmer_profile_dedup.utils.chunks import chunked_by_partner


class FakeSettings:
    dry_run = True
    fetch_limit = 100
    chunk_limit = 10
    nidp_concurrency = 1
    include_id_type_list = ["UID", "FAN", "RID"]
    partner_unique_id_prefix = ""
    rerun_invalid_records = True
    background_enabled = False
    lock_enabled = True
    response_id_type = "FAN"
    response_id_field = "fan"
    service_db_auto_migrate = True
    retry_after_hours = 24.0
    invalid_retry_after_hours = 168.0
    odoo_filestore_dir = ""
    required_update_field_list = ["name"]


class FakeFarmerIdRepository:
    """Returns its IDs from the "untried" pass only, like a fresh database."""

    def __init__(self, pending_ids, retry_ids=None):
        self.pending_ids = pending_ids
        self.retry_ids = retry_ids or []
        self.calls = []

    async def fetch_pending_ids(self, session, include_id_types, limit, **kwargs):
        self.calls.append({"limit": limit, **kwargs})
        rows = self.pending_ids if kwargs["fetch_pass"] == UNTRIED else self.retry_ids
        after = kwargs["after_reg_id"]
        return [row for row in rows if (row.reg_id or 0) > after][:limit]


class FakeNidpClient:
    def __init__(self, response):
        self.response = response
        self.called_ids = []

    async def call_get_data_by_id(self, ids):
        self.called_ids.append(ids)
        return NidpChunkResult(requested_ids=ids, response=self.response)


class FakeUpdateRepository:
    def __init__(self):
        self.calls = []
        self.attempted = []

    async def apply_updates(self, session, updates):
        self.calls.append(updates)
        return len(updates)

    async def mark_reg_ids_attempted(self, session, reg_ids, *, response_status):
        if reg_ids:
            self.attempted.append((list(reg_ids), response_status))

    async def get_missing_reg_id_columns(self, session):
        return []


class FakeLogRepository:
    def __init__(self):
        self.runs = []
        self.finished_runs = []
        self.chunks = []
        self.finished_chunks = []
        self.pending_items = []
        self.update_items = []
        self.next_run_id = 1
        self.next_chunk_id = 10

    async def create_run(self, session, **kwargs):
        self.runs.append(kwargs)
        run_id = self.next_run_id
        self.next_run_id += 1
        return run_id

    async def finish_run(self, session, run_id, **kwargs):
        self.finished_runs.append((run_id, kwargs))

    async def create_chunk(self, session, **kwargs):
        self.chunks.append(kwargs)
        chunk_id = self.next_chunk_id
        self.next_chunk_id += 1
        return chunk_id

    async def finish_chunk(self, session, chunk_id, **kwargs):
        self.finished_chunks.append((chunk_id, kwargs))

    async def log_pending_items(self, session, **kwargs):
        self.pending_items.append(kwargs)

    async def log_updates(self, session, **kwargs):
        self.update_items.append(kwargs)


class FakeSession:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


@asynccontextmanager
async def fake_get_session():
    yield FakeSession()


def processed_response():
    return {
        "error": None,
        "response": [
            {
                "id": "102783059500",
                "status": "PROCESSED",
                "message": "Data retrieved successfully.",
                "data": {
                    "fan": "1027830595001234",
                    "fullName": [
                        {"language": "eng", "value": "Abebe Kebede Bekele"},
                        {"language": "amh", "value": "አበበ ከበደ በቀለ"},
                    ],
                    "gender": [{"language": "eng", "value": "Male"}],
                    "dateOfBirth": "1990/01/01",
                    "photo": "/9j/test",
                    "birth_place": "Addis Ababa",
                },
            }
        ],
    }


def failed_response():
    return {
        "error": None,
        "response": [
            {
                "id": "12345678901234567890123456789",
                "status": "FAILED",
                "message": "Invalid ID format.",
                "data": None,
            }
        ],
    }


class TestNationalIdDedupService(unittest.IsolatedAsyncioTestCase):
    def build_service(self, pending_ids, response):
        service = NationalIdDedupService()
        service.settings = FakeSettings()
        service.farmer_id_repository = FakeFarmerIdRepository(pending_ids)
        service.nidp_client = FakeNidpClient(response)
        service.farmer_update_repository = FakeUpdateRepository()
        service.log_repository = FakeLogRepository()
        return service

    async def test_dry_run_does_not_write(self):
        service = self.build_service(
            [PendingId(partner_id=1, reg_id=10, id_type="UID", value="102783059500")],
            processed_response(),
        )

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            result = await service.run_once(dry_run=True)

        self.assertEqual(result.run_id, 1)
        self.assertEqual(result.fetched, 1)
        self.assertEqual(result.sent_to_nidp, 1)
        self.assertEqual(result.transformed, 1)
        self.assertEqual(result.processed, 1)
        self.assertEqual(result.updated, 0)
        self.assertEqual(service.farmer_update_repository.calls, [])
        self.assertEqual(result.status, "dry_run_complete")
        self.assertEqual(service.log_repository.finished_runs[0][1]["status"], "dry_run_complete")
        self.assertEqual(service.log_repository.update_items[0]["update_status"], "dry_run")

    async def test_successful_run_marks_ids_processed_and_writes(self):
        service = self.build_service(
            [PendingId(partner_id=1, reg_id=10, id_type="UID", value="102783059500")],
            processed_response(),
        )

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            result = await service.run_once(dry_run=False)

        self.assertEqual(result.updated, 1)
        updates = service.farmer_update_repository.calls[0]
        id_updates = {id_update.id_type: id_update for id_update in updates[0].id_updates}
        self.assertTrue(id_updates["FAN"].fayda_processed)
        self.assertTrue(id_updates["UID"].fayda_processed)
        self.assertEqual(result.status, "db_update_complete")
        self.assertEqual(service.log_repository.update_items[0]["update_status"], "updated")

    async def test_failed_run_keeps_id_unprocessed_and_writes_invalid_status(self):
        service = self.build_service(
            [
                PendingId(
                    partner_id=1,
                    reg_id=10,
                    id_type="RID",
                    value="12345678901234567890123456789",
                )
            ],
            failed_response(),
        )

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            result = await service.run_once(dry_run=False)

        self.assertEqual(result.failed, 1)
        self.assertEqual(result.updated, 1)
        updates = service.farmer_update_repository.calls[0]
        id_update = updates[0].id_updates[0]
        self.assertEqual(id_update.status, "invalid")
        self.assertFalse(id_update.fayda_processed)
        self.assertEqual(result.status, "db_update_complete")

    async def test_chunks_are_sent_concurrently_up_to_limit(self):
        pending = [
            PendingId(partner_id=index, reg_id=index, id_type="UID", value=f"10278305{index:04d}")
            for index in range(1, 61)
        ]
        service = self.build_service(pending, processed_response())
        service.settings.chunk_limit = 10
        service.settings.nidp_concurrency = 3

        state = {"active": 0, "peak": 0}

        class SlowNidpClient(FakeNidpClient):
            async def call_get_data_by_id(self, ids):
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
                await asyncio.sleep(0.01)
                state["active"] -= 1
                return await super().call_get_data_by_id(ids)

        service.nidp_client = SlowNidpClient(processed_response())

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            result = await service.run_once(dry_run=True)

        self.assertEqual(state["peak"], 3)
        self.assertEqual(result.nidp_chunks, 6)
        self.assertEqual(result.sent_to_nidp, 60)
        self.assertEqual(len(service.log_repository.finished_chunks), 6)

    async def test_failed_chunk_marks_run_as_error(self):
        pending = [
            PendingId(partner_id=index, reg_id=index, id_type="UID", value=f"10278305{index:04d}")
            for index in range(1, 31)
        ]
        service = self.build_service(pending, processed_response())
        service.settings.nidp_concurrency = 3

        class BrokenNidpClient(FakeNidpClient):
            async def call_get_data_by_id(self, ids):
                raise RuntimeError("boom")

        service.nidp_client = BrokenNidpClient(processed_response())

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            with self.assertRaises(RuntimeError):
                await service.run_once(dry_run=True)

        self.assertEqual(service.log_repository.finished_runs[0][1]["status"], "error")

    async def test_shared_id_is_sent_once_and_updates_every_farmer(self):
        service = self.build_service(
            [
                PendingId(partner_id=1, reg_id=10, id_type="UID", value="102783059500"),
                PendingId(partner_id=2, reg_id=20, id_type="UID", value="1027 8305 9500"),
            ],
            processed_response(),
        )

        with patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_session",
            fake_get_session,
        ), patch(
            "openg2p_farmer_profile_dedup.services.national_id_dedup_service.get_service_session",
            fake_get_session,
        ):
            result = await service.run_once(dry_run=False)

        self.assertEqual(service.nidp_client.called_ids, [["102783059500"]])
        self.assertEqual(result.sent_to_nidp, 1)
        self.assertEqual(result.updated, 2)
        updates = service.farmer_update_repository.calls[0]
        self.assertEqual(
            sorted((update.partner_id, update.reg_id) for update in updates),
            [(1, 10), (2, 20)],
        )
        logged = service.log_repository.update_items[0]["updates"]
        self.assertEqual(sorted(update.partner_id for update in logged), [1, 2])


def patched_sessions():
    module = "openg2p_farmer_profile_dedup.services.national_id_dedup_service"
    return patch(f"{module}.get_session", fake_get_session), patch(
        f"{module}.get_service_session", fake_get_session
    )


def uid(reg_id, value=None):
    return PendingId(
        partner_id=reg_id, reg_id=reg_id, id_type="UID", value=value or f"9{reg_id:011d}"
    )


class TestFetchQueue(unittest.IsolatedAsyncioTestCase):
    def build_service(self, untried, retry=(), response=None):
        service = NationalIdDedupService()
        service.settings = FakeSettings()
        service.farmer_id_repository = FakeFarmerIdRepository(list(untried), list(retry))
        service.nidp_client = FakeNidpClient(response or {"error": None, "response": []})
        service.farmer_update_repository = FakeUpdateRepository()
        service.log_repository = FakeLogRepository()
        return service

    async def run_service(self, service, **kwargs):
        session_patch, service_session_patch = patched_sessions()
        with session_patch, service_session_patch:
            return await service.run_once(**kwargs)

    async def test_untried_ids_go_first_and_retries_only_fill_remaining_room(self):
        service = self.build_service(
            untried=[uid(1), uid(2), uid(3)], retry=[uid(10), uid(11), uid(12), uid(13)]
        )

        result = await self.run_service(service, limit=5, dry_run=True)

        calls = service.farmer_id_repository.calls
        self.assertEqual([call["fetch_pass"] for call in calls], [UNTRIED, RETRY])
        self.assertEqual([call["limit"] for call in calls], [5, 2])
        self.assertEqual(calls[1]["retry_after_hours"], 24.0)
        self.assertEqual(calls[1]["invalid_retry_after_hours"], 168.0)
        self.assertEqual(result.fetched, 5)

    async def test_full_batch_of_untried_ids_skips_retry_pass(self):
        service = self.build_service(untried=[uid(i) for i in range(1, 6)], retry=[uid(10)])

        await self.run_service(service, limit=5, dry_run=True)

        self.assertEqual(
            [call["fetch_pass"] for call in service.farmer_id_repository.calls], [UNTRIED]
        )

    async def test_cursor_continues_after_last_row_and_wraps_at_the_end(self):
        service = self.build_service(untried=[uid(i) for i in range(1, 8)])

        await self.run_service(service, limit=5, dry_run=True)  # ids 1-5: full page
        self.assertEqual(service.fetch_cursors[UNTRIED], 5)

        await self.run_service(service, limit=5, dry_run=True)  # ids 6-7: end reached
        self.assertEqual(service.farmer_id_repository.calls[1]["after_reg_id"], 5)
        self.assertEqual(service.fetch_cursors[UNTRIED], 0)

    async def test_ids_nidp_did_not_answer_are_marked_tried(self):
        answered = uid(1, "102783059500")
        service = self.build_service(untried=[answered, uid(2)], response=processed_response())

        await self.run_service(service, dry_run=False)

        self.assertEqual(service.farmer_update_repository.attempted, [([2], "NO_RESPONSE")])

    async def test_dry_run_marks_nothing(self):
        service = self.build_service(untried=[uid(2)])

        await self.run_service(service, dry_run=True)

        self.assertEqual(service.farmer_update_repository.attempted, [])

    async def test_missing_filestore_blocks_real_runs_but_not_dry_runs(self):
        service = self.build_service(untried=[uid(1)])
        service.settings.required_update_field_list = ["name", "image_1920"]

        with self.assertRaisesRegex(RuntimeError, "ODOO_FILESTORE_DIR"):
            await self.run_service(service, dry_run=False)
        await self.run_service(service, dry_run=True)

    async def test_missing_g2p_ati_columns_block_runs(self):
        service = self.build_service(untried=[uid(1)])

        async def missing(session):
            return ["fayda_response_status"]

        service.farmer_update_repository.get_missing_reg_id_columns = missing

        with self.assertRaisesRegex(RuntimeError, "g2p_ati"):
            await self.run_service(service, dry_run=True)


class TestBacklog(unittest.TestCase):
    def setUp(self):
        self.worker = BackgroundWorker()
        self.worker.settings = FakeSettings()

    def result(self, **kwargs):
        values = {
            "fetched": 100,
            "nidp_chunks": 10,
            "nidp_errors": 0,
            "dry_run": False,
            "status": "db_update_complete",
        }
        values.update(kwargs)
        return DedupRunResponse(**values)

    def test_full_batch_means_backlog(self):
        self.assertTrue(self.worker.has_backlog(self.result()))

    def test_partial_batch_means_drained(self):
        self.assertFalse(self.worker.has_backlog(self.result(fetched=40)))

    def test_no_backlog_mode_when_nidp_is_failing_dry_running_or_errored(self):
        self.assertFalse(self.worker.has_backlog(self.result(nidp_errors=10)))
        self.assertFalse(self.worker.has_backlog(self.result(dry_run=True)))
        self.assertFalse(self.worker.has_backlog(self.result(status="error")))
        self.assertFalse(self.worker.has_backlog(self.result(status="lock_not_acquired")))
        self.assertFalse(self.worker.has_backlog(None))


class ChunkedByPartnerTest(unittest.TestCase):
    def test_farmer_ids_never_split_across_chunks(self):
        pending = []
        for partner_id in range(1, 8):
            for id_type in ("FAN", "RID"):
                pending.append(
                    PendingId(partner_id=partner_id, id_type=id_type, value=f"{partner_id}{id_type}")
                )
        pending.append(PendingId(partner_id=8, id_type="UID", value="8UID"))

        chunks = chunked_by_partner(pending, 5)

        self.assertTrue(all(len(chunk) <= 5 for chunk in chunks))
        self.assertEqual(sum(len(chunk) for chunk in chunks), len(pending))
        seen = {}
        for index, chunk in enumerate(chunks):
            for pending_id in chunk:
                seen.setdefault(pending_id.partner_id, set()).add(index)
        self.assertTrue(all(len(indexes) == 1 for indexes in seen.values()))


if __name__ == "__main__":
    unittest.main()
