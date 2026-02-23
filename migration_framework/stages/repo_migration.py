"""
Phase 3 — Data Migration (Repositories, MRs, Issues)

Bare-clones every GitLab repo and pushes --mirror to GitHub.
Handles LFS objects, migrates MRs → PRs, Issues → Issues,
labels, and milestones.  Supports parallel execution and
idempotent re-runs.
"""

import copy
import json
import logging
import os
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

logger = logging.getLogger(__name__)


# =====================================================================
# Bash-level helpers (called via subprocess for git operations)
# =====================================================================


def _run(cmd: list[str], cwd: str | None = None, check: bool = True) -> str:
    """Run a shell command and return stdout."""
    # Redact tokens from log output
    safe_cmd = [_redact_token(c) for c in cmd]
    logger.debug("$ %s", " ".join(safe_cmd))
    result = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        logger.warning(
            "Command failed (rc=%d): %s\nSTDERR: %s",
            result.returncode, " ".join(safe_cmd), result.stderr.strip(),
        )
        if check:
            raise subprocess.CalledProcessError(
                result.returncode, safe_cmd,
                output=result.stdout, stderr=result.stderr,
            )
    return result.stdout.strip()


def _redact_token(s: str) -> str:
    """Replace embedded tokens in URLs with ***."""
    import re
    return re.sub(r"(://)[^@]+@", r"\1***@", s)


def mirror_repo(
    gitlab_clone_url: str,
    github_push_url: str,
    has_lfs: bool = False,
    dry_run: bool = True,
) -> bool:
    """
    Bare-clone from GitLab, (optionally) fetch LFS, then push --mirror to GitHub.
    """
    if dry_run:
        logger.info(
            "[DRY-RUN] Would mirror %s → %s (lfs=%s)",
            gitlab_clone_url, github_push_url, has_lfs,
        )
        return True

    with tempfile.TemporaryDirectory(prefix="gl2gh_") as tmpdir:
        repo_dir = os.path.join(tmpdir, "repo.git")

        # 1. Bare clone
        _run(["git", "clone", "--bare", gitlab_clone_url, repo_dir])

        # 2. LFS
        if has_lfs:
            _run(["git", "lfs", "fetch", "--all"], cwd=repo_dir, check=False)

        # 3. Push mirror
        _run(
            ["git", "push", "--mirror", github_push_url],
            cwd=repo_dir,
        )

        # 4. Push LFS to new remote
        if has_lfs:
            _run(
                ["git", "lfs", "push", "--all", github_push_url],
                cwd=repo_dir,
                check=False,
            )

    return True


# =====================================================================
# Naming helper
# =====================================================================


def _github_repo_name(project: dict) -> str:
    """Derive a collision-free GitHub repo name from a GitLab project.

    GitLab supports nested groups (e.g. ``org-alpha/backend/api-gateway``)
    but GitHub has a flat namespace.  We replace ``/`` with ``-`` to
    preserve the full path and avoid collisions::

        org-alpha/backend/api-gateway   → org-alpha-backend-api-gateway
        org-alpha/frontend/api-gateway  → org-alpha-frontend-api-gateway

    Falls back to the plain ``path`` (project slug) if
    ``path_with_namespace`` is unavailable.
    """
    full_path = project.get("path_with_namespace", "").strip()
    if full_path:
        return full_path.replace("/", "-")
    return project.get("path", project["name"])


# =====================================================================
# GitHub data helpers (issues, PRs, labels, milestones)
# =====================================================================


