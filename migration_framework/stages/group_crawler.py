"""
Group-Level Recursive Crawler
==============================
Traverses a GitLab Group hierarchy (root → subgroups → projects)
and discovers every project's ``.gitlab-ci.yml`` content, metadata,
and CI topology for downstream migration stages.

This module is the *entry-point* for the group-level migration
framework requirement — it feeds data to:
  - ``pattern_analyzer.py``  (shared-pattern extraction)
  - ``composite_actions.py`` (global composite actions generator)
  - ``reusable_workflows.py``(YAML-anchor → reusable-workflow refactor)
  - ``importer_orchestrator.py`` (gh actions-importer automation)
  - ``dashboard.py``         (progress dashboard)
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import requests
import yaml

from migration_framework.stages.cicd_migration import (
    CIPipeline,
    parse_gitlab_ci,
    convert_pipeline,
)
from migration_framework.stages.repo_migration import _github_repo_name

logger = logging.getLogger(__name__)


# =====================================================================
# Data structures
# =====================================================================


@dataclass
class ProjectInfo:
    """All metadata the framework needs for one GitLab project."""

    id: int
    name: str
    path: str
    path_with_namespace: str
    default_branch: str = "main"
    visibility: str = "private"
    has_ci_file: bool = False
    ci_yaml_raw: str | None = None
    ci_pipeline: CIPipeline | None = None
    gha_workflow: dict | None = None
    conversion_warnings: list[str] = field(default_factory=list)
    conversion_status: str = "pending"  # pending | converted | error | no_ci
    tags_used: list[str] = field(default_factory=list)
    stages_used: list[str] = field(default_factory=list)
    variables_global: dict = field(default_factory=dict)
    ci_anchors: list[str] = field(default_factory=list)
    ci_templates: list[str] = field(default_factory=list)  # .dot-prefixed keys
    error: str | None = None


@dataclass
class GroupNode:
    """A node in the group/subgroup tree."""

    id: int
    name: str
    path: str
    full_path: str
    parent_id: int | None = None
    children: list[GroupNode] = field(default_factory=list)
    projects: list[ProjectInfo] = field(default_factory=list)


@dataclass
class CrawlResult:
    """Complete output of a recursive group crawl."""

    root_group: GroupNode
    all_groups: list[GroupNode] = field(default_factory=list)
    all_projects: list[ProjectInfo] = field(default_factory=list)

    # Aggregate stats
    total_groups: int = 0
    total_projects: int = 0
    projects_with_ci: int = 0
    projects_converted: int = 0
    projects_error: int = 0
    projects_no_ci: int = 0


# =====================================================================
# GitLab API Client (extends existing GitLabClient)
# =====================================================================


class GroupCrawlerClient:
    """Paginated GitLab v4 API client tuned for recursive group crawling."""

    def __init__(self, url: str, token: str, per_page: int = 100):
        self.url = url.rstrip("/")
        self.token = token
        self.per_page = per_page
        self.session = requests.Session()
        self.session.headers.update({"Private-Token": self.token})

    def _paginated_get(self, endpoint: str, params: dict | None = None) -> list:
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
            nxt = resp.headers.get("x-next-page", "")
            if not nxt:
                break
            page = int(nxt)
        return results

    def get_group(self, group_id_or_path: str | int) -> dict:
        """Fetch a single group by ID or URL-encoded path."""
        encoded = requests.utils.quote(str(group_id_or_path), safe="")
        resp = self.session.get(f"{self.url}/api/v4/groups/{encoded}")
        resp.raise_for_status()
        return resp.json()

    def list_subgroups(self, group_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/groups/{group_id}/subgroups")

    def list_group_projects(self, group_id: int, include_subgroups: bool = False) -> list[dict]:
        params: dict[str, Any] = {}
        if include_subgroups:
            params["include_subgroups"] = True
        return self._paginated_get(f"/api/v4/groups/{group_id}/projects", params)

    def get_file_raw(self, project_id: int, file_path: str, ref: str = "HEAD") -> str | None:
        encoded = requests.utils.quote(file_path, safe="")
        resp = self.session.get(
            f"{self.url}/api/v4/projects/{project_id}/repository/files/{encoded}/raw",
            params={"ref": ref},
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.text

    def list_branches(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/repository/branches")

    def list_project_variables(self, project_id: int) -> list[dict]:
        return self._paginated_get(f"/api/v4/projects/{project_id}/variables")


# =====================================================================
# Recursive crawler
# =====================================================================


class GroupCrawler:
    """Recursively crawls a GitLab group tree, fetching CI configs
    and converting each project's pipeline."""

    def __init__(
        self,
        client: GroupCrawlerClient,
        *,
        convert: bool = True,
        fetch_variables: bool = True,
        max_depth: int = 10,
    ):
        self.client = client
        self.convert = convert
        self.fetch_variables = fetch_variables
        self.max_depth = max_depth
        self._seen_project_ids: set[int] = set()

    def crawl(self, group_id_or_path: str | int) -> CrawlResult:
        """Entry-point: crawl *group_id_or_path* and everything below it."""
        logger.info("[Crawler] Starting recursive crawl for group '%s' …", group_id_or_path)

        root_data = self.client.get_group(group_id_or_path)
        root = self._build_group_node(root_data, depth=0)

        result = CrawlResult(root_group=root)
        self._collect(root, result)

        result.total_groups = len(result.all_groups)
        result.total_projects = len(result.all_projects)
        result.projects_with_ci = sum(1 for p in result.all_projects if p.has_ci_file)
        result.projects_converted = sum(1 for p in result.all_projects if p.conversion_status == "converted")
        result.projects_error = sum(1 for p in result.all_projects if p.conversion_status == "error")
        result.projects_no_ci = sum(1 for p in result.all_projects if p.conversion_status == "no_ci")

        logger.info(
            "[Crawler] Done — %d groups, %d projects (%d with CI, %d converted, %d errors)",
            result.total_groups,
            result.total_projects,
            result.projects_with_ci,
            result.projects_converted,
            result.projects_error,
        )
        return result

    # ------------------------------------------------------------------

    def _build_group_node(self, data: dict, depth: int) -> GroupNode:
        node = GroupNode(
            id=data["id"],
            name=data.get("name", ""),
            path=data.get("path", ""),
            full_path=data.get("full_path", ""),
            parent_id=data.get("parent_id"),
        )
        # Fetch direct projects
        direct_projects = self.client.list_group_projects(node.id, include_subgroups=False)
        for p in direct_projects:
            if p["id"] in self._seen_project_ids:
                continue
            self._seen_project_ids.add(p["id"])
            pi = self._process_project(p)
            node.projects.append(pi)

        # Recurse subgroups
        if depth < self.max_depth:
            subgroups = self.client.list_subgroups(node.id)
            for sg in subgroups:
                child_data = self.client.get_group(sg["id"])
                child = self._build_group_node(child_data, depth + 1)
                node.children.append(child)

        return node

    def _process_project(self, p: dict) -> ProjectInfo:
        pi = ProjectInfo(
            id=p["id"],
            name=p.get("name", ""),
            path=p.get("path", ""),
            path_with_namespace=p.get("path_with_namespace", ""),
            default_branch=p.get("default_branch", "main") or "main",
            visibility=p.get("visibility", "private"),
        )

        # Fetch .gitlab-ci.yml
        ci_raw = self.client.get_file_raw(pi.id, ".gitlab-ci.yml", ref=pi.default_branch)
        if not ci_raw:
            pi.conversion_status = "no_ci"
            return pi

        pi.has_ci_file = True
        pi.ci_yaml_raw = ci_raw

        # Extract anchor/template names for pattern analysis
        pi.ci_anchors = _extract_anchor_names(ci_raw)
        pi.ci_templates = _extract_template_names(ci_raw)

        # Parse + convert
        try:
            pipeline = parse_gitlab_ci(ci_raw)
            pi.ci_pipeline = pipeline
            pi.stages_used = list(pipeline.stages)
            pi.variables_global = dict(pipeline.global_variables)
            pi.tags_used = list({t for j in pipeline.jobs for t in j.tags})
            pi.conversion_warnings.extend(pipeline.warnings)

            if self.convert:
                workflow = convert_pipeline(pipeline)
                pi.gha_workflow = workflow
                pi.conversion_warnings.extend(
                    w for j in pipeline.jobs for w in j.warnings
                )
                pi.conversion_status = "converted"
            else:
                pi.conversion_status = "parsed"
        except Exception as exc:
            logger.warning("[Crawler] Conversion failed for %s: %s", pi.path_with_namespace, exc)
            pi.conversion_status = "error"
            pi.error = str(exc)

        return pi

    def _collect(self, node: GroupNode, result: CrawlResult) -> None:
        """Flatten tree into result lists."""
        result.all_groups.append(node)
        result.all_projects.extend(node.projects)
        for child in node.children:
            self._collect(child, result)


# =====================================================================
# Helpers
# =====================================================================


_ANCHOR_RE = re.compile(r"&(\w+)")
_TEMPLATE_RE = re.compile(r"^(\.[a-zA-Z_][\w-]*):", re.MULTILINE)


def _extract_anchor_names(yaml_text: str) -> list[str]:
    """Extract YAML anchor names (&name) from raw text."""
    return _ANCHOR_RE.findall(yaml_text)


def _extract_template_names(yaml_text: str) -> list[str]:
    """Extract dot-prefixed template names (.foo:) from raw text."""
    return _TEMPLATE_RE.findall(yaml_text)


def github_repo_name(project: ProjectInfo) -> str:
    """Derive flat GitHub repo name from a ProjectInfo."""
    return _github_repo_name({
        "path_with_namespace": project.path_with_namespace,
        "path": project.path,
        "name": project.name,
    })
