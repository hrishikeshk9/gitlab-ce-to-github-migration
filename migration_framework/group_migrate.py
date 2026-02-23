"""
Group-Level Migration CLI
==========================
Entry-point for running the full group-level recursive migration.

Usage:
  # Crawl + convert + dashboard (builtin mode):
  python -m migration_framework.group_migrate \\
      --gitlab-url http://localhost:8929 --gitlab-token TOKEN \\
      --group org-alpha \\
      --output-dir output

  # With GitHub Actions Importer:
  python -m migration_framework.group_migrate \\
      --gitlab-url http://localhost:8929 --gitlab-token TOKEN \\
      --group org-alpha \\
      --mode importer \\
      --github-org my-org --github-token GH_TOKEN

  # Dry-run (no external calls, simulated crawl):
  python -m migration_framework.group_migrate \\
      --group org-alpha --dry-run
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from migration_framework.stages.group_crawler import GroupCrawler, GroupCrawlerClient
from migration_framework.stages.importer_orchestrator import run_group_migration
from migration_framework.stages.dashboard import DashboardBuilder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
)
logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Group-Level GitLab → GitHub Migration Framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--gitlab-url", default="http://localhost:8929",
        help="GitLab CE base URL (default: http://localhost:8929)",
    )
    parser.add_argument(
        "--gitlab-token", default="",
        help="GitLab personal access token (scopes: api, read_repository)",
    )
    parser.add_argument(
        "--group", required=True,
        help="GitLab Group ID or full path to crawl recursively",
    )
    parser.add_argument(
        "--github-org", default="",
        help="Target GitHub organization",
    )
    parser.add_argument(
        "--github-token", default="",
        help="GitHub PAT (scopes: repo, admin:org, workflow)",
    )
    parser.add_argument(
        "--output-dir", default="output",
        help="Output directory (default: output)",
    )
    parser.add_argument(
        "--mode", choices=["builtin", "importer"], default="builtin",
        help="Conversion mode: 'builtin' (default, no external deps) or 'importer' (uses gh actions-importer CLI)",
    )
    parser.add_argument(
        "--library-repo", default="actions-library",
        help="Name of the central composite actions repo (default: actions-library)",
    )
    parser.add_argument(
        "--min-pattern-frequency", type=int, default=2,
        help="Minimum number of projects sharing a pattern to extract (default: 2)",
    )
    parser.add_argument(
        "--max-depth", type=int, default=10,
        help="Maximum subgroup recursion depth (default: 10)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Dry-run mode — no external API calls",
    )
    parser.add_argument(
        "--skip-dashboard", action="store_true",
        help="Skip dashboard generation",
    )
    args = parser.parse_args()

    # ---- Phase 1: Crawl ----
    logger.info("=" * 60)
    logger.info("Group-Level Migration: %s", args.group)
    logger.info("=" * 60)

    if args.dry_run and not args.gitlab_token:
        logger.error("--gitlab-token is required (even dry-run needs to crawl)")
        return 1

    client = GroupCrawlerClient(
        url=args.gitlab_url,
        token=args.gitlab_token,
    )
    crawler = GroupCrawler(
        client,
        convert=True,
        max_depth=args.max_depth,
    )

    try:
        crawl_result = crawler.crawl(args.group)
    except Exception as exc:
        logger.error("Crawl failed: %s", exc)
        return 1

    logger.info(
        "Crawled %d groups, %d projects (%d with CI)",
        crawl_result.total_groups,
        crawl_result.total_projects,
        crawl_result.projects_with_ci,
    )

    # ---- Phase 2-6: Orchestrate ----
    orch_result = run_group_migration(
        crawl_result,
        output_dir=args.output_dir,
        mode=args.mode,
        gitlab_url=args.gitlab_url,
        gitlab_token=args.gitlab_token,
        github_org=args.github_org,
        github_token=args.github_token,
        library_repo=args.library_repo,
        min_pattern_frequency=args.min_pattern_frequency,
        dry_run=args.dry_run,
    )

    # ---- Phase 7: Dashboard ----
    if not args.skip_dashboard:
        output = Path(args.output_dir)
        dash = DashboardBuilder(orch_result)
        dash.build()
        dash.write_markdown(output / "migration_dashboard.md")
        dash.write_csv(output / "migration_dashboard.csv")
        dash.write_stage_detail(output / "migration_stage_detail.md")

    # ---- Summary ----
    converted = sum(1 for te in orch_result.transform_entries if te.status == "converted")
    errors = sum(1 for te in orch_result.transform_entries if te.status == "error")
    no_ci = sum(1 for te in orch_result.transform_entries if te.status == "no_ci")
    patterns = len(orch_result.analysis.shared_patterns)
    composites = len(orch_result.composite_actions)
    reusables = sum(len(rp.reusable_workflows) for rp in orch_result.refactored_projects)

    logger.info("=" * 60)
    logger.info("MIGRATION COMPLETE in %.1fs", orch_result.elapsed_seconds)
    logger.info("  Converted:  %d", converted)
    logger.info("  Errors:     %d", errors)
    logger.info("  No CI:      %d", no_ci)
    logger.info("  Shared Patterns:     %d", patterns)
    logger.info("  Composite Actions:   %d", composites)
    logger.info("  Reusable Workflows:  %d", reusables)
    logger.info("  Output: %s/", args.output_dir)
    logger.info("=" * 60)

    return 0 if errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