class _GitHubDataClient:
    """Helper to create issues/PRs on GitHub via REST API.

    Supports org and personal account destinations.
    """

    API = "https://api.github.com"

    def __init__(self, org: str, token: str, dry_run: bool = True,
                 dest_type: str = "org", username: str = ""):
        self.org = org
        self.token = token
        self.dry_run = dry_run
        self.dest_type = dest_type
        self.username = username or org
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"token {self.token}",
                "Accept": "application/vnd.github+json",
            }
        )

    @property
    def owner(self) -> str:
        return self.org if self.dest_type == "org" else self.username

    def ensure_repo(self, repo: str, private: bool = True,
                    max_retries: int = 4) -> bool:
        """Create a GitHub repo if it does not already exist.

        Retries with exponential back-off on 403 (secondary rate limit)
        or 429 responses.
        """
        import time as _time

        if self.dry_run:
            logger.info("[DRY-RUN] Would ensure repo %s/%s exists", self.owner, repo)
            return True
        # Check existence first
        resp = self.session.get(f"{self.API}/repos/{self.owner}/{repo}")
        if resp.status_code == 200:
            logger.debug("[GitHub] Repo %s/%s already exists", self.owner, repo)
            return True

        # Create
        if self.dest_type == "org":
            url = f"{self.API}/orgs/{self.owner}/repos"
        else:
            url = f"{self.API}/user/repos"
        payload = {"name": repo, "private": private, "auto_init": False}

        for attempt in range(max_retries + 1):
            resp = self.session.post(url, json=payload)
            if resp.status_code in (200, 201):
                logger.info("[GitHub] Created repo %s/%s", self.owner, repo)
                return True
            if resp.status_code == 422:  # already exists (race condition)
                logger.debug("[GitHub] Repo %s/%s already exists (422)", self.owner, repo)
                return True
            # Secondary rate limit or throttle — back off and retry
            if resp.status_code in (403, 429) and attempt < max_retries:
                retry_after = int(resp.headers.get("Retry-After", 0))
                wait = max(retry_after, 2 ** (attempt + 1))  # 2, 4, 8, 16s
                logger.warning(
                    "[GitHub] Rate-limited creating %s/%s (attempt %d/%d) — "
                    "waiting %ds before retry",
                    self.owner, repo, attempt + 1, max_retries, wait,
                )
                _time.sleep(wait)
                continue
            # Non-retryable error
            break

        logger.error(
            "[GitHub] Failed to create repo %s/%s: %s %s",
            self.owner, repo, resp.status_code, resp.text,
        )
        return False

    def create_label(self, repo: str, name: str, color: str = "ededed") -> bool:
        if self.dry_run:
            return True
        resp = self.session.post(
            f"{self.API}/repos/{self.owner}/{repo}/labels",
            json={"name": name, "color": color},
        )
        return resp.status_code in (200, 201, 422)  # 422 = already exists

    def create_milestone(
        self, repo: str, title: str, state: str = "open", description: str = ""
    ) -> int | None:
        if self.dry_run:
            return -1
        resp = self.session.post(
            f"{self.API}/repos/{self.owner}/{repo}/milestones",
            json={"title": title, "state": state, "description": description},
        )
        if resp.status_code in (200, 201):
            return resp.json().get("number")
        return None

    def create_issue(self, repo: str, **kwargs) -> int | None:
        if self.dry_run:
            logger.info("[DRY-RUN] Would create issue '%s' on %s", kwargs.get("title"), repo)
            return -1
        resp = self.session.post(
            f"{self.API}/repos/{self.owner}/{repo}/issues", json=kwargs
        )
        if resp.status_code in (200, 201):
            return resp.json().get("number")
        logger.warning("Failed to create issue: %s", resp.text)
        return None

    def create_issue_comment(self, repo: str, issue_number: int, body: str) -> bool:
        if self.dry_run:
            return True
        resp = self.session.post(
            f"{self.API}/repos/{self.owner}/{repo}/issues/{issue_number}/comments",
            json={"body": body},
        )
        return resp.status_code in (200, 201)

    def create_pull_request(self, repo: str, **kwargs) -> int | None:
        """Create a PR. kwargs: title, body, head, base, draft."""
        if self.dry_run:
            logger.info("[DRY-RUN] Would create PR '%s' on %s", kwargs.get("title"), repo)
            return -1
        resp = self.session.post(
            f"{self.API}/repos/{self.owner}/{repo}/pulls", json=kwargs
        )
        if resp.status_code in (200, 201):
            return resp.json().get("number")
        logger.warning("Failed to create PR: %s", resp.text)
        return None


# =====================================================================
# GitLab MR / Issue fetcher
# =====================================================================


