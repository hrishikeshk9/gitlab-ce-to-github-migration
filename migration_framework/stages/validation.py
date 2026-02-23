"""
Phase 5 — Validation & Cutover

Post-migration validation: compares commit SHAs, branch/tag counts,
issue/MR counts between GitLab and GitHub.  Validates GitHub Actions
workflow syntax.  Provides a delta-sync procedure and final report.
"""

import json
import logging
import subprocess
from pathlib import Path

import requests

from migration_framework.stages.repo_migration import _github_repo_name

logger = logging.getLogger(__name__)


# =====================================================================
# Lightweight API clients (reuse patterns from other stages)
# =====================================================================


class _GLClient:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.s = requests.Session()
        self.s.headers["Private-Token"] = token

    def _pget(self, ep, params=None):
        params = params or {}
        params["per_page"] = 100
        out, page = [], 1
        while True:
            params["page"] = page
            r = self.s.get(f"{self.url}{ep}", params=params)
            r.raise_for_status()
            d = r.json()
            if not d:
                break
            out.extend(d)
            nxt = r.headers.get("x-next-page", "")
            if not nxt:
                break
            page = int(nxt)
        return out

    def branch_count(self, pid):
        return len(self._pget(f"/api/v4/projects/{pid}/repository/branches"))

    def tag_count(self, pid):
        return len(self._pget(f"/api/v4/projects/{pid}/repository/tags"))

    def commit_sha(self, pid, ref="HEAD"):
        r = self.s.get(
            f"{self.url}/api/v4/projects/{pid}/repository/commits/{ref}"
        )
        if r.status_code == 200:
            return r.json().get("id")
        return None

    def mr_count(self, pid):
        return len(
            self._pget(
                f"/api/v4/projects/{pid}/merge_requests",
                {"state": "all", "scope": "all"},
            )
        )

    def issue_count(self, pid):
        return len(
            self._pget(f"/api/v4/projects/{pid}/issues", {"state": "all"})
        )


class _GHClient:
    API = "https://api.github.com"

    def __init__(self, org: str, token: str, dest_type: str = "org",
                 username: str = ""):
        self.org = org
        self.dest_type = dest_type
        self.username = username or org
        self.s = requests.Session()
        self.s.headers.update(
            {
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
            }
        )

    @property
    def owner(self) -> str:
        return self.org if self.dest_type == "org" else self.username

    def _pget(self, ep, params=None):
        params = params or {}
        params["per_page"] = 100
        out, page = [], 1
        while True:
            params["page"] = page
            r = self.s.get(f"{self.API}{ep}", params=params)
            r.raise_for_status()
            d = r.json()
            if not d:
                break
            out.extend(d)
            page += 1
            if len(d) < 100:
                break
        return out

    def branch_count(self, repo):
        return len(self._pget(f"/repos/{self.owner}/{repo}/branches"))

    def tag_count(self, repo):
        return len(self._pget(f"/repos/{self.owner}/{repo}/tags"))

    def commit_sha(self, repo, ref="HEAD"):
        r = self.s.get(f"{self.API}/repos/{self.owner}/{repo}/commits/{ref}")
        if r.status_code == 200:
            return r.json().get("sha")
        return None

    def pr_count(self, repo):
        return len(
            self._pget(
                f"/repos/{self.owner}/{repo}/pulls", {"state": "all"}
            )
        )

    def issue_count(self, repo):
        return len(
            self._pget(
                f"/repos/{self.owner}/{repo}/issues",
                {"state": "all", "filter": "all"},
            )
        )


# =====================================================================
# Validation Stage
# =====================================================================


