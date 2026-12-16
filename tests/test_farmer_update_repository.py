import unittest
from unittest.mock import AsyncMock

from openg2p_farmer_profile_dedup.repositories import FarmerUpdateRepository
from openg2p_farmer_profile_dedup.schemas import FarmerDedupUpdate, IdUpdate


def build_update(partner_id, reg_id):
    return FarmerDedupUpdate(
        requested_id="102783059500",
        requested_id_type="UID",
        partner_id=partner_id,
        reg_id=reg_id,
        partner_values={"name": "Abebe Kebede Bekele"},
        id_updates=[
            IdUpdate(id_type="FAN", value="1027830595001234", status="valid"),
            IdUpdate(id_type="UID", value="102783059500", status="valid"),
        ],
        is_valid_complete_update=True,
    )


class TestFarmerUpdateRepository(unittest.IsolatedAsyncioTestCase):
    def build_repository(self, active_partner_ids):
        repository = FarmerUpdateRepository()
        repository.is_active_farmer = AsyncMock(
            side_effect=lambda session, partner_id: partner_id in active_partner_ids
        )
        repository.update_partner_fields = AsyncMock()
        repository.update_requested_reg_id = AsyncMock()
        repository.upsert_reg_id = AsyncMock()
        repository.mark_reg_ids_attempted = AsyncMock()
        return repository

    async def test_shared_id_updates_each_farmer_by_its_own_ids(self):
        repository = self.build_repository({1, 2})

        updated = await repository.apply_updates(
            session=None,
            updates=[build_update(1, 10), build_update(2, 20)],
        )

        self.assertEqual(updated, 2)
        self.assertEqual(
            [call.args[1] for call in repository.update_partner_fields.await_args_list],
            [1, 2],
        )
        # The requested UID row is updated by its own reg_id, not looked up by value.
        self.assertEqual(
            [call.args[1] for call in repository.update_requested_reg_id.await_args_list],
            [10, 20],
        )
        # The FAN from the response is upserted onto each farmer.
        self.assertEqual(
            [
                (call.args[1], call.args[2].id_type)
                for call in repository.upsert_reg_id.await_args_list
            ],
            [(1, "FAN"), (2, "FAN")],
        )

    async def test_inactive_or_missing_farmer_is_skipped(self):
        repository = self.build_repository({1})

        updated = await repository.apply_updates(
            session=None,
            updates=[build_update(1, 10), build_update(2, 20), build_update(None, None)],
        )

        self.assertEqual(updated, 1)
        self.assertEqual(
            [call.args[1] for call in repository.update_partner_fields.await_args_list],
            [1],
        )

    async def test_sent_row_is_marked_tried_even_without_its_own_id_update(self):
        # NIDP answered PROCESSED but the returned FAN was malformed: only an
        # invalid FAN IdUpdate exists, nothing for the UID row we sent.
        repository = self.build_repository({1})
        update = FarmerDedupUpdate(
            requested_id="102783059500",
            requested_id_type="UID",
            partner_id=1,
            reg_id=10,
            id_updates=[IdUpdate(id_type="FAN", value="123", status="invalid")],
            response_status="PROCESSED",
        )

        await repository.apply_updates(session=None, updates=[update])

        repository.update_requested_reg_id.assert_not_awaited()
        repository.mark_reg_ids_attempted.assert_awaited_once_with(
            None, [10], response_status="PROCESSED"
        )

    async def test_written_row_is_not_marked_twice(self):
        repository = self.build_repository({1})

        await repository.apply_updates(session=None, updates=[build_update(1, 10)])

        repository.mark_reg_ids_attempted.assert_not_awaited()


class TestFaydaColumnValues(unittest.TestCase):
    def test_reg_id_values_record_the_nidp_attempt(self):
        repository = FarmerUpdateRepository()
        processed = IdUpdate(
            id_type="FAN", value="1", status="valid",
            fayda_processed=True, fayda_response_status="PROCESSED",
        )
        no_photo = IdUpdate(id_type="UID", value="2", status="valid")

        processed_values = repository.build_reg_id_values(1, 5, processed)
        no_photo_values = repository.build_reg_id_values(1, 5, no_photo)

        self.assertEqual(processed_values["fayda_processed"], "true")
        self.assertEqual(processed_values["fayda_response_status"], "PROCESSED")
        # Any non-NULL status marks the ID as tried, so it moves to the retry queue.
        self.assertEqual(no_photo_values["fayda_processed"], "false")
        self.assertEqual(no_photo_values["fayda_response_status"], "NO_STATUS")


