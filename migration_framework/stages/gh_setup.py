"""
GitHub Setup Script Generator
================================
Generates per-repo ``gh`` CLI scripts for post-migration configuration:

  - ``gh repo create`` — create the target repository
  - ``gh api`` — set branch-protection rules
  - ``gh secret set`` / ``gh variable set`` — migrate CI variables
  - ``gh api`` — create environments with protection rules
  - ``dependabot.yml`` — keep actions and dependencies up to date
  - ``CODEOWNERS`` — assign migration team as code-owners

All scripts are pure ``gh`` CLI commands so they can be reviewed,
audited, and run idempotently.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)


# =====================================================================
# Data
# =====================================================================


@dataclass
class RepoSetupPlan:
    """Setup plan for one migrated repository."""

    github_repo: str              # org/repo-name
    github_org: str
    repo_name: str
    description: str = ""
    default_branch: str = "main"
    visibility: str = "private"   # "private" | "public" | "internal"
    topics: list[str] = field(default_factory=list)
    # Secrets / variables from GitLab CI variables
    secrets: list[dict] = field(default_factory=list)
    variables: list[dict] = field(default_factory=list)
    # Environments (e.g. "manual-approval" for when:manual)
    environments: list[str] = field(default_factory=list)
    # Branch protection
    protected_branches: list[str] = field(default_factory=lambda: ["main"])
    require_pr_reviews: int = 1
    require_status_checks: list[str] = field(default_factory=list)
    # Features
    has_wiki: bool = False
    has_issues: bool = True


# =====================================================================
# Script Generator
# =====================================================================


class SetupScriptGenerator:
    """Generates ``gh`` CLI setup scripts for migrated repos."""

    def __init__(
        self,
        github_org: str,
        *,
        default_branch: str = "main",
        visibility: str = "private",
    ):
        self.github_org = github_org
        self.default_branch = default_branch
        self.visibility = visibility

    def generate_repo_script(self, plan: RepoSetupPlan) -> str:
        """Generate a complete ``gh`` CLI setup script for one repo."""
        lines: list[str] = [
            "#!/usr/bin/env bash",
            "# Auto-generated migration setup script",
            f"# Repository: {plan.github_repo}",
            "# Review before running — idempotent where possible",
            "set -euo pipefail\n",
            f'REPO="{plan.github_repo}"',
            f'ORG="{plan.github_org}"',
            f'DEFAULT_BRANCH="{plan.default_branch}"\n',
        ]

        # 1. Create repo
        lines.extend(self._create_repo(plan))
        # 2. Set topics
        lines.extend(self._set_topics(plan))
        # 3. Secrets & variables
        lines.extend(self._set_secrets_and_vars(plan))
        # 4. Environments
        lines.extend(self._create_environments(plan))
        # 5. Branch protection
        lines.extend(self._set_branch_protection(plan))
        # 6. Summary
        lines.extend([
            '\necho "✅ Setup complete for $REPO"',
            f'echo "   Branch protection: {", ".join(plan.protected_branches)}"',
            f'echo "   Environments: {", ".join(plan.environments) or "none"}"',
            f'echo "   Secrets: {len(plan.secrets)}, Variables: {len(plan.variables)}"',
        ])

        return "\n".join(lines) + "\n"

    def generate_dependabot_yml(
        self, ecosystems: list[str] | None = None
    ) -> str:
        """Generate a ``dependabot.yml`` for keeping actions up to date.

        GH Best Practice: always include ``github-actions`` ecosystem to
        keep action versions current and patched.
        """
        if ecosystems is None:
            ecosystems = ["github-actions"]

        doc: dict[str, Any] = {
            "version": 2,
            "updates": [],
        }
        for eco in ecosystems:
            entry: dict[str, Any] = {
                "package-ecosystem": eco,
                "directory": "/" if eco != "github-actions" else "/",
                "schedule": {"interval": "weekly"},
            }
            if eco == "github-actions":
                entry["directory"] = "/"
                entry["labels"] = ["dependencies", "github-actions"]
                entry["commit-message"] = {"prefix": "ci"}
            doc["updates"].append(entry)

        return yaml.dump(doc, default_flow_style=False, sort_keys=False)

    def generate_codeowners(
        self, teams: list[str] | None = None
    ) -> str:
        """Generate a ``CODEOWNERS`` file for the migrated repo."""
        if not teams:
            teams = [f"@{self.github_org}/migration-team"]

        owners = " ".join(teams)
        lines = [
            "# Auto-generated CODEOWNERS from migration",
            f"* {owners}",
            f".github/ {owners}",
        ]
        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------
    # Script sections
    # ------------------------------------------------------------------

    def _create_repo(self, plan: RepoSetupPlan) -> list[str]:
        lines = [
            "# ── Create repository ─────────────────────────────────",
            f'echo "Creating $REPO …"',
            "gh repo create \"$REPO\" \\",
            f'  --{plan.visibility} \\',
        ]
        if plan.description:
            lines.append(f'  --description "{plan.description}" \\')
        lines.extend([
            "  --confirm 2>/dev/null || echo 'Repo already exists'\n",
        ])
        return lines

    def _set_topics(self, plan: RepoSetupPlan) -> list[str]:
        if not plan.topics:
            return []
        topics = ",".join(plan.topics)
        return [
            "# ── Set topics ────────────────────────────────────────",
            f'gh repo edit "$REPO" --add-topic "{topics}"\n',
        ]

    def _set_secrets_and_vars(self, plan: RepoSetupPlan) -> list[str]:
        lines: list[str] = []

        if plan.secrets:
            lines.append("# ── Secrets ───────────────────────────────────────────")
            for s in plan.secrets:
                key = s.get("key", "UNKNOWN")
                lines.append(
                    f'echo "Set secret {key}…"'
                )
                lines.append(
                    f'echo "${{{{ {key}_VALUE }}}}" | gh secret set "{key}" --repo "$REPO"'
                )
            lines.append("")

        if plan.variables:
            lines.append("# ── Variables ─────────────────────────────────────────")
            for v in plan.variables:
                key = v.get("key", "UNKNOWN")
                value = v.get("value", "")
                lines.append(
                    f'gh variable set "{key}" --repo "$REPO" --body "{value}"'
                )
            lines.append("")

        return lines

    def _create_environments(self, plan: RepoSetupPlan) -> list[str]:
        if not plan.environments:
            return []

        lines = [
            "# ── Environments ──────────────────────────────────────",
        ]
        for env_name in plan.environments:
            lines.extend([
                f'echo "Creating environment: {env_name}…"',
                f"gh api --method PUT \\",
                f'  "repos/$REPO/environments/{env_name}" \\',
                f'  --silent 2>/dev/null || echo "env {env_name} exists"',
            ])

            # For manual-approval environments, add protection rule placeholder
            if "manual" in env_name or "production" in env_name:
                lines.extend([
                    f"# ⚠ Configure required reviewers for '{env_name}' via:",
                    f"#   Settings → Environments → {env_name} → Required reviewers",
                    f'echo "⚠  Configure required reviewers for {env_name} in GitHub UI"',
                ])
        lines.append("")
        return lines

    def _set_branch_protection(self, plan: RepoSetupPlan) -> list[str]:
        lines = [
            "# ── Branch protection ─────────────────────────────────",
        ]
        for branch in plan.protected_branches:
            # Build the protection payload
            payload: dict[str, Any] = {
                "required_status_checks": None,
                "enforce_admins": True,
                "required_pull_request_reviews": {
                    "required_approving_review_count": plan.require_pr_reviews,
                    "dismiss_stale_reviews": True,
                },
                "restrictions": None,
            }
            if plan.require_status_checks:
                payload["required_status_checks"] = {
                    "strict": True,
                    "contexts": plan.require_status_checks,
                }
            import json
            payload_json = json.dumps(payload)

            lines.extend([
                f'echo "Setting branch protection for {branch}…"',
                f"gh api --method PUT \\",
                f"  \"repos/$REPO/branches/{branch}/protection\" \\",
                f"  --input - <<'EOF'",
                payload_json,
                "EOF",
                "",
            ])
        return lines


# =====================================================================
# Batch generator
# =====================================================================


def generate_migration_scripts(
    plans: list[RepoSetupPlan],
    output_dir: Path,
    *,
    github_org: str = "",
) -> dict[str, str]:
    """Generate all setup scripts for a batch of repos.

    Returns dict of ``{filename: content}`` and writes files to disk.
    """
    gen = SetupScriptGenerator(github_org or (plans[0].github_org if plans else "org"))
    output_dir.mkdir(parents=True, exist_ok=True)

    files: dict[str, str] = {}

    # Per-repo scripts
    for plan in plans:
        script = gen.generate_repo_script(plan)
        fname = f"setup-{plan.repo_name}.sh"
        path = output_dir / fname
        with open(path, "w") as f:
            f.write(script)
        path.chmod(0o755)
        files[fname] = script

    # Master run-all script
    run_all_lines = [
        "#!/usr/bin/env bash",
        "# Run all migration setup scripts",
        "set -euo pipefail",
        f'DIR="$(cd "$(dirname "$0")" && pwd)"',
        "",
    ]
    for plan in plans:
        run_all_lines.append(f'echo "── {plan.github_repo} ──"')
        run_all_lines.append(f'"$DIR/setup-{plan.repo_name}.sh"')
        run_all_lines.append("")
    run_all_lines.append('echo "✅ All repos configured"')
    run_all_content = "\n".join(run_all_lines) + "\n"
    run_all_path = output_dir / "run-all-setup.sh"
    with open(run_all_path, "w") as f:
        f.write(run_all_content)
    run_all_path.chmod(0o755)
    files["run-all-setup.sh"] = run_all_content

    # Shared dependabot.yml
    dependabot = gen.generate_dependabot_yml()
    dep_path = output_dir / "dependabot.yml"
    with open(dep_path, "w") as f:
        f.write(dependabot)
    files["dependabot.yml"] = dependabot

    # Shared CODEOWNERS
    codeowners = gen.generate_codeowners()
    co_path = output_dir / "CODEOWNERS"
    with open(co_path, "w") as f:
        f.write(codeowners)
    files["CODEOWNERS"] = codeowners

    logger.info(
        "[SetupGen] Generated %d setup scripts + dependabot.yml + CODEOWNERS → %s",
        len(plans), output_dir,
    )
    return files
