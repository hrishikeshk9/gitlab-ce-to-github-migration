"""
Reusable Workflow Generator
============================
Converts repo-specific YAML anchors and dot-prefixed templates into
GitHub Actions **Reusable Workflows** (``workflow_call``).

The monolithic GitLab CI pattern — where anchors/templates are defined
at the top of a single 8,000-line file — maps to GitHub's modular
"template-based" architecture:

  - **YAML anchors** (``&name``) → extracted into reusable workflows
  - **Dot-templates** (``.base:``) → reusable workflows or composite actions
  - **Cross-repo includes** → ``uses: org/repo/.github/workflows/X.yml@main``

This module also handles the mapping of Windows-specific env vars
(``C:\\softwares\\…``, ``D:\\CI_BUILD_ROOT\\…``) to self-hosted
runner environment variables via a configurable env-map.
"""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from migration_framework.stages.group_crawler import ProjectInfo, CrawlResult
from migration_framework.stages.composite_actions import (
    AnalysisResult,
    CompositeAction,
)

logger = logging.getLogger(__name__)


# =====================================================================
# Data structures
# =====================================================================


@dataclass
class ReusableWorkflow:
    """A generated GitHub Actions reusable workflow."""

    name: str
    filename: str           # e.g. "_compile.yml"
    description: str
    inputs: dict = field(default_factory=dict)
    secrets: dict = field(default_factory=dict)
    jobs: dict = field(default_factory=dict)
    yaml_content: str = ""
    source_templates: list[str] = field(default_factory=list)


@dataclass
class RefactoredProject:
    """A project with its monolithic workflow refactored into modules."""

    project: ProjectInfo
    main_workflow: dict                         # The orchestrator workflow
    reusable_workflows: list[ReusableWorkflow] = field(default_factory=list)
    composite_action_refs: list[str] = field(default_factory=list)
    env_map: dict[str, str] = field(default_factory=dict)


# =====================================================================
# Windows Environment Mapper
# =====================================================================

# Default mapping: hard-coded Windows paths → self-hosted runner env vars
DEFAULT_ENV_MAP: dict[str, str] = {
    r"C:\softwares":                  "${{ vars.SW_ROOT }}",
    r"D:\CI_BUILD_ROOT":             "${{ vars.CI_BUILD_ROOT }}",
    r"E:\AUTOSAR_RELEASES":          "${{ vars.ARCHIVE_ROOT }}",
    r"C:\softwares\Adaptive_SDK_2024_01": "${{ vars.ADAPTIVE_SDK }}",
    r"C:\softwares\Valgrind-Win\bin\valgrind.exe": "${{ vars.VALGRIND_PATH }}",
    r"C:\softwares\Compilers":       "${{ vars.COMPILER_DIR }}",
    r"C:\softwares\CppCheck":        "${{ vars.CPPCHECK_DIR }}",
    r"C:\softwares\Psite":           "${{ vars.PSITE_DIR }}",
}


def _apply_env_map(text: str, env_map: dict[str, str]) -> str:
    """Replace hard-coded Windows paths with runner env-var references.

    Longer paths are replaced first to avoid partial matches.
    """
    # Sort by length descending so "C:\softwares\Adaptive_SDK_2024_01"
    # is replaced before "C:\softwares"
    for path in sorted(env_map.keys(), key=len, reverse=True):
        text = text.replace(path, env_map[path])
    return text


# =====================================================================
# Template → Reusable Workflow Converter
# =====================================================================


