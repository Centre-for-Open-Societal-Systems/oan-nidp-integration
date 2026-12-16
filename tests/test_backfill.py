import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

from openg2p_farmer_profile_dedup import backfill

# Service log: latest written attempt per reg_id.
LOG = [
    {"reg_id": 1, "fayda_response_status": "PROCESSED", "fayda_processed": True},
    {"reg_id": 2, "fayda_response_status": "FAILED", "fayda_processed": False},
    {"reg_id": 3, "fayda_response_status": None, "fayda_processed": None},
    {"reg_id": 4, "fayda_response_status": "PROCESSED", "fayda_processed": True},
    {"reg_id": 5, "fayda_response_status": "PROCESSED", "fayda_processed": True},
]
# What the farmer DB says about each reg_id.
OUTCOMES = {1: "to_update", 2: "to_update", 3: "to_update", 4: "has_photo", 5: "missing_row"}


class FakeResult:
    def __init__(self, rows=(), rowcount=0):
        self.rows = list(rows)
        self.rowcount = rowcount

    def mappings(self):
        return self

    def all(self):
        return self.rows


class FakeDb:
    def __init__(self):
        self.log_queries = []
        self.updates = []
        self.commits = 0

    def service_session(self):
        db = self

        class Session:
            async def execute(self, query, params):
                db.log_queries.append(params)
                rows = [row for row in LOG if row["reg_id"] > params["after_reg_id"]]
                return FakeResult(rows[: params["limit"]])

        return Session()

    def farmer_session(self):
        db = self

        class Session:
            async def execute(self, query, params):
                if "UPDATE g2p_reg_id" in str(query):
                    db.updates.append(params)
                    return FakeResult(rowcount=len(params["reg_ids"]))
                return FakeResult(
                    {"reg_id": reg_id, "outcome": OUTCOMES[reg_id]} for reg_id in params["reg_ids"]
                )

            async def commit(self):
                db.commits += 1

        return Session()


class TestBackfill(unittest.IsolatedAsyncioTestCase):
    async def run_backfill(self, missing_columns=(), **kwargs):
        db = FakeDb()

        @asynccontextmanager
        async def farmer():
            yield db.farmer_session()

        @asynccontextmanager
        async def service():
            yield db.service_session()

        with patch.object(backfill, "get_session", farmer), patch.object(
            backfill, "get_service_session", service
        ), patch.object(
            backfill.FarmerUpdateRepository,
            "get_missing_reg_id_columns",
            AsyncMock(return_value=list(missing_columns)),
        ):
            report = await backfill.backfill_reg_id_attempts(**kwargs)
        return report, db

    async def test_report_only_writes_nothing(self):
        report, db = await self.run_backfill(batch_size=2)

        self.assertEqual(db.updates, [])
        self.assertEqual(db.commits, 0)
        self.assertEqual(report.scanned, 5)
        self.assertEqual(report.outcomes["to_update"], 3)
        self.assertEqual(report.outcomes["has_photo"], 1)
        self.assertEqual(report.outcomes["missing_row"], 1)
        self.assertEqual(
            dict(report.statuses_to_update), {"PROCESSED": 1, "FAILED": 1, "NO_STATUS": 1}
        )

    async def test_reads_the_log_in_reg_id_batches(self):
        _, db = await self.run_backfill(batch_size=2)

        self.assertEqual([q["after_reg_id"] for q in db.log_queries], [0, 2, 4])
        self.assertTrue(all(q["written"] == "updated" for q in db.log_queries))

    async def test_apply_marks_only_rows_still_needing_it(self):
        report, db = await self.run_backfill(apply=True, batch_size=10)

        self.assertEqual(len(db.updates), 1)
        self.assertEqual(db.updates[0]["reg_ids"], [1, 2, 3])
        self.assertEqual(
            db.updates[0]["response_statuses"], ["PROCESSED", "FAILED", "NO_STATUS"]
        )
        self.assertEqual(db.updates[0]["processed"], ["true", "false", "false"])
        self.assertEqual(db.commits, 1)
        self.assertEqual(report.updated, 3)

    async def test_update_never_overwrites_or_touches_write_date(self):
        query = str(backfill._UPDATE_QUERY)

        self.assertIn("gid.fayda_response_status IS NULL", query)
        self.assertNotIn("write_date", query)

    async def test_refuses_without_g2p_ati_columns(self):
        with self.assertRaisesRegex(RuntimeError, "g2p_ati"):
            await self.run_backfill(missing_columns=["fayda_response_status"])
