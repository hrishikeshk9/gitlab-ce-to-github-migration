"""
Pattern Analyzer & Composite Actions Generator
================================================
Scans all discovered projects' CI pipelines to find shared patterns:
  - Common stage sequences (the 10-stage AUTOSAR lifecycle)
  - Repeated .pre/.post hooks (before_script / after_script)
  - Shared variable blocks
  - Common script fragments

Extracts these into **Global GitHub Composite Actions** to be hosted
in a central ``actions-library`` repo, replacing the monolithic
GitLab CI patterns.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

import yaml

from migration_framework.stages.group_crawler import ProjectInfo, CrawlResult

logger = logging.getLogger(__name__)


# =====================================================================
# Data structures
# =====================================================================


@dataclass
class SharedPattern:
    """A pattern detected across multiple projects."""

    pattern_id: str           # e.g. "pre-hook-autosar-compile"
    pattern_type: str         # "pre_hook" | "post_hook" | "stage_sequence" | "script_block" | "variable_block"
    description: str
    content: str | list | dict  # The actual shared content
    frequency: int            # Number of projects using it
    project_paths: list[str] = field(default_factory=list)  # Which projects


@dataclass
class CompositeAction:
    """A generated GitHub Composite Action extracted from shared patterns."""

    name: str               # e.g. "autosar-pre-compile"
    description: str
    inputs: dict = field(default_factory=dict)    # action.yml inputs
    runs_steps: list[dict] = field(default_factory=list)  # action steps
    source_pattern: SharedPattern | None = None
    yaml_content: str = ""   # Rendered action.yml


@dataclass
class AnalysisResult:
    """Complete output of the pattern analysis."""

    shared_patterns: list[SharedPattern] = field(default_factory=list)
    composite_actions: list[CompositeAction] = field(default_factory=list)
    stage_frequency: dict[str, int] = field(default_factory=dict)
    runner_tag_frequency: dict[str, int] = field(default_factory=dict)
    variable_frequency: dict[str, int] = field(default_factory=dict)


# =====================================================================
# Pattern Analyzer
# =====================================================================


class PatternAnalyzer:
    """Scans crawled projects to identify shared CI patterns."""

    # Minimum number of projects sharing a pattern to be worth extracting
    MIN_FREQUENCY = 2

    def __init__(self, crawl_result: CrawlResult, *, min_frequency: int = 2):
        self.crawl = crawl_result
        self.MIN_FREQUENCY = min_frequency
        self.result = AnalysisResult()

    def analyze(self) -> AnalysisResult:
        """Run all pattern detection passes."""
        logger.info("[PatternAnalyzer] Analyzing %d projects …", len(self.crawl.all_projects))

        projects_with_ci = [p for p in self.crawl.all_projects if p.ci_pipeline]

        self._analyze_stage_sequences(projects_with_ci)
        self._analyze_pre_post_hooks(projects_with_ci)
        self._analyze_variable_blocks(projects_with_ci)
        self._analyze_script_fragments(projects_with_ci)
        self._analyze_runner_tags(projects_with_ci)

        logger.info(
            "[PatternAnalyzer] Found %d shared patterns",
            len(self.result.shared_patterns),
        )
        return self.result

    # ------------------------------------------------------------------
    # Stage-sequence analysis
    # ------------------------------------------------------------------

    def _analyze_stage_sequences(self, projects: list[ProjectInfo]) -> None:
        """Find repeated stage orderings."""
        seq_map: dict[str, list[str]] = defaultdict(list)
        for p in projects:
            if not p.ci_pipeline:
                continue
            key = "|".join(p.ci_pipeline.stages)
            seq_map[key].append(p.path_with_namespace)
            # Track individual stage frequency
            for s in p.ci_pipeline.stages:
                self.result.stage_frequency[s] = self.result.stage_frequency.get(s, 0) + 1

        for key, paths in seq_map.items():
            if len(paths) >= self.MIN_FREQUENCY:
                stages = key.split("|")
                pid = _hash_id("stage_seq", key)
                self.result.shared_patterns.append(SharedPattern(
                    pattern_id=pid,
                    pattern_type="stage_sequence",
                    description=f"Shared {len(stages)}-stage pipeline: {' → '.join(stages)}",
                    content=stages,
                    frequency=len(paths),
                    project_paths=paths,
                ))

    # ------------------------------------------------------------------
    # Pre/post hook analysis
    # ------------------------------------------------------------------

    def _analyze_pre_post_hooks(self, projects: list[ProjectInfo]) -> None:
        """Find shared before_script / after_script blocks."""
        pre_map: dict[str, list[str]] = defaultdict(list)
        post_map: dict[str, list[str]] = defaultdict(list)

        for p in projects:
            if not p.ci_pipeline:
                continue

            # Global hooks
            if p.ci_pipeline.global_before_script:
                key = _normalize_script(p.ci_pipeline.global_before_script)
                pre_map[key].append(p.path_with_namespace)
            if p.ci_pipeline.global_after_script:
                key = _normalize_script(p.ci_pipeline.global_after_script)
                post_map[key].append(p.path_with_namespace)

            # Per-job hooks
            for job in p.ci_pipeline.jobs:
                if job.before_script:
                    key = _normalize_script(job.before_script)
                    pre_map[key].append(p.path_with_namespace)
                if job.after_script:
                    key = _normalize_script(job.after_script)
                    post_map[key].append(p.path_with_namespace)

        for key, paths in pre_map.items():
            unique = list(set(paths))
            if len(unique) >= self.MIN_FREQUENCY:
                pid = _hash_id("pre_hook", key)
                self.result.shared_patterns.append(SharedPattern(
                    pattern_id=pid,
                    pattern_type="pre_hook",
                    description=f"Shared before_script ({len(key.split(chr(10)))} lines)",
                    content=key,
                    frequency=len(unique),
                    project_paths=unique,
                ))

        for key, paths in post_map.items():
            unique = list(set(paths))
            if len(unique) >= self.MIN_FREQUENCY:
                pid = _hash_id("post_hook", key)
                self.result.shared_patterns.append(SharedPattern(
                    pattern_id=pid,
                    pattern_type="post_hook",
                    description=f"Shared after_script ({len(key.split(chr(10)))} lines)",
                    content=key,
                    frequency=len(unique),
                    project_paths=unique,
                ))

    # ------------------------------------------------------------------
    # Variable block analysis
    # ------------------------------------------------------------------

    def _analyze_variable_blocks(self, projects: list[ProjectInfo]) -> None:
        """Find shared variable configurations across projects."""
        var_block_map: dict[str, list[str]] = defaultdict(list)

        for p in projects:
            if not p.variables_global:
                continue
            # Sort keys for stable hashing
            key = "|".join(f"{k}={v}" for k, v in sorted(p.variables_global.items()))
            var_block_map[key].append(p.path_with_namespace)

            # Individual variable tracking
            for v in p.variables_global:
                self.result.variable_frequency[v] = self.result.variable_frequency.get(v, 0) + 1

        for key, paths in var_block_map.items():
            unique = list(set(paths))
            if len(unique) >= self.MIN_FREQUENCY:
                variables = dict(item.split("=", 1) for item in key.split("|") if "=" in item)
                pid = _hash_id("var_block", key)
                self.result.shared_patterns.append(SharedPattern(
                    pattern_id=pid,
                    pattern_type="variable_block",
                    description=f"Shared variable block ({len(variables)} vars)",
                    content=variables,
                    frequency=len(unique),
                    project_paths=unique,
                ))

    # ------------------------------------------------------------------
    # Script fragment analysis
    # ------------------------------------------------------------------

    def _analyze_script_fragments(self, projects: list[ProjectInfo]) -> None:
        """Find repeated multi-line script blocks across jobs."""
        script_map: dict[str, list[str]] = defaultdict(list)

        for p in projects:
            if not p.ci_pipeline:
                continue
            for job in p.ci_pipeline.jobs:
                if not job.script:
                    continue
                key = _normalize_script(job.script)
                # Only consider non-trivial scripts (> 2 lines)
                if key.count("\n") >= 2:
                    script_map[key].append(f"{p.path_with_namespace}:{job.name}")

        for key, origins in script_map.items():
            # Deduplicate to projects
            unique_projects = list({o.split(":")[0] for o in origins})
            if len(unique_projects) >= self.MIN_FREQUENCY:
                pid = _hash_id("script_block", key)
                self.result.shared_patterns.append(SharedPattern(
                    pattern_id=pid,
                    pattern_type="script_block",
                    description=f"Shared script block ({len(key.split(chr(10)))} lines, {len(origins)} occurrences)",
                    content=key,
                    frequency=len(unique_projects),
                    project_paths=unique_projects,
                ))

    # ------------------------------------------------------------------
    # Runner tag analysis
    # ------------------------------------------------------------------

    def _analyze_runner_tags(self, projects: list[ProjectInfo]) -> None:
        """Track runner tag usage across all projects."""
        for p in projects:
            for tag in p.tags_used:
                self.result.runner_tag_frequency[tag] = \
                    self.result.runner_tag_frequency.get(tag, 0) + 1


# =====================================================================
# Composite Action Generator
# =====================================================================


class CompositeActionGenerator:
    """Converts shared patterns into GitHub Composite Actions."""

    # Known AUTOSAR environment variables that should become action inputs
    AUTOSAR_INPUT_VARS = {
        "SW_ROOT", "ADAPTIVE_SDK", "BUILD_DIR", "ARCHIVE_DIR",
        "VALGRIND_PATH", "CMAKE_OPTS", "ARA_COM_BINDER", "MANIFEST_TOOL",
        "COMPILER_DIR", "DAVINCI_PATH", "HIGHTEC_HOME", "TRACE32_PATH",
    }

    def __init__(self, analysis: AnalysisResult, *, library_repo: str = "actions-library"):
        self.analysis = analysis
        self.library_repo = library_repo

    def generate(self) -> list[CompositeAction]:
        """Generate composite actions from all suitable patterns."""
        actions: list[CompositeAction] = []

        for pattern in self.analysis.shared_patterns:
            if pattern.pattern_type == "pre_hook":
                action = self._generate_hook_action(pattern, hook_type="pre")
                if action:
                    actions.append(action)
            elif pattern.pattern_type == "post_hook":
                action = self._generate_hook_action(pattern, hook_type="post")
                if action:
                    actions.append(action)
            elif pattern.pattern_type == "script_block":
                action = self._generate_script_action(pattern)
                if action:
                    actions.append(action)
            elif pattern.pattern_type == "variable_block":
                # Variable blocks become environment setup composite actions
                action = self._generate_env_setup_action(pattern)
                if action:
                    actions.append(action)

        # Always generate the AUTOSAR lifecycle composite actions
        stage_patterns = [p for p in self.analysis.shared_patterns if p.pattern_type == "stage_sequence"]
        for sp in stage_patterns:
            if isinstance(sp.content, list) and len(sp.content) >= 5:
                actions.extend(self._generate_lifecycle_actions(sp))

        for a in actions:
            a.yaml_content = self._render_action_yaml(a)

        logger.info("[CompositeGen] Generated %d composite actions", len(actions))
        return actions

    # ------------------------------------------------------------------

    def _generate_hook_action(self, pattern: SharedPattern, hook_type: str) -> CompositeAction | None:
        """Generate a composite action for a shared pre/post hook."""
        lines = pattern.content if isinstance(pattern.content, str) else "\n".join(pattern.content)
        if not lines.strip():
            return None

        # Detect inputs from variable references
        inputs = self._detect_inputs(lines)

        name = f"shared-{hook_type}-hook-{pattern.pattern_id[:8]}"
        steps = self._lines_to_steps(lines, name=f"Run {hook_type} hook")

        return CompositeAction(
            name=name,
            description=f"Shared {hook_type} hook used by {pattern.frequency} projects",
            inputs=inputs,
            runs_steps=steps,
            source_pattern=pattern,
        )

    def _generate_script_action(self, pattern: SharedPattern) -> CompositeAction | None:
        """Generate a composite action for a repeated script block."""
        lines = pattern.content if isinstance(pattern.content, str) else "\n".join(pattern.content)
        if not lines.strip():
            return None

        inputs = self._detect_inputs(lines)
        name = f"shared-script-{pattern.pattern_id[:8]}"
        steps = self._lines_to_steps(lines, name="Run shared script")

        return CompositeAction(
            name=name,
            description=f"Shared script block used across {pattern.frequency} projects",
            inputs=inputs,
            runs_steps=steps,
            source_pattern=pattern,
        )

    def _generate_env_setup_action(self, pattern: SharedPattern) -> CompositeAction | None:
        """Generate a composite action that sets up shared environment variables."""
        if not isinstance(pattern.content, dict):
            return None

        name = f"shared-env-{pattern.pattern_id[:8]}"
        # Each variable becomes an input with a default
        inputs = {}
        env_lines = []
        for k, v in pattern.content.items():
            input_name = k.lower().replace("_", "-")
            inputs[input_name] = {
                "description": f"Value for {k}",
                "required": False,
                "default": str(v),
            }
            env_lines.append(f'echo "{k}=${{{{ inputs.{input_name} }}}}" >> $GITHUB_ENV')

        return CompositeAction(
            name=name,
            description=f"Environment setup ({len(pattern.content)} vars) shared by {pattern.frequency} projects",
            inputs=inputs,
            runs_steps=[{
                "name": "Set environment variables",
                "shell": "bash",
                "run": "\n".join(env_lines),
            }],
            source_pattern=pattern,
        )

    def _generate_lifecycle_actions(self, pattern: SharedPattern) -> list[CompositeAction]:
        """Generate per-stage composite actions for a shared lifecycle (e.g. AUTOSAR 10-stage)."""
        if not isinstance(pattern.content, list):
            return []

        actions = []
        stages = pattern.content

        # Determine if this is an AUTOSAR-style pipeline
        autosar_markers = {"prebuild_setup", "compile", "static_analysis", "dynamic_analysis"}
        is_autosar = bool(autosar_markers & set(stages))
        prefix = "autosar" if is_autosar else "lifecycle"

        for stage in stages:
            a = CompositeAction(
                name=f"{prefix}-{stage}",
                description=f"Stage '{stage}' from shared {len(stages)}-stage pipeline",
                inputs={
                    "working-directory": {
                        "description": "Working directory for the stage",
                        "required": False,
                        "default": ".",
                    },
                },
                runs_steps=[{
                    "name": f"Run {stage} stage",
                    "shell": "cmd",
                    "run": f"echo [STAGE] Running {stage} …",
                    "working-directory": "${{ inputs.working-directory }}",
                }],
            )

            # AUTOSAR-specific inputs
            if is_autosar:
                a.inputs.update({
                    "sw-root": {"description": "Software root path", "required": False, "default": r"C:\softwares"},
                    "build-dir": {"description": "Build directory", "required": False, "default": r"D:\CI_BUILD_ROOT"},
                    "archive-dir": {"description": "Archive directory", "required": False, "default": r"E:\AUTOSAR_RELEASES"},
                })
            actions.append(a)

        return actions

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    def _detect_inputs(self, text: str) -> dict:
        """Detect variable references that should become action inputs."""
        inputs: dict = {}
        # Windows %VAR% style
        for m in re.finditer(r"%([A-Z_][A-Z0-9_]*)%", text):
            var = m.group(1)
            if var in self.AUTOSAR_INPUT_VARS:
                iname = var.lower().replace("_", "-")
                inputs[iname] = {"description": f"Value for {var}", "required": False, "default": ""}
        # Unix $VAR style
        for m in re.finditer(r"\$([A-Z_][A-Z0-9_]*)", text):
            var = m.group(1)
            if var in self.AUTOSAR_INPUT_VARS:
                iname = var.lower().replace("_", "-")
                inputs[iname] = {"description": f"Value for {var}", "required": False, "default": ""}
        return inputs

    def _lines_to_steps(self, lines: str, name: str) -> list[dict]:
        """Convert script text to composite action steps."""
        # Detect shell type
        is_cmd = bool(re.search(r"[A-Z]:\\|%[A-Z_]+%|\bxcopy\b|\bcall\b", lines))
        shell = "cmd" if is_cmd else "bash"

        return [{
            "name": name,
            "shell": shell,
            "run": lines,
        }]

    def _render_action_yaml(self, action: CompositeAction) -> str:
        """Render a CompositeAction to action.yml content."""
        doc: dict[str, Any] = {
            "name": action.name,
            "description": action.description,
        }
        if action.inputs:
            doc["inputs"] = action.inputs
        doc["runs"] = {
            "using": "composite",
            "steps": action.runs_steps,
        }
        return yaml.dump(doc, default_flow_style=False, sort_keys=False, width=120)


# =====================================================================
# Helpers
# =====================================================================


def _hash_id(prefix: str, content: str) -> str:
    """Generate a short deterministic ID from content."""
    h = hashlib.sha256(content.encode()).hexdigest()[:12]
    return f"{prefix}-{h}"


def _normalize_script(lines: list[str]) -> str:
    """Normalize a script list to a canonical string for comparison."""
    return "\n".join(l.strip() for l in lines if l.strip())
