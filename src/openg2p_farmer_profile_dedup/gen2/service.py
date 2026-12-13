"""Retries the Gen 2 farmers the registry could not verify, and writes the results back.

Pending farmers are written directly in the registry database (pending_writer);
approved farmers get a change request through the partner API (partner_client),
approved by this service when FARMER_DEDUP_GEN2_AUTO_APPROVE is on (approver).
"""

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import text

from ..config import get_settings
from ..services.nidp_client import NidpClient
from ..utils.chunks import chunked
from .approver import ApprovalFailed
from .attempts import AttemptRepository, key_of
from .candidates import PENDING, REGISTERED, Candidate, CandidateRepository
from .mapping import BAD_FORMAT, VERIFIED, compact, read_entry
from .partner_client import RegistryRejected
from .pending_writer import PendingWriter, PendingWriteRefused
from .photo import PhotoError, prepare_photo

_logger = logging.getLogger(__name__)

PAGE_SIZE = 500

DUPLICATE = "duplicate"
BAD_FORMAT_VERDICT = "bad_format"
NO_ANSWER = "no_answer"
NIDP_ERROR = "nidp_error"
# NIDP gave nothing to write: only the service's own record changes.
NOT_WRITTEN_VERDICTS = {NO_ANSWER, NIDP_ERROR}


@dataclass
class Outcome:
    candidate: Candidate
    verdict: str
    values: dict[str, Any] = field(default_factory=dict)
    photo: str = ""
    detail: str = ""
    written: bool = False
    photo_owed: bool = False  # verified pending farmer: the photo still has to reach the registry
    change_request_id: str = ""
    approved: bool = False
    error: str = ""


def enrichment(verdict: str, detail: str) -> dict[str, str]:
    """enrichment_status / enrichment_remark, worded as the registry's enricher words them."""
    if verdict == VERIFIED:
        return {"enrichment_status": "COMPLETED", "enrichment_remark": "Fayda: verified"}
    if verdict == BAD_FORMAT_VERDICT:
        return {"enrichment_status": "FAILED",
                "enrichment_remark": "Fayda: not a 12, 16 or 29 digit ID"}
    remark = f"Fayda: {verdict}, to be retried" + (f" ({detail[:200]})" if detail else "")
    return {"enrichment_status": "FAILED", "enrichment_remark": remark}


