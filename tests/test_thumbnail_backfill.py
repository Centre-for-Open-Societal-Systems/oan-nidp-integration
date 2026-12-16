import tempfile
import unittest
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

from openg2p_farmer_profile_dedup import thumbnail_backfill
from openg2p_farmer_profile_dedup.repositories import FarmerUpdateRepository


def jpeg_bytes(width, height):
    buffer = BytesIO()
    Image.new("RGB", (width, height), (10, 120, 60)).save(buffer, "JPEG")
    return buffer.getvalue()


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []
        self.commits = 0

    async def execute(self, query, params):
        self.queries.append(params)
        after = params["after_partner_id"]
        rows = [r for r in self.rows if r["partner_id"] > after]
        return FakeResult(rows[: params["limit"]])

    async def commit(self):
        self.commits += 1


class TestThumbnailBackfill(unittest.IsolatedAsyncioTestCase):
    async def run_backfill(self, rows, files, **kwargs):
        kwargs.setdefault("pause_seconds", 0)
        session = FakeSession(rows)

        @asynccontextmanager
        async def fake_get_session():
            yield session

        store = AsyncMock()
        with tempfile.TemporaryDirectory() as filestore:
            for name, data in files.items():
                path = Path(filestore) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            settings = type("S", (), {"odoo_filestore_dir": filestore})()
            with patch.object(thumbnail_backfill, "get_session", fake_get_session), patch.object(
                thumbnail_backfill, "get_settings", lambda: settings
            ), patch.object(FarmerUpdateRepository, "_store_image", store):
                report = await thumbnail_backfill.backfill_thumbnails(**kwargs)
        return report, store, session

    async def test_report_only_writes_nothing(self):
        rows = [{"partner_id": 1, "store_fname": "aa/one", "existing": []}]
        report, store, session = await self.run_backfill(rows, {"aa/one": jpeg_bytes(300, 400)})

        self.assertEqual(report.farmers_fixed, 1)
        self.assertEqual(report.thumbnails_written, 4)
        store.assert_not_awaited()
        self.assertEqual(session.commits, 0)

    async def test_apply_adds_only_missing_sizes_and_skips_missing_files(self):
        rows = [
            {"partner_id": 1, "store_fname": "aa/one", "existing": ["image_1024", "image_512"]},
            {"partner_id": 2, "store_fname": "bb/gone", "existing": []},
            {"partner_id": 3, "store_fname": "cc/three", "existing": []},
        ]
        files = {"aa/one": jpeg_bytes(600, 800), "cc/three": jpeg_bytes(300, 400)}
        report, store, session = await self.run_backfill(rows, files, apply=True, batch_size=2)

        written = [(call.args[2], call.args[3]) for call in store.await_args_list]
        self.assertEqual(
            written,
            [(1, "image_256"), (1, "image_128"),
             (3, "image_1024"), (3, "image_512"), (3, "image_256"), (3, "image_128")],
        )
        self.assertEqual(report.farmers_fixed, 2)
        self.assertEqual(report.photo_file_missing, 1)
        self.assertEqual(report.missing_file_partner_ids, [2])
        self.assertEqual(session.commits, 2)  # one per batch

        small = next(call.args[4] for call in store.await_args_list if call.args[2:4] == (1, "image_128"))
        with Image.open(BytesIO(small)) as image:
            self.assertEqual(image.size, (96, 128))

    async def test_limit_stops_early(self):
        rows = [{"partner_id": i, "store_fname": "aa/one", "existing": []} for i in range(1, 6)]
        report, store, _ = await self.run_backfill(
            rows, {"aa/one": jpeg_bytes(100, 100)}, apply=True, limit=3, batch_size=2
        )
        self.assertEqual(report.farmers_found, 3)
        self.assertEqual(sorted({call.args[2] for call in store.await_args_list}), [1, 2, 3])

    async def test_rests_between_batches_only(self):
        rows = [{"partner_id": i, "store_fname": "aa/one", "existing": []} for i in range(1, 6)]
        files = {"aa/one": jpeg_bytes(100, 100)}

        with patch.object(thumbnail_backfill.asyncio, "sleep", AsyncMock()) as sleep:
            report, _, session = await self.run_backfill(
                rows, files, apply=True, batch_size=2, pause_seconds=7
            )
        self.assertEqual(report.farmers_fixed, 5)
        self.assertEqual(session.commits, 3)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [7, 7])

        # A slow batch (30s) is followed by an equally long rest.
        clock = iter([0, 30, 100, 101, 200, 201])
        with patch.object(thumbnail_backfill.asyncio, "sleep", AsyncMock()) as sleep, patch.object(
            thumbnail_backfill, "monotonic", lambda: next(clock)
        ):
            await self.run_backfill(rows, files, batch_size=2, pause_seconds=7)
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [30, 7])

        with patch.object(thumbnail_backfill.asyncio, "sleep", AsyncMock()) as sleep:
            await self.run_backfill(rows, files, batch_size=2, pause_seconds=0)
        sleep.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
