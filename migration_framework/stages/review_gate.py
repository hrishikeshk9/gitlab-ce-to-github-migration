"""
Human-Review Gate — Validation CSV Generation & Pause
======================================================

Runs **after discovery + CI/CD local conversion** (before repos are
pushed to GitHub).  Generates a **CSV file** with one row per repository
containing all migration-relevant details for human review.  The
migration is then **paused** until the reviewer approves (resumes)
via the UI or API.  After resume the remaining stages (users, repos,
validation) execute.

CSV columns (TSV-like layout, but actual CSV):
  gitlab_repo, gitlab_repo_path, group_id, group_name, github_repo,
  github_org, github_repo_path, is_cicd_migrated, is_cicd_dry_run_validated,
  gitlab_users_access_json_str, are_users_mapped, are_all_branches_migrated,
  LFS_count, ineligible_file_paths_str, repo_migration_status,
  repo_migration_comment, repo_migration_action_todos
"""

from __future__ import annotations

import csv
import json
import logging
from io import StringIO
from pathlib import Path

from migration_framework.stages.repo_migration import _github_repo_name

logger = logging.getLogger(__name__)

# CSV columns (the user asked for TSV "format" but CSV file)
CSV_COLUMNS = [
    "gitlab_repo",
    "gitlab_repo_path",
    "group_id",
    "group_name",
    "github_repo",
    "github_org",
    "github_repo_path",
    "is_cicd_migrated",
    "is_cicd_dry_run_validated",
    "gitlab_users_access_json_str",
    "are_users_mapped",
    "are_all_branches_migrated",
    "LFS_count",
    "ineligible_file_paths_str",
    "repo_migration_status",
    "repo_migration_comment",
    "repo_migration_action_todos",
]


def generate_review_csv(
    audit: dict,
    cicd_report: list[dict] | None = None,
    validation_report: dict | None = None,
    github_org: str = "",
    user_mapping: list[dict] | None = None,
    dry_run: bool = True,
) -> str:
    """Build the CSV string from audit + cicd + validation data.

    Returns the CSV string (with header row).
    """
    user_mapping = user_mapping or []
    mapped_gl_users = {m.get("gitlab", "").lower() for m in user_mapping if m.get("github")}

    # Index cicd report by repo name for quick lookup
    cicd_by_repo: dict[str, dict] = {}
    for entry in (cicd_report or []):
        cicd_by_repo[entry.get("repo", "")] = entry

    # Index validation results by repo name
    val_by_repo: dict[str, dict] = {}
    for entry in (validation_report or {}).get("repos", []):
        val_by_repo[entry.get("repo", "")] = entry

    # Build a group-id → group-name map
    group_map: dict[int, str] = {}
    for g in audit.get("groups", []):
        group_map[g["id"]] = g.get("name", g.get("path", ""))

    # Project members by project id
    project_members: dict[str, list] = audit.get("project_members", {})
    # Group members by group id
    group_members: dict[str, list] = audit.get("group_members", {})

    # Repo details by project id
    repo_details: dict[str, dict] = audit.get("repo_details", {})

    # Project CICD details by project id
    project_cicd: dict[str, dict] = audit.get("project_cicd", {})

    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS)
    writer.writeheader()

    for project in audit.get("projects", []):
        pid = project["id"]
        pid_str = str(pid)
        repo_name = _github_repo_name(project)
        path_with_ns = project.get("path_with_namespace", "")
        namespace = project.get("namespace", {})
        group_id = namespace.get("id", "")
        group_name = group_map.get(namespace.get("parent_id", group_id), namespace.get("name", ""))
        # If the namespace id maps to a group, use it
        if group_id and isinstance(group_id, int) and group_id in group_map:
            group_name = group_map[group_id]

        # Users with access
        members = project_members.get(pid_str, [])
        # Also include inherited group members
        parent_group_id = namespace.get("parent_id") or namespace.get("id")
        if parent_group_id:
            members = members + group_members.get(str(parent_group_id), [])
        # Deduplicate by username
        seen_users: set[str] = set()
        unique_members: list[dict] = []
        for m in members:
            uname = m.get("username", "")
            if uname and uname not in seen_users:
                seen_users.add(uname)
                unique_members.append({
                    "username": uname,
                    "access_level": m.get("access_level", 0),
                })
        users_json = json.dumps(unique_members, separators=(",", ":"))

        # Check if all users are mapped
        all_mapped = all(
            u["username"].lower() in mapped_gl_users for u in unique_members
        ) if unique_members else False

        # CICD status
        cicd_entry = cicd_by_repo.get(repo_name, {})
        ci_status = cicd_entry.get("status", "")
        cd = project_cicd.get(pid_str, {})
        has_ci = cd.get("has_ci_file", False)

        is_cicd_migrated = ci_status in ("converted", "converted_with_warnings")
        is_cicd_validated = False

        # Validation status
        val_entry = val_by_repo.get(repo_name, {})
        is_cicd_validated = val_entry.get("pass", False)

        # Branch check
        rd = repo_details.get(pid_str, {})
        branch_count = rd.get("branch_count", 0)
        val_branches = val_entry.get("checks", {}).get("branches", {})
        all_branches = val_branches.get("match", dry_run)

        # LFS
        has_lfs = rd.get("has_lfs", False)
        lfs_count = 1 if has_lfs else 0

        # Ineligible file paths (placeholder — could be extended)
        ineligible: list[str] = []
        # Check for files > 100MB, etc. (heuristic: if LFS is used, note it)
        if has_lfs:
            ineligible.append("LFS objects require GitHub LFS quota")

        # Migration status
        migration_status = "pending_review"
        migration_comment = ""
        action_todos: list[str] = []

        if not has_ci:
            migration_comment = "No .gitlab-ci.yml found"
        elif ci_status == "parse_error":
            migration_status = "needs_attention"
            migration_comment = "CI/CD YAML parse error"
            action_todos.append("Fix .gitlab-ci.yml syntax before re-running")
        elif ci_status == "converted_with_warnings":
            warnings = cicd_entry.get("warnings", [])
            migration_comment = f"{len(warnings)} warnings during conversion"
            if any("manual" in w.lower() for w in warnings):
                action_todos.append("Configure GitHub Environment reviewers for manual gates")
            if any("codecov" in w.lower() for w in warnings):
                action_todos.append("Set CODECOV_TOKEN secret in GitHub repo settings")
            if any("docker" in w.lower() for w in warnings):
                action_todos.append("Verify GHCR permissions and docker/build-push-action config")

        if not all_mapped and unique_members:
            action_todos.append("Map remaining GitLab users to GitHub accounts")

        if has_lfs:
            action_todos.append("Ensure GitHub LFS quota is sufficient")

        github_repo_path = f"{github_org}/{repo_name}" if github_org else repo_name

        row = {
            "gitlab_repo": project.get("name", ""),
            "gitlab_repo_path": path_with_ns,
            "group_id": group_id,
            "group_name": group_name,
            "github_repo": repo_name,
            "github_org": github_org,
            "github_repo_path": github_repo_path,
            "is_cicd_migrated": str(is_cicd_migrated),
            "is_cicd_dry_run_validated": str(is_cicd_validated),
            "gitlab_users_access_json_str": users_json,
            "are_users_mapped": str(all_mapped),
            "are_all_branches_migrated": str(all_branches),
            "LFS_count": str(lfs_count),
            "ineligible_file_paths_str": "; ".join(ineligible) if ineligible else "",
            "repo_migration_status": migration_status,
            "repo_migration_comment": migration_comment,
            "repo_migration_action_todos": "; ".join(action_todos) if action_todos else "",
        }
        writer.writerow(row)

    return buf.getvalue()


