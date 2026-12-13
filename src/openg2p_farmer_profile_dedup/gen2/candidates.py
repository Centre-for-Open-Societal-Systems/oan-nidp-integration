"""Finds Gen 2 farmers the registry could not verify, pending or approved.

On arrival the registry asks NIDP itself (farmer extension, nidp_lookup.py). A
farmer it could not verify keeps fayda_validated not true; this service retries
those. BAD_FORMAT is final while the ID keeps that shape; once the ID asked first
(FAN, else FIN, else RID) is 12, 16 or 29 digits it is retried. The registry also
resets the status when an ID changes (fayda_response ID_CHANGED) and asks NIDP
again itself; such a farmer is a candidate here too, in case it cannot.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .mapping import ID_COLUMNS, compact

PENDING = "pending"  # FINAL intake waiting for approval; reference = submission_id
REGISTERED = "registered"  # approved farmer; reference = internal_record_id

ID_TYPES = {"foundational_id": "FAN", "fin": "FIN", "rid": "RID"}


@dataclass(frozen=True)
class Candidate:
    kind: str
    reference: str
    internal_record_id: str
    id_column: str  # where the checked ID was read: foundational_id, fin or rid
    id_value: str
    language: str = ""

    @property
    def well_formed(self) -> bool:
        return self.id_value.isdigit() and len(self.id_value) in ID_COLUMNS

    @property
    def id_type(self) -> str | None:
        """FAN, FIN or RID by the ID's shape; None when it is not a Fayda ID."""
        return ID_TYPES[ID_COLUMNS[len(self.id_value)]] if self.well_formed else None


@dataclass(frozen=True)
class Holder:
    """A farmer, registered or pending, that has a Fayda ID."""

    id_value: str
    kind: str
    reference: str


def checked_id(row) -> tuple[str, str]:
    """(column, value) to ask NIDP with: the FAN first, then the FIN, then the RID."""
    for column in ("foundational_id", "fin", "rid"):
        value = compact(row[column])
        if value:
            return column, value
    return "", ""


_NOT_VERIFIED = r"""
       f.fayda_validated IS NOT TRUE
   AND (COALESCE(f.fayda_response, '') <> 'BAD_FORMAT'
        OR COALESCE(NULLIF(regexp_replace(COALESCE(f.foundational_id, ''), '\s', '', 'g'), ''),
                    NULLIF(regexp_replace(COALESCE(f.fin, ''), '\s', '', 'g'), ''),
                    NULLIF(regexp_replace(COALESCE(f.rid, ''), '\s', '', 'g'), ''))
           ~ '^([0-9]{12}|[0-9]{16}|[0-9]{29})$')
   AND (BTRIM(COALESCE(f.foundational_id, '')) <> ''
        OR BTRIM(COALESCE(f.fin, '')) <> ''
        OR BTRIM(COALESCE(f.rid, '')) <> '')
"""

CANDIDATES_SQL = {
    PENDING: f"""
        SELECT s.submission_id::text AS reference, f.internal_record_id::text AS internal_record_id,
               f.foundational_id, f.fin, f.rid, f.language_spoken
          FROM g2p_intake_form_submissions s
          JOIN g2p_intake_form_farmers f ON f.submission_id::text = s.submission_id::text
         WHERE s.draft_status = 'FINAL'
           AND s.approval_status = 'PENDING'
           AND s.register_id = :register_id
           AND {_NOT_VERIFIED}
           AND s.submission_id::text > :after
         ORDER BY 1
         LIMIT :limit
    """,
    REGISTERED: f"""
        SELECT f.internal_record_id::text AS reference, f.internal_record_id::text AS internal_record_id,
               f.foundational_id, f.fin, f.rid, f.language_spoken
          FROM g2p_register_farmers f
         WHERE COALESCE(f.record_status, '') <> 'ARCHIVED'
           AND {_NOT_VERIFIED}
           AND f.internal_record_id::text > :after
         ORDER BY 1
         LIMIT :limit
    """,
}

# As the registry's form_integrity.check_fayda_id_unique and nidp_lookup.HOLDER_SQL.
HOLDERS_SQL = """
    SELECT REPLACE(f.foundational_id, ' ', '') AS id_value,
           'registered' AS kind,
           f.internal_record_id::text AS reference
      FROM g2p_register_farmers f
     WHERE REPLACE(f.foundational_id, ' ', '') = ANY(:values)
       AND COALESCE(f.record_status, '') <> 'ARCHIVED'
    UNION ALL
    SELECT REPLACE(f.foundational_id, ' ', ''),
           'pending',
           s.submission_id::text
      FROM g2p_intake_form_farmers f
      JOIN g2p_intake_form_submissions s ON s.submission_id::text = f.submission_id::text
     WHERE REPLACE(f.foundational_id, ' ', '') = ANY(:values)
       AND s.draft_status = 'FINAL'
       AND s.approval_status = 'PENDING'
"""


class CandidateRepository:
    async def fetch(
        self, session: AsyncSession, register_id: str, kind: str, limit: int, after: str = ""
    ) -> list[Candidate]:
        """One page of `kind`, in reference order, after the reference `after`."""
        params = {"limit": limit, "after": after}
        if kind == PENDING:
            params["register_id"] = register_id
        result = await session.execute(text(CANDIDATES_SQL[kind]), params)
        candidates = []
        for row in result.mappings().all():
            column, value = checked_id(row)
            candidates.append(Candidate(
                kind=kind,
                reference=row["reference"],
                internal_record_id=row["internal_record_id"],
                id_column=column,
                id_value=value,
                language=row["language_spoken"] or "",
            ))
        return candidates

    async def fetch_holders(self, session: AsyncSession, values: list[str]) -> list[Holder]:
        if not values:
            return []
        result = await session.execute(text(HOLDERS_SQL), {"values": values})
        return [Holder(**row) for row in result.mappings().all()]
