"""One-time repair: add the missing photo thumbnails for farmers this service updated.

Before the thumbnail fix, the service saved only image_1920. The farmer form in
Odoo shows image_128, so those farmers show the grey placeholder even though
their photo is saved. This command reads each saved image_1920 file from the
Odoo filestore and adds the missing image_1024/512/256/128 copies, exactly as
the service now does for new photos (same files, same ir_attachment rows).

Nothing in Odoo is changed or run: no res_partner rows are written, only the
missing thumbnail files and their ir_attachment rows are added. Farmers that
already have all thumbnails are skipped, so it is safe to run again.

Report-only unless --apply. Each batch is committed on its own, so it can be
stopped at any time and run again.

Built to stay out of the way: one connection, one photo at a time, small batches,
lowest CPU priority, and a rest after each batch as long as the batch took (at
least --pause seconds), so it slows down by itself when the DB or storage is busy.

Usage (inside the dedup container, which has the DB settings and the filestore mount):

    python -m openg2p_farmer_profile_dedup.thumbnail_backfill                     # report only
    python -m openg2p_farmer_profile_dedup.thumbnail_backfill --apply --partner-ids 1425492
    python -m openg2p_farmer_profile_dedup.thumbnail_backfill --apply             # everyone
    python -m openg2p_farmer_profile_dedup.thumbnail_backfill --apply --pause 10  # gentler
    python -m openg2p_farmer_profile_dedup.thumbnail_backfill --apply --pause 0   # no rests
"""

import argparse
import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic

from sqlalchemy import bindparam, text

from .config import get_settings
from .engine import dispose_engines, get_session
from .repositories.farmer_update_repository import THUMBNAIL_SIZES, FarmerUpdateRepository

_logger = logging.getLogger(__name__)

DEFAULT_BATCH_SIZE = 50
DEFAULT_PAUSE_SECONDS = 2.0

THUMBNAIL_FIELDS = [name for name, _size in THUMBNAIL_SIZES]

# Farmers with a saved photo but at least one missing thumbnail, in partner order.
_TODO_QUERY = text(
    """
    SELECT a.res_id AS partner_id,
           a.store_fname,
           ARRAY(
               SELECT b.res_field
               FROM ir_attachment b
               WHERE b.res_model = 'res.partner'
                 AND b.res_id = a.res_id
                 AND b.res_field IN :thumbnail_fields
           ) AS existing
    FROM ir_attachment a
    WHERE a.res_model = 'res.partner'
      AND a.res_field = 'image_1920'
      AND a.res_id > :after_partner_id
      AND a.store_fname IS NOT NULL
      AND (CAST(:partner_ids AS integer[]) IS NULL OR a.res_id = ANY(CAST(:partner_ids AS integer[])))
      AND (
          SELECT COUNT(*)
          FROM ir_attachment b
          WHERE b.res_model = 'res.partner'
            AND b.res_id = a.res_id
            AND b.res_field IN :thumbnail_fields
      ) < :thumbnail_count
    ORDER BY a.res_id
    LIMIT :limit
    """
).bindparams(bindparam("thumbnail_fields", expanding=True))


@dataclass
class ThumbnailReport:
    applied: bool
    farmers_found: int = 0
    farmers_fixed: int = 0
    thumbnails_written: int = 0
    photo_file_missing: int = 0
    failed: int = 0
    sample_partner_ids: list[int] = field(default_factory=list)
    missing_file_partner_ids: list[int] = field(default_factory=list)

    def lines(self) -> list[str]:
        mode = "APPLIED" if self.applied else "REPORT ONLY (nothing written; add --apply to write)"
        return [
            f"Thumbnail repair: {mode}",
            f"  farmers with a photo but missing thumbnails: {self.farmers_found}",
            f"  farmers {'fixed' if self.applied else 'that would be fixed'}: {self.farmers_fixed}",
            f"  thumbnails {'written' if self.applied else 'to write'}: {self.thumbnails_written}",
            f"  photo file missing on disk (skipped): {self.photo_file_missing}"
            + (f"  e.g. {self.missing_file_partner_ids}" if self.missing_file_partner_ids else ""),
            f"  failed: {self.failed}",
            f"  sample partner ids: {self.sample_partner_ids}",
        ]