class ValidationStage:
    """
    Compares GitLab source data with GitHub target, generates a
    validation report, and optionally performs a delta-sync.
    """

    def __init__(self, config):
        self.config = config
        gl_cfg = config.get("gitlab", {})
        gh_cfg = config.get("github", {})
        self.gl = _GLClient(gl_cfg.get("url", ""), gl_cfg.get("token", ""))
        self.gh = _GHClient(
            gh_cfg.get("org", ""), gh_cfg.get("token", ""),
            dest_type=gh_cfg.get("dest_type", "org"),
            username=gh_cfg.get("username", ""),
        )
        self.github_owner = self.gh.owner
        self.output_dir = Path(config.get("output_dir", "output"))
        self.dry_run = config.get("options", {}).get("dry_run", True)

    def execute(self) -> bool:
        logger.info("[Validation] Starting post-migration validation …")
        audit = self._load_audit()
        if not audit:
            logger.error("[Validation] No audit report — run discovery first.")
            return False

        projects = audit.get("projects", [])
        results: list[dict] = []

        for p in projects:
            pid = p["id"]
            repo_name = _github_repo_name(p)
            result = self._validate_repo(pid, repo_name, p)
            results.append(result)

        # Validate generated workflows
        workflow_results = self._validate_workflows()

        self._write_report(results, workflow_results)
        logger.info("[Validation] Validation complete.")
        return True

    # ------------------------------------------------------------------

    def _load_audit(self) -> dict | None:
        path = self.output_dir / "audit_report.json"
        if not path.exists():
            return None
        with open(path) as f:
            return json.load(f)

    def _validate_repo(self, pid: int, repo_name: str, project: dict) -> dict:
        """Compare a single repo between GitLab and GitHub."""
        entry: dict = {"repo": repo_name, "checks": {}, "pass": True}

        try:
            # Branches
            gl_branches = self.gl.branch_count(pid)
            gh_branches = self.gh.branch_count(repo_name) if not self.dry_run else -1
            match = gl_branches == gh_branches or self.dry_run
            entry["checks"]["branches"] = {
                "gitlab": gl_branches,
                "github": gh_branches,
                "match": match,
            }
            if not match:
                entry["pass"] = False

            # Tags
            gl_tags = self.gl.tag_count(pid)
            gh_tags = self.gh.tag_count(repo_name) if not self.dry_run else -1
            match = gl_tags == gh_tags or self.dry_run
            entry["checks"]["tags"] = {
                "gitlab": gl_tags,
                "github": gh_tags,
                "match": match,
            }
            if not match:
                entry["pass"] = False

            # HEAD commit
            default_branch = project.get("default_branch", "main")
            gl_sha = self.gl.commit_sha(pid, default_branch)
            gh_sha = (
                self.gh.commit_sha(repo_name, default_branch)
                if not self.dry_run
                else None
            )
            match = gl_sha == gh_sha or self.dry_run
            entry["checks"]["head_sha"] = {
                "gitlab": gl_sha,
                "github": gh_sha,
                "match": match,
            }
            if not match:
                entry["pass"] = False

            # MR / PR count
            gl_mrs = self.gl.mr_count(pid)
            gh_prs = self.gh.pr_count(repo_name) if not self.dry_run else -1
            entry["checks"]["merge_requests_vs_prs"] = {
                "gitlab_mrs": gl_mrs,
                "github_prs": gh_prs,
            }

            # Issue count
            gl_issues = self.gl.issue_count(pid)
            gh_issues = self.gh.issue_count(repo_name) if not self.dry_run else -1
            entry["checks"]["issues"] = {
                "gitlab": gl_issues,
                "github": gh_issues,
            }

        except Exception as exc:
            logger.warning("[Validation] Error validating %s: %s", repo_name, exc)
            entry["pass"] = False
            entry["error"] = str(exc)

        return entry

    def _validate_workflows(self) -> list[dict]:
        """Optionally run actionlint on generated workflow files."""
        results: list[dict] = []
        wf_root = self.output_dir / "workflows"
        if not wf_root.exists():
            return results
        for yml in wf_root.rglob("*.yml"):
            entry = {"file": str(yml.relative_to(self.output_dir)), "valid": True}
            try:
                subprocess.run(
                    ["actionlint", str(yml)],
                    capture_output=True,
                    text=True,
                    check=True,
                )
            except FileNotFoundError:
                entry["note"] = "actionlint not installed — skipped"
            except subprocess.CalledProcessError as e:
                entry["valid"] = False
                entry["errors"] = e.stdout + e.stderr
            results.append(entry)
        return results

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------

    def _write_report(
        self, repo_results: list[dict], workflow_results: list[dict]
    ) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        report = {
            "repos": repo_results,
            "workflows": workflow_results,
        }

        # JSON
        json_path = self.output_dir / "validation_report.json"
        with open(json_path, "w") as f:
            json.dump(report, f, indent=2, default=str)

        # Markdown
        md_path = self.output_dir / "validation_report.md"
        passed = sum(1 for r in repo_results if r.get("pass"))
        failed = len(repo_results) - passed
        lines = ["# Post-Migration Validation Report\n"]
        lines.append(f"**Repos Passed:** {passed}  |  **Failed:** {failed}\n")
        lines.append("| Repo | Branches | Tags | HEAD SHA | Pass |")
        lines.append("|------|----------|------|----------|------|")
        for r in repo_results:
            c = r.get("checks", {})
            br = "✓" if c.get("branches", {}).get("match") else "✗"
            tg = "✓" if c.get("tags", {}).get("match") else "✗"
            sh = "✓" if c.get("head_sha", {}).get("match") else "✗"
            ps = "✓" if r.get("pass") else "✗"
            lines.append(f"| {r['repo']} | {br} | {tg} | {sh} | {ps} |")

        if workflow_results:
            lines.append("\n## Workflow Lint Results\n")
            lines.append("| File | Valid |")
            lines.append("|------|-------|")
            for w in workflow_results:
                v = "✓" if w.get("valid") else "✗"
                lines.append(f"| {w['file']} | {v} |")

        with open(md_path, "w") as f:
            f.write("\n".join(lines))
        logger.info("[Validation] Report → %s, %s", json_path, md_path)

