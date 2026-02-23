"""
GitHub Actions Importer Orchestrator
======================================
Automates the ``gh actions-importer audit`` and ``gh actions-importer
transform`` commands for an entire GitLab group.

Workflow:
  1. For each project discovered by the crawler, run ``audit``
     to get a compatibility report.
  2. Run ``transform`` to generate initial GHA workflow files.
  3. Apply our custom converter on top (handles AUTOSAR Windows cmd,
     parallel matrix, self-hosted runners, etc.).
  4. Write final output—one directory per repo under
     ``output/workflows/<repo>/``.

The orchestrator can operate in two modes:
  - **importer** — delegates to ``gh actions-importer`` CLI (requires install)
  - **builtin** — uses our own ``parse_gitlab_ci`` + ``convert_pipeline``
    pipeline (the default, no external deps needed)
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from migration_framework.stages.group_crawler import (
    CrawlResult,
    ProjectInfo,
    github_repo_name,
)
from migration_framework.stages.composite_actions import (
    AnalysisResult,
    CompositeAction,
    CompositeActionGenerator,
    PatternAnalyzer,
)
from migration_framework.stages.reusable_workflows import (
    RefactoredProject,
    ReusableWorkflowGenerator,
)
from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
from migration_framework.stages.workflow_validator import (
    WorkflowValidator,
    ValidationResult,
    validate_workflow,
)
from migration_framework.stages.gh_setup import (
    RepoSetupPlan,
    SetupScriptGenerator,
    generate_migration_scripts,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Data structures
# =====================================================================


@dataclass
class AuditEntry:
    """Result of ``gh actions-importer audit`` for one project."""

    project_path: str
    repo_name: str
    status: str  # "success" | "partial" | "unsupported" | "error"
    supported_pct: float = 0.0
    unsupported_features: list[str] = field(default_factory=list)
    raw_output: str = ""


@dataclass
class TransformEntry:
    """Result of ``gh actions-importer transform`` or builtin conversion."""

    project_path: str
    repo_name: str
    status: str  # "converted" | "error" | "no_ci"
    workflow_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class OrchestrationResult:
    """Complete output of a group-level migration orchestration."""

    crawl: CrawlResult
    analysis: AnalysisResult
    composite_actions: list[CompositeAction] = field(default_factory=list)
    refactored_projects: list[RefactoredProject] = field(default_factory=list)
    audit_entries: list[AuditEntry] = field(default_factory=list)
    transform_entries: list[TransformEntry] = field(default_factory=list)
    actions_library_files: dict[str, str] = field(default_factory=dict)
    validation_results: list[ValidationResult] = field(default_factory=list)
    setup_scripts: dict[str, str] = field(default_factory=dict)
    elapsed_seconds: float = 0.0


# =====================================================================
# Orchestrator
# =====================================================================


class ImporterOrchestrator:
    """Orchestrates the full group-level migration pipeline."""

    def __init__(
        self,
        crawl_result: CrawlResult,
        *,
        output_dir: str | Path = "output",
        mode: str = "builtin",  # "builtin" | "importer"
        gitlab_url: str = "",
        gitlab_token: str = "",
        github_org: str = "",
        github_token: str = "",
        library_repo: str = "actions-library",
        env_map: dict[str, str] | None = None,
        min_pattern_frequency: int = 2,
        dry_run: bool = True,
    ):
        self.crawl = crawl_result
        self.output_dir = Path(output_dir)
        self.mode = mode
        self.gitlab_url = gitlab_url
        self.gitlab_token = gitlab_token
        self.github_org = github_org
        self.github_token = github_token
        self.library_repo = library_repo
        self.env_map = env_map
        self.min_pattern_frequency = min_pattern_frequency
        self.dry_run = dry_run

    def run(self) -> OrchestrationResult:
        """Execute the full orchestration pipeline."""
        t0 = time.monotonic()
        logger.info("[Orchestrator] Starting group-level migration …")

        result = OrchestrationResult(crawl=self.crawl, analysis=AnalysisResult())

        # Phase 1: Pattern Analysis
        logger.info("[Orchestrator] Phase 1 — Pattern analysis …")
        analyzer = PatternAnalyzer(self.crawl, min_frequency=self.min_pattern_frequency)
        result.analysis = analyzer.analyze()

        # Phase 2: Composite Action Generation
        logger.info("[Orchestrator] Phase 2 — Composite action generation …")
        ca_gen = CompositeActionGenerator(result.analysis, library_repo=self.library_repo)
        result.composite_actions = ca_gen.generate()

        # Phase 3: Reusable Workflow Generation
        logger.info("[Orchestrator] Phase 3 — Reusable workflow generation …")
        rw_gen = ReusableWorkflowGenerator(
            self.crawl,
            result.analysis,
            result.composite_actions,
            library_repo=self.library_repo,
            env_map=self.env_map,
        )
        result.refactored_projects = rw_gen.generate_all()

        # Phase 4: Audit (if using GitHub Actions Importer mode)
        if self.mode == "importer":
            logger.info("[Orchestrator] Phase 4 — Actions Importer audit …")
            result.audit_entries = self._run_importer_audit()
        else:
            logger.info("[Orchestrator] Phase 4 — Skipped (builtin mode)")

        # Phase 5: Transform / Write Output
        logger.info("[Orchestrator] Phase 5 — Transform & write output …")
        result.transform_entries = self._write_all_outputs(result)

        # Phase 6: Write actions-library repo
        logger.info("[Orchestrator] Phase 6 — Generate actions-library …")
        result.actions_library_files = self._write_actions_library(result.composite_actions)

        # Phase 7: Validate generated workflows (GH best practice)
        logger.info("[Orchestrator] Phase 7 — Workflow validation …")
        result.validation_results = self._validate_outputs(result)

        # Phase 8: Generate gh CLI setup scripts + dependabot.yml
        logger.info("[Orchestrator] Phase 8 — Generate setup scripts …")
        result.setup_scripts = self._generate_setup_scripts(result)

        result.elapsed_seconds = time.monotonic() - t0
        v_errors = sum(len(vr.errors) for vr in result.validation_results)
        v_warnings = sum(len(vr.warnings) for vr in result.validation_results)
        logger.info(
            "[Orchestrator] Complete in %.1fs — %d repos transformed, "
            "%d composite actions, %d reusable workflows, "
            "%d validation errors, %d validation warnings, "
            "%d setup scripts",
            result.elapsed_seconds,
            len(result.transform_entries),
            len(result.composite_actions),
            sum(len(rp.reusable_workflows) for rp in result.refactored_projects),
            v_errors, v_warnings,
            len(result.setup_scripts),
        )
        return result

    # ------------------------------------------------------------------
    # Importer mode: run `gh actions-importer`
    # ------------------------------------------------------------------

    def _run_importer_audit(self) -> list[AuditEntry]:
        """Run ``gh actions-importer audit`` for each project."""
        entries: list[AuditEntry] = []

        for project in self.crawl.all_projects:
            if not project.has_ci_file:
                continue

            repo_name = github_repo_name(project)
            if self.dry_run:
                entries.append(AuditEntry(
                    project_path=project.path_with_namespace,
                    repo_name=repo_name,
                    status="dry_run",
                    supported_pct=100.0,
                ))
                continue

            try:
                cmd = [
                    "gh", "actions-importer", "audit",
                    "--source-url", self.gitlab_url,
                    "--gitlab-access-token", self.gitlab_token,
                    "--gitlab-instance-url", self.gitlab_url,
                    "--target-url", f"https://github.com/{self.github_org}",
                    "--github-access-token", self.github_token,
                    "--output-dir", str(self.output_dir / "importer-audit" / repo_name),
                    "--namespace", project.path_with_namespace.rsplit("/", 1)[0],
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)

                if proc.returncode == 0:
                    pct, unsupported = self._parse_audit_output(proc.stdout)
                    entries.append(AuditEntry(
                        project_path=project.path_with_namespace,
                        repo_name=repo_name,
                        status="success" if pct >= 90 else "partial",
                        supported_pct=pct,
                        unsupported_features=unsupported,
                        raw_output=proc.stdout,
                    ))
                else:
                    entries.append(AuditEntry(
                        project_path=project.path_with_namespace,
                        repo_name=repo_name,
                        status="error",
                        raw_output=proc.stderr,
                    ))
            except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                entries.append(AuditEntry(
                    project_path=project.path_with_namespace,
                    repo_name=repo_name,
                    status="error",
                    raw_output=str(exc),
                ))

        return entries

    def _parse_audit_output(self, output: str) -> tuple[float, list[str]]:
        """Parse audit summary to extract support percentage."""
        # Heuristic parsing of the audit CLI output
        lines = output.strip().split("\n")
        pct = 100.0
        unsupported: list[str] = []
        for line in lines:
            if "not supported" in line.lower() or "unsupported" in line.lower():
                unsupported.append(line.strip())
            if "%" in line:
                import re
                m = re.search(r"(\d+(?:\.\d+)?)%", line)
                if m:
                    pct = float(m.group(1))
        return pct, unsupported

    # ------------------------------------------------------------------
    # Output writing
    # ------------------------------------------------------------------

    def _write_all_outputs(self, result: OrchestrationResult) -> list[TransformEntry]:
        """Write transformed workflows for all projects."""
        entries: list[TransformEntry] = []

        # Build lookup: project_path → RefactoredProject
        refactored_lookup: dict[str, RefactoredProject] = {
            rp.project.path_with_namespace: rp for rp in result.refactored_projects
        }

        for project in self.crawl.all_projects:
            repo_name = github_repo_name(project)
            out_dir = self.output_dir / "workflows" / repo_name / ".github" / "workflows"

            if not project.has_ci_file:
                entries.append(TransformEntry(
                    project_path=project.path_with_namespace,
                    repo_name=repo_name,
                    status="no_ci",
                ))
                continue

            if project.conversion_status == "error":
                entries.append(TransformEntry(
                    project_path=project.path_with_namespace,
                    repo_name=repo_name,
                    status="error",
                    error=project.error,
                ))
                continue

            out_dir.mkdir(parents=True, exist_ok=True)
            written_files: list[str] = []
            warnings: list[str] = list(project.conversion_warnings)

            # Check if we have a refactored version
            rp = refactored_lookup.get(project.path_with_namespace)

            if rp:
                # Write main orchestrator workflow
                main_path = out_dir / "ci.yml"
                with open(main_path, "w") as f:
                    yaml.dump(rp.main_workflow, f, default_flow_style=False, sort_keys=False, width=120)
                written_files.append(str(main_path))

                # Write reusable workflows
                for rw in rp.reusable_workflows:
                    rw_path = out_dir / rw.filename
                    with open(rw_path, "w") as f:
                        f.write(rw.yaml_content)
                    written_files.append(str(rw_path))

                if rp.composite_action_refs:
                    warnings.append(
                        f"Uses composite actions from {self.library_repo}: "
                        + ", ".join(rp.composite_action_refs)
                    )
            elif project.gha_workflow:
                # Write the monolithic workflow as-is
                main_path = out_dir / "ci.yml"
                with open(main_path, "w") as f:
                    yaml.dump(project.gha_workflow, f, default_flow_style=False, sort_keys=False, width=120)
                written_files.append(str(main_path))
            else:
                entries.append(TransformEntry(
                    project_path=project.path_with_namespace,
                    repo_name=repo_name,
                    status="error",
                    error="no workflow generated",
                ))
                continue

            entries.append(TransformEntry(
                project_path=project.path_with_namespace,
                repo_name=repo_name,
                status="converted",
                workflow_files=written_files,
                warnings=warnings,
            ))

        return entries

    # ------------------------------------------------------------------
    # Actions library
    # ------------------------------------------------------------------

    def _write_actions_library(self, composites: list[CompositeAction]) -> dict[str, str]:
        """Write the ``actions-library`` repo structure."""
        lib_dir = self.output_dir / "actions-library"
        lib_dir.mkdir(parents=True, exist_ok=True)
        files: dict[str, str] = {}

        for ca in composites:
            action_dir = lib_dir / ca.name
            action_dir.mkdir(parents=True, exist_ok=True)
            action_path = action_dir / "action.yml"
            with open(action_path, "w") as f:
                f.write(ca.yaml_content)
            files[f"{ca.name}/action.yml"] = ca.yaml_content

        # Write a README
        readme_lines = [
            f"# {self.library_repo}\n",
            "Central repository of shared GitHub Composite Actions extracted",
            "from the GitLab-to-GitHub group migration.\n",
            "## Available Actions\n",
            "| Action | Description | Used By |",
            "|--------|-------------|---------|",
        ]
        for ca in composites:
            freq = ca.source_pattern.frequency if ca.source_pattern else "—"
            readme_lines.append(f"| `{ca.name}` | {ca.description} | {freq} projects |")

        readme_lines.extend([
            "\n## Usage\n",
            "```yaml",
            "steps:",
            f"  - uses: {self.library_repo}/<action-name>@main",
            "    with:",
            "      sw-root: ${{ vars.SW_ROOT }}",
            "```",
        ])
        readme_path = lib_dir / "README.md"
        readme_content = "\n".join(readme_lines)
        with open(readme_path, "w") as f:
            f.write(readme_content)
        files["README.md"] = readme_content

        logger.info("[Orchestrator] Actions library → %s (%d actions)", lib_dir, len(composites))
        return files

    # ------------------------------------------------------------------
    # Workflow validation
    # ------------------------------------------------------------------

    def _validate_outputs(self, result: OrchestrationResult) -> list[ValidationResult]:
        """Validate all generated workflow files against GH best practices."""
        validator = WorkflowValidator()
        results: list[ValidationResult] = []

        for te in result.transform_entries:
            if te.status != "converted":
                continue
            for wf_path in te.workflow_files:
                vr = validator.validate_file(Path(wf_path))
                results.append(vr)
                if vr.errors:
                    te.warnings.append(
                        f"Validation errors in {Path(wf_path).name}: "
                        + "; ".join(e.message for e in vr.errors)
                    )

        passed = sum(1 for vr in results if vr.passed)
        logger.info(
            "[Orchestrator] Validated %d workflows — %d passed, %d have errors",
            len(results), passed, len(results) - passed,
        )
        return results

    # ------------------------------------------------------------------
    # gh CLI setup scripts
    # ------------------------------------------------------------------

    def _generate_setup_scripts(self, result: OrchestrationResult) -> dict[str, str]:
        """Generate ``gh`` CLI setup scripts for all converted repos.

        Produces per-repo setup scripts, a run-all orchestrator,
        ``dependabot.yml``, and ``CODEOWNERS``.
        """
        plans: list[RepoSetupPlan] = []

        for te in result.transform_entries:
            if te.status != "converted":
                continue

            # Find the project to get extra metadata
            project = next(
                (p for p in self.crawl.all_projects
                 if p.path_with_namespace == te.project_path),
                None,
            )

            environments: list[str] = []
            secrets: list[dict] = []
            variables: list[dict] = []

            # Detect environments from workflow (manual-approval, etc.)
            for wf_path in te.workflow_files:
                try:
                    with open(wf_path) as f:
                        wf = yaml.safe_load(f) or {}
                    for jdata in (wf.get("jobs") or {}).values():
                        if isinstance(jdata, dict):
                            env = jdata.get("environment")
                            if isinstance(env, str) and env not in environments:
                                environments.append(env)
                            elif isinstance(env, dict):
                                ename = env.get("name", "")
                                if ename and ename not in environments:
                                    environments.append(ename)
                except Exception:
                    pass

            # Collect variables/secrets from project metadata
            if project and project.variables_global:
                for k, v in project.variables_global.items():
                    variables.append({"key": k, "value": str(v)})

            plans.append(RepoSetupPlan(
                github_repo=f"{self.github_org}/{te.repo_name}" if self.github_org else te.repo_name,
                github_org=self.github_org or "org",
                repo_name=te.repo_name,
                description=f"Migrated from GitLab: {te.project_path}",
                environments=environments,
                secrets=secrets,
                variables=variables,
            ))

        if not plans:
            return {}

        scripts_dir = self.output_dir / "setup-scripts"
        return generate_migration_scripts(
            plans, scripts_dir, github_org=self.github_org,
        )


# =====================================================================
# Convenience function
# =====================================================================


def run_group_migration(
    crawl_result: CrawlResult,
    *,
    output_dir: str = "output",
    mode: str = "builtin",
    gitlab_url: str = "",
    gitlab_token: str = "",
    github_org: str = "",
    github_token: str = "",
    library_repo: str = "actions-library",
    env_map: dict[str, str] | None = None,
    min_pattern_frequency: int = 2,
    dry_run: bool = True,
) -> OrchestrationResult:
    """One-shot function to run the full group-level migration."""
    orch = ImporterOrchestrator(
        crawl_result,
        output_dir=output_dir,
        mode=mode,
        gitlab_url=gitlab_url,
        gitlab_token=gitlab_token,
        github_org=github_org,
        github_token=github_token,
        library_repo=library_repo,
        env_map=env_map,
        min_pattern_frequency=min_pattern_frequency,
        dry_run=dry_run,
    )
    return orch.run()
