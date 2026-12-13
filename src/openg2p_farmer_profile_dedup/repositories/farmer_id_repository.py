from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..schemas import PendingId

UNTRIED = "untried"
RETRY = "retry"

# Which IDs each pass picks up. An ID counts as "tried" when this service wrote a
# NIDP result to g2p_reg_id.fayda_response_status, or when its status is
# 'invalid' (only ever set from an NIDP answer; new/pending records are 'valid'
# or empty). Status 'valid' alone proves nothing: pending records default to it.
_PASS_CONDITIONS = {
    # Never sent to NIDP: always first in line.
    UNTRIED: """
                  AND gid.fayda_response_status IS NULL
                  AND gid.status IS DISTINCT FROM 'invalid'
    """,
    # Already tried, the farmer still has no photo, and the retry wait is over.
    # Retrying moves write_date to NOW(), which takes the row out of this window
    # again, so retries rotate without sorting by write_date.
    RETRY: """
                  AND (
                      gid.fayda_response_status IS NOT NULL
                      OR gid.status = 'invalid'
                  )
                  AND (
                      (
                          gid.status = 'invalid'
                          AND :rerun_invalid_records = TRUE
                          AND gid.write_date < NOW() - make_interval(secs => :invalid_retry_seconds)
                      )
                      OR (
                          gid.status IS DISTINCT FROM 'invalid'
                          AND gid.write_date < NOW() - make_interval(secs => :retry_seconds)
                      )
                  )
    """,
}


class FarmerIdRepository:
    """Direct database access for farmer ID fetch operations."""

    async def fetch_pending_ids(
        self,
        session: AsyncSession,
        include_id_types: list[str],
        limit: int,
        partner_unique_id_prefix: str = "",
        rerun_invalid_records: bool = True,
        fetch_pass: str = UNTRIED,
        after_reg_id: int = 0,
        retry_after_hours: float = 24.0,
        invalid_retry_after_hours: float = 168.0,
    ) -> list[PendingId]:
        """Fetch up to `limit` IDs of farmers without a photo, for one pass.

        Rows are read in g2p_reg_id.id order starting after `after_reg_id`, so
        Postgres can walk the primary key and stop at the limit instead of
        sorting the whole table (no extra index needed).
        """
        if not include_id_types or limit <= 0:
            return []
        if fetch_pass not in _PASS_CONDITIONS:
            raise ValueError(f"Unknown fetch pass: {fetch_pass}")

        query = (
            text(
                f"""
                SELECT
                    rp.id AS partner_id,
                    gid.id AS reg_id,
                    t.name AS id_type,
                    gid.value AS value
                FROM g2p_reg_id gid
                JOIN g2p_id_type t
                    ON t.id = gid.id_type
                JOIN res_partner rp
                    ON rp.id = gid.partner_id
                WHERE gid.id > :after_reg_id
                  AND rp.is_farmer = 'yes'
                  AND rp.is_registrant = TRUE
                  AND rp.is_group = FALSE
                  AND rp.active = TRUE
                  AND (
                      :partner_unique_id_prefix = ''
                      OR rp.unique_id LIKE :partner_unique_id_pattern
                  )
                  AND t.name IN :include_id_types
                  AND gid.value IS NOT NULL
                  AND BTRIM(gid.value) <> ''
                  AND NOT EXISTS (
                      SELECT 1
                      FROM ir_attachment att
                      WHERE att.res_model = 'res.partner'
                        AND att.res_field = 'image_1920'
                        AND att.res_id = rp.id
                  )
                  {_PASS_CONDITIONS[fetch_pass]}
                ORDER BY gid.id ASC
                LIMIT :limit
                """
            )
            .bindparams(bindparam("include_id_types", expanding=True))
            .bindparams(bindparam("limit"))
        )

        params = {
            "include_id_types": include_id_types,
            "limit": limit,
            "after_reg_id": after_reg_id,
            "partner_unique_id_prefix": partner_unique_id_prefix,
            "partner_unique_id_pattern": f"{partner_unique_id_prefix}%",
        }
        if fetch_pass == RETRY:
            params["rerun_invalid_records"] = rerun_invalid_records
            params["retry_seconds"] = float(retry_after_hours) * 3600
            params["invalid_retry_seconds"] = float(invalid_retry_after_hours) * 3600

        result = await session.execute(query, params)
        return [PendingId.model_validate(row) for row in result.mappings().all()]
