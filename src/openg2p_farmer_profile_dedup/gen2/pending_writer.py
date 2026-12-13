"""Writes a Fayda result into a pending intake, directly in the registry database.

One transaction: the submission is locked and must still be FINAL and PENDING,
the farmer must still have the ID that was checked, and a FAN another farmer
already holds is refused. The photo is not written here: it has to go through
the registry's document store, which this service cannot reach.
"""

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .candidates import Candidate, checked_id

TABLE = "g2p_intake_form_farmers"

# Every column read_entry and the service may set. Anything else is refused.
WRITABLE = frozenset({
    "first_name", "middle_name", "last_name",
    "first_name_amharic", "father_name_amharic", "grandfather_name_amharic",
    "first_name_local", "middle_name_local", "last_name_local", "local_name_from_fayda",
    "gender", "birth_date",
    "foundational_id", "fin", "has_national_id",
    "fayda_validated", "fayda_response",
    "foundational_id_status", "foundational_id_description", "foundational_id_expiry_date",
    "fin_status", "fin_description", "rid_status", "rid_description",
    "enrichment_status", "enrichment_remark",
})
# Worked out from the typed birth date; the registry clears them when Fayda gives one.
CLEARED_WITH_BIRTH_DATE = ("birth_date_ec", "estimated_age")

LOCK_SUBMISSION_SQL = """
    SELECT draft_status, approval_status
      FROM g2p_intake_form_submissions
     WHERE submission_id::text = :submission_id
       FOR UPDATE
"""
LOCK_FARMER_SQL = f"""
    SELECT foundational_id, fin, rid
      FROM {TABLE}
     WHERE submission_id::text = :submission_id AND internal_record_id::text = :internal_record_id
       FOR UPDATE
"""
OTHER_HOLDER_SQL = """
    SELECT 'registered:' || f.internal_record_id::text
      FROM g2p_register_farmers f
     WHERE REPLACE(f.foundational_id, ' ', '') = :value
       AND COALESCE(f.record_status, '') <> 'ARCHIVED'
    UNION ALL
    SELECT 'pending:' || s.submission_id::text
      FROM g2p_intake_form_farmers f
      JOIN g2p_intake_form_submissions s ON s.submission_id::text = f.submission_id::text
     WHERE REPLACE(f.foundational_id, ' ', '') = :value
       AND s.draft_status = 'FINAL' AND s.approval_status = 'PENDING'
       AND s.submission_id::text <> :submission_id
     LIMIT 1
"""
COLUMNS_SQL = """
    SELECT column_name FROM information_schema.columns
     WHERE table_schema = current_schema() AND table_name = :table
"""


class PendingWriteRefused(Exception):
    """This farmer cannot take the result now; it is retried later."""


class PendingWriter:
    def __init__(self):
        self._columns: set[str] | None = None

    async def _table_columns(self, session: AsyncSession) -> set[str]:
        if self._columns is None:
            result = await session.execute(text(COLUMNS_SQL), {"table": TABLE})
            self._columns = set(result.scalars().all())
        return self._columns

    async def write(self, session: AsyncSession, candidate: Candidate, values: dict[str, Any]) -> None:
        """Call inside a transaction; the caller commits."""
        unknown = set(values) - WRITABLE
        if unknown:
            raise ValueError(f"not writable: {', '.join(sorted(unknown))}")
        columns = await self._table_columns(session)
        missing = set(values) - columns
        if missing:
            # The registry database is older than the fields this service writes.
            raise PendingWriteRefused(f"{TABLE} has no column {', '.join(sorted(missing))}")

        params = {"submission_id": candidate.reference,
                  "internal_record_id": candidate.internal_record_id}
        submission = (await session.execute(text(LOCK_SUBMISSION_SQL), params)).first()
        if submission is None or (submission.draft_status, submission.approval_status) != (
                "FINAL", "PENDING"):
            raise PendingWriteRefused("the intake is no longer pending")
        farmer = (await session.execute(text(LOCK_FARMER_SQL), params)).mappings().first()
        if farmer is None:
            raise PendingWriteRefused("the farmer is no longer on the intake")
        if checked_id(farmer) != (candidate.id_column, candidate.id_value):
            raise PendingWriteRefused("the farmer's ID changed since it was checked")

        fan = values.get("foundational_id")
        if fan:
            holder = (await session.execute(
                text(OTHER_HOLDER_SQL), {"value": fan, "submission_id": candidate.reference}
            )).scalar()
            if holder and holder != f"registered:{candidate.internal_record_id}":
                raise PendingWriteRefused(f"FAN already held by {holder}")

        assignments = {column: f":v_{column}" for column in sorted(values)}
        if "birth_date" in values:
            assignments.update({c: "NULL" for c in CLEARED_WITH_BIRTH_DATE if c in columns})
        # Column names come from WRITABLE and the table itself, never from input.
        sets = ", ".join(f"{column} = {value}" for column, value in assignments.items())
        await session.execute(
            text(f"UPDATE {TABLE} SET {sets} WHERE submission_id::text = :submission_id "
                 "AND internal_record_id::text = :internal_record_id"),
            {**params, **{f"v_{column}": value for column, value in values.items()}},
        )
