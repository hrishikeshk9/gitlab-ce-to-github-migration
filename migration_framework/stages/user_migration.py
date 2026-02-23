"""
Phase 2 — Infrastructure & Identity Mapping

Maps GitLab groups/subgroups → GitHub Teams, GitLab users → GitHub handles,
GitLab roles → GitHub team roles. Creates teams and sets membership via the
GitHub API. Provisions repository-level settings (branch protection, etc.).
"""

import json
import logging
from pathlib import Path

import requests

from migration_framework.stages.repo_migration import _github_repo_name

logger = logging.getLogger(__name__)

# GitLab access level → human label
GITLAB_ACCESS_LEVELS = {
    10: "Guest",
    20: "Reporter",
    30: "Developer",
    40: "Maintainer",
    50: "Owner",
}

# GitLab role → GitHub team permission
ROLE_MAP = {
    "Guest": "pull",       # read
    "Reporter": "triage",
    "Developer": "push",   # write
    "Maintainer": "maintain",
    "Owner": "admin",
}

VISIBILITY_MAP = {
    "public": "public",
    "internal": "private",   # GitHub has no "internal" for non-GHEC
    "private": "private",
}


class GitHubClient:
    """Thin wrapper for GitHub REST API v3 (teams, repos, members).

    Supports two destination types:
      - ``dest_type='org'``      → repos under ``/orgs/{org}/repos``, teams enabled
      - ``dest_type='personal'`` → repos under ``/user/repos``, team ops are no-ops
    """

    API = "https://api.github.com"

    def __init__(self, org: str, token: str, dry_run: bool = True,
                 dest_type: str = "org", username: str = ""):
        self.org = org
        self.token = token
        self.dry_run = dry_run
        self.dest_type = dest_type        # 'org' | 'personal'
        self.username = username or org   # fallback: use org as username
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"token {self.token}",
                "Accept": "application/vnd.github+json",
            }
        )

    @property
    def owner(self) -> str:
        """The GitHub owner for API paths (org name or personal username)."""
        return self.org if self.dest_type == "org" else self.username

    @property
    def is_personal(self) -> bool:
        return self.dest_type == "personal"

    # ---- Teams -------------------------------------------------------

    def create_team(
        self,
        name: str,
        description: str = "",
        parent_team_id: int | None = None,
        privacy: str = "closed",
    ) -> dict | None:
        if self.is_personal:
            logger.info("[PERSONAL] Skipping team creation for '%s' (personal account)", name)
            return {"id": -1, "slug": name.lower().replace(" ", "-")}
        payload: dict = {
            "name": name,
            "description": description,
            "privacy": privacy,
        }
        if parent_team_id:
            payload["parent_team_id"] = parent_team_id
        if self.dry_run:
            logger.info("[DRY-RUN] Would create team: %s", name)
            return {"id": -1, "slug": name.lower().replace(" ", "-")}
        resp = self.session.post(
            f"{self.API}/orgs/{self.org}/teams", json=payload
        )
        if resp.status_code == 422:
            # team may already exist
            return self.get_team(name)
        resp.raise_for_status()
        return resp.json()

    def get_team(self, slug: str) -> dict | None:
        if self.is_personal:
            return None
        resp = self.session.get(
            f"{self.API}/orgs/{self.org}/teams/{slug}"
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()

    def add_team_member(
        self, team_slug: str, username: str, role: str = "member"
    ) -> bool:
        if self.is_personal:
            logger.info("[PERSONAL] Skipping team membership (personal account)")
            return True
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would add %s to team %s as %s",
                username, team_slug, role,
            )
            return True
        resp = self.session.put(
            f"{self.API}/orgs/{self.org}/teams/{team_slug}/memberships/{username}",
            json={"role": role},
        )
        return resp.status_code in (200, 204)

    # ---- Repos -------------------------------------------------------

    def create_repo(
        self,
        name: str,
        visibility: str = "private",
        description: str = "",
        team_id: int | None = None,
    ) -> dict | None:
        payload: dict = {
            "name": name,
            "description": description,
            "auto_init": False,
        }
        # Personal accounts use 'private' bool; org repos use 'visibility' string
        if self.is_personal:
            payload["private"] = (visibility != "public")
            endpoint = f"{self.API}/user/repos"
        else:
            payload["visibility"] = visibility
            if team_id:
                payload["team_id"] = team_id
            endpoint = f"{self.API}/orgs/{self.org}/repos"

        owner = self.owner
        if self.dry_run:
            logger.info("[DRY-RUN] Would create repo: %s/%s", owner, name)
            return {"full_name": f"{owner}/{name}"}
        resp = self.session.post(endpoint, json=payload)
        if resp.status_code == 422:
            logger.warning("Repo %s may already exist", name)
            return {"full_name": f"{owner}/{name}"}
        resp.raise_for_status()
        return resp.json()

    def set_branch_protection(
        self, repo: str, branch: str = "main", **kwargs
    ) -> bool:
        owner = self.owner
        payload = {
            "required_status_checks": kwargs.get("required_status_checks"),
            "enforce_admins": kwargs.get("enforce_admins", True),
            "required_pull_request_reviews": kwargs.get(
                "required_pull_request_reviews",
                {"required_approving_review_count": 1},
            ),
            "restrictions": kwargs.get("restrictions"),
        }
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would set branch protection on %s/%s:%s",
                owner, repo, branch,
            )
            return True
        resp = self.session.put(
            f"{self.API}/repos/{owner}/{repo}/branches/{branch}/protection",
            json=payload,
        )
        return resp.status_code in (200, 204)

    def add_team_to_repo(
        self, team_slug: str, repo: str, permission: str = "push"
    ) -> bool:
        if self.is_personal:
            logger.info("[PERSONAL] Skipping team-to-repo assignment (personal account)")
            return True
        if self.dry_run:
            logger.info(
                "[DRY-RUN] Would grant team %s %s on %s",
                team_slug, permission, repo,
            )
            return True
        resp = self.session.put(
            f"{self.API}/orgs/{self.org}/teams/{team_slug}/repos/{self.org}/{repo}",
            json={"permission": permission},
        )
        return resp.status_code in (200, 204)