class ReusableWorkflowGenerator:
    """Converts GitLab dot-templates and anchors into reusable workflows."""

    def __init__(
        self,
        crawl_result: CrawlResult,
        analysis: AnalysisResult,
        composite_actions: list[CompositeAction],
        *,
        library_repo: str = "actions-library",
        env_map: dict[str, str] | None = None,
    ):
        self.crawl = crawl_result
        self.analysis = analysis
        self.composites = composite_actions
        self.library_repo = library_repo
        self.env_map = env_map or DEFAULT_ENV_MAP
        self._composite_lookup: dict[str, CompositeAction] = {
            ca.name: ca for ca in composite_actions
        }

    def generate_all(self) -> list[RefactoredProject]:
        """Refactor every converted project into modular workflows."""
        results: list[RefactoredProject] = []

        for project in self.crawl.all_projects:
            if project.conversion_status not in ("converted", "parsed"):
                continue
            if not project.gha_workflow:
                continue

            refactored = self._refactor_project(project)
            results.append(refactored)

        logger.info(
            "[ReusableGen] Refactored %d projects into modular workflows",
            len(results),
        )
        return results

    # ------------------------------------------------------------------

    def _refactor_project(self, project: ProjectInfo) -> RefactoredProject:
        """Refactor one project's monolithic workflow."""
        workflow = copy.deepcopy(project.gha_workflow)
        reusables: list[ReusableWorkflow] = []
        composite_refs: list[str] = []

        # 1. Extract large repeated job groups into reusable workflows
        extracted_reusables = self._extract_reusable_workflows(project, workflow)
        reusables.extend(extracted_reusables)

        # 2. Replace extracted jobs in main workflow with `uses:` calls
        for rw in extracted_reusables:
            self._replace_with_caller(workflow, rw)

        # 3. Wire composite actions for shared hooks
        composite_refs = self._wire_composite_actions(project, workflow)

        # 4. Apply env_map to all text content
        workflow = self._apply_env_map_to_workflow(workflow)
        for rw in reusables:
            rw.yaml_content = _apply_env_map(rw.yaml_content, self.env_map)

        return RefactoredProject(
            project=project,
            main_workflow=workflow,
            reusable_workflows=reusables,
            composite_action_refs=composite_refs,
            env_map=self.env_map,
        )

    # ------------------------------------------------------------------
    # Step 1: Extract reusable workflows from template-derived jobs
    # ------------------------------------------------------------------

    def _extract_reusable_workflows(
        self, project: ProjectInfo, workflow: dict
    ) -> list[ReusableWorkflow]:
        """Identify job clusters that share a template origin and extract them."""
        reusables: list[ReusableWorkflow] = []

        if not project.ci_pipeline:
            return reusables

        # Group jobs by their originating template
        template_jobs: dict[str, list[str]] = {}
        for job in project.ci_pipeline.jobs:
            raw = job._raw
            extends = raw.get("extends")
            if extends:
                tmpl_name = extends if isinstance(extends, str) else extends[0]
                template_jobs.setdefault(tmpl_name, []).append(job.name)

        # Only extract if 3+ jobs share a template (worth the reusable overhead)
        for tmpl_name, job_names in template_jobs.items():
            if len(job_names) < 3:
                continue

            # Build a reusable workflow containing those jobs
            rw_jobs: dict = {}
            for jname in job_names:
                sanitized = re.sub(r"[^a-zA-Z0-9_-]", "_", jname)
                if sanitized in workflow.get("jobs", {}):
                    rw_jobs[sanitized] = copy.deepcopy(workflow["jobs"][sanitized])

            if not rw_jobs:
                continue

            wf_inputs = self._infer_reusable_inputs(rw_jobs)
            safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", tmpl_name.lstrip("."))
            filename = f"_reusable-{safe_name}.yml"

            rw = ReusableWorkflow(
                name=f"Reusable: {tmpl_name}",
                filename=filename,
                description=f"Reusable workflow extracted from template '{tmpl_name}' ({len(job_names)} jobs)",
                inputs=wf_inputs,
                jobs=rw_jobs,
                source_templates=[tmpl_name],
            )
            rw.yaml_content = self._render_reusable_yaml(rw)
            reusables.append(rw)

        return reusables

    # ------------------------------------------------------------------
    # Step 2: Replace extracted jobs with caller references
    # ------------------------------------------------------------------

    def _replace_with_caller(self, workflow: dict, rw: ReusableWorkflow) -> None:
        """Replace jobs in the main workflow with a ``uses:`` call
        to the reusable workflow."""
        jobs = workflow.get("jobs", {})

        # Collect all needs from extracted jobs
        all_needs: set[str] = set()
        extracted_job_ids: set[str] = set(rw.jobs.keys())
        for jid, jdata in rw.jobs.items():
            for n in jdata.get("needs", []):
                if n not in extracted_job_ids:
                    all_needs.add(n)

        # Remove extracted jobs from main workflow
        for jid in extracted_job_ids:
            jobs.pop(jid, None)

        # Add a single caller job
        caller_id = f"call-{rw.filename.replace('.yml', '').lstrip('_')}"
        caller: dict[str, Any] = {
            "uses": f"./.github/workflows/{rw.filename}",
        }
        if all_needs:
            caller["needs"] = sorted(all_needs)
        if rw.inputs:
            caller["with"] = {
                k: f"${{{{ vars.{k.upper().replace('-','_')} }}}}"
                for k in rw.inputs
            }
        caller["secrets"] = "inherit"
        jobs[caller_id] = caller

        # Re-wire any downstream jobs that needed the extracted jobs
        for jid, jdata in jobs.items():
            if jid == caller_id:
                continue
            needs = jdata.get("needs", [])
            new_needs = []
            for n in needs:
                if n in extracted_job_ids:
                    if caller_id not in new_needs:
                        new_needs.append(caller_id)
                else:
                    new_needs.append(n)
            if new_needs != needs:
                jdata["needs"] = new_needs

    # ------------------------------------------------------------------
    # Step 3: Wire composite actions for shared hooks
    # ------------------------------------------------------------------

    def _wire_composite_actions(
        self, project: ProjectInfo, workflow: dict
    ) -> list[str]:
        """Replace inline pre/post steps with composite action references."""
        refs_used: list[str] = []

        for ca in self.composites:
            if ca.source_pattern and project.path_with_namespace in ca.source_pattern.project_paths:
                for jid, jdata in workflow.get("jobs", {}).items():
                    steps = jdata.get("steps", [])
                    for i, step in enumerate(steps):
                        if step.get("name", "").startswith("Pre-steps") and "pre" in ca.name:
                            steps[i] = {
                                "name": step["name"],
                                "uses": f"{self.library_repo}/{ca.name}@main",
                            }
                            refs_used.append(ca.name)
                        elif step.get("name", "").startswith("Post-steps") and "post" in ca.name:
                            steps[i] = {
                                "name": step["name"],
                                "uses": f"{self.library_repo}/{ca.name}@main",
                            }
                            refs_used.append(ca.name)

        return list(set(refs_used))

    # ------------------------------------------------------------------
    # Step 4: Environment mapping
    # ------------------------------------------------------------------

    def _apply_env_map_to_workflow(self, workflow: dict) -> dict:
        """Apply env_map substitution throughout a workflow dict."""
        text = yaml.dump(workflow, default_flow_style=False, sort_keys=False)
        text = _apply_env_map(text, self.env_map)
        return yaml.safe_load(text) or {}

    # ------------------------------------------------------------------
    # Utility methods
    # ------------------------------------------------------------------

    def _infer_reusable_inputs(self, jobs: dict) -> dict:
        """Infer workflow_call inputs from the env vars used by extracted jobs."""
        inputs: dict = {}
        seen_vars: set[str] = set()

        for jdata in jobs.values():
            for k, v in jdata.get("env", {}).items():
                if k not in seen_vars:
                    seen_vars.add(k)
                    inputs[k.lower().replace("_", "-")] = {
                        "description": f"Value for {k}",
                        "type": "string",
                        "required": False,
                        "default": str(v) if not str(v).startswith("${{") else "",
                    }
        return inputs

    def _render_reusable_yaml(self, rw: ReusableWorkflow) -> str:
        """Render a ReusableWorkflow to YAML content."""
        doc: dict[str, Any] = {
            "name": rw.name,
            "on": {"workflow_call": {}},
        }
        if rw.inputs:
            doc["on"]["workflow_call"]["inputs"] = rw.inputs
        doc["jobs"] = rw.jobs
        return yaml.dump(doc, default_flow_style=False, sort_keys=False, width=120)
