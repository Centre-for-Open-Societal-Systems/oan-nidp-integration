"""One-time repair: convert farmer genders saved as NIDP text to the registry's values.

res_partner.gender is a selection built from gender_type: the stored value must be
gender_type.value (e.g. 'male'); gender_type.code ('Male') is only the label. Before
this fix the service wrote NIDP's text ('Male', 'Female') as-is, which Odoo does not
recognise, so the Gender field shows empty on those farmers.

This rewrites gender only where the saved text matches a gender type's value or
label case-insensitively but is not already the exact stored value. Anything that
matches no gender type is reported and left alone. write_date is left unchanged,
so "updated in the last N days" reports are not affected.

Report-only unless --apply.

Usage (inside the dedup container):

    python -m openg2p_farmer_profile_dedup.gender_backfill            # report only
    python -m openg2p_farmer_profile_dedup.gender_backfill --apply    # write
"""

import argparse
import asyncio
import logging

from sqlalchemy import text

from .engine import dispose_engines, get_session

_logger = logging.getLogger(__name__)

# Each farmer whose gender is set but is not an exact gender_type.value, with the
# value it maps to (NULL when nothing matches).
_MISMATCH_CTE = """
    WITH types AS (
        SELECT DISTINCT ON (key) key, value
        FROM (
            SELECT LOWER(TRIM(value)) AS key, value, 0 AS rank FROM gender_type
            WHERE active IS NOT FALSE AND value IS NOT NULL
            UNION ALL
            SELECT LOWER(TRIM(code)) AS key, value, 1 AS rank FROM gender_type
            WHERE active IS NOT FALSE AND value IS NOT NULL AND code IS NOT NULL
        ) k
        ORDER BY key, rank
    ), mismatched AS (
        SELECT rp.id, rp.gender AS current, t.value AS fixed
        FROM res_partner rp
        LEFT JOIN types t ON t.key = LOWER(TRIM(rp.gender))
        WHERE rp.is_farmer = 'yes'
          AND rp.gender IS NOT NULL
          AND rp.gender <> ''
          AND rp.gender NOT IN (SELECT value FROM gender_type WHERE value IS NOT NULL)
    )
"""

_REPORT_QUERY = text(
    _MISMATCH_CTE
    + """
    SELECT current, fixed, COUNT(*) AS farmers
    FROM mismatched
    GROUP BY current, fixed
    ORDER BY farmers DESC
    """
)

_UPDATE_QUERY = text(
    _MISMATCH_CTE
    + """
    UPDATE res_partner rp
    SET gender = m.fixed
    FROM mismatched m
    WHERE rp.id = m.id
      AND m.fixed IS NOT NULL
    """
)


async def backfill_genders(*, apply: bool = False) -> list[str]:
    async with get_session() as session:
        result = await session.execute(_REPORT_QUERY)
        rows = [dict(row) for row in result.mappings().all()]

        fixable = sum(row["farmers"] for row in rows if row["fixed"])
        unknown = sum(row["farmers"] for row in rows if not row["fixed"])
        lines = [f"Gender repair: {'APPLIED' if apply else 'REPORT ONLY (nothing written; add --apply to write)'}"]
        for row in rows:
            target = repr(row["fixed"]) if row["fixed"] else "no matching gender type (left as is)"
            lines.append(f"  {row['current']!r} -> {target}: {row['farmers']} farmers")
        if not rows:
            lines.append("  nothing to fix: every farmer gender is already a registry value")

        if apply and fixable:
            result = await session.execute(_UPDATE_QUERY)
            await session.commit()
            lines.append(f"  updated: {result.rowcount} farmers")
        else:
            lines.append(f"  {'would update' if not apply else 'updated'}: {fixable if not apply else 0} farmers")
        if unknown:
            lines.append(f"  not fixable (unknown gender text): {unknown} farmers")
    return lines


async def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Convert NIDP gender text to registry gender values.")
    parser.add_argument("--apply", action="store_true", help="write changes (default: report only)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        lines = await backfill_genders(apply=args.apply)
    finally:
        await dispose_engines()
    print("\n".join(lines))


if __name__ == "__main__":
    asyncio.run(main())