async def backfill_thumbnails(
    *,
    apply: bool = False,
    partner_ids: list[int] | None = None,
    limit: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    sample_size: int = 10,
) -> ThumbnailReport:
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")
    if pause_seconds < 0:
        raise ValueError("pause_seconds must not be negative")

    filestore_dir = get_settings().odoo_filestore_dir
    if not filestore_dir:
        raise RuntimeError("FARMER_DEDUP_ODOO_FILESTORE_DIR is not set; cannot read or write photos.")

    repository = FarmerUpdateRepository()
    report = ThumbnailReport(applied=apply)
    after_partner_id = 0
    last_batch_seconds: float | None = None

    while True:
        room = batch_size if limit is None else min(batch_size, limit - report.farmers_found)
        if room <= 0:
            break

        # Rest before the next batch, with no session open. 0 turns resting off.
        if pause_seconds and last_batch_seconds is not None:
            await asyncio.sleep(max(pause_seconds, last_batch_seconds))
        batch_started = monotonic()

        async with get_session() as session:
            result = await session.execute(
                _TODO_QUERY,
                {
                    "thumbnail_fields": THUMBNAIL_FIELDS,
                    "thumbnail_count": len(THUMBNAIL_FIELDS),
                    "after_partner_id": after_partner_id,
                    "partner_ids": partner_ids or None,
                    "limit": room,
                },
            )
            rows = [dict(row) for row in result.mappings().all()]
            if not rows:
                break
            after_partner_id = rows[-1]["partner_id"]
            report.farmers_found += len(rows)

            for row in rows:
                partner_id = row["partner_id"]
                path = Path(filestore_dir) / row["store_fname"]
                try:
                    photo = await asyncio.to_thread(path.read_bytes)
                except FileNotFoundError:
                    report.photo_file_missing += 1
                    if len(report.missing_file_partner_ids) < sample_size:
                        report.missing_file_partner_ids.append(partner_id)
                    continue

                existing = set(row["existing"] or [])
                try:
                    written = 0
                    for res_field, size in THUMBNAIL_SIZES:
                        if res_field in existing:
                            continue
                        resized = await asyncio.to_thread(repository._resize_image, photo, size)
                        if apply:
                            await repository._store_image(
                                session, filestore_dir, partner_id, res_field, resized
                            )
                        written += 1
                except Exception:
                    report.failed += 1
                    _logger.warning("Could not make thumbnails for partner_id=%s", partner_id, exc_info=True)
                    continue

                report.farmers_fixed += 1
                report.thumbnails_written += written
                if len(report.sample_partner_ids) < sample_size:
                    report.sample_partner_ids.append(partner_id)

            if apply:
                await session.commit()

        last_batch_seconds = monotonic() - batch_started
        _logger.info(
            "Thumbnail batch up to partner_id %s in %.1fs: found=%s fixed=%s missing_file=%s failed=%s",
            after_partner_id,
            last_batch_seconds,
            report.farmers_found,
            report.farmers_fixed,
            report.photo_file_missing,
            report.failed,
        )
        if len(rows) < room:
            break

    return report


def _parse_ids(value: str) -> list[int]:
    return [int(part) for part in value.replace(" ", "").split(",") if part]


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Add missing image_1024/512/256/128 thumbnails for farmers whose photo is saved."
    )
    parser.add_argument("--apply", action="store_true", help="write changes (default: report only)")
    parser.add_argument("--partner-ids", type=_parse_ids, help="comma-separated res.partner ids")
    parser.add_argument("--limit", type=int, help="stop after this many farmers")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="shortest rest between batches, in seconds (0: no rests; default: %(default)s)",
    )
    parser.add_argument("--sample", type=int, default=10, help="how many partner ids to list")
    args = parser.parse_args(argv)

    os.nice(19)  # lowest CPU priority: everything else goes first
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        report = await backfill_thumbnails(
            apply=args.apply,
            partner_ids=args.partner_ids,
            limit=args.limit,
            batch_size=args.batch_size,
            pause_seconds=args.pause,
            sample_size=args.sample,
        )
    finally:
        await dispose_engines()
    print("\n".join(report.lines()))


if __name__ == "__main__":
    asyncio.run(main())
