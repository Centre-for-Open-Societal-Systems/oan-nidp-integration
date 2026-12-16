import asyncio
import logging
import os
from collections import defaultdict
from typing import Any

from ..config import get_settings
from ..engine import get_service_session, get_session
from ..repositories import DedupLogRepository, FarmerIdRepository, FarmerUpdateRepository
from ..repositories.farmer_id_repository import RETRY, UNTRIED
from ..repositories.farmer_update_repository import NO_RESPONSE_STATUS
from ..repositories.log_repository import DRY_RUN_UPDATE_STATUS, WRITTEN_UPDATE_STATUS
from ..schemas import DedupRunResponse, DedupStatusResponse, FarmerDedupUpdate, PendingId
from ..utils.chunks import chunked_by_partner
from .nidp_client import NidpClient
from .response_transformer import ResponseTransformer

_logger = logging.getLogger(__name__)


class NationalIdDedupService:
    """Orchestrates fetch, NIDP processing, transformation, and DB updates."""

    def __init__(self):
        self.settings = get_settings()
        self.farmer_id_repository = FarmerIdRepository()
        self.farmer_update_repository = FarmerUpdateRepository()
        self.log_repository = DedupLogRepository()
        self.nidp_client = NidpClient()
        self.response_transformer = ResponseTransformer()
        # Where each fetch pass continues from (last g2p_reg_id.id it returned).
        # Kept in memory: a restart simply starts again from the beginning.
        self.fetch_cursors = {UNTRIED: 0, RETRY: 0}
        self._reg_id_columns_checked = False

    async def _fetch_pending_ids(self, run_id: int, limit: int) -> list[PendingId]:
        """Never-tried IDs first; IDs due for a retry only fill the remaining room."""
        pending_ids: list[PendingId] = []
        async with get_session() as session:
            for fetch_pass in (UNTRIED, RETRY):
                room = limit - len(pending_ids)
                if room <= 0:
                    break
                after_reg_id = self.fetch_cursors[fetch_pass]
                rows = await self.farmer_id_repository.fetch_pending_ids(
                    session=session,
                    include_id_types=self.settings.include_id_type_list,
                    limit=room,
                    partner_unique_id_prefix=self.settings.partner_unique_id_prefix,
                    rerun_invalid_records=self.settings.rerun_invalid_records,
                    fetch_pass=fetch_pass,
                    after_reg_id=after_reg_id,
                    retry_after_hours=self.settings.retry_after_hours,
                    invalid_retry_after_hours=self.settings.invalid_retry_after_hours,
                )
                # A short page means this pass reached the end of the table: start
                # over from the beginning next run so nothing is skipped for good.
                self.fetch_cursors[fetch_pass] = (
                    rows[-1].reg_id if len(rows) == room and rows[-1].reg_id else 0
                )
                _logger.info(
                    "Farmer dedup run %s %s pass fetched %s IDs after reg_id %s.",
                    run_id,
                    fetch_pass,
                    len(rows),
                    after_reg_id,
                )
                pending_ids.extend(rows)
        return pending_ids

    async def run_once(
        self,
        limit: int | None = None,
        dry_run: bool | None = None,
    ) -> DedupRunResponse:
        effective_dry_run = self.settings.dry_run if dry_run is None else dry_run
        effective_limit = limit or self.settings.fetch_limit
        await self.check_ready(effective_dry_run)
        run_id = await self._create_log_run(
            dry_run=effective_dry_run,
            fetch_limit=effective_limit,
        )

        pending_ids = await self._fetch_pending_ids(run_id, effective_limit)
        _logger.info(
            "Farmer dedup run %s fetched %s pending IDs. dry_run=%s limit=%s "
            "id_types=%s unique_id_prefix=%s",
            run_id,
            len(pending_ids),
            effective_dry_run,
            effective_limit,
            self.settings.include_id_type_list,
            self.settings.partner_unique_id_prefix,
        )

        totals = {
            "sent_to_nidp": 0,
            "nidp_chunks": 0,
            "nidp_errors": 0,
            "processed": 0,
            "failed": 0,
            "transformed": 0,
            "updated": 0,
        }
        status = "dry_run_complete" if effective_dry_run else "db_update_complete"
        concurrency = max(1, self.settings.nidp_concurrency)
        semaphore = asyncio.Semaphore(concurrency)
        chunks = chunked_by_partner(pending_ids, self.settings.chunk_limit)
        _logger.info(
            "Farmer dedup run %s split %s IDs into %s chunks; sending up to %s at a time.",
            run_id,
            len(pending_ids),
            len(chunks),
            concurrency,
        )

        async def run_chunk(chunk_index: int, pending_chunk: list) -> None:
            async with semaphore:
                counts = await self._process_chunk(
                    run_id=run_id,
                    chunk_index=chunk_index,
                    pending_chunk=pending_chunk,
                    dry_run=effective_dry_run,
                )
            for key, value in counts.items():
                totals[key] += value

        try:
            async with asyncio.TaskGroup() as group:
                for chunk_index, pending_chunk in enumerate(chunks, start=1):
                    group.create_task(run_chunk(chunk_index, pending_chunk))
        except Exception as error:
            # TaskGroup wraps failures; report the first real error.
            if isinstance(error, ExceptionGroup):
                error = error.exceptions[0]
            status = "error"
            await self._finish_log_run(
                run_id=run_id,
                status=status,
                fetched=len(pending_ids),
                skipped=0,
                error_message=str(error),
                **totals,
            )
            raise error

        await self._finish_log_run(
            run_id=run_id,
            status=status,
            fetched=len(pending_ids),
            skipped=0,
            **totals,
        )

        return DedupRunResponse(
            run_id=run_id,
            fetched=len(pending_ids),
            dry_run=effective_dry_run,
            status=status,
            **totals,
        )

    async def _process_chunk(
        self,
        *,
        run_id: int,
        chunk_index: int,
        pending_chunk: list,
        dry_run: bool,
    ) -> dict[str, int]:
        """Send one chunk to NIDP, apply its updates and log it. Returns its counts."""
        # Several farmers can share one ID value: send each value once, then
        # give every farmer holding it its own update.
        pending_by_value: dict[str, list[PendingId]] = defaultdict(list)
        for pending_id in pending_chunk:
            pending_by_value[pending_id.value].append(pending_id)
        lookup_values = list(pending_by_value)
        counts = {
            "sent_to_nidp": len(lookup_values),
            "nidp_chunks": 1,
            "nidp_errors": 0,
            "processed": 0,
            "failed": 0,
            "transformed": 0,
            "updated": 0,
        }
        _logger.info(
            "Farmer dedup run %s sending chunk %s with %s IDs to NIDP.",
            run_id,
            chunk_index,
            len(lookup_values),
        )
        chunk_id = await self._create_log_chunk(
            run_id=run_id,
            chunk_index=chunk_index,
            requested_count=len(lookup_values),
        )

        result = await self.nidp_client.call_get_data_by_id(lookup_values)
        if not result.ok:
            counts["nidp_errors"] = 1
            await self._log_nidp_error_chunk(
                run_id=run_id,
                chunk_id=chunk_id,
                pending_chunk=pending_chunk,
                error_message=result.error,
            )
            return counts

        id_type_by_value = {
            value: pending_ids[0].id_type for value, pending_ids in pending_by_value.items()
        }
        response_updates = self.response_transformer.transform_get_data_by_id_response(
            result.response,
            id_type_by_value=id_type_by_value,
        )
        chunk_updates = self._assign_updates_to_farmers(response_updates, pending_by_value)
        self._log_transformed_updates(
            run_id=run_id,
            chunk_index=chunk_index,
            chunk_updates=chunk_updates,
        )
        counts["transformed"] = len(chunk_updates)
        counts["processed"] = sum(
            1 for update in chunk_updates if update.is_valid_complete_update
        )
        counts["failed"] = sum(
            1
            for update in chunk_updates
            if any(id_update.status == "invalid" for id_update in update.id_updates)
        )

        # IDs NIDP returned nothing usable for (missing from the response, or an
        # unknown status). They are marked as tried too, otherwise they would stay
        # "never tried" and be resent at the front of every run.
        answered_values = {update.requested_id for update in response_updates}
        unanswered_reg_ids = [
            pending_id.reg_id
            for pending_id in pending_chunk
            if pending_id.value not in answered_values and pending_id.reg_id
        ]
        if unanswered_reg_ids:
            _logger.info(
                "Farmer dedup run %s chunk %s: NIDP gave no usable answer for %s IDs.",
                run_id,
                chunk_index,
                len(unanswered_reg_ids),
            )

        if not dry_run and (chunk_updates or unanswered_reg_ids):
            async with get_session() as session:
                counts["updated"] = await self.farmer_update_repository.apply_updates(
                    session,
                    chunk_updates,
                )
                await self.farmer_update_repository.mark_reg_ids_attempted(
                    session,
                    unanswered_reg_ids,
                    response_status=NO_RESPONSE_STATUS,
                )
                await session.commit()
            _logger.info(
                "Farmer dedup run %s chunk %s applied %s transformed updates.",
                run_id,
                chunk_index,
                counts["updated"],
            )

        await self._log_successful_chunk(
            run_id=run_id,
            chunk_id=chunk_id,
            chunk_updates=chunk_updates,
            update_status=DRY_RUN_UPDATE_STATUS if dry_run else WRITTEN_UPDATE_STATUS,
            transformed=counts["transformed"],
            processed=counts["processed"],
            failed=counts["failed"],
            updated=counts["updated"],
        )
        return counts

    @staticmethod
    def _assign_updates_to_farmers(
        response_updates: list[FarmerDedupUpdate],
        pending_by_value: dict[str, list[PendingId]],
    ) -> list[FarmerDedupUpdate]:
        """Copy each NIDP update once per farmer that holds the requested ID."""
        return [
            update.model_copy(
                update={"partner_id": pending_id.partner_id, "reg_id": pending_id.reg_id},
                deep=True,
            )
            for update in response_updates
            for pending_id in pending_by_value.get(update.requested_id, [])
        ]

    def _log_transformed_updates(
        self,
        *,
        run_id: int,
        chunk_index: int,
        chunk_updates: list,
    ) -> None:
        if not chunk_updates:
            _logger.info(
                "Farmer dedup run %s chunk %s produced no transformed updates.",
                run_id,
                chunk_index,
            )
            return

        for update in chunk_updates:
            partner_values = self._summarize_partner_values(update.partner_values)
            id_updates = [
                {
                    "id_type": id_update.id_type,
                    "value": id_update.value,
                    "status": id_update.status,
                    "description": id_update.description,
                    "fayda_processed": id_update.fayda_processed,
                    "fayda_response_status": id_update.fayda_response_status,
                }
                for id_update in update.id_updates
            ]
            _logger.info(
                "Transformed Fayda update run_id=%s chunk=%s partner_id=%s "
                "requested_id_type=%s requested_id=%s complete=%s "
                "partner_values=%s id_updates=%s",
                run_id,
                chunk_index,
                update.partner_id,
                update.requested_id_type,
                update.requested_id,
                update.is_valid_complete_update,
                partner_values,
                id_updates,
            )

    @staticmethod
    def _summarize_partner_values(partner_values: dict[str, Any]) -> dict[str, Any]:
        summarized = {}
        for key, value in partner_values.items():
            if key == "image_1920":
                summarized[key] = "<image data present>" if value else ""
            else:
                summarized[key] = value
        return summarized

    async def check_ready(self, dry_run: bool | None = None) -> None:
        """Fail early instead of silently re-fetching the same farmers forever."""
        effective_dry_run = self.settings.dry_run if dry_run is None else dry_run
        problems = []
        if not self._reg_id_columns_checked:
            async with get_session() as session:
                missing = await self.farmer_update_repository.get_missing_reg_id_columns(
                    session
                )
            if missing:
                problems.append(
                    f"g2p_reg_id is missing column(s) {', '.join(missing)}; install/upgrade "
                    "the g2p_ati module in the farmer DB. They record which IDs were sent "
                    "to NIDP."
                )
        problems.extend(self.filestore_problems(effective_dry_run))
        if problems:
            raise RuntimeError("Farmer dedup service is not ready: " + " | ".join(problems))
        self._reg_id_columns_checked = True

    def filestore_problems(self, dry_run: bool) -> list[str]:
        if dry_run or "image_1920" not in self.settings.required_update_field_list:
            return []
        filestore_dir = self.settings.odoo_filestore_dir
        if not filestore_dir:
            return [
                "FARMER_DEDUP_ODOO_FILESTORE_DIR is empty but photos are required "
                "(image_1920 in FARMER_DEDUP_REQUIRED_UPDATE_FIELDS) and dry run is off."
            ]
        if not os.path.isdir(filestore_dir):
            return [f"FARMER_DEDUP_ODOO_FILESTORE_DIR={filestore_dir} is not a directory."]
        if not os.access(filestore_dir, os.W_OK | os.X_OK):
            return [f"FARMER_DEDUP_ODOO_FILESTORE_DIR={filestore_dir} is not writable."]
        return []

    async def migrate_service_db(self) -> None:
        from ..migration import migrate_service_db

        await migrate_service_db(self.log_repository)

    async def get_latest_persisted_run(self) -> dict | None:
        async with get_service_session() as session:
            return await self.log_repository.get_latest_run(session)

    async def _create_log_run(self, *, dry_run: bool, fetch_limit: int) -> int:
        async with get_service_session() as session:
            run_id = await self.log_repository.create_run(
                session,
                dry_run=dry_run,
                fetch_limit=fetch_limit,
                chunk_limit=self.settings.chunk_limit,
                include_id_types=self.settings.include_id_type_list,
            )
            await session.commit()
            return run_id

    async def _finish_log_run(
        self,
        *,
        run_id: int,
        status: str,
        fetched: int,
        sent_to_nidp: int,
        nidp_chunks: int,
        nidp_errors: int,
        processed: int,
        failed: int,
        transformed: int,
        updated: int,
        skipped: int,
        error_message: str | None = None,
    ) -> None:
        async with get_service_session() as session:
            await self.log_repository.finish_run(
                session,
                run_id,
                status=status,
                counts={
                    "fetched": fetched,
                    "sent_to_nidp": sent_to_nidp,
                    "nidp_chunks": nidp_chunks,
                    "nidp_errors": nidp_errors,
                    "processed": processed,
                    "failed": failed,
                    "transformed": transformed,
                    "updated": updated,
                    "skipped": skipped,
                },
                error_message=error_message,
            )
            await session.commit()

    async def _create_log_chunk(
        self,
        *,
        run_id: int,
        chunk_index: int,
        requested_count: int,
    ) -> int:
        async with get_service_session() as session:
            chunk_id = await self.log_repository.create_chunk(
                session,
                run_id=run_id,
                chunk_index=chunk_index,
                requested_count=requested_count,
            )
            await session.commit()
            return chunk_id

    async def _log_nidp_error_chunk(
        self,
        *,
        run_id: int,
        chunk_id: int,
        pending_chunk,
        error_message: str | None,
    ) -> None:
        async with get_service_session() as session:
            await self.log_repository.log_pending_items(
                session,
                run_id=run_id,
                chunk_id=chunk_id,
                pending_ids=list(pending_chunk),
                status="nidp_error",
                error_message=error_message,
            )
            await self.log_repository.finish_chunk(
                session,
                chunk_id,
                status="nidp_error",
                error_message=error_message,
            )
            await session.commit()

    async def _log_successful_chunk(
        self,
        *,
        run_id: int,
        chunk_id: int,
        chunk_updates,
        update_status: str,
        transformed: int,
        processed: int,
        failed: int,
        updated: int,
    ) -> None:
        async with get_service_session() as session:
            await self.log_repository.log_updates(
                session,
                run_id=run_id,
                chunk_id=chunk_id,
                updates=chunk_updates,
                update_status=update_status,
            )
            await self.log_repository.finish_chunk(
                session,
                chunk_id,
                status=update_status,
                transformed=transformed,
                processed=processed,
                failed=failed,
                updated=updated,
            )
            await session.commit()

    def get_status(self) -> DedupStatusResponse:
        return DedupStatusResponse(
            background_enabled=self.settings.background_enabled,
            lock_enabled=self.settings.lock_enabled,
            dry_run=self.settings.dry_run,
            chunk_limit=self.settings.chunk_limit,
            nidp_concurrency=self.settings.nidp_concurrency,
            fetch_limit=self.settings.fetch_limit,
            include_id_types=self.settings.include_id_type_list,
            partner_unique_id_prefix=self.settings.partner_unique_id_prefix,
            response_id_type=self.settings.response_id_type,
            response_id_field=self.settings.response_id_field,
            service_db_auto_migrate=self.settings.service_db_auto_migrate,
        )
