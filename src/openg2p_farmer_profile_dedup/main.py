#!/usr/bin/env python3
"""Entry point: python -m openg2p_farmer_profile_dedup.main run|migrate"""

from openg2p_farmer_profile_dedup.app import create_app, migrate
from openg2p_farmer_profile_dedup.server import run_cli

app = create_app()


if __name__ == "__main__":
    run_cli(app, migrate)
