import asyncio
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openg2p_farmer_profile_dedup import migration


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock())
        self.repository = SimpleNamespace(migrate=AsyncMock())
        self.config = SimpleNamespace(
            migration_lock_timeout_seconds=10,
            migration_statement_timeout_seconds=120,
            migration_timeout_seconds=1,
        )
        self.closed = False

        @asynccontextmanager
        async def session_scope():
            try:
                yield self.session
            finally:
                self.closed = True

        self.patches = [
            patch.object(migration, "get_settings", return_value=self.config),
            patch.object(migration, "get_service_session", session_scope),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def test_migration_sets_transaction_limits_and_commits(self):
        await migration.migrate_service_db(self.repository)
        calls = self.session.execute.await_args_list
        self.assertIn("set_config('lock_timeout', :value, true)", str(calls[0].args[0]))
        self.assertEqual(calls[0].args[1], {"value": "10000ms"})
        self.assertIn("set_config('statement_timeout', :value, true)", str(calls[1].args[0]))
        self.assertEqual(calls[1].args[1], {"value": "120000ms"})
        self.repository.migrate.assert_awaited_once_with(self.session)
        self.session.commit.assert_awaited_once()
        self.assertTrue(self.closed)

    async def test_failed_migration_does_not_commit(self):
        self.repository.migrate.side_effect = RuntimeError("database lock failure")
        with self.assertRaises(RuntimeError):
            await migration.migrate_service_db(self.repository)
        self.session.commit.assert_not_awaited()
        self.assertTrue(self.closed)

    async def test_total_timeout_cancels_migration_and_closes_session(self):
        self.config.migration_timeout_seconds = 0.01

        async def blocked(session):
            await asyncio.Event().wait()

        self.repository.migrate.side_effect = blocked
        with self.assertRaises(TimeoutError):
            await migration.migrate_service_db(self.repository)
        self.session.commit.assert_not_awaited()
        self.assertTrue(self.closed)

    async def test_cli_disposes_engines_on_failure(self):
        with patch.object(migration, "migrate_service_db", new_callable=AsyncMock) as run, \
                patch.object(migration, "dispose_engines", new_callable=AsyncMock) as dispose:
            run.side_effect = RuntimeError("failure")
            with self.assertRaises(RuntimeError):
                await migration.run_migration_command()
            dispose.assert_awaited_once()
