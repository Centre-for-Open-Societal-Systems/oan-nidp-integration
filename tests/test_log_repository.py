import unittest

from openg2p_farmer_profile_dedup.repositories import DedupLogRepository


class FakeMappings:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return FakeMappings(self.rows)


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.executed_query = None
        self.executed_params = None

    async def execute(self, query, params):
        self.executed_query = " ".join(str(query).split())
        self.executed_params = params
        return FakeResult(self.rows)


class TestApprovalCandidateQuery(unittest.IsolatedAsyncioTestCase):
    async def fetch(self, rows=None):
        session = FakeSession(rows or [])
        result = await DedupLogRepository().fetch_successfully_processed_candidates(
            session,
            valid_id_types=["UID", "FAN"],
            response_status="PROCESSED",
            limit=50,
        )
        return session, result

    async def test_only_rows_written_to_farmer_db_are_candidates(self):
        session, _ = await self.fetch()

        self.assertEqual(session.executed_params["written_update_status"], "updated")
        self.assertIn("update_status = :written_update_status", session.executed_query)

    async def test_latest_result_per_id_type_is_checked_after_picking_it(self):
        session, _ = await self.fetch()
        query = session.executed_query

        # The success filters must apply to the latest row, not before choosing it.
        inner, outer = query.split(") latest", 1)
        self.assertIn("DISTINCT ON (partner_id, id_type)", inner)
        self.assertNotIn("fayda_processed IS TRUE", inner)
        self.assertIn("fayda_processed IS TRUE", outer)
        self.assertIn("UPPER(:response_status)", outer)

    async def test_rows_are_returned_as_candidates(self):
        row = {"partner_id": 1, "dedup_id_type": "UID", "dedup_id_value": "102783059500"}
        session, result = await self.fetch([row])

        self.assertEqual(result, [row])
        self.assertEqual(session.executed_params["valid_id_types"], ["UID", "FAN"])
        self.assertEqual(session.executed_params["limit"], 50)

    async def test_no_id_types_returns_nothing(self):
        session = FakeSession([])
        result = await DedupLogRepository().fetch_successfully_processed_candidates(
            session, valid_id_types=[], response_status="PROCESSED", limit=50
        )
        self.assertEqual(result, [])
        self.assertIsNone(session.executed_query)
