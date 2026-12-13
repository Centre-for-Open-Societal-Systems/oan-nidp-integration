"""One-time backfill: copy past NIDP attempts from the service log onto g2p_reg_id.

Before this service wrote g2p_reg_id.fayda_response_status, the only record of
which IDs were already sent to NIDP was the service log (farmer_dedup_item). Such
rows look exactly like never-tried pending records in the farmer DB (status
'valid', no description), so without this backfill they would all be resent in
the first sweep after deploying the retry queue.

For each reg_id with a written attempt in the log (update_status = 'updated'),
the latest attempt's result is copied to g2p_reg_id.fayda_response_status and
fayda_processed, only when:
  - the row still exists,
  - fayda_response_status is still empty (never overwrite newer results),
  - the farmer has no photo (finished farmers are never fetched anyway).

write_date is left alone: the old service already set it to NOW() on each
attempt it really wrote, so it is the last-attempt time the retry wait uses.

Report-only unless apply=True. Each batch is committed on its own.

Usage (from the service directory so .env is read, or inside the container):

    python -m openg2p_farmer_profile_dedup.backfill            # report only
    python -m openg2p_farmer_profile_dedup.backfill --apply    # write
"""

import argparse
import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import text

from .engine import dispose_engines, get_service_session, get_session
from .repositories.farmer_update_repository import NO_STATUS, FarmerUpdateRepository
from .repositories.log_repository import WRITTEN_UPDATE_STATUS

_logger = logging.getLogger(__name__)

TO_UPDATE = "to_update"
OUTCOMES = (TO_UPDATE, "already_marked", "has_photo", "missing_row")

_LOG_ATTEMPTS_QUERY = text(
    """
    SELECT DISTINCT ON (reg_id)
        reg_id,
        fayda_response_status,
        fayda_processed
    FROM farmer_dedup_item
    WHERE update_status = :written
      AND reg_id IS NOT NULL
      AND reg_id > :after_reg_id
    ORDER BY reg_id ASC, created_at DESC, id DESC
    LIMIT :limit
    """
)

_CLASSIFY_QUERY = text(
    """
    SELECT
        v.reg_id,
        CASE
            WHEN gid.id IS NULL THEN 'missing_row'
            WHEN gid.fayda_response_status IS NOT NULL THEN 'already_marked'
            WHEN EXISTS (
                SELECT 1
                FROM ir_attachment att
                WHERE att.res_model = 'res.partner'
                  AND att.res_field = 'image_1920'
                  AND att.res_id = gid.partner_id
            ) THEN 'has_photo'
            ELSE 'to_update'
        END AS outcome
    FROM unnest(CAST(:reg_ids AS INTEGER[])) AS v(reg_id)
    LEFT JOIN g2p_reg_id gid
        ON gid.id = v.reg_id
    """
)

_UPDATE_QUERY = text(
    """
    UPDATE g2p_reg_id gid
    SET fayda_response_status = v.response_status,
        fayda_processed = v.processed
    FROM unnest(
        CAST(:reg_ids AS INTEGER[]),
        CAST(:response_statuses AS TEXT[]),
        CAST(:processed AS TEXT[])
    ) AS v(reg_id, response_status, processed)
    WHERE gid.id = v.reg_id
      AND gid.fayda_response_status IS NULL
    """
)


@dataclass
class BackfillReport:
    applied: bool
    scanned: int = 0
    outcomes: Counter = field(default_factory=Counter)
    statuses_to_update: Counter = field(default_factory=Counter)
    updated: int = 0
    sample_reg_ids: list[int] = field(default_factory=list)

    def lines(self) -> list[str]:
        mode = "APPLIED" if self.applied else "REPORT ONLY (nothing written; pass --apply to write)"
        lines = [
            f"Backfill of g2p_reg_id NIDP attempts: {mode}",
            f"  reg_ids with a written attempt in the service log: {self.scanned}",
        ]
        labels = {
            TO_UPDATE: "to mark as tried",
            "already_marked": "already have fayda_response_status (left alone)",
            "has_photo": "farmer already has a photo (left alone)",
            "missing_row": "row no longer exists (left alone)",
        }
        for outcome in OUTCOMES:
            lines.append(f"  {labels[outcome]}: {self.outcomes.get(outcome, 0)}")
        if self.statuses_to_update:
            breakdown = ", ".join(
                f"{status}={count}" for status, count in self.statuses_to_update.most_common()
            )
            lines.append(f"  by last NIDP response: {breakdown}")
        if self.applied:
            lines.append(f"  rows updated: {self.updated}")
        if self.sample_reg_ids:
            lines.append(f"  sample reg_ids: {self.sample_reg_ids}")
        return lines


def _processed_value(value) -> str:
    return "true" if value else "false"


async def backfill_reg_id_attempts(
    *, apply: bool = False, batch_size: int = 1000, sample_size: int = 10
) -> BackfillReport:
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")

    async with get_session() as session:
        missing = await FarmerUpdateRepository().get_missing_reg_id_columns(session)
    if missing:
        raise RuntimeError(
            f"g2p_reg_id is missing column(s) {', '.join(missing)}; install/upgrade g2p_ati first."
        )

    report = BackfillReport(applied=apply)
    after_reg_id = 0
    while True:
        async with get_service_session() as service_session:
            result = await service_session.execute(
                _LOG_ATTEMPTS_QUERY,
                {"written": WRITTEN_UPDATE_STATUS, "after_reg_id": after_reg_id, "limit": batch_size},
            )
            attempts = [dict(row) for row in result.mappings().all()]
        if not attempts:
            break
        after_reg_id = attempts[-1]["reg_id"]
        report.scanned += len(attempts)

        async with get_session() as session:
            result = await session.execute(
                _CLASSIFY_QUERY, {"reg_ids": [a["reg_id"] for a in attempts]}
            )
            outcome_by_reg_id = {row["reg_id"]: row["outcome"] for row in result.mappings().all()}
            to_update = [a for a in attempts if outcome_by_reg_id.get(a["reg_id"]) == TO_UPDATE]

            report.outcomes.update(outcome_by_reg_id.values())
            report.statuses_to_update.update(
                a["fayda_response_status"] or NO_STATUS for a in to_update
            )
            room = sample_size - len(report.sample_reg_ids)
            report.sample_reg_ids.extend(a["reg_id"] for a in to_update[: max(room, 0)])

            if apply and to_update:
                result = await session.execute(
                    _UPDATE_QUERY,
                    {
                        "reg_ids": [a["reg_id"] for a in to_update],
                        "response_statuses": [
                            a["fayda_response_status"] or NO_STATUS for a in to_update
                        ],
                        "processed": [_processed_value(a["fayda_processed"]) for a in to_update],
                    },
                )
                await session.commit()
                report.updated += result.rowcount or 0

        _logger.info(
            "Backfill batch up to reg_id %s: scanned=%s to_update=%s",
            after_reg_id,
            len(attempts),
            len(to_update),
        )

        if len(attempts) < batch_size:
            break

    return report


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Mark IDs already sent to NIDP (per the service log) as tried on g2p_reg_id."
    )
    parser.add_argument("--apply", action="store_true", help="write changes (default: report only)")
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--sample", type=int, default=10, help="how many reg_ids to list")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        report = await backfill_reg_id_attempts(
            apply=args.apply, batch_size=args.batch_size, sample_size=args.sample
        )
    finally:
        await dispose_engines()
    print("\n".join(report.lines()))


if __name__ == "__main__":
    asyncio.run(main())
