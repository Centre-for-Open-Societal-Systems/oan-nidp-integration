import asyncio
import base64
import binascii
import hashlib
import logging
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..schemas import FarmerDedupUpdate, IdUpdate

_logger = logging.getLogger(__name__)

IMAGE_COLUMN = "image_1920"
# Smaller copies Odoo keeps next to image_1920 (image.mixin). The farmer form
# shows image_128, so without these the form shows the placeholder avatar.
THUMBNAIL_SIZES = (("image_1024", 1024), ("image_512", 512), ("image_256", 256), ("image_128", 128))

# Written to g2p_reg_id.fayda_response_status when NIDP gave no status of its own.
# Any non-NULL value marks the ID as tried (see FarmerIdRepository).
NO_STATUS = "NO_STATUS"
NO_RESPONSE_STATUS = "NO_RESPONSE"
# g2p_ati columns this service relies on to remember which IDs were tried.
REQUIRED_REG_ID_COLUMNS = ("fayda_processed", "fayda_response_status")


def fayda_processed_value(id_update: IdUpdate) -> str:
    """g2p_reg_id.fayda_processed is an Odoo selection of 'true' / 'false'."""
    return "true" if id_update.fayda_processed else "false"


def fayda_response_status_value(id_update: IdUpdate) -> str:
    return id_update.fayda_response_status or NO_STATUS