# =====================================================================
# User / Identity Mapping Stage
# =====================================================================


class UserMigrationStage:
    """
    Reads the discovery audit report, builds the identity & team mapping,
    and provisions teams/repos/membership on GitHub.
    """

    def __init__(self, config):
        self.config = config
        github_cfg = config.get("github", {})
        self.dry_run = config.get("options", {}).get("dry_run", True)
        dest_type = github_cfg.get("dest_type", "org")
        self.gh = GitHubClient(
            org=github_cfg.get("org", ""),
            token=github_cfg.get("token", ""),
            dry_run=self.dry_run,
            dest_type=dest_type,
            username=github_cfg.get("username", ""),
        )
        self.user_map: dict[str, str] = {
            entry["gitlab"]: entry["github"]
            for entry in config.get("user_mapping", [])
        }
        self.output_dir = Path(config.get("output_dir", "output"))
        self.team_id_cache: dict[str, int] = {}

    # ------------------------------------------------------------------

    def execute(self) -> bool:
        logger.info("[UserMigration] Building identity & team mapping …")
        audit = self._load_audit()
        if not audit:
            logger.error("[UserMigration] No audit report found — run discovery first.")
            return False

        self._create_teams(audit)
        self._create_repos(audit)
        self._map_members(audit)
        self._write_mapping_report(audit)

        logger.info("[UserMigration] Identity mapping complete.")
        return True

    # ------------------------------------------------------------------

    def _load_audit(self) -> dict | None:
        path = self.output_dir / "audit_report.json"
        if not path.exists():
            return None
        with open(path) as f:
            return json.load(f)

    def _group_to_team_slug(self, full_path: str) -> str:
        return full_path.replace("/", "-").lower()

    def _create_teams(self, audit: dict) -> None:
        """Map GitLab groups → GitHub Teams (nested hierarchy)."""
        groups = audit.get("groups", [])
        for g in groups:
            slug = self._group_to_team_slug(g.get("full_path", g["path"]))
            team = self.gh.create_team(
                name=slug,
                description=f"Migrated from GitLab group {g.get('full_path', '')}",
            )
            if team:
                self.team_id_cache[slug] = team.get("id", -1)
            # subgroups as child teams
            for sg in g.get("subgroups", []):
                child_slug = self._group_to_team_slug(
                    sg.get("full_path", sg["path"])
                )
                parent_id = self.team_id_cache.get(slug)
                child = self.gh.create_team(
                    name=child_slug,
                    description=f"Sub-team for {sg.get('full_path', '')}",
                    parent_team_id=parent_id,
                )
                if child:
                    self.team_id_cache[child_slug] = child.get("id", -1)

    def _create_repos(self, audit: dict) -> None:
        """Create GitHub repos matching GitLab projects."""
        projects = audit.get("projects", [])
        for p in projects:
            visibility = VISIBILITY_MAP.get(
                p.get("visibility", "private"), "private"
            )
            repo_name = _github_repo_name(p)
            self.gh.create_repo(
                name=repo_name,
                visibility=visibility,
                description=p.get("description", ""),
            )
            # Attach team
            ns = p.get("namespace", {})
            team_slug = self._group_to_team_slug(
                ns.get("full_path", ns.get("path", ""))
            )
            if team_slug in self.team_id_cache:
                self.gh.add_team_to_repo(team_slug, repo_name, permission="push")

            # Branch protection for default branch
            default_branch = p.get("default_branch", "main")
            self.gh.set_branch_protection(repo_name, branch=default_branch)

    def _map_members(self, audit: dict) -> None:
        """Add mapped users to the correct GitHub teams with roles."""
        group_members = audit.get("group_members", {})
        for gid_str, members in group_members.items():
            # find team slug for this group id
            group = next(
                (g for g in audit.get("groups", []) if str(g["id"]) == str(gid_str)),
                None,
            )
            if not group:
                continue
            team_slug = self._group_to_team_slug(
                group.get("full_path", group["path"])
            )
            for m in members:
                gl_user = m.get("username", "")
                gh_user = self.user_map.get(gl_user)
                if not gh_user:
                    logger.warning(
                        "No GitHub mapping for GitLab user %s — skipping", gl_user
                    )
                    continue
                access = m.get("access_level", 30)
                gl_role = GITLAB_ACCESS_LEVELS.get(access, "Developer")
                gh_role = "maintainer" if gl_role in ("Owner", "Maintainer") else "member"
                self.gh.add_team_member(team_slug, gh_user, role=gh_role)

    def _write_mapping_report(self, audit: dict) -> None:
        report = {
            "teams_created": list(self.team_id_cache.keys()),
            "user_mapping": self.user_map,
            "role_map": ROLE_MAP,
            "visibility_map": VISIBILITY_MAP,
        }
        path = self.output_dir / "identity_mapping.json"
        with open(path, "w") as f:
            json.dump(report, f, indent=2)
        logger.info("[UserMigration] Mapping report → %s", path)