class Gen2DedupService:
    def __init__(
        self,
        session_maker,
        repository=None,
        nidp_client=None,
        service_session_maker=None,
        attempts=None,
        partner_client=None,
        pending_writer=None,
        approver=None,
        today: date | None = None,
    ):
        self.settings = get_settings()
        self.session_maker = session_maker
        self.repository = repository or CandidateRepository()
        self.nidp_client = nidp_client or NidpClient()
        self.service_session_maker = service_session_maker
        self.attempts = attempts or AttemptRepository()
        self.partner_client = partner_client
        self.pending_writer = pending_writer or PendingWriter()
        self.approver = approver  # None: change requests wait for staff
        self.today = today
        self.exhausted = 0  # farmers skipped because they reached the maximum attempts
        # Which farmers to retry; the background worker leaves out REGISTERED
        # when the partner API is not configured.
        self.kinds: tuple[str, ...] = (PENDING, REGISTERED)

    # --- runs -----------------------------------------------------------------
    async def dry_run(self, limit: int) -> list[Outcome]:
        """Ask NIDP and show what would be written. Writes nothing anywhere."""
        candidates: list[Candidate] = []
        for kind in self.kinds:
            if len(candidates) >= limit:
                break
            async with self.session_maker() as session:
                await session.execute(text("SET TRANSACTION READ ONLY"))
                candidates += await self.repository.fetch(
                    session, self.settings.gen2_register_id, kind, limit - len(candidates))
        return await self._check(candidates)

    async def run(self, limit: int) -> list[Outcome]:
        """Retry up to `limit` due farmers and write the results.

        PartnerApiUnavailable and ApprovalUnavailable end the run: every other
        farmer would fail too. What was done before is recorded.
        """
        outcomes = await self._check(await self._due_candidates(limit))
        for outcome in outcomes:
            if outcome.verdict not in NOT_WRITTEN_VERDICTS:
                if outcome.candidate.kind == PENDING:
                    await self._write_pending(outcome)
                else:
                    await self._write_registered(outcome)
            async with self.service_session_maker() as session:
                await self.attempts.record(session, outcome)
                await session.commit()
        return outcomes

    async def _due_candidates(self, limit: int) -> list[Candidate]:
        due: list[Candidate] = []
        self.exhausted = 0
        for kind in self.kinds:
            after = ""
            while len(due) < limit:
                async with self.session_maker() as session:
                    await session.execute(text("SET TRANSACTION READ ONLY"))
                    page = await self.repository.fetch(
                        session, self.settings.gen2_register_id, kind, PAGE_SIZE, after)
                if not page:
                    break
                after = page[-1].reference
                async with self.service_session_maker() as session:
                    status = await self.attempts.due_status(session, page)
                self.exhausted += len(status.exhausted)
                due += [c for c in page if key_of(c) not in status.not_due]
        return due[:limit]

    # --- writing --------------------------------------------------------------
    async def _write_pending(self, outcome: Outcome) -> None:
        # The document store is out of reach: the photo is owed, not lost.
        outcome.photo_owed = bool(outcome.photo)
        try:
            async with self.session_maker() as session:
                async with session.begin():
                    await self.pending_writer.write(session, outcome.candidate, outcome.values)
            outcome.written = True
        except PendingWriteRefused as error:
            outcome.error = str(error)
            _logger.warning("Pending intake %s not written: %s", outcome.candidate.reference, error)

    async def _write_registered(self, outcome: Outcome) -> None:
        photo = None
        if outcome.photo:
            try:
                photo = prepare_photo(outcome.photo)
            except PhotoError as error:
                # A verified farmer always has a photo, so do not write half of it.
                outcome.error = f"photo: {error}"
                return
        try:
            outcome.change_request_id = await self.partner_client.send_change_request(
                candidate=outcome.candidate, verdict=outcome.verdict,
                values=outcome.values, photo=photo)
            outcome.written = True
        except RegistryRejected as error:
            outcome.error = str(error)
            _logger.warning("Registry refused the change for farmer %s: %s",
                            outcome.candidate.internal_record_id, error)
            return
        # One change request per section the values touch; none for a status-only result,
        # which the registry writes at once.
        change_requests = [i for i in outcome.change_request_id.split(",") if i]
        if self.approver is not None and change_requests:
            try:
                for change_request_id in change_requests:
                    await self.approver.approve(change_request_id)
                outcome.approved = True
            except ApprovalFailed as error:
                outcome.error = f"approval: {error}"
                _logger.warning("Change requests %s not all approved: %s",
                                outcome.change_request_id, error)

    # --- checking -------------------------------------------------------------
    async def _check(self, candidates: list[Candidate]) -> list[Outcome]:
        entries, errors = await self._ask(candidates)
        today = self.today or datetime.now(UTC).date()
        outcomes = [self._outcome(c, entries.get(c.id_value), errors, today) for c in candidates]
        await self._mark_duplicates(outcomes)
        for outcome in outcomes:
            if outcome.verdict not in NOT_WRITTEN_VERDICTS:
                outcome.values.update(enrichment(outcome.verdict, outcome.detail))
        return outcomes

    async def _ask(self, candidates: list[Candidate]) -> tuple[dict[str, dict], dict[str, str]]:
        """NIDP's entry per ID, and the error per ID it could not answer."""
        ids = sorted({c.id_value for c in candidates if c.well_formed})
        entries: dict[str, dict] = {}
        errors: dict[str, str] = {}
        for chunk in chunked(ids, self.settings.chunk_limit):
            result = await self.nidp_client.call_get_data_by_id(chunk)
            error = result.error or (result.response or {}).get("error")
            if error or not result.ok:
                errors.update(dict.fromkeys(chunk, str(error or "empty response")))
                continue
            for entry in (result.response or {}).get("response") or []:
                if isinstance(entry, dict) and compact(entry.get("id")) in chunk:
                    entries[compact(entry["id"])] = entry
        return entries, errors

    @staticmethod
    def _outcome(candidate: Candidate, entry: dict | None, errors: dict[str, str],
                 today: date) -> Outcome:
        if not candidate.well_formed:
            return Outcome(candidate, BAD_FORMAT_VERDICT,
                           {"fayda_validated": False, "fayda_response": BAD_FORMAT},
                           detail="not a 12, 16 or 29 digit ID")
        if candidate.id_value in errors:
            return Outcome(candidate, NIDP_ERROR, detail=errors[candidate.id_value])
        if entry is None:
            return Outcome(candidate, NO_ANSWER)
        reading = read_entry(entry, candidate.id_value, candidate.language, today)
        return Outcome(candidate, reading.verdict, reading.values, reading.photo, reading.detail)

    async def _mark_duplicates(self, outcomes: list[Outcome]) -> None:
        """A FAN may belong to one farmer only: refuse one another farmer holds,
        and one that two farmers of this batch resolve to."""
        holders: dict[str, set[tuple[str, str]]] = defaultdict(set)
        verified = [o for o in outcomes if o.verdict == VERIFIED]
        for outcome in verified:
            holders[outcome.values["foundational_id"]].add(
                (outcome.candidate.kind, outcome.candidate.reference))
        if not holders:
            return
        async with self.session_maker() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            for holder in await self.repository.fetch_holders(session, sorted(holders)):
                holders[holder.id_value].add((holder.kind, holder.reference))

        for outcome in verified:
            own = (outcome.candidate.kind, outcome.candidate.reference)
            others = holders[outcome.values["foundational_id"]] - {own}
            if others:
                outcome.verdict = DUPLICATE
                outcome.detail = "FAN already held by " + ", ".join(
                    f"{kind}:{ref}" for kind, ref in sorted(others))
                outcome.values = {"fayda_validated": False,
                                  "fayda_response": outcome.values["fayda_response"]}
                outcome.photo = ""


def summary(outcomes: list[Outcome]) -> dict[str, int]:
    return dict(Counter(f"{o.candidate.kind}/{o.verdict}" for o in outcomes))