class FarmerUpdateRepository:
    """Direct database writes for farmer profile and registration ID updates."""

    PARTNER_UPDATE_COLUMNS = {
        "name",
        "given_name",
        "family_name",
        "addl_name",
        "gf_name_eng",
        "first_name_amh",
        "family_name_amh",
        "gf_name_amh",
        "gender",
        "birthdate",
        "birth_place",
        IMAGE_COLUMN,
        "registration_date",
    }

    def __init__(self):
        self._partner_table_columns: set[str] | None = None
        self._gender_values: dict[str, str] | None = None
        self._id_type_ids: dict[str, int] = {}
        self.settings = get_settings()

    async def get_missing_reg_id_columns(self, session: AsyncSession) -> list[str]:
        result = await session.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'g2p_reg_id'
                """
            )
        )
        existing = {row["column_name"] for row in result.mappings().all()}
        return [column for column in REQUIRED_REG_ID_COLUMNS if column not in existing]

    async def mark_reg_ids_attempted(
        self,
        session: AsyncSession,
        reg_ids: list[int],
        *,
        response_status: str,
    ) -> None:
        """Record a NIDP attempt on ID rows without touching their value or status."""
        if not reg_ids:
            return
        await session.execute(
            text(
                """
                UPDATE g2p_reg_id
                SET fayda_response_status = :response_status,
                    fayda_processed = 'false',
                    write_date = NOW()
                WHERE id IN :reg_ids
                """
            ).bindparams(bindparam("reg_ids", expanding=True)),
            {"reg_ids": list(reg_ids), "response_status": response_status},
        )

    async def apply_updates(
        self,
        session: AsyncSession,
        updates: list[FarmerDedupUpdate],
    ) -> int:
        updated = 0
        for update in updates:
            partner_id = update.partner_id
            if not partner_id or not await self.is_active_farmer(session, partner_id):
                _logger.warning(
                    "Skipping Fayda update because the farmer was not found or is no "
                    "longer an active farmer. partner_id=%s requested_id_type=%s "
                    "requested_id=%s",
                    partner_id,
                    update.requested_id_type,
                    update.requested_id,
                )
                continue

            if update.is_valid_complete_update and update.partner_values:
                await self.update_partner_fields(
                    session,
                    partner_id,
                    update.partner_values,
                )

            requested_row_written = False
            for id_update in update.id_updates:
                if update.reg_id and self.is_requested_id(update, id_update):
                    # The row we sent to NIDP: update it by id and keep its stored
                    # value as-is (it may contain spaces we stripped for NIDP).
                    await self.update_requested_reg_id(session, update.reg_id, id_update)
                    requested_row_written = True
                else:
                    await self.upsert_reg_id(session, partner_id, id_update)

            if update.reg_id and not requested_row_written:
                # e.g. NIDP answered but the returned FAN was malformed: the row we
                # sent has no IdUpdate of its own. Still record that it was tried.
                await self.mark_reg_ids_attempted(
                    session,
                    [update.reg_id],
                    response_status=update.response_status or NO_STATUS,
                )

            updated += 1
            _logger.info(
                "Applied Fayda update partner_id=%s requested_id_type=%s requested_id=%s "
                "complete=%s id_update_count=%s",
                partner_id,
                update.requested_id_type,
                update.requested_id,
                update.is_valid_complete_update,
                len(update.id_updates),
            )

        return updated

    async def is_active_farmer(self, session: AsyncSession, partner_id: int) -> bool:
        result = await session.execute(
            text(
                """
                SELECT 1
                FROM res_partner rp
                WHERE rp.id = :partner_id
                  AND rp.is_farmer = 'yes'
                  AND rp.is_registrant = TRUE
                  AND rp.is_group = FALSE
                  AND rp.active = TRUE
                """
            ),
            {"partner_id": partner_id},
        )
        return result.first() is not None

    @staticmethod
    def is_requested_id(update: FarmerDedupUpdate, id_update: IdUpdate) -> bool:
        return (
            id_update.id_type == update.requested_id_type
            and str(id_update.value) == str(update.requested_id)
        )

    async def update_requested_reg_id(
        self,
        session: AsyncSession,
        reg_id: int,
        id_update: IdUpdate,
    ) -> None:
        await session.execute(
            text(
                """
                UPDATE g2p_reg_id
                SET status = :status,
                    description = :description,
                    expiry_date = :expiry_date,
                    fayda_processed = :fayda_processed,
                    fayda_response_status = :fayda_response_status,
                    write_date = NOW()
                WHERE id = :id
                """
            ),
            {
                "id": reg_id,
                "status": id_update.status,
                "description": id_update.description,
                "expiry_date": self.prepare_date_value(id_update.expiry_date),
                "fayda_processed": fayda_processed_value(id_update),
                "fayda_response_status": fayda_response_status_value(id_update),
            },
        )
        _logger.info(
            "Updated requested registrant ID from Fayda reg_id=%s id_type=%s status=%s",
            reg_id,
            id_update.id_type,
            id_update.status,
        )

    async def update_partner_fields(
        self,
        session: AsyncSession,
        partner_id: int,
        partner_values: dict[str, Any],
    ) -> None:
        image_value = partner_values.get(IMAGE_COLUMN)
        if image_value not in (None, ""):
            await self.write_image_attachment(session, partner_id, image_value)

        partner_table_columns = await self.get_partner_table_columns(session)
        skipped_columns = sorted(
            key
            for key, value in partner_values.items()
            if key in self.PARTNER_UPDATE_COLUMNS
            and key not in partner_table_columns
            and key != IMAGE_COLUMN
            and value not in (None, "")
        )
        if skipped_columns:
            _logger.info(
                "Skipping partner fields that are not physical res_partner columns "
                "partner_id=%s fields=%s",
                partner_id,
                skipped_columns,
            )
        values = {
            key: self.prepare_partner_value(key, value)
            for key, value in partner_values.items()
            if key in self.PARTNER_UPDATE_COLUMNS
            and key in partner_table_columns
            and value not in (None, "")
        }
        if "gender" in values:
            gender = await self.resolve_gender(session, values["gender"])
            if gender:
                values["gender"] = gender
            else:
                _logger.warning(
                    "Not writing gender for partner_id=%s: NIDP value %r matches no gender type.",
                    partner_id,
                    values["gender"],
                )
                del values["gender"]
        if not values:
            return

        _logger.info(
            "Updating partner fields from Fayda partner_id=%s fields=%s",
            partner_id,
            sorted(values),
        )
        set_clause = ", ".join(f"{column} = :{column}" for column in values)
        values["partner_id"] = partner_id
        await session.execute(
            text(
                f"""
                UPDATE res_partner
                SET {set_clause},
                    write_date = NOW()
                WHERE id = :partner_id
                """
            ),
            values,
        )

    async def get_partner_table_columns(self, session: AsyncSession) -> set[str]:
        if self._partner_table_columns is not None:
            return self._partner_table_columns

        result = await session.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'res_partner'
                """
            )
        )
        self._partner_table_columns = {
            row["column_name"] for row in result.mappings().all()
        }
        return self._partner_table_columns

    async def resolve_gender(self, session: AsyncSession, nidp_value: str) -> str | None:
        """Map NIDP's gender text (e.g. 'Male') to the registry's stored value (e.g. 'male').

        res_partner.gender is a selection built from gender_type: the stored key is
        gender_type.value, the label is gender_type.code. Any other text is not shown
        by Odoo, so unknown values are not written.
        """
        if self._gender_values is None:
            result = await session.execute(
                text("SELECT code, value FROM gender_type WHERE active IS NOT FALSE AND value IS NOT NULL")
            )
            mapping: dict[str, str] = {}
            for row in result.mappings().all():
                for key in (row["value"], row["code"]):
                    if key:
                        mapping.setdefault(str(key).strip().lower(), row["value"])
            self._gender_values = mapping
        return self._gender_values.get(str(nidp_value).strip().lower())

    @staticmethod
    def prepare_partner_value(key: str, value: Any) -> Any:
        if key in {"birthdate", "registration_date"} and isinstance(value, str):
            return date.fromisoformat(value)
        return value

    async def write_image_attachment(
        self,
        session: AsyncSession,
        partner_id: int,
        raw_value: Any,
    ) -> None:
        """Persist image_1920 the way Odoo's ORM does: as a filestore blob plus an
        ir_attachment row, since it is an attachment-backed field, not a physical
        res_partner column.
        """
        if isinstance(raw_value, bytes):
            encoded = raw_value
        elif isinstance(raw_value, str):
            encoded = raw_value.encode()
        else:
            return

        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            _logger.warning(
                "Skipping %s attachment write for partner_id=%s: "
                "value is not valid base64 image data.",
                IMAGE_COLUMN,
                partner_id,
            )
            return
        if not decoded:
            return

        filestore_dir = self.settings.odoo_filestore_dir
        if not filestore_dir:
            _logger.warning(
                "Skipping %s attachment write for partner_id=%s: "
                "FARMER_DEDUP_ODOO_FILESTORE_DIR is not configured.",
                IMAGE_COLUMN,
                partner_id,
            )
            return

        await self._store_image(session, filestore_dir, partner_id, IMAGE_COLUMN, decoded)
        _logger.info(
            "Wrote %s attachment partner_id=%s bytes=%s",
            IMAGE_COLUMN,
            partner_id,
            len(decoded),
        )

        for res_field, size in THUMBNAIL_SIZES:
            try:
                resized = await asyncio.to_thread(self._resize_image, decoded, size)
            except Exception:
                _logger.warning(
                    "Could not make %s for partner_id=%s; the form will show the placeholder.",
                    res_field,
                    partner_id,
                    exc_info=True,
                )
                continue
            await self._store_image(session, filestore_dir, partner_id, res_field, resized)

    async def _store_image(
        self,
        session: AsyncSession,
        filestore_dir: str,
        partner_id: int,
        res_field: str,
        data: bytes,
    ) -> None:
        checksum = hashlib.sha1(data).hexdigest()
        store_fname = f"{checksum[:2]}/{checksum}"
        await asyncio.to_thread(self._write_filestore_blob, filestore_dir, store_fname, data)
        await self._upsert_image_attachment(
            session,
            partner_id=partner_id,
            res_field=res_field,
            store_fname=store_fname,
            checksum=checksum,
            mimetype=self._guess_image_mimetype(data),
            file_size=len(data),
        )

    @staticmethod
    def _resize_image(data: bytes, size: int) -> bytes:
        """Fit the image inside size x size, like Odoo's image_process.

        Images already small enough are kept byte-for-byte, as Odoo does.
        """
        from PIL import Image, ImageOps

        with Image.open(BytesIO(data)) as image:
            image_format = image.format or "JPEG"
            if max(image.size) <= size:
                return data
            image = ImageOps.exif_transpose(image)
            image.thumbnail((size, size), Image.Resampling.LANCZOS)
            if image_format == "JPEG" and image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            output = BytesIO()
            save_options = {"quality": 95} if image_format == "JPEG" else {"optimize": True}
            image.save(output, format=image_format, **save_options)
            return output.getvalue()

    @staticmethod
    def _write_filestore_blob(filestore_dir: str, store_fname: str, data: bytes) -> None:
        path = Path(filestore_dir) / store_fname
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f"{path.name}.tmp")
        tmp_path.write_bytes(data)
        tmp_path.replace(path)

    @staticmethod
    def _guess_image_mimetype(data: bytes) -> str:
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            return "image/webp"
        if data.lstrip().startswith((b"<svg", b"<?xml")):
            return "image/svg+xml"
        return "application/octet-stream"

    async def _upsert_image_attachment(
        self,
        session: AsyncSession,
        *,
        partner_id: int,
        store_fname: str,
        checksum: str,
        mimetype: str,
        file_size: int,
        res_field: str = IMAGE_COLUMN,
    ) -> None:
        result = await session.execute(
            text(
                """
                SELECT id
                FROM ir_attachment
                WHERE res_model = 'res.partner'
                  AND res_field = :res_field
                  AND res_id = :partner_id
                LIMIT 1
                """
            ),
            {"res_field": res_field, "partner_id": partner_id},
        )
        existing = result.mappings().first()

        if existing:
            await session.execute(
                text(
                    """
                    UPDATE ir_attachment
                    SET store_fname = :store_fname,
                        checksum = :checksum,
                        mimetype = :mimetype,
                        file_size = :file_size,
                        db_datas = NULL,
                        write_date = NOW()
                    WHERE id = :id
                    """
                ),
                {
                    "id": existing["id"],
                    "store_fname": store_fname,
                    "checksum": checksum,
                    "mimetype": mimetype,
                    "file_size": file_size,
                },
            )
        else:
            await session.execute(
                text(
                    """
                    INSERT INTO ir_attachment (
                        name, res_model, res_field, res_id, type,
                        store_fname, checksum, mimetype, file_size,
                        public, create_date, write_date
                    ) VALUES (
                        :res_field, 'res.partner', :res_field, :partner_id, 'binary',
                        :store_fname, :checksum, :mimetype, :file_size,
                        FALSE, NOW(), NOW()
                    )
                    """
                ),
                {
                    "res_field": res_field,
                    "partner_id": partner_id,
                    "store_fname": store_fname,
                    "checksum": checksum,
                    "mimetype": mimetype,
                    "file_size": file_size,
                },
            )

    async def upsert_reg_id(
        self,
        session: AsyncSession,
        partner_id: int,
        id_update: IdUpdate,
    ) -> None:
        id_type_id = await self.get_id_type_id(session, id_update.id_type)
        if not id_type_id:
            return

        existing_id = await self.find_existing_reg_id(
            session=session,
            partner_id=partner_id,
            id_type_id=id_type_id,
            value=id_update.value,
        )

        values = self.build_reg_id_values(
            partner_id=partner_id,
            id_type_id=id_type_id,
            id_update=id_update,
        )

        if existing_id:
            values["id"] = existing_id
            await self.update_reg_id(session, values)
            _logger.info(
                "Updated registrant ID from Fayda partner_id=%s id_type=%s value=%s "
                "status=%s",
                partner_id,
                id_update.id_type,
                id_update.value,
                id_update.status,
            )
        else:
            await self.insert_reg_id(session, values)
            _logger.info(
                "Inserted registrant ID from Fayda partner_id=%s id_type=%s value=%s "
                "status=%s",
                partner_id,
                id_update.id_type,
                id_update.value,
                id_update.status,
            )

    async def get_id_type_id(self, session: AsyncSession, id_type: str) -> int | None:
        if id_type in self._id_type_ids:
            return self._id_type_ids[id_type]
        result = await session.execute(
            text(
                """
                SELECT id
                FROM g2p_id_type
                WHERE name = :name
                LIMIT 1
                """
            ),
            {"name": id_type},
        )
        row = result.mappings().first()
        if not row:
            return None
        # ID types are reference data: cache found ones, keep re-checking missing ones.
        self._id_type_ids[id_type] = row["id"]
        return row["id"]

    async def find_existing_reg_id(
        self,
        session: AsyncSession,
        partner_id: int,
        id_type_id: int,
        value: str,
    ) -> int | None:
        exact = await session.execute(
            text(
                """
                SELECT id
                FROM g2p_reg_id
                WHERE partner_id = :partner_id
                  AND id_type = :id_type_id
                  AND value = :value
                ORDER BY id ASC
                LIMIT 1
                """
            ),
            {
                "partner_id": partner_id,
                "id_type_id": id_type_id,
                "value": value,
            },
        )
        exact_row = exact.mappings().first()
        if exact_row:
            return exact_row["id"]

        fallback = await session.execute(
            text(
                """
                SELECT id
                FROM g2p_reg_id
                WHERE partner_id = :partner_id
                  AND id_type = :id_type_id
                ORDER BY id ASC
                LIMIT 1
                """
            ),
            {
                "partner_id": partner_id,
                "id_type_id": id_type_id,
            },
        )
        fallback_row = fallback.mappings().first()
        return fallback_row["id"] if fallback_row else None

    def build_reg_id_values(
        self,
        partner_id: int,
        id_type_id: int,
        id_update: IdUpdate,
    ) -> dict[str, Any]:
        values = {
            "partner_id": partner_id,
            "id_type_id": id_type_id,
            "value": id_update.value,
            "status": id_update.status,
            "description": id_update.description,
            "expiry_date": self.prepare_date_value(id_update.expiry_date),
            "fayda_processed": fayda_processed_value(id_update),
            "fayda_response_status": fayda_response_status_value(id_update),
        }
        return values

    @staticmethod
    def prepare_date_value(value: Any) -> Any:
        if isinstance(value, str) and value:
            return date.fromisoformat(value)
        return value

    async def update_reg_id(self, session: AsyncSession, values: dict[str, Any]) -> None:
        set_fields = [
            "value = :value",
            "status = :status",
            "description = :description",
            "expiry_date = :expiry_date",
            "fayda_processed = :fayda_processed",
            "fayda_response_status = :fayda_response_status",
            "write_date = NOW()",
        ]

        await session.execute(
            text(
                f"""
                UPDATE g2p_reg_id
                SET {", ".join(set_fields)}
                WHERE id = :id
                """
            ),
            values,
        )

    async def insert_reg_id(self, session: AsyncSession, values: dict[str, Any]) -> None:
        columns = [
            "partner_id",
            "id_type",
            "value",
            "status",
            "description",
            "expiry_date",
            "fayda_processed",
            "fayda_response_status",
            "create_date",
            "write_date",
        ]
        params = [
            ":partner_id",
            ":id_type_id",
            ":value",
            ":status",
            ":description",
            ":expiry_date",
            ":fayda_processed",
            ":fayda_response_status",
            "NOW()",
            "NOW()",
        ]

        await session.execute(
            text(
                f"""
                INSERT INTO g2p_reg_id ({", ".join(columns)})
                VALUES ({", ".join(params)})
                """
            ),
            values,
        )
