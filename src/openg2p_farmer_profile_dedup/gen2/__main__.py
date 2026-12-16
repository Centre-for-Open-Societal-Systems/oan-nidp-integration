"""Retry the Gen 2 farmers the registry could not verify with Fayda.

    python -m openg2p_farmer_profile_dedup.gen2 [--limit N] [--report FILE] [--write]

Without --write nothing is changed. Either way the farmers' IDs are sent to the
configured NIDP URL. The report lists column names, not values.
"""

import argparse
import asyncio
import csv

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ..config import get_settings
from ..engine import dispose_engines, get_service_session
from ..repositories import LockRepository
from .approver import ApprovalUnavailable, ChangeRequestApprover
from .attempts import AttemptRepository
from .partner_client import PartnerApiClient, PartnerApiUnavailable
from .service import Gen2DedupService, Outcome, summary


def mask(value: str) -> str:
    return "*" * max(0, len(value) - 4) + value[-4:]


async def write_run(service: Gen2DedupService, limit: int) -> list[Outcome]:
    # Fail on missing configuration before asking Fayda anything.
    service.partner_client = PartnerApiClient()
    if service.settings.gen2_auto_approve:
        service.approver = ChangeRequestApprover()
    lock_id = service.settings.gen2_lock_id
    async with get_service_session() as session:
        await AttemptRepository().migrate(session)
        await session.commit()
    async with get_service_session() as lock_session:
        locks = LockRepository()
        if not await locks.acquire(lock_session, lock_id):
            raise SystemExit("Another Gen 2 run is in progress.")
        try:
            return await service.run(limit)
        finally:
            await locks.release(lock_session, lock_id)


async def run(limit: int, report: str | None, write: bool) -> None:
    settings = get_settings()
    if not settings.gen2_db_datasource:
        raise SystemExit("Set FARMER_DEDUP_GEN2_DB_DATASOURCE to the Gen 2 registry database.")
    engine = create_async_engine(
        settings.gen2_db_datasource,
        pool_pre_ping=True,
        connect_args={"timeout": settings.db_connect_timeout_seconds},
    )
    service = Gen2DedupService(
        async_sessionmaker(engine), service_session_maker=get_service_session
    )
    try:
        outcomes = await (write_run(service, limit) if write else service.dry_run(limit))
    except PartnerApiUnavailable as error:
        raise SystemExit(f"Partner API unavailable, run stopped: {error}") from None
    except ApprovalUnavailable as error:
        raise SystemExit(f"Auto-approval unavailable, run stopped: {error}") from None
    finally:
        await engine.dispose()
        await dispose_engines()

    if write:
        written = sum(o.written for o in outcomes)
        mode = (f"{written} written, {sum(o.approved for o in outcomes)} approved, "
                f"{sum(bool(o.error) for o in outcomes)} failed")
    else:
        mode = "DRY RUN, nothing written"
    print(f"{len(outcomes)} farmers checked: {mode}")
    for verdict, count in sorted(summary(outcomes).items()):
        print(f"  {verdict:24} {count}")
    if write and service.exhausted:
        print(f"{service.exhausted} farmers reached FARMER_DEDUP_GEN2_MAX_ATTEMPTS="
              f"{settings.gen2_max_attempts} and are no longer retried (see gen2_fayda_retry).")
    owed = sum(o.photo_owed and o.written for o in outcomes)
    if owed:
        print(f"{owed} verified pending farmers still need their Fayda photo in the registry.")
    if report:
        with open(report, "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["kind", "reference", "id_column", "id", "verdict", "columns", "photo",
                             "written", "change_request_id", "approved", "detail", "error"])
            for o in outcomes:
                writer.writerow([
                    o.candidate.kind, o.candidate.reference, o.candidate.id_column,
                    mask(o.candidate.id_value), o.verdict, " ".join(sorted(o.values)),
                    "owed" if o.photo_owed else ("yes" if o.photo else "no"),
                    "yes" if o.written else "no", o.change_request_id,
                    "yes" if o.approved else "no", o.detail, o.error,
                ])
        print(f"Report: {report}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--report")
    parser.add_argument("--write", action="store_true", help="write results to the registry")
    args = parser.parse_args()
    asyncio.run(run(args.limit, args.report, args.write))


if __name__ == "__main__":
    main()
