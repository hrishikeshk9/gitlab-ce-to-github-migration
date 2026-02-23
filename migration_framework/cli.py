"""
CLI entry-point for the GitLab → GitHub migration framework.

Usage:
    python -m migration_framework.cli --config config.yaml [--stage discovery|users|repos|cicd|validation] [--dry-run]
"""

import argparse
import logging
import sys

from migration_framework.config import MigrationConfig
from migration_framework.migrator import Migrator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
)


STAGES = ["discovery", "users", "repos", "cicd", "validation"]


def main():
    parser = argparse.ArgumentParser(
        description="GitLab CE → GitHub Enterprise Migration Framework"
    )
    parser.add_argument(
        "--config", required=True, help="Path to migration config YAML"
    )
    parser.add_argument(
        "--stage",
        choices=STAGES,
        default=None,
        help="Run a single stage instead of the full pipeline",
    )
    parser.add_argument(
        "--stages",
        nargs="+",
        choices=STAGES,
        default=None,
        help="Run only the listed stages (in canonical order)",
    )
    parser.add_argument(
        "--dest-type",
        choices=["org", "personal"],
        default=None,
        help="GitHub destination: 'org' (organization) or 'personal' (individual account)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Override config to enable dry-run mode",
    )
    args = parser.parse_args()

    config = MigrationConfig(args.config)

    # CLI --dry-run overrides YAML setting
    if args.dry_run:
        config.data.setdefault("options", {})["dry_run"] = True

    # CLI --dest-type overrides YAML setting
    if args.dest_type:
        config.data.setdefault("github", {})["dest_type"] = args.dest_type

    migrator = Migrator(config)

    if args.stage:
        ok = migrator.run_stage(args.stage)
    elif args.stages:
        ok = migrator.run(selected_stages=args.stages)
    else:
        ok = migrator.run()

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