class _GitLabDataClient:
    """Fetch merge requests, issues, labels, milestones from GitLab."""

    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Private-Token": token})

    def _paginated_get(self, endpoint: str, params: dict | None = None) -> list:
        params = params or {}
        params["per_page"] = 100
        results: list = []
        page = 1
        while True:
            params["page"] = page
            resp = self.session.get(f"{self.url}{endpoint}", params=params)
            resp.raise_for_status()
            data = resp.json()
            if not data:
                break
            results.extend(data)
            nxt = resp.headers.get("x-next-page", "")
            if not nxt:
                break
            page = int(nxt)
        return results

    def list_merge_requests(self, project_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/merge_requests",
            {"state": "all", "scope": "all"},
        )

    def list_mr_notes(self, project_id: int, mr_iid: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/merge_requests/{mr_iid}/notes"
        )

    def list_issues(self, project_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/issues", {"state": "all"}
        )

    def list_issue_notes(self, project_id: int, issue_iid: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/issues/{issue_iid}/notes"
        )

    def list_labels(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/labels")

    def list_milestones(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/milestones")


# =====================================================================
# Repo Migration Stage
# =====================================================================


class RepoMigrationStage:
    """
    Orchestrates the full data migration for all projects discovered
    in the audit report.
    """

    def __init__(self, config):
        self.config = config
        gitlab_cfg = config.get("gitlab", {})
        github_cfg = config.get("github", {})
        opts = config.get("options", {})

        self.dry_run = opts.get("dry_run", True)
        self.concurrency = opts.get("concurrency", 4)

        dest_type = github_cfg.get("dest_type", "org")
        gh_username = github_cfg.get("username", "")

        self.gl = _GitLabDataClient(
            url=gitlab_cfg.get("url", ""),
            token=gitlab_cfg.get("token", ""),
        )
        self.gh = _GitHubDataClient(
            org=github_cfg.get("org", ""),
            token=github_cfg.get("token", ""),
            dry_run=self.dry_run,
            dest_type=dest_type,
            username=gh_username,
        )
        self.github_owner = self.gh.owner
        self.github_token = github_cfg.get("token", "")
        self.gitlab_url = gitlab_cfg.get("url", "").rstrip("/")
        self.gitlab_token = gitlab_cfg.get("token", "")

        self.user_map: dict[str, str] = {
            e["gitlab"]: e["github"] for e in config.get("user_mapping", [])
        }

        self.output_dir = Path(config.get("output_dir", "output"))
        self.state_file = self.output_dir / "migration_state.json"
        self._state_lock = threading.Lock()
        self._state: dict = self._load_state()

    # ------------------------------------------------------------------

    def execute(self) -> bool:
        logger.info("[RepoMigration] Starting data migration …")
        audit = self._load_audit()
        if not audit:
            logger.error("[RepoMigration] No audit_report.json — run discovery first.")
            return False

        projects = audit.get("projects", [])
        repo_details = audit.get("repo_details", {})

        # Parallel mirror
        self._mirror_repos(projects, repo_details)

        # Sequential MR/Issue migration (API-heavy, easier to throttle)
        for p in projects:
            repo_name = _github_repo_name(p)
            pid = p["id"]
            if self._already_done(repo_name, "data"):
                logger.info("[RepoMigration] %s already migrated — skipping", repo_name)
                continue
            if not self._already_done(repo_name, "mirror"):
                logger.info("[RepoMigration] %s not mirrored — skipping data migration", repo_name)
                continue

            try:
                self._migrate_labels(pid, repo_name)
                self._migrate_milestones(pid, repo_name)
                self._migrate_issues(pid, repo_name)
                self._migrate_merge_requests(pid, repo_name)
                self._mark_done(repo_name, "data")
            except Exception as exc:
                logger.error("[RepoMigration] Data migration failed for %s: %s", repo_name, exc)

        self._save_state()
        logger.info("[RepoMigration] Data migration complete.")
        return True

    # ------------------------------------------------------------------
    # State persistence (idempotent re-run)
    # ------------------------------------------------------------------

    def _load_state(self) -> dict:
        if self.state_file.exists():
            with open(self.state_file) as f:
                return json.load(f)
        return {}

    def _save_state(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        with self._state_lock:
            snapshot = copy.deepcopy(self._state)
        with open(self.state_file, "w") as f:
            json.dump(snapshot, f, indent=2)

    def _already_done(self, repo: str, phase: str) -> bool:
        with self._state_lock:
            return self._state.get(repo, {}).get(phase) == "done"

    def _mark_done(self, repo: str, phase: str) -> None:
        with self._state_lock:
            self._state.setdefault(repo, {})[phase] = "done"
        self._save_state()

    # ------------------------------------------------------------------
    # Audit loader
    # ------------------------------------------------------------------

    def _load_audit(self) -> dict | None:
        path = self.output_dir / "audit_report.json"
        if not path.exists():
            return None
        with open(path) as f:
            return json.load(f)

    # ------------------------------------------------------------------
    # Git mirror
    # ------------------------------------------------------------------

    def _mirror_repos(self, projects: list[dict], repo_details: dict) -> None:
        tasks = []
        for p in projects:
            repo_name = _github_repo_name(p)
            if self._already_done(repo_name, "mirror"):
                continue
            # Build clone URL from the configured GitLab URL + path
            # (don't rely on http_url_to_repo which uses GitLab's external_url)
            path_ns = p.get("path_with_namespace", "")
            gl_url = f"{self.gitlab_url}/{path_ns}.git"
            # Embed token for auth
            if self.gitlab_token:
                gl_url = gl_url.replace("://", f"://oauth2:{self.gitlab_token}@", 1)
            gh_url = f"https://{self.github_token}@github.com/{self.github_owner}/{repo_name}.git"
            has_lfs = repo_details.get(str(p["id"]), {}).get("has_lfs", False)
            tasks.append((repo_name, gl_url, gh_url, has_lfs))

        logger.info("[RepoMigration] Mirroring %d repos (concurrency=%d) …", len(tasks), self.concurrency)

        def _do_mirror(args):
            rn, gl, gh, lfs = args
            try:
                # Ensure the GitHub repo exists before pushing
                if not self.gh.ensure_repo(rn, private=True):
                    logger.error("[RepoMigration] Cannot create GitHub repo %s — skipping mirror", rn)
                    return rn, False
                ok = mirror_repo(gl, gh, has_lfs=lfs, dry_run=self.dry_run)
            except Exception as exc:
                logger.error("[RepoMigration] Mirror failed for %s: %s", rn, exc)
                ok = False
            if ok:
                self._mark_done(rn, "mirror")
            return rn, ok

        failed_repos: list[str] = []
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            futures = {pool.submit(_do_mirror, t): t[0] for t in tasks}
            for fut in as_completed(futures):
                name, ok = fut.result()
                status = "✓" if ok else "✗"
                logger.info("[RepoMigration] Mirror %s %s", name, status)
                if not ok:
                    failed_repos.append(name)

        if failed_repos:
            logger.warning(
                "[RepoMigration] %d/%d repos failed to mirror: %s",
                len(failed_repos), len(tasks), ", ".join(failed_repos),
            )

    # ------------------------------------------------------------------
    # Labels & Milestones
    # ------------------------------------------------------------------

    def _migrate_labels(self, project_id: int, repo_name: str) -> None:
        for lbl in self.gl.list_labels(project_id):
            color = lbl.get("color", "#ededed").lstrip("#")
            self.gh.create_label(repo_name, lbl["name"], color=color)

    def _migrate_milestones(self, project_id: int, repo_name: str) -> None:
        for ms in self.gl.list_milestones(project_id):
            state = "open" if ms.get("state") == "active" else "closed"
            self.gh.create_milestone(
                repo_name,
                title=ms["title"],
                state=state,
                description=ms.get("description", ""),
            )

    # ------------------------------------------------------------------
    # Issues
    # ------------------------------------------------------------------

    def _migrate_issues(self, project_id: int, repo_name: str) -> None:
        issues = self.gl.list_issues(project_id)
        logger.info("[RepoMigration] Migrating %d issues for %s", len(issues), repo_name)
        for issue in sorted(issues, key=lambda i: i["iid"]):
            labels = [l for l in issue.get("labels", [])]
            assignees = [
                self.user_map.get(a.get("username", ""), a.get("username", ""))
                for a in issue.get("assignees", [])
            ]
            body = self._attribution_header(issue) + (issue.get("description") or "")
            gh_num = self.gh.create_issue(
                repo_name,
                title=issue["title"],
                body=body,
                labels=labels,
                assignees=assignees,
            )
            if gh_num:
                for note in self.gl.list_issue_notes(project_id, issue["iid"]):
                    if note.get("system"):
                        continue
                    comment = self._attribution_header(note) + (note.get("body") or "")
                    self.gh.create_issue_comment(repo_name, gh_num, comment)

    # ------------------------------------------------------------------
    # Merge Requests → Pull Requests
    # ------------------------------------------------------------------

    def _migrate_merge_requests(self, project_id: int, repo_name: str) -> None:
        mrs = self.gl.list_merge_requests(project_id)
        logger.info("[RepoMigration] Migrating %d MRs for %s", len(mrs), repo_name)
        for mr in sorted(mrs, key=lambda m: m["iid"]):
            head = mr.get("source_branch", "unknown")
            base = mr.get("target_branch", "main")
            body = self._attribution_header(mr) + (mr.get("description") or "")
            labels = mr.get("labels", [])

            gh_num = self.gh.create_pull_request(
                repo_name,
                title=mr["title"],
                body=body,
                head=head,
                base=base,
            )
            if gh_num and gh_num > 0:
                for note in self.gl.list_mr_notes(project_id, mr["iid"]):
                    if note.get("system"):
                        continue
                    comment = self._attribution_header(note) + (note.get("body") or "")
                    self.gh.create_issue_comment(repo_name, gh_num, comment)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _attribution_header(item: dict) -> str:
        author = item.get("author", {}).get("username", "unknown")
        created = item.get("created_at", "")
        return f"*Migrated from GitLab — originally by @{author} on {created}*\n\n"

