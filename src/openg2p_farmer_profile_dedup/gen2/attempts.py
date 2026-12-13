"""The service's own record of every retry, in the service database.

A farmer is retried after FARMER_DEDUP_GEN2_RETRY_WAIT_HOURS, at most
FARMER_DEDUP_GEN2_MAX_ATTEMPTS times for the same ID. A corrected ID is a new row,
so it is tried at once. Done for good: a verified result that was written (a
registered farmer's change request then waits for its approval) and a BAD_FORMAT
that was written.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from .candidates import Candidate

CREATE_SQL = """
    CREATE TABLE IF NOT EXISTS gen2_fayda_retry (
        record_kind VARCHAR(16) NOT NULL,
        reference VARCHAR(64) NOT NULL,
        id_value VARCHAR(255) NOT NULL,
        id_type VARCHAR(16),
        verdict VARCHAR(32) NOT NULL,
        description TEXT,
        columns_written TEXT,
        written BOOLEAN NOT NULL DEFAULT FALSE,
        photo_owed BOOLEAN NOT NULL DEFAULT FALSE,
        change_request_id TEXT,
        approved BOOLEAN NOT NULL DEFAULT FALSE,
        error TEXT,
        attempts INTEGER NOT NULL DEFAULT 1,
        first_attempted_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
        attempted_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
        PRIMARY KEY (record_kind, reference, id_value)
    )
"""

# One change request per section, comma separated: wider than one id. A no-op once TEXT.
WIDEN_SQL = "ALTER TABLE gen2_fayda_retry ALTER COLUMN change_request_id TYPE TEXT"

STATUS_SQL = """
    SELECT record_kind, reference, id_value,
           (written AND verdict IN ('verified', 'bad_format')) AS done,
           attempts >= :max_attempts AS exhausted,
           attempted_at > NOW() - make_interval(secs => :wait_seconds) AS waiting
      FROM gen2_fayda_retry
     WHERE reference = ANY(:references)
"""

RECORD_SQL = """
    INSERT INTO gen2_fayda_retry
        (record_kind, reference, id_value, id_type, verdict, description, columns_written,
         written, photo_owed, change_request_id, approved, error)
    VALUES
        (:record_kind, :reference, :id_value, :id_type, :verdict, :description, :columns_written,
         :written, :photo_owed, :change_request_id, :approved, :error)
    ON CONFLICT (record_kind, reference, id_value) DO UPDATE
       SET id_type = EXCLUDED.id_type,
           verdict = EXCLUDED.verdict,
           description = EXCLUDED.description,
           columns_written = EXCLUDED.columns_written,
           written = EXCLUDED.written,
           photo_owed = EXCLUDED.photo_owed,
           change_request_id = EXCLUDED.change_request_id,
           approved = EXCLUDED.approved,
           error = EXCLUDED.error,
           attempts = gen2_fayda_retry.attempts + 1,
           attempted_at = NOW()
"""


def key_of(candidate: Candidate) -> tuple[str, str, str]:
    return candidate.kind, candidate.reference, candidate.id_value[:255]


@dataclass
class DueStatus:
    not_due: set[tuple[str, str, str]]  # done, waiting or exhausted
    exhausted: set[tuple[str, str, str]]


class AttemptRepository:
    def __init__(self):
        self.settings = get_settings()

    async def migrate(self, session: AsyncSession) -> None:
        await session.execute(text(CREATE_SQL))
        await session.execute(text(WIDEN_SQL))

    async def due_status(self, session: AsyncSession, candidates: list[Candidate]) -> DueStatus:
        result = await session.execute(
            text(STATUS_SQL),
            {
                "references": sorted({c.reference for c in candidates}),
                "max_attempts": self.settings.gen2_max_attempts,
                "wait_seconds": self.settings.gen2_retry_wait_hours * 3600,
            },
        )
        status = DueStatus(set(), set())
        for row in result.mappings().all():
            key = (row["record_kind"], row["reference"], row["id_value"])
            if row["exhausted"] and not row["done"]:
                status.exhausted.add(key)
            if row["done"] or row["exhausted"] or row["waiting"]:
                status.not_due.add(key)
        return status

    async def record(self, session: AsyncSession, outcome) -> None:
        kind, reference, id_value = key_of(outcome.candidate)
        await session.execute(
            text(RECORD_SQL),
            {
                "record_kind": kind,
                "reference": reference,
                "id_value": id_value,
                "id_type": outcome.candidate.id_type,
                "verdict": outcome.verdict,
                "description": outcome.detail or None,
                "columns_written": " ".join(sorted(outcome.values)) if outcome.written else None,
                "written": outcome.written,
                "photo_owed": outcome.photo_owed,
                "change_request_id": outcome.change_request_id or None,
                "approved": outcome.approved,
                "error": outcome.error or None,
            },
        )
