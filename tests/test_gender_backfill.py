import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from openg2p_farmer_profile_dedup import gender_backfill


class FakeResult:
    def __init__(self, rows=(), rowcount=0):
        self.rows = list(rows)
        self.rowcount = rowcount

    def mappings(self):
        return self

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.updates = 0
        self.commits = 0

    async def execute(self, statement, params=None):
        if str(statement).strip().splitlines()[-1].strip().startswith("ORDER BY farmers"):
            return FakeResult(self.rows)
        self.updates += 1
        return FakeResult(rowcount=sum(r["farmers"] for r in self.rows if r["fixed"]))

    async def commit(self):
        self.commits += 1


class TestGenderBackfill(unittest.IsolatedAsyncioTestCase):
    async def run_it(self, rows, apply):
        session = FakeSession(rows)

        @asynccontextmanager
        async def fake_get_session():
            yield session

        with patch.object(gender_backfill, "get_session", fake_get_session):
            lines = await gender_backfill.backfill_genders(apply=apply)
        return lines, session

    async def test_report_only_does_not_update(self):
        rows = [{"current": "Male", "fixed": "male", "farmers": 10}, {"current": "M", "fixed": None, "farmers": 2}]
        lines, session = await self.run_it(rows, apply=False)
        self.assertEqual(session.updates, 0)
        self.assertIn("  would update: 10 farmers", lines)
        self.assertIn("  not fixable (unknown gender text): 2 farmers", lines)

    async def test_apply_updates_and_commits(self):
        rows = [{"current": "Male", "fixed": "male", "farmers": 10}, {"current": "Female", "fixed": "female", "farmers": 7}]
        lines, session = await self.run_it(rows, apply=True)
        self.assertEqual(session.updates, 1)
        self.assertEqual(session.commits, 1)
        self.assertIn("  updated: 17 farmers", lines)


if __name__ == "__main__":
    unittest.main()
