"""
Phase 1 — Pre-Migration Audit & Discovery

Enumerates all groups, subgroups, projects, members, CI/CD variables,
protected branches, deploy keys, .gitlab-ci.yml presence, and Git LFS usage
from a GitLab CE 14.0.12 instance via the v4 API.

Exports a JSON audit report and a human-readable Markdown summary.
"""

import json
import logging
import os
from pathlib import Path

import requests
import yaml

logger = logging.getLogger(__name__)


class GitLabClient:
    """Thin wrapper around GitLab v4 REST API with pagination."""

    def __init__(self, url: str, token: str, per_page: int = 100):
        self.url = url.rstrip("/")
        self.token = token
        self.per_page = per_page
        self.session = requests.Session()
        self.session.headers.update({"Private-Token": self.token})

    # ------------------------------------------------------------------
    # Generic helpers
    # ------------------------------------------------------------------

    def _paginated_get(self, endpoint: str, params: dict | None = None) -> list:
        """Return all pages for a paginated GET endpoint."""
        params = params or {}
        params["per_page"] = self.per_page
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
            # GitLab 14 returns x-next-page header
            next_page = resp.headers.get("x-next-page", "")
            if not next_page:
                break
            page = int(next_page)
        return results

    # ------------------------------------------------------------------
    # Groups & projects
    # ------------------------------------------------------------------

    def list_groups(self) -> list[dict]:
        return self._paginated_get("/api/v4/groups", {"all_available": True})

    def list_subgroups(self, group_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/groups/{group_id}/subgroups")

    def list_group_projects(self, group_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/groups/{group_id}/projects",
            {"include_subgroups": True},
        )

    def list_all_projects(self) -> list[dict]:
        return self._paginated_get("/api/v4/projects")

    # ------------------------------------------------------------------
    # Members
    # ------------------------------------------------------------------

    def list_group_members(self, group_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/groups/{group_id}/members")

    def list_project_members(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/members")

    # ------------------------------------------------------------------
    # CI/CD variables
    # ------------------------------------------------------------------

    def list_group_variables(self, group_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/groups/{group_id}/variables")

    def list_project_variables(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/variables")

    # ------------------------------------------------------------------
    # Protected branches & deploy keys
    # ------------------------------------------------------------------

    def list_protected_branches(self, project_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/protected_branches"
        )

    def list_deploy_keys(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/deploy_keys")

    # ------------------------------------------------------------------
    # Repository helpers
    # ------------------------------------------------------------------

    def get_file_content(
        self, project_id: int, file_path: str, ref: str = "HEAD"
    ) -> str | None:
        """Return raw file content or None if not found."""
        resp = self.session.get(
            f"{self.url}/api/v4/projects/{project_id}/repository/files/"
            f"{requests.utils.quote(file_path, safe='')}/raw",
            params={"ref": ref},
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text

    def has_lfs_objects(self, project_id: int) -> bool:
        """Heuristic: check for .gitattributes containing 'lfs'."""
        content = self.get_file_content(project_id, ".gitattributes")
        if content and "filter=lfs" in content:
            return True
        return False

    def list_branches(self, project_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/repository/branches"
        )

    def list_tags(self, project_id: int) -> list[dict]:
        return self._paginated_get(
            f"/api/v4/projects/{project_id}/repository/tags"
        )


# =====================================================================
# Discovery Stage
# =====================================================================


class DiscoveryStage:
    """
    Runs the full pre-migration audit against GitLab and persists the
    results as ``audit_report.json`` and ``audit_report.md``.
    """

    def __init__(self, config):
        self.config = config
        gitlab_cfg = config.get("gitlab", {})
        self.client = GitLabClient(
            url=gitlab_cfg.get("url", "http://localhost:8080"),
            token=gitlab_cfg.get("token", ""),
        )
        self.target_group = gitlab_cfg.get("group")
        self.output_dir = Path(config.get("output_dir", "output"))
        self.report: dict = {}

    # ------------------------------------------------------------------

    def execute(self) -> bool:
        logger.info("[Discovery] Starting pre-migration audit …")
        self.output_dir.mkdir(parents=True, exist_ok=True)

        try:
            groups = self._discover_groups()
            projects = self._discover_projects(groups)
            self._discover_members(groups, projects)
            self._discover_cicd(groups, projects)
            self._discover_repo_details(projects)
        except requests.exceptions.ConnectionError as exc:
            logger.error(
                "[Discovery] Cannot connect to GitLab at %s — is it running?\n  %s",
                self.client.url, exc,
            )
            return False
        except requests.exceptions.HTTPError as exc:
            logger.error("[Discovery] GitLab API error: %s", exc)
            return False

        self._write_json()
        self._write_markdown()

        logger.info(
            "[Discovery] Audit complete — %d groups, %d projects",
            len(self.report.get("groups", [])),
            len(self.report.get("projects", [])),
        )
        return True

    # ------------------------------------------------------------------
    # Internal discovery helpers
    # ------------------------------------------------------------------

    def _discover_groups(self) -> list[dict]:
        logger.info("[Discovery] Enumerating groups & subgroups …")
        if self.target_group:
            groups = [
                g
                for g in self.client.list_groups()
                if g.get("full_path", "").startswith(self.target_group)
                or g.get("path") == self.target_group
            ]
        else:
            groups = self.client.list_groups()

        enriched = []
        for g in groups:
            g["subgroups"] = self.client.list_subgroups(g["id"])
            enriched.append(g)
        self.report["groups"] = enriched
        return enriched

    def _discover_projects(self, groups: list[dict]) -> list[dict]:
        logger.info("[Discovery] Enumerating projects …")
        seen_ids: set[int] = set()
        projects: list[dict] = []
        for g in groups:
            for p in self.client.list_group_projects(g["id"]):
                if p["id"] not in seen_ids:
                    seen_ids.add(p["id"])
                    projects.append(p)
        # also catch any orphan projects if no target group specified
        if not self.target_group:
            for p in self.client.list_all_projects():
                if p["id"] not in seen_ids:
                    seen_ids.add(p["id"])
                    projects.append(p)
        self.report["projects"] = projects
        return projects

    def _discover_members(
        self, groups: list[dict], projects: list[dict]
    ) -> None:
        logger.info("[Discovery] Listing members & roles …")
        group_members: dict[int, list] = {}
        for g in groups:
            group_members[g["id"]] = self.client.list_group_members(g["id"])
        self.report["group_members"] = group_members

        project_members: dict[int, list] = {}
        for p in projects:
            project_members[p["id"]] = self.client.list_project_members(p["id"])
        self.report["project_members"] = project_members

    def _discover_cicd(
        self, groups: list[dict], projects: list[dict]
    ) -> None:
        logger.info("[Discovery] Inventorying CI/CD variables & configs …")
        group_vars: dict[int, list] = {}
        for g in groups:
            group_vars[g["id"]] = self.client.list_group_variables(g["id"])
        self.report["group_variables"] = group_vars

        project_details: dict[int, dict] = {}
        for p in projects:
            pid = p["id"]
            ci_content = self.client.get_file_content(pid, ".gitlab-ci.yml")
            ci_parsed: dict | None = None
            if ci_content:
                try:
                    ci_parsed = yaml.safe_load(ci_content)
                except yaml.YAMLError:
                    # Retry with backslash-escaped content (handles Windows
                    # paths like $CI_PROJECT_DIR\.nuget in C# templates)
                    try:
                        fixed = ci_content.replace('\\', '/')
                        ci_parsed = yaml.safe_load(fixed)
                        if ci_parsed:
                            ci_parsed['_yaml_fixed'] = True
                    except yaml.YAMLError:
                        ci_parsed = {"_parse_error": True}
            project_details[pid] = {
                "variables": self.client.list_project_variables(pid),
                "protected_branches": self.client.list_protected_branches(pid),
                "deploy_keys": self.client.list_deploy_keys(pid),
                "has_ci_file": ci_content is not None,
                "ci_raw": ci_content,
                "ci_parsed": ci_parsed,
                "ci_includes": _extract_includes(ci_parsed) if ci_parsed else [],
                "ci_images": _extract_images(ci_parsed) if ci_parsed else [],
                "ci_services": _extract_services(ci_parsed) if ci_parsed else [],
            }
        self.report["project_cicd"] = project_details

    def _discover_repo_details(self, projects: list[dict]) -> None:
        logger.info("[Discovery] Checking LFS usage & branch/tag counts …")
        repo_details: dict[int, dict] = {}
        for p in projects:
            pid = p["id"]
            repo_details[pid] = {
                "has_lfs": self.client.has_lfs_objects(pid),
                "branch_count": len(self.client.list_branches(pid)),
                "tag_count": len(self.client.list_tags(pid)),
            }
        self.report["repo_details"] = repo_details

    # ------------------------------------------------------------------
    # Report writers
    # ------------------------------------------------------------------

    def _write_json(self) -> None:
        path = self.output_dir / "audit_report.json"
        with open(path, "w") as f:
            json.dump(self.report, f, indent=2, default=str)
        logger.info("[Discovery] JSON report → %s", path)

    def _write_markdown(self) -> None:
        path = self.output_dir / "audit_report.md"
        lines = ["# Pre-Migration Audit Report\n"]

        groups = self.report.get("groups", [])
        projects = self.report.get("projects", [])
        lines.append(f"**Groups:** {len(groups)}  ")
        lines.append(f"**Projects:** {len(projects)}\n")

        # Group summary
        lines.append("## Groups\n")
        lines.append("| ID | Path | Visibility | Subgroups |")
        lines.append("|----|------|------------|-----------|")
        for g in groups:
            sg_count = len(g.get("subgroups", []))
            lines.append(
                f"| {g['id']} | {g.get('full_path','')} "
                f"| {g.get('visibility','')} | {sg_count} |"
            )

        # Project summary
        lines.append("\n## Projects\n")
        lines.append(
            "| ID | Path | Visibility | CI File | LFS | Branches | Tags |"
        )
        lines.append("|----|----- |------------|---------|-----|----------|------|")
        repo_details = self.report.get("repo_details", {})
        cicd = self.report.get("project_cicd", {})
        for p in projects:
            pid = p["id"]
            rd = repo_details.get(pid, {})
            cd = cicd.get(pid, {})
            lines.append(
                f"| {pid} | {p.get('path_with_namespace','')} "
                f"| {p.get('visibility','')} "
                f"| {'✓' if cd.get('has_ci_file') else '✗'} "
                f"| {'✓' if rd.get('has_lfs') else '✗'} "
                f"| {rd.get('branch_count', '?')} "
                f"| {rd.get('tag_count', '?')} |"
            )

        # Members summary
        lines.append("\n## Members\n")
        gm = self.report.get("group_members", {})
        unique_users: set = set()
        for members in gm.values():
            for m in members:
                unique_users.add(m.get("username", ""))
        pm = self.report.get("project_members", {})
        for members in pm.values():
            for m in members:
                unique_users.add(m.get("username", ""))
        lines.append(f"**Unique users across groups & projects:** {len(unique_users)}\n")

        with open(path, "w") as f:
            f.write("\n".join(lines))
        logger.info("[Discovery] Markdown report → %s", path)


# =====================================================================
# YAML parsing helpers
# =====================================================================


def _extract_includes(ci: dict | None) -> list:
    if not ci:
        return []
    inc = ci.get("include", [])
    if isinstance(inc, str):
        return [inc]
    if isinstance(inc, dict):
        return [inc]
    return list(inc)


def _extract_images(ci: dict | None) -> list[str]:
    images: list[str] = []
    if not ci:
        return images
    if "image" in ci:
        img = ci["image"]
        images.append(img if isinstance(img, str) else img.get("name", str(img)))
    for key, val in ci.items():
        if isinstance(val, dict) and "image" in val:
            img = val["image"]
            images.append(
                img if isinstance(img, str) else img.get("name", str(img))
            )
    return images


def _extract_services(ci: dict | None) -> list:
    services: list = []
    if not ci:
        return services
    if "services" in ci:
        services.extend(ci["services"])
    for key, val in ci.items():
        if isinstance(val, dict) and "services" in val:
            services.extend(val["services"])
    return services

