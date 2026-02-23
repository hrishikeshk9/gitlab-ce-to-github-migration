"""
Orchestrates all migration stages in sequence.
"""

import logging

from migration_framework.stages.discovery import DiscoveryStage
from migration_framework.stages.user_migration import UserMigrationStage
from migration_framework.stages.repo_migration import RepoMigrationStage
from migration_framework.stages.cicd_migration import CICDMigrationStage
from migration_framework.stages.validation import ValidationStage

logger = logging.getLogger(__name__)

STAGE_MAP = {
    "discovery": DiscoveryStage,
    "users": UserMigrationStage,
    "repos": RepoMigrationStage,
    "cicd": CICDMigrationStage,
    "validation": ValidationStage,
}

STAGE_ORDER = ["discovery", "users", "repos", "cicd", "validation"]


class Migrator:
    def __init__(self, config):
        self.config = config
        self.stages = {
            name: cls(config) for name, cls in STAGE_MAP.items()
        }

    def run(self, selected_stages: list[str] | None = None) -> bool:
        """Execute stages in order. If *selected_stages* is given only those
        stages are executed (preserving canonical order). Stops on first failure."""
        order = selected_stages if selected_stages else STAGE_ORDER
        # Filter to valid names and keep canonical order
        order = [s for s in STAGE_ORDER if s in order]
        skipped = [s for s in STAGE_ORDER if s not in order]
        if skipped:
            logger.info("Skipping stages: %s", ", ".join(skipped))

        for name in order:
            stage = self.stages[name]
            logger.info("=== Stage: %s ===", name)
            ok = stage.execute()
            if not ok:
                logger.error("Stage %s failed — aborting pipeline.", name)
                return False
        logger.info("=== All requested stages completed successfully ===")
        return True

    def run_stage(self, name: str) -> bool:
        """Execute a single named stage."""
        stage = self.stages.get(name)
        if not stage:
            logger.error("Unknown stage: %s", name)
            return False
        logger.info("=== Stage: %s ===", name)
        return stage.execute()

