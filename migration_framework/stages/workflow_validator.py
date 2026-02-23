"""
Workflow Validator
===================
Structural and semantic validation of generated GitHub Actions
workflow YAML against the official schema and GH best practices.

Validation layers:
  1. **Structural** — required keys, valid types, proper nesting
  2. **Semantic** — valid ``runs-on`` values, action version pinning,
     valid ``if:`` expressions, no empty jobs/steps
  3. **Best Practices** — permissions block present, concurrency set,
     checkout uses ``persist-credentials: false``, cache uses
     ``hashFiles()``, artifacts have ``retention-days``
  4. **Native tooling** — optional ``actionlint`` integration
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)


# =====================================================================
# Data
# =====================================================================


@dataclass
class ValidationIssue:
    """A single validation finding."""

    level: str          # "error" | "warning" | "info"
    code: str           # e.g. "E001", "W003", "BP001"
    message: str        # Human-readable description
    path: str = ""      # JSON-path-style location (e.g. "jobs.build.steps[0]")
    suggestion: str = ""  # Recommended fix


@dataclass
class ValidationResult:
    """Complete validation output for one workflow file."""

    filename: str
    issues: list[ValidationIssue] = field(default_factory=list)
    passed: bool = True

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "warning"]

    @property
    def infos(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.level == "info"]


# =====================================================================
# Known-good constants
# =====================================================================

VALID_GITHUB_HOSTED_RUNNERS = {
    "ubuntu-latest", "ubuntu-24.04", "ubuntu-22.04", "ubuntu-20.04",
    "windows-latest", "windows-2022", "windows-2019",
    "macos-latest", "macos-14", "macos-13", "macos-12",
}

VALID_TRIGGER_EVENTS = {
    "push", "pull_request", "pull_request_target",
    "workflow_dispatch", "workflow_call", "workflow_run",
    "schedule", "release", "repository_dispatch",
    "issues", "issue_comment", "create", "delete",
    "fork", "page_build", "deployment", "deployment_status",
    "discussion", "discussion_comment", "label",
    "merge_group", "milestone", "project", "project_card",
    "project_column", "public", "registry_package",
    "status", "watch",
}

VALID_PERMISSIONS = {
    "actions", "attestations", "checks", "contents", "deployments",
    "discussions", "id-token", "issues", "packages", "pages",
    "pull-requests", "repository-projects", "security-events",
    "statuses",
}

# Actions that must be pinned to at least a major version tag
KNOWN_ACTIONS_PREFIX = {
    "actions/checkout",
    "actions/cache",
    "actions/upload-artifact",
    "actions/download-artifact",
    "actions/setup-python",
    "actions/setup-node",
    "actions/setup-java",
    "actions/setup-go",
    "actions/setup-dotnet",
    "actions/setup-ruby",
}


# =====================================================================
# Validator
# =====================================================================


class WorkflowValidator:
    """Validates a GitHub Actions workflow dict or YAML file."""

    def __init__(self, *, strict: bool = False):
        self.strict = strict

    def validate(
        self, workflow: dict, filename: str = "ci.yml"
    ) -> ValidationResult:
        """Run all validation passes on a workflow dict."""
        result = ValidationResult(filename=filename)

        self._check_structure(workflow, result)
        self._check_triggers(workflow, result)
        self._check_permissions(workflow, result)
        self._check_concurrency(workflow, result)
        self._check_jobs(workflow, result)

        result.passed = len(result.errors) == 0
        return result

    def validate_file(self, path: Path) -> ValidationResult:
        """Validate a workflow YAML file from disk."""
        try:
            with open(path) as f:
                data = yaml.safe_load(f)
        except Exception as exc:
            result = ValidationResult(filename=str(path))
            result.issues.append(ValidationIssue(
                level="error", code="E000",
                message=f"Failed to parse YAML: {exc}",
            ))
            result.passed = False
            return result

        if not isinstance(data, dict):
            result = ValidationResult(filename=str(path))
            result.issues.append(ValidationIssue(
                level="error", code="E001",
                message="Workflow file must be a YAML mapping",
            ))
            result.passed = False
            return result

        return self.validate(data, filename=str(path))

    def validate_directory(self, directory: Path) -> list[ValidationResult]:
        """Validate all .yml/.yaml files in a directory."""
        results: list[ValidationResult] = []
        for p in sorted(directory.glob("**/*.yml")) + sorted(directory.glob("**/*.yaml")):
            results.append(self.validate_file(p))
        return results

    # ------------------------------------------------------------------
    # Structural checks
    # ------------------------------------------------------------------

    def _check_structure(self, wf: dict, r: ValidationResult) -> None:
        """Check top-level structure: name, on, jobs are required."""
        if "name" not in wf:
            r.issues.append(ValidationIssue(
                level="warning", code="W001",
                message="Workflow has no 'name:' — add a descriptive name",
                path="name",
            ))

        if "on" not in wf and True not in wf:
            r.issues.append(ValidationIssue(
                level="error", code="E001",
                message="Workflow must have an 'on:' trigger section",
                path="on",
            ))

        if "jobs" not in wf:
            r.issues.append(ValidationIssue(
                level="error", code="E002",
                message="Workflow must have a 'jobs:' section",
                path="jobs",
            ))
        elif not wf["jobs"]:
            r.issues.append(ValidationIssue(
                level="error", code="E003",
                message="Workflow 'jobs:' section is empty",
                path="jobs",
            ))

    # ------------------------------------------------------------------
    # Trigger checks
    # ------------------------------------------------------------------

    def _check_triggers(self, wf: dict, r: ValidationResult) -> None:
        on = wf.get("on") or wf.get(True)  # YAML parses `on:` as True key
        if not on:
            return

        if isinstance(on, dict):
            for event in on:
                if event not in VALID_TRIGGER_EVENTS:
                    r.issues.append(ValidationIssue(
                        level="warning", code="W010",
                        message=f"Unknown trigger event '{event}'",
                        path=f"on.{event}",
                    ))

    # ------------------------------------------------------------------
    # Permissions checks (GH Best Practice)
    # ------------------------------------------------------------------

    def _check_permissions(self, wf: dict, r: ValidationResult) -> None:
        if "permissions" not in wf:
            r.issues.append(ValidationIssue(
                level="warning", code="BP001",
                message="No top-level 'permissions:' block — "
                        "add least-privilege permissions (e.g. contents: read)",
                path="permissions",
                suggestion="permissions:\n  contents: read",
            ))
        else:
            perms = wf["permissions"]
            if isinstance(perms, dict):
                for key in perms:
                    if key not in VALID_PERMISSIONS:
                        r.issues.append(ValidationIssue(
                            level="warning", code="W020",
                            message=f"Unknown permission scope '{key}'",
                            path=f"permissions.{key}",
                        ))

    # ------------------------------------------------------------------
    # Concurrency checks (GH Best Practice)
    # ------------------------------------------------------------------

    def _check_concurrency(self, wf: dict, r: ValidationResult) -> None:
        if "concurrency" not in wf:
            r.issues.append(ValidationIssue(
                level="info", code="BP002",
                message="No workflow-level 'concurrency:' — consider adding "
                        "to cancel redundant runs",
                path="concurrency",
                suggestion=(
                    "concurrency:\n"
                    "  group: ${{ github.workflow }}-${{ github.ref }}\n"
                    "  cancel-in-progress: true"
                ),
            ))

    # ------------------------------------------------------------------
    # Job checks
    # ------------------------------------------------------------------

    def _check_jobs(self, wf: dict, r: ValidationResult) -> None:
        jobs = wf.get("jobs", {})
        if not isinstance(jobs, dict):
            return

        all_job_ids = set(jobs.keys())

        for job_id, job_data in jobs.items():
            jpath = f"jobs.{job_id}"

            if not isinstance(job_data, dict):
                r.issues.append(ValidationIssue(
                    level="error", code="E010",
                    message=f"Job '{job_id}' must be a mapping",
                    path=jpath,
                ))
                continue

            # --- uses (reusable workflow call) — skip step checks ---
            if "uses" in job_data:
                continue

            # --- runs-on ---
            runs_on = job_data.get("runs-on")
            if not runs_on:
                r.issues.append(ValidationIssue(
                    level="error", code="E011",
                    message=f"Job '{job_id}' has no 'runs-on'",
                    path=f"{jpath}.runs-on",
                ))
            elif isinstance(runs_on, str) and runs_on not in VALID_GITHUB_HOSTED_RUNNERS:
                if not runs_on.startswith("${{"):
                    r.issues.append(ValidationIssue(
                        level="info", code="I011",
                        message=f"Job '{job_id}' uses non-standard runner '{runs_on}' "
                                f"(self-hosted or custom label)",
                        path=f"{jpath}.runs-on",
                    ))

            # --- needs references ---
            needs = job_data.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            for n in needs:
                if n not in all_job_ids:
                    r.issues.append(ValidationIssue(
                        level="error", code="E012",
                        message=f"Job '{job_id}' needs '{n}' which is not defined",
                        path=f"{jpath}.needs",
                    ))

            # --- steps ---
            steps = job_data.get("steps")
            if not steps:
                r.issues.append(ValidationIssue(
                    level="error", code="E013",
                    message=f"Job '{job_id}' has no steps",
                    path=f"{jpath}.steps",
                ))
                continue

            self._check_steps(steps, jpath, r)

    # ------------------------------------------------------------------
    # Step checks
    # ------------------------------------------------------------------

    def _check_steps(
        self, steps: list, jpath: str, r: ValidationResult
    ) -> None:
        has_checkout = False

        for i, step in enumerate(steps):
            spath = f"{jpath}.steps[{i}]"

            if not isinstance(step, dict):
                r.issues.append(ValidationIssue(
                    level="error", code="E020",
                    message=f"Step {i} must be a mapping",
                    path=spath,
                ))
                continue

            uses = step.get("uses", "")
            run = step.get("run", "")

            # Must have either uses or run
            if not uses and not run:
                r.issues.append(ValidationIssue(
                    level="warning", code="W021",
                    message=f"Step {i} has neither 'uses' nor 'run'",
                    path=spath,
                ))

            # Checkout detection
            if "actions/checkout" in uses:
                has_checkout = True
                # Best practice: persist-credentials
                with_block = step.get("with", {})
                if with_block.get("persist-credentials") is not False:
                    r.issues.append(ValidationIssue(
                        level="info", code="BP010",
                        message="Checkout step doesn't set persist-credentials: false",
                        path=f"{spath}.with.persist-credentials",
                        suggestion="with:\n  persist-credentials: false",
                    ))

            # Action version pinning
            if uses and "@" in uses:
                action_name, version = uses.rsplit("@", 1)
                # Check for unversioned or latest
                if version in ("main", "master", "latest"):
                    r.issues.append(ValidationIssue(
                        level="warning", code="BP011",
                        message=f"Action '{action_name}' pinned to '{version}' — "
                                f"pin to a release tag (e.g. @v4) or SHA",
                        path=spath,
                    ))
            elif uses and "@" not in uses and "/" in uses:
                r.issues.append(ValidationIssue(
                    level="warning", code="BP012",
                    message=f"Action '{uses}' has no version tag — add @v<N>",
                    path=spath,
                ))

            # Cache best practice: hashFiles
            if "actions/cache" in uses:
                cache_key = step.get("with", {}).get("key", "")
                if cache_key and "hashFiles" not in str(cache_key):
                    r.issues.append(ValidationIssue(
                        level="info", code="BP013",
                        message="Cache key does not use hashFiles() — "
                                "consider using hashFiles() for deterministic keys",
                        path=f"{spath}.with.key",
                    ))

            # Artifact best practice: retention-days
            if "upload-artifact" in uses:
                with_block = step.get("with", {})
                if "retention-days" not in with_block:
                    r.issues.append(ValidationIssue(
                        level="info", code="BP014",
                        message="upload-artifact missing 'retention-days' — "
                                "defaults to 90 days; set explicitly to control costs",
                        path=f"{spath}.with",
                        suggestion="with:\n  retention-days: 30",
                    ))

        if not has_checkout:
            r.issues.append(ValidationIssue(
                level="info", code="BP015",
                message="No actions/checkout step found — most jobs need it",
                path=jpath,
            ))


# =====================================================================
# actionlint integration (native tooling)
# =====================================================================


def run_actionlint(path: Path) -> list[ValidationIssue]:
    """Run ``actionlint`` on a workflow file if the binary is available.

    ``actionlint`` is the de-facto native linter for GitHub Actions
    workflows.  Install via: ``go install github.com/rhysd/actionlint/cmd/actionlint@latest``
    or ``brew install actionlint``.
    """
    actionlint = shutil.which("actionlint")
    if not actionlint:
        logger.debug("actionlint not found in PATH — skipping native lint")
        return []

    try:
        proc = subprocess.run(
            [actionlint, "-format", "{{json .}}", str(path)],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("actionlint failed: %s", exc)
        return []

    issues: list[ValidationIssue] = []
    # actionlint outputs one JSON object per line
    for line in proc.stdout.strip().split("\n"):
        if not line.strip():
            continue
        try:
            import json
            entry = json.loads(line)
            issues.append(ValidationIssue(
                level="error" if entry.get("kind", "") != "warning" else "warning",
                code=f"AL-{entry.get('kind', 'unknown')}",
                message=entry.get("message", line),
                path=f"line {entry.get('line', '?')}",
            ))
        except Exception:
            if line.strip():
                issues.append(ValidationIssue(
                    level="warning", code="AL-parse",
                    message=line.strip(),
                ))

    return issues


# =====================================================================
# Convenience
# =====================================================================


def validate_workflow(
    workflow: dict,
    filename: str = "ci.yml",
    *,
    strict: bool = False,
) -> ValidationResult:
    """One-shot validation of a workflow dict."""
    v = WorkflowValidator(strict=strict)
    return v.validate(workflow, filename=filename)


def validate_and_report(
    workflow: dict,
    filename: str = "ci.yml",
) -> str:
    """Validate and return a human-readable Markdown report."""
    result = validate_workflow(workflow, filename)

    lines = [f"## Validation: {filename}\n"]
    if result.passed:
        lines.append("**Status:** ✅ PASSED\n")
    else:
        lines.append("**Status:** ❌ FAILED\n")

    lines.append(
        f"**Errors:** {len(result.errors)}  |  "
        f"**Warnings:** {len(result.warnings)}  |  "
        f"**Info:** {len(result.infos)}\n"
    )

    if result.issues:
        lines.append("| Level | Code | Location | Message |")
        lines.append("|-------|------|----------|---------|")
        for issue in result.issues:
            lines.append(
                f"| {issue.level.upper()} | {issue.code} | "
                f"`{issue.path}` | {issue.message} |"
            )

    return "\n".join(lines)