class ReviewGateStage:
    """
    Generates the human-review CSV from discovery + CICD data.
    Does NOT pause the migration itself — pausing is handled by the
    orchestrator in api.py which checks for 'awaiting_review' status.
    """

    def __init__(self, config):
        self.config = config
        self.output_dir = Path(config.get("output_dir", "output"))
        self.dry_run = config.get("options", {}).get("dry_run", True)
        gh_cfg = config.get("github", {})
        self.github_org = gh_cfg.get("org", "")
        self.user_mapping = config.get("user_mapping", [])

    def execute(self) -> bool:
        logger.info("[ReviewGate] Generating human-review CSV …")

        # Load audit report
        audit_path = self.output_dir / "audit_report.json"
        if not audit_path.exists():
            logger.error("[ReviewGate] No audit_report.json found — run discovery first")
            return False
        with open(audit_path) as f:
            audit = json.load(f)

        # Load CICD conversion report (JSON format)
        cicd_report = self._load_cicd_report()

        # Load validation report
        val_report = self._load_validation_report()

        csv_content = generate_review_csv(
            audit=audit,
            cicd_report=cicd_report,
            validation_report=val_report,
            github_org=self.github_org,
            user_mapping=self.user_mapping,
            dry_run=self.dry_run,
        )

        # Write CSV
        csv_path = self.output_dir / "migration_review.csv"
        csv_path.write_text(csv_content)
        logger.info("[ReviewGate] Review CSV → %s (%d repos)",
                     csv_path, csv_content.count("\n") - 1)

        return True

    def _load_cicd_report(self) -> list[dict]:
        """Load CICD conversion results from the JSON report."""
        path = self.output_dir / "cicd_conversion_report.json"
        if path.exists():
            try:
                with open(path) as f:
                    data = json.load(f)
                return data if isinstance(data, list) else data.get("repos", [])
            except Exception:
                pass

        # Fallback: parse the Markdown report (less structured)
        md_path = self.output_dir / "cicd_conversion_report.md"
        if not md_path.exists():
            return []

        results: list[dict] = []
        for line in md_path.read_text().splitlines():
            if line.startswith("|") and not line.startswith("| Repo") and not line.startswith("|---"):
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 4:
                    repo = parts[1]
                    status = parts[2]
                    warnings_str = parts[3] if len(parts) > 3 else ""
                    results.append({
                        "repo": repo,
                        "status": status,
                        "warnings": [w.strip() for w in warnings_str.split(";") if w.strip()],
                    })
        return results

    def _load_validation_report(self) -> dict | None:
        path = self.output_dir / "validation_report.json"
        if path.exists():
            try:
                with open(path) as f:
                    return json.load(f)
            except Exception:
                pass
        return None