def jpeg_bytes(width, height):
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (width, height), (120, 80, 40)).save(buffer, "JPEG")
    return buffer.getvalue()


class TestPhotoThumbnails(unittest.IsolatedAsyncioTestCase):
    def test_small_photo_is_kept_and_large_one_is_shrunk(self):
        from io import BytesIO

        from PIL import Image

        photo = jpeg_bytes(300, 400)
        self.assertEqual(FarmerUpdateRepository._resize_image(photo, 1024), photo)
        small = FarmerUpdateRepository._resize_image(photo, 128)
        with Image.open(BytesIO(small)) as image:
            self.assertEqual(image.size, (96, 128))
            self.assertEqual(image.format, "JPEG")

    async def test_photo_write_stores_full_image_and_all_thumbnails(self):
        import base64
        import tempfile
        from pathlib import Path

        repository = FarmerUpdateRepository()
        repository._upsert_image_attachment = AsyncMock()
        photo = jpeg_bytes(600, 800)

        with tempfile.TemporaryDirectory() as filestore:
            repository.settings = type("S", (), {"odoo_filestore_dir": filestore})()
            await repository.write_image_attachment(None, 7, base64.b64encode(photo).decode())

            calls = repository._upsert_image_attachment.await_args_list
            fields = [call.kwargs["res_field"] for call in calls]
            self.assertEqual(fields, ["image_1920", "image_1024", "image_512", "image_256", "image_128"])
            self.assertTrue(all(call.kwargs["partner_id"] == 7 for call in calls))
            self.assertEqual(calls[0].kwargs["file_size"], len(photo))
            for call in calls:
                self.assertTrue((Path(filestore) / call.kwargs["store_fname"]).exists())
                self.assertEqual(call.kwargs["mimetype"], "image/jpeg")

    async def test_bad_thumbnail_does_not_block_full_photo(self):
        import base64
        import tempfile

        repository = FarmerUpdateRepository()
        repository._upsert_image_attachment = AsyncMock()
        not_an_image = b"\xff\xd8\xff" + b"broken jpeg"

        with tempfile.TemporaryDirectory() as filestore:
            repository.settings = type("S", (), {"odoo_filestore_dir": filestore})()
            await repository.write_image_attachment(None, 7, base64.b64encode(not_an_image).decode())

        fields = [call.kwargs["res_field"] for call in repository._upsert_image_attachment.await_args_list]
        self.assertEqual(fields, ["image_1920"])


class FakeGenderSession:
    def __init__(self):
        self.statements = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append((sql, params))
        if "FROM gender_type" in sql:
            rows = [{"code": "Male", "value": "male"}, {"code": "Female", "value": "female"}]
        elif "information_schema.columns" in sql:
            rows = [{"column_name": c} for c in ("name", "gender", "birthdate")]
        else:
            rows = []
        return FakeGenderResult(rows)


class FakeGenderResult:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return self

    def all(self):
        return self.rows


class TestGenderMapping(unittest.IsolatedAsyncioTestCase):
    async def test_nidp_text_maps_to_registry_value(self):
        repository = FarmerUpdateRepository()
        session = FakeGenderSession()
        self.assertEqual(await repository.resolve_gender(session, "Male"), "male")
        self.assertEqual(await repository.resolve_gender(session, " FEMALE "), "female")
        self.assertEqual(await repository.resolve_gender(session, "female"), "female")
        self.assertIsNone(await repository.resolve_gender(session, "Unknown"))

    async def test_partner_update_writes_mapped_gender(self):
        repository = FarmerUpdateRepository()
        session = FakeGenderSession()
        await repository.update_partner_fields(session, 5, {"name": "Abebe", "gender": "Male"})
        sql, params = session.statements[-1]
        self.assertIn("UPDATE res_partner", sql)
        self.assertEqual(params["gender"], "male")

    async def test_unknown_gender_is_not_written(self):
        repository = FarmerUpdateRepository()
        session = FakeGenderSession()
        await repository.update_partner_fields(session, 5, {"name": "Abebe", "gender": "X"})
        sql, params = session.statements[-1]
        self.assertNotIn("gender", params)
        self.assertEqual(params["name"], "Abebe")
