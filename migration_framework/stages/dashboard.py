"""
Migration Progress Dashboard
==============================
Generates CSV and Markdown dashboards tracking the status of every
repository's 10-stage AUTOSAR pipeline conversion across the group.

Dashboard columns:
  - GitLab Path | GitHub Repo | Stages | Jobs | Status
  - Conversion Warnings | Runner Tags | Matrix Jobs | Reusable Workflows
  - Composite Actions Referenced | Windows Shell | Env-Map Applied
"""

from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from migration_framework.stages.group_crawler import CrawlResult, ProjectInfo, github_repo_name
from migration_framework.stages.importer_orchestrator import (
    OrchestrationResult,
    TransformEntry,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Data
# =====================================================================


@dataclass
class DashboardRow:
    """One row in the migration dashboard — one per repo."""

    gitlab_path: str
    github_repo: str
    conversion_status: str
    stage_count: int = 0
    job_count: int = 0
    stages: str = ""
    warnings: list[str] = field(default_factory=list)
    runner_tags: list[str] = field(default_factory=list)
    has_matrix: bool = False
    has_windows_cmd: bool = False
    reusable_workflow_count: int = 0
    composite_action_refs: list[str] = field(default_factory=list)
    workflow_files: list[str] = field(default_factory=list)
    error: str | None = None


# =====================================================================
# Dashboard Builder
# =====================================================================


class DashboardBuilder:
    """Builds migration dashboards from orchestration results."""

    def __init__(self, orch_result: OrchestrationResult):
        self.orch = orch_result
        self.rows: list[DashboardRow] = []

    def build(self) -> list[DashboardRow]:
        """Compile dashboard rows from the orchestration result."""
        # Build lookups
        transform_lookup: dict[str, TransformEntry] = {
            te.project_path: te for te in self.orch.transform_entries
        }
        refactored_lookup: dict[str, Any] = {
            rp.project.path_with_namespace: rp for rp in self.orch.refactored_projects
        }

        for project in self.orch.crawl.all_projects:
            te = transform_lookup.get(project.path_with_namespace)
            rp = refactored_lookup.get(project.path_with_namespace)

            row = DashboardRow(
                gitlab_path=project.path_with_namespace,
                github_repo=github_repo_name(project),
                conversion_status=te.status if te else project.conversion_status,
            )

            if project.ci_pipeline:
                row.stage_count = len(project.ci_pipeline.stages)
                row.job_count = len(project.ci_pipeline.jobs)
                row.stages = " → ".join(project.ci_pipeline.stages)
                row.runner_tags = project.tags_used
                row.has_matrix = any(j.parallel for j in project.ci_pipeline.jobs)
                row.has_windows_cmd = any(
                    any(s.get("shell") == "cmd" for s in j.get("steps", []))
                    for j in (project.gha_workflow or {}).get("jobs", {}).values()
                )

            if te:
                row.warnings = te.warnings
                row.workflow_files = te.workflow_files
                row.error = te.error

            if rp:
                row.reusable_workflow_count = len(rp.reusable_workflows)
                row.composite_action_refs = rp.composite_action_refs

            self.rows.append(row)

        logger.info("[Dashboard] Built %d rows", len(self.rows))
        return self.rows

    # ------------------------------------------------------------------
    # Markdown output
    # ------------------------------------------------------------------

    def write_markdown(self, output_path: str | Path) -> str:
        """Write a Markdown migration dashboard."""
        if not self.rows:
            self.build()

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        lines: list[str] = []
        lines.append("# Migration Progress Dashboard\n")
        lines.append(f"_Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_\n")

        # Summary
        total = len(self.rows)
        converted = sum(1 for r in self.rows if r.conversion_status == "converted")
        errors = sum(1 for r in self.rows if r.conversion_status == "error")
        no_ci = sum(1 for r in self.rows if r.conversion_status in ("no_ci", "pending"))
        with_warnings = sum(1 for r in self.rows if r.warnings)
        with_matrix = sum(1 for r in self.rows if r.has_matrix)
        with_cmd = sum(1 for r in self.rows if r.has_windows_cmd)
        with_reusable = sum(1 for r in self.rows if r.reusable_workflow_count > 0)
        total_reusable = sum(r.reusable_workflow_count for r in self.rows)

        lines.append("## Summary\n")
        lines.append(f"| Metric | Count |")
        lines.append(f"|--------|-------|")
        lines.append(f"| Total Repos | {total} |")
        lines.append(f"| Converted | {converted} |")
        lines.append(f"| Errors | {errors} |")
        lines.append(f"| No CI File | {no_ci} |")
        lines.append(f"| With Warnings | {with_warnings} |")
        lines.append(f"| Using Matrix | {with_matrix} |")
        lines.append(f"| Windows CMD Shell | {with_cmd} |")
        lines.append(f"| Using Reusable Workflows | {with_reusable} ({total_reusable} total) |")
        lines.append("")

        # Shared patterns summary
        if self.orch.analysis.shared_patterns:
            lines.append("## Shared Patterns Detected\n")
            lines.append("| Type | Description | Frequency |")
            lines.append("|------|-------------|-----------|")
            for sp in self.orch.analysis.shared_patterns:
                lines.append(f"| {sp.pattern_type} | {sp.description} | {sp.frequency} projects |")
            lines.append("")

        # Composite actions
        if self.orch.composite_actions:
            lines.append("## Composite Actions (actions-library)\n")
            lines.append("| Action | Description |")
            lines.append("|--------|-------------|")
            for ca in self.orch.composite_actions:
                lines.append(f"| `{ca.name}` | {ca.description} |")
            lines.append("")

        # Per-repo table
        lines.append("## Per-Repository Status\n")
        lines.append(
            "| # | GitLab Path | GitHub Repo | Status | Stages | Jobs | "
            "Matrix | Win CMD | Reusable WFs | Warnings |"
        )
        lines.append(
            "|---|-------------|-------------|--------|--------|------|"
            "--------|---------|--------------|----------|"
        )

        for i, row in enumerate(self.rows, 1):
            status_icon = {
                "converted": "✅",
                "error": "❌",
                "no_ci": "⬜",
                "pending": "⏳",
                "dry_run": "🔵",
            }.get(row.conversion_status, "❓")

            warn_count = len(row.warnings) if row.warnings else 0
            warn_text = f"{warn_count}" if warn_count else "—"
            matrix_icon = "✓" if row.has_matrix else "—"
            cmd_icon = "✓" if row.has_windows_cmd else "—"

            lines.append(
                f"| {i} | `{row.gitlab_path}` | `{row.github_repo}` | "
                f"{status_icon} {row.conversion_status} | "
                f"{row.stage_count} | {row.job_count} | "
                f"{matrix_icon} | {cmd_icon} | "
                f"{row.reusable_workflow_count} | {warn_text} |"
            )

        # Errors detail
        error_rows = [r for r in self.rows if r.error]
        if error_rows:
            lines.append("\n## Errors\n")
            for r in error_rows:
                lines.append(f"- **{r.gitlab_path}**: {r.error}")

        # Warnings detail
        warn_rows = [r for r in self.rows if r.warnings]
        if warn_rows:
            lines.append("\n## Warnings\n")
            for r in warn_rows:
                lines.append(f"### {r.gitlab_path}\n")
                for w in r.warnings:
                    lines.append(f"- {w}")
                lines.append("")

        content = "\n".join(lines)
        with open(path, "w") as f:
            f.write(content)

        logger.info("[Dashboard] Markdown → %s", path)
        return content

    # ------------------------------------------------------------------
    # CSV output
    # ------------------------------------------------------------------

    def write_csv(self, output_path: str | Path) -> str:
        """Write a CSV migration dashboard."""
        if not self.rows:
            self.build()

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        fieldnames = [
            "gitlab_path", "github_repo", "conversion_status",
            "stage_count", "job_count", "stages",
            "has_matrix", "has_windows_cmd",
            "runner_tags", "reusable_workflow_count",
            "composite_action_refs", "warning_count",
            "workflow_files", "error",
        ]

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()

        for row in self.rows:
            writer.writerow({
                "gitlab_path": row.gitlab_path,
                "github_repo": row.github_repo,
                "conversion_status": row.conversion_status,
                "stage_count": row.stage_count,
                "job_count": row.job_count,
                "stages": row.stages,
                "has_matrix": row.has_matrix,
                "has_windows_cmd": row.has_windows_cmd,
                "runner_tags": "|".join(row.runner_tags),
                "reusable_workflow_count": row.reusable_workflow_count,
                "composite_action_refs": "|".join(row.composite_action_refs),
                "warning_count": len(row.warnings),
                "workflow_files": "|".join(row.workflow_files),
                "error": row.error or "",
            })

        csv_content = output.getvalue()
        with open(path, "w") as f:
            f.write(csv_content)

        logger.info("[Dashboard] CSV → %s", path)
        return csv_content

    # ------------------------------------------------------------------
    # Stage-level detail view
    # ------------------------------------------------------------------

    def write_stage_detail(self, output_path: str | Path) -> str:
        """Write a detailed per-stage breakdown (10-stage AUTOSAR lifecycle tracking)."""
        if not self.rows:
            self.build()

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Collect all unique stages
        all_stages: list[str] = []
        for sp in self.orch.analysis.shared_patterns:
            if sp.pattern_type == "stage_sequence" and isinstance(sp.content, list):
                if len(sp.content) > len(all_stages):
                    all_stages = sp.content

        if not all_stages:
            # Fallback: collect from frequency
            all_stages = sorted(
                self.orch.analysis.stage_frequency.keys(),
                key=lambda s: self.orch.analysis.stage_frequency.get(s, 0),
                reverse=True,
            )[:15]

        lines: list[str] = []
        lines.append("# Stage-Level Migration Detail\n")
        lines.append(f"_Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_\n")

        # Header
        stage_headers = " | ".join(f"`{s}`" for s in all_stages)
        lines.append(f"| Repo | {stage_headers} |")
        separator = " | ".join("---" for _ in all_stages)
        lines.append(f"|------|{separator}|")

        for row in self.rows:
            if not row.stages:
                cells = " | ".join("—" for _ in all_stages)
                lines.append(f"| `{row.github_repo}` | {cells} |")
                continue

            repo_stages = set(row.stages.split(" → "))
            cells = []
            for s in all_stages:
                if s in repo_stages:
                    cells.append("✅")
                else:
                    cells.append("—")
            lines.append(f"| `{row.github_repo}` | {' | '.join(cells)} |")

        # Stage frequency
        lines.append("\n## Stage Frequency\n")
        lines.append("| Stage | Count |")
        lines.append("|-------|-------|")
        for stage, count in sorted(
            self.orch.analysis.stage_frequency.items(),
            key=lambda x: x[1],
            reverse=True,
        ):
            lines.append(f"| `{stage}` | {count} |")

        content = "\n".join(lines)
        with open(path, "w") as f:
            f.write(content)

        logger.info("[Dashboard] Stage detail → %s", path)
        return content
