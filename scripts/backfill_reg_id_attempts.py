#!/usr/bin/env python3
"""Local wrapper for: python -m openg2p_farmer_profile_dedup.backfill [--apply]

Marks IDs the dedup service already sent to NIDP (per its service log) as tried
on g2p_reg_id. Report-only unless --apply is given. Run from the service
directory so .env is picked up. See src/openg2p_farmer_profile_dedup/backfill.py.
"""

import asyncio

from openg2p_farmer_profile_dedup.backfill import main

if __name__ == "__main__":
    asyncio.run(main())
