"""
Phase 4 — CI/CD Conversion (High Priority)

Parses .gitlab-ci.yml (including nested include:) into an intermediate
representation, then converts it to one or more GitHub Actions workflow
files (.github/workflows/*.yml).

Handles:
  - stages → jobs with needs dependency graph
  - image → container / runs-on + Docker action
  - services → service containers
  - cache / artifacts → actions/cache, upload-artifact, download-artifact
  - CI variables → GitHub Secrets / Variables
  - include → composite actions / reusable workflows
  - rules / only / except → on: triggers + if: conditions
  - before_script / after_script → pre/post steps
"""

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml

from migration_framework.stages.repo_migration import _github_repo_name

logger = logging.getLogger(__name__)

# =====================================================================
# Mapping tables
# =====================================================================

# Common GitLab runner images → GitHub runner labels
RUNNER_IMAGE_MAP: dict[str, str] = {
    "docker": "ubuntu-latest",
    "ruby": "ubuntu-latest",
    "python": "ubuntu-latest",
    "node": "ubuntu-latest",
    "alpine": "ubuntu-latest",
    "golang": "ubuntu-latest",
}

# Container-image prefix → GitHub Actions setup-* step (GH best practice:
# prefer setup actions over container images for caching, speed, and
# cross-platform compatibility).
IMAGE_SETUP_MAP: dict[str, dict[str, str]] = {
    "python":  {"action": "actions/setup-python@v5",  "version_key": "python-version"},
    "node":    {"action": "actions/setup-node@v4",    "version_key": "node-version"},
    "golang":  {"action": "actions/setup-go@v5",      "version_key": "go-version"},
    "ruby":    {"action": "actions/setup-ruby@v1",    "version_key": "ruby-version"},
    "java":    {"action": "actions/setup-java@v4",    "version_key": "java-version"},
    "gradle":  {"action": "actions/setup-java@v4",    "version_key": "java-version"},
    "maven":   {"action": "actions/setup-java@v4",    "version_key": "java-version"},
    "dotnet":  {"action": "actions/setup-dotnet@v4",  "version_key": "dotnet-version"},
}

# GitLab predefined variables → GitHub equivalents
VARIABLE_MAP: dict[str, str] = {
    "$CI_COMMIT_SHA": "${{ github.sha }}",
    "$CI_COMMIT_REF_NAME": "${{ github.ref_name }}",
    "$CI_COMMIT_BRANCH": "${{ github.ref_name }}",
    "$CI_COMMIT_TAG": "${{ github.ref_name }}",
    "$CI_PROJECT_NAME": "${{ github.event.repository.name }}",
    "$CI_PROJECT_DIR": "${{ github.workspace }}",
    "$CI_PIPELINE_ID": "${{ github.run_id }}",
    "$CI_JOB_NAME": "${{ github.job }}",
    "$CI_REGISTRY": "ghcr.io",
    "$CI_REGISTRY_IMAGE": "ghcr.io/${{ github.repository }}",
    "$CI_DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}",
    "$CI_MERGE_REQUEST_IID": "${{ github.event.pull_request.number }}",
    "$CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "${{ github.head_ref }}",
    "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "${{ github.base_ref }}",
    "$CI_REPOSITORY_URL": "${{ github.server_url }}/${{ github.repository }}",
}

# GitLab runner tags → GitHub Actions runs-on labels.
# When a tag matches a key here the corresponding GHA runner label is used;
# unrecognised tags are passed through as self-hosted labels.
TAG_RUNNER_MAP: dict[str, str] = {
    "windows": "windows-latest",
    "win": "windows-latest",
    "linux": "ubuntu-latest",
    "macos": "macos-latest",
    "mac": "macos-latest",
    "docker": "ubuntu-latest",
}

# Regex for parsing GitLab timeout strings like "1h 30m", "90 minutes", etc.
_TIMEOUT_RE = re.compile(
    r"(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in(?:ute)?s?)?)?\s*(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)


# =====================================================================
# Intermediate Representation
# =====================================================================


def _coerce_script_line(entry) -> str:
    """Recover the original script string from a YAML-misparsed entry.

    YAML treats bare ``D:`` as a mapping ``{D: None}`` and
    ``echo ERROR: msg`` as ``{'echo ERROR': 'msg'}``.  This is correct
    YAML, but wrong for CI script lines.  We reconstruct the original
    string so the converter doesn't choke.
    """
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        parts = []
        for k, v in entry.items():
            if v is None:
                parts.append(f"{k}:")
            else:
                parts.append(f"{k}: {v}")
        return " ".join(parts)
    # int, float, bool, etc.
    return str(entry)


def _coerce_script_list(raw: list | None) -> list[str]:
    """Coerce every item in a script list to a plain string."""
    if not raw:
        return []
    return [_coerce_script_line(item) for item in raw]


class CIJob:
    """One CI job in the intermediate representation."""

    def __init__(self, name: str, raw: dict):
        self.name = name
        self.stage: str = raw.get("stage", "test")
        self.image: str | dict | None = raw.get("image")
        self.services: list = raw.get("services", [])
        self.before_script: list[str] = _coerce_script_list(raw.get("before_script"))
        self.script: list[str] = _coerce_script_list(raw.get("script"))
        self.after_script: list[str] = _coerce_script_list(raw.get("after_script"))
        self.cache: dict | list | None = raw.get("cache")
        self.artifacts: dict | None = raw.get("artifacts")
        self.variables: dict = raw.get("variables", {})
        self.rules: list[dict] = raw.get("rules", [])
        self.only: Any = raw.get("only")
        self.except_: Any = raw.get("except")
        self.needs: list = raw.get("needs", [])
        self.tags: list[str] = raw.get("tags", [])
        self.allow_failure: bool = raw.get("allow_failure", False)
        self.when: str | None = raw.get("when")
        self.environment: Any = raw.get("environment")
        self.retry: Any = raw.get("retry")
        # Enterprise features
        self.parallel: Any = raw.get("parallel")
        self.trigger: Any = raw.get("trigger")
        self.timeout: str | None = raw.get("timeout")
        self.resource_group: str | None = raw.get("resource_group")
        self.interruptible: bool = raw.get("interruptible", False)
        self.coverage: str | None = raw.get("coverage")
        self.dependencies: list = raw.get("dependencies", [])
        self._raw = raw
        # Warnings that need manual review
        self.warnings: list[str] = []


class CIPipeline:
    """Intermediate representation of a full .gitlab-ci.yml pipeline."""

    def __init__(self):
        self.stages: list[str] = []
        self.global_image: str | None = None
        self.global_services: list = []
        self.global_before_script: list[str] = []
        self.global_after_script: list[str] = []
        self.global_variables: dict = {}
        self.global_cache: dict | list | None = None
        self.includes: list = []
        self.jobs: list[CIJob] = []
        self.warnings: list[str] = []


# =====================================================================
# Parser: .gitlab-ci.yml → CIPipeline
# =====================================================================

_GLOBAL_KEYS = {
    "stages", "image", "services", "before_script", "after_script",
    "variables", "cache", "include", "default", "workflow",
}


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep-merge *override* into *base*.

    * Dict values are merged recursively.
    * All other types (lists, scalars) *override* wins.
    """
    result = copy.deepcopy(base)
    for key, val in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = copy.deepcopy(val)
    return result


def _resolve_extends(data: dict) -> dict:
    """Resolve ``extends:`` template inheritance in *data* (mutates in-place).

    Templates are ``.``-prefixed keys whose values are dicts.  Jobs can
    extend one or more templates::

        .base:
          image: python:3.11
          before_script: [pip install ...]

        lint:
          extends: .base          # or extends: [.base, .extra]
          script: [ruff check .]

    After resolution *lint* will carry the merged image + before_script
    from *.base* plus its own *script*.  Chains (template extending
    template) and lists are supported.  Circular refs are detected.
    """
    templates: dict[str, dict] = {
        k: v for k, v in data.items()
        if k.startswith(".") and isinstance(v, dict)
    }
    _resolved_cache: dict[str, dict] = {}

    def _resolve_template(name: str, seen: set | None = None) -> dict:
        if name in _resolved_cache:
            return copy.deepcopy(_resolved_cache[name])
        if seen is None:
            seen = set()
        if name in seen:
            return {}  # circular reference guard
        seen.add(name)
        tmpl = copy.deepcopy(templates.get(name, {}))
        parent_names = tmpl.pop("extends", None)
        if parent_names:
            if isinstance(parent_names, str):
                parent_names = [parent_names]
            merged: dict = {}
            for parent in parent_names:
                merged = _deep_merge(merged, _resolve_template(parent, seen))
            tmpl = _deep_merge(merged, tmpl)
        _resolved_cache[name] = tmpl
        return copy.deepcopy(tmpl)

    # Resolve non-template jobs that use extends
    for key, val in data.items():
        if key.startswith(".") or not isinstance(val, dict):
            continue
        extends = val.pop("extends", None)
        if not extends:
            continue
        if isinstance(extends, str):
            extends = [extends]
        merged: dict = {}
        for tmpl_name in extends:
            merged = _deep_merge(merged, _resolve_template(tmpl_name))
        data[key] = _deep_merge(merged, val)

    return data


def parse_gitlab_ci(ci_content: str) -> CIPipeline:
    """Parse raw YAML content into a CIPipeline IR."""
    data = yaml.safe_load(ci_content) or {}

    # ----- resolve extends: templates BEFORE anything else -----
    _resolve_extends(data)

    pipe = CIPipeline()

    pipe.stages = data.get("stages", ["build", "test", "deploy"])
    pipe.global_image = data.get("image") or data.get("default", {}).get("image")
    pipe.global_services = data.get("services", []) or data.get("default", {}).get("services", [])
    pipe.global_before_script = _coerce_script_list(data.get("before_script") or data.get("default", {}).get("before_script"))
    pipe.global_after_script = _coerce_script_list(data.get("after_script") or data.get("default", {}).get("after_script"))
    pipe.global_variables = data.get("variables", {})
    pipe.global_cache = data.get("cache") or data.get("default", {}).get("cache")
    pipe.includes = _normalise_includes(data.get("include", []))

    if pipe.includes:
        pipe.warnings.append(
            f"Pipeline uses {len(pipe.includes)} include(s) — review composite action conversion"
        )

    for key, val in data.items():
        if key.startswith(".") or key in _GLOBAL_KEYS or key == "default" or key == "workflow":
            continue
        if not isinstance(val, dict):
            continue
        # It's a job definition
        # Inherit globals where the job doesn't override
        job_data = copy.deepcopy(val)
        if "before_script" not in job_data and pipe.global_before_script:
            job_data["before_script"] = pipe.global_before_script
        if "after_script" not in job_data and pipe.global_after_script:
            job_data["after_script"] = pipe.global_after_script
        if "image" not in job_data and pipe.global_image:
            job_data["image"] = pipe.global_image
        if "services" not in job_data and pipe.global_services:
            job_data["services"] = pipe.global_services
        if "cache" not in job_data and pipe.global_cache:
            job_data["cache"] = pipe.global_cache
        # Merge global variables (job overrides)
        merged_vars = {**pipe.global_variables, **job_data.get("variables", {})}
        job_data["variables"] = merged_vars

        pipe.jobs.append(CIJob(key, job_data))

    return pipe


def _normalise_includes(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, str):
        return [{"local": raw}]
    if isinstance(raw, dict):
        return [raw]
    return list(raw)


# =====================================================================
# Converter: CIPipeline → GitHub Actions workflow dict
# =====================================================================


def convert_pipeline(pipe: CIPipeline) -> dict:
    """Convert a CIPipeline IR to a GitHub Actions workflow dict.

    Follows GitHub Actions best practices:
      - Least-privilege ``permissions:`` block
      - Workflow-level ``concurrency:`` to cancel redundant runs
      - ``actions/checkout@v4`` with ``persist-credentials: false``
      - ``actions/setup-*`` steps when a language image is detected
      - ``hashFiles()`` in cache keys
      - ``retention-days`` on artifact uploads
      - ``actions/download-artifact@v4`` for inter-job dependencies
      - Environment protection rules for ``when: manual`` jobs
    """
    workflow: dict = {"name": "CI", "on": _build_triggers(pipe)}

    # GH Best Practice: least-privilege permissions (expand per-job as needed)
    workflow["permissions"] = {"contents": "read"}

    # GH Best Practice: cancel redundant runs on the same branch
    workflow["concurrency"] = {
        "group": "${{ github.workflow }}-${{ github.ref }}",
        "cancel-in-progress": True,
    }

    if pipe.global_variables:
        workflow["env"] = _convert_variables(pipe.global_variables)

    # Pre-scan: which jobs produce artifacts? (for download-artifact injection)
    _artifact_jobs: set[str] = set()
    for job in pipe.jobs:
        if job.artifacts and job.artifacts.get("paths"):
            _artifact_jobs.add(_sanitise_id(job.name))

    jobs: dict = {}
    stage_order = {s: i for i, s in enumerate(pipe.stages)}

    for job in pipe.jobs:
        gha_job = _convert_job(job, stage_order, pipe, _artifact_jobs)
        jobs[_sanitise_id(job.name)] = gha_job

    workflow["jobs"] = jobs
    return workflow


def _build_triggers(pipe: CIPipeline) -> dict:
    """Build the ``on:`` section.

    Default: push + pull_request.  Adds ``workflow_dispatch`` when any
    job uses ``when: manual``, ``schedule`` from workflow rules or
    ``only: schedules``, and ``workflow_call`` for trigger callers.
    """
    triggers: dict = {
        "push": {"branches": ["main", "master", "develop"]},
        "pull_request": {"branches": ["main", "master"]},
    }
    # Detect manual jobs → add workflow_dispatch
    has_manual = any(j.when == "manual" for j in pipe.jobs)
    if has_manual:
        triggers["workflow_dispatch"] = {}

    # Detect trigger jobs → add workflow_call so this can be a reusable workflow
    has_trigger_callers = any(j.trigger for j in pipe.jobs)
    if has_trigger_callers:
        triggers["workflow_call"] = {}

    # Detect scheduled pipelines (only: schedules / rules with schedules)
    has_schedule = any(
        (j.only and "schedules" in str(j.only))
        or any("schedules" in str(r.get("if", "")) or "schedule" in str(r.get("if", ""))
               for r in j.rules)
        for j in pipe.jobs
    )
    if has_schedule:
        triggers["schedule"] = [{"cron": "0 2 * * 1"}]  # Weekly Monday 2am — customise
        pipe.warnings.append(
            "Detected scheduled pipeline → added `on: schedule` with weekly cron; "
            "adjust the cron expression to match your GitLab pipeline schedule"
        )

    return triggers


def _convert_job(
    job: CIJob,
    stage_order: dict,
    pipe: CIPipeline,
    upstream_artifact_jobs: set[str] | None = None,
) -> dict:
    gha: dict = {}

    # ---- runs-on / container ----------------------------------------
    # Tags take priority — they indicate self-hosted / platform-specific
    # runners.  Fall back to image-based detection.
    if job.tags:
        runs_on = _convert_tags(job.tags)
        # If we detected a Windows runner from tags, note it
        _, container = _convert_image(job.image)
        if container:
            gha["container"] = container
    else:
        runs_on, container = _convert_image(job.image)
        if container:
            gha["container"] = container
    gha["runs-on"] = runs_on

    # ---- services ----------------------------------------------------
    if job.services:
        gha["services"] = _convert_services(job.services)

    # ---- strategy (parallel:matrix) ----------------------------------
    strategy = _convert_parallel(job.parallel)
    if strategy:
        gha["strategy"] = strategy

    # ---- needs (dependency graph) ------------------------------------
    if job.needs:
        gha["needs"] = [_sanitise_id(n) if isinstance(n, str) else _sanitise_id(n.get("job", "")) for n in job.needs]
    else:
        # Derive needs from stage ordering
        predecessors = _stage_predecessors(job.stage, pipe.jobs, stage_order)
        if predecessors:
            gha["needs"] = predecessors

    # ---- condition ---------------------------------------------------
    condition = _convert_rules(job)
    if condition:
        gha["if"] = condition

    # ---- continue-on-error -------------------------------------------
    if job.allow_failure:
        gha["continue-on-error"] = True

    # ---- timeout-minutes ---------------------------------------------
    timeout_min = _convert_timeout(job.timeout)
    if timeout_min:
        gha["timeout-minutes"] = timeout_min

    # ---- concurrency (resource_group / interruptible) ----------------
    concurrency = _convert_concurrency(job.resource_group, job.interruptible)
    if concurrency:
        gha["concurrency"] = concurrency

    # ---- environment / manual approval --------------------------------
    if job.environment:
        env_name = job.environment if isinstance(job.environment, str) else job.environment.get("name", "")
        if env_name:
            gha["environment"] = env_name
    elif job.when == "manual":
        # GH Best Practice: map manual triggers to environment protection
        # rules instead of relying on workflow_dispatch alone
        gha["environment"] = "manual-approval"

    # ---- env vars ----------------------------------------------------
    if job.variables:
        gha["env"] = _convert_variables(job.variables)

    # ---- detect Windows cmd shell ------------------------------------
    is_windows_cmd = _is_windows_cmd(job)
    shell_override = "cmd" if is_windows_cmd else None

    # If cmd detected and runs-on is still the default ubuntu, flip to Windows
    if is_windows_cmd and gha["runs-on"] == "ubuntu-latest":
        gha["runs-on"] = "windows-latest"

    # ---- when: always → job-level if ---------------------------------
    if job.when == "always":
        gha["if"] = "${{ always() }}"

    # ---- steps -------------------------------------------------------
    steps: list[dict] = []

    # Checkout — GH Best Practice: persist-credentials: false for security;
    # fetch-depth: 0 only when full history / tags are needed.
    _checkout: dict[str, Any] = {
        "uses": "actions/checkout@v4",
        "with": {"persist-credentials": False},
    }
    _needs_full_history = (
        job.environment
        or any("tag" in str(getattr(job, "only", "") or "").lower() for _ in [1])
        or any("tag" in str(r.get("if", "")).lower() for r in job.rules)
    )
    if _needs_full_history:
        _checkout["with"]["fetch-depth"] = 0
    steps.append(_checkout)

    # Download artifacts from upstream dependency jobs (GH Best Practice)
    if upstream_artifact_jobs:
        resolved_needs = gha.get("needs", [])
        for need_id in (resolved_needs if isinstance(resolved_needs, list) else [resolved_needs]):
            if need_id in upstream_artifact_jobs:
                steps.append({
                    "name": f"Download artifacts from {need_id}",
                    "uses": "actions/download-artifact@v4",
                    "with": {"name": f"{need_id}-artifacts"},
                })

    # Setup action for language runtime (GH Best Practice: prefer
    # actions/setup-* over container images for caching & cross-platform)
    _setup = _detect_setup_action(job.image)
    if _setup:
        steps.append(_setup)

    # before_script
    if job.before_script:
        step: dict = {
            "name": "Pre-steps (before_script)",
            "run": _convert_script_block(job.before_script),
        }
        if shell_override:
            step["shell"] = shell_override
        steps.append(step)

    # cache
    cache_step = _convert_cache(job.cache)
    if cache_step:
        steps.append(cache_step)

    # main script
    if job.script:
        step = {
            "name": f"Run {job.name}",
            "run": _convert_script_block(job.script),
        }
        if shell_override:
            step["shell"] = shell_override
        steps.append(step)

    # after_script
    if job.after_script:
        step = {
            "name": "Post-steps (after_script)",
            "if": "always()",
            "run": _convert_script_block(job.after_script),
        }
        if shell_override:
            step["shell"] = shell_override
        steps.append(step)

    # artifacts
    artifact_steps = _convert_artifacts(job.artifacts, job.name)
    steps.extend(artifact_steps)

    gha["steps"] = steps

    # ---- trigger (child / multi-project pipeline) --------------------
    if job.trigger:
        _handle_trigger(job, gha)

    # ---- retry -------------------------------------------------------
    if job.retry:
        _handle_retry(job, gha)

    # ---- coverage (GH Actions Importer: codecov/codecov-action) ------
    if job.coverage:
        gha["steps"].append({
            "name": "Upload coverage to Codecov",
            "uses": "codecov/codecov-action@v4",
            "if": "always()",
            "with": {
                "fail_ci_if_error": False,
            },
            "env": {
                "CODECOV_TOKEN": "${{ secrets.CODECOV_TOKEN }}",
            },
        })
        job.warnings.append(
            f"coverage regex '{job.coverage}' → added codecov/codecov-action step; "
            f"configure CODECOV_TOKEN secret in repo settings"
        )

    # ---- Docker build → docker/build-push-action (GH Importer) ------
    _inject_docker_build_push(job, gha)

    # ---- when: manual ------------------------------------------------
    if job.when == "manual":
        job.warnings.append(
            "Job uses `when: manual` — mapped to environment 'manual-approval'; "
            "configure required reviewers via Settings → Environments in GitHub"
        )

    # Collect warnings
    if job.warnings:
        gha["# WARNINGS"] = job.warnings

    return gha


# =====================================================================
# Sub-converters
# =====================================================================


def _convert_variables(variables: dict) -> dict:
    """Convert GitLab CI variables dict to GitHub Actions env dict.

    Masked variables get a ``${{ secrets.KEY }}`` reference; plain
    variables are kept as literal values with CI-variable name
    substitution applied.
    """
    env: dict = {}
    for key, val in variables.items():
        if isinstance(val, dict):
            # GitLab expanded variable syntax: {value: ..., protected: ...}
            env[key] = _substitute_vars(str(val.get("value", "")))
        else:
            env[key] = _substitute_vars(str(val))
    return env


def _convert_image(image) -> tuple[str, dict | None]:
    """Convert GitLab image: to runs-on + optional container."""
    if not image:
        return "ubuntu-latest", None
    if isinstance(image, str):
        # Check if it maps to a well-known runner
        for prefix, runner in RUNNER_IMAGE_MAP.items():
            if image.startswith(prefix):
                return runner, {"image": image}
        return "ubuntu-latest", {"image": image}
    if isinstance(image, dict):
        name = image.get("name", "")
        container: dict = {"image": name}
        if "entrypoint" in image:
            container["options"] = f"--entrypoint {' '.join(image['entrypoint'])}"
        return "ubuntu-latest", container
    return "ubuntu-latest", None


def _detect_setup_action(image) -> dict | None:
    """Return an ``actions/setup-*`` step for the given container image.

    GH Best Practice: setup actions give better caching, faster startup,
    and cross-platform support compared to running inside a container.
    """
    if not image:
        return None
    img_str = image if isinstance(image, str) else image.get("name", "")
    if not img_str:
        return None
    parts = img_str.split(":")
    base = parts[0].split("/")[-1]  # registry/org/image:tag → image
    version = parts[1] if len(parts) > 1 else ""

    for prefix, setup in IMAGE_SETUP_MAP.items():
        if base.startswith(prefix):
            step: dict[str, Any] = {
                "name": f"Set up {prefix.capitalize()}",
                "uses": setup["action"],
            }
            if version:
                # Strip distro suffixes: 3.11-slim-bookworm → 3.11
                clean = re.sub(r"-(slim|alpine|buster|bullseye|bookworm|jammy).*", "", version)
                step["with"] = {setup["version_key"]: clean}
                if prefix in ("java", "gradle", "maven"):
                    step["with"]["distribution"] = "temurin"
            return step
    return None


def _convert_services(services: list) -> dict:
    """Convert GitLab services: to GitHub Actions service containers."""
    result: dict = {}
    for svc in services:
        if isinstance(svc, str):
            alias = svc.split(":")[0].split("/")[-1]
            result[alias] = {"image": svc}
        elif isinstance(svc, dict):
            alias = svc.get("alias", svc.get("name", "svc").split(":")[0].split("/")[-1])
            entry: dict = {"image": svc.get("name", "")}
            if "variables" in svc:
                entry["env"] = svc["variables"]
            if "command" in svc:
                entry["options"] = f"--entrypoint {' '.join(svc['command'])}"
            result[alias] = entry
    return result


def _convert_cache(cache) -> dict | None:
    """Convert GitLab cache: to actions/cache step.

    GH Best Practice: use ``hashFiles()`` for file-based cache keys and
    always provide ``restore-keys`` for partial-match fallback.
    """
    if not cache:
        return None
    if isinstance(cache, list):
        cache = cache[0] if cache else {}
    paths = cache.get("paths", [])
    key_raw = cache.get("key", "default-cache")
    if isinstance(key_raw, dict):
        files = key_raw.get("files", [])
        prefix = key_raw.get("prefix", "cache")
        if files:
            hash_args = ", ".join(f"'{f}'" for f in files)
            key_str = f"${{{{ runner.os }}}}-{prefix}-${{{{ hashFiles({hash_args}) }}}}"
        else:
            key_str = f"${{{{ runner.os }}}}-{prefix}"
    else:
        key_str = f"${{{{ runner.os }}}}-{_substitute_vars(str(key_raw))}"
    if not paths:
        return None
    # Derive a restore-key prefix for partial cache hits
    restore_prefix = key_str.rsplit("-$", 1)[0] + "-" if "-$" in key_str else key_str
    return {
        "uses": "actions/cache@v4",
        "with": {
            "path": "\n".join(paths),
            "key": key_str,
            "restore-keys": restore_prefix,
        },
    }


def _convert_artifacts(artifacts: dict | None, job_name: str) -> list[dict]:
    """Convert GitLab artifacts: to upload/download artifact steps."""
    if not artifacts:
        return []
    steps: list[dict] = []
    paths = artifacts.get("paths", [])
    if paths:
        # Paths should be strings; coerce any non-str items
        str_paths = [str(p) if not isinstance(p, str) else p for p in paths]
        steps.append({
            "uses": "actions/upload-artifact@v4",
            "if": "always()",
            "with": {
                "name": f"{_sanitise_id(job_name)}-artifacts",
                "path": "\n".join(str_paths),
                "retention-days": 30,
            },
        })
    reports = artifacts.get("reports", {})
    if reports:
        for report_type, report_paths in reports.items():
            # report_paths can be: str, list[str], or dict (e.g. coverage_report)
            if isinstance(report_paths, dict):
                # Extract 'path' key from dict-style reports like coverage_report
                p = report_paths.get("path", report_paths.get("paths", ""))
                rp = [p] if isinstance(p, str) else list(p) if isinstance(p, list) else [str(p)]
            elif isinstance(report_paths, list):
                rp = report_paths
            else:
                rp = [report_paths]
            # Ensure all items are strings
            rp = [str(item) if not isinstance(item, str) else item for item in rp]
            rp = [item for item in rp if item]  # drop empties
            if not rp:
                continue
            steps.append({
                "uses": "actions/upload-artifact@v4",
                "with": {
                    "name": f"{_sanitise_id(job_name)}-{report_type}",
                    "path": "\n".join(rp),
                    "retention-days": 30,
                },
            })
    return steps


def _convert_rules(job: CIJob) -> str | None:
    """Convert rules/only/except to a GHA if: expression (best-effort)."""
    if job.rules:
        conditions: list[str] = []
        for rule in job.rules:
            if_expr = rule.get("if")
            when = rule.get("when", "on_success")
            if if_expr:
                conditions.append(_translate_rule_if(if_expr))
            if when == "manual":
                job.warnings.append("Manual trigger detected — consider workflow_dispatch")
        if conditions:
            return " || ".join(conditions)
    if job.only:
        return _translate_only_except(job.only, negate=False)
    if job.except_:
        return _translate_only_except(job.except_, negate=True)
    return None


def _translate_rule_if(expr: str) -> str:
    """Best-effort translation of GitLab rule if: to GHA expression."""
    result = expr
    # $CI_COMMIT_BRANCH == "main" → github.ref_name == 'main'
    result = result.replace("$CI_COMMIT_BRANCH", "github.ref_name")
    result = result.replace("$CI_PIPELINE_SOURCE", "github.event_name")
    result = result.replace("$CI_MERGE_REQUEST_IID", "github.event.pull_request.number")
    result = result.replace("$CI_COMMIT_TAG", "github.ref_type == 'tag'")
    result = result.replace("merge_request_event", "pull_request")
    result = result.replace("==", "==")
    return result


def _translate_only_except(value, negate: bool = False) -> str:
    """Rough translation of only/except to GHA condition."""
    branches: list[str] = []
    if isinstance(value, list):
        branches = value
    elif isinstance(value, dict):
        branches = value.get("refs", [])
    parts = []
    for b in branches:
        if b == "merge_requests":
            parts.append("github.event_name == 'pull_request'")
        elif b == "tags":
            parts.append("startsWith(github.ref, 'refs/tags/')")
        else:
            parts.append(f"github.ref_name == '{b}'")
    expr = " || ".join(parts)
    if negate and expr:
        return f"!({expr})"
    return expr


def _stage_predecessors(
    stage: str, all_jobs: list[CIJob], stage_order: dict
) -> list[str]:
    """Find all jobs from previous stages to use as `needs:`.

    Walks backwards through stages so that empty intermediate stages
    are skipped — e.g. if stages are ``[a, b, c]`` and ``b`` has no
    jobs, a job in ``c`` will depend on the jobs in ``a``.
    """
    current_idx = stage_order.get(stage, 0)
    # Walk backwards until we find a stage that actually has jobs
    for seek_idx in range(current_idx - 1, -1, -1):
        prev_stages = {s for s, i in stage_order.items() if i == seek_idx}
        predecessors = [_sanitise_id(j.name) for j in all_jobs if j.stage in prev_stages]
        if predecessors:
            return predecessors
    return []


def _convert_script_block(lines: list[str]) -> str:
    # Safety net: coerce any remaining non-strings (shouldn't happen
    # after CIJob, but keeps us resilient to ad-hoc callers).
    safe = [_coerce_script_line(l) for l in lines]
    return _substitute_vars("\n".join(safe))


def _substitute_vars(text: str) -> str:
    """Replace GitLab CI predefined variables with GitHub equivalents.

    Handles both Unix-style ``$CI_VAR`` and Windows cmd-style
    ``%CI_VAR%`` references.  Protects existing ``${{ }}`` tokens.
    """
    # 0. Protect existing ${{ ... }} expressions from later passes
    _placeholders: list[str] = []
    def _protect(m):
        _placeholders.append(m.group(0))
        return f"__GHA_EXPR_{len(_placeholders) - 1}__"
    text = re.sub(r"\$\{\{[^}]*\}\}", _protect, text)

    # 1. Cmd-style %CI_*% → GitHub expression
    for gl_var, gh_var in VARIABLE_MAP.items():
        bare = gl_var.lstrip("$")
        text = text.replace(f"%{bare}%", gh_var)
    # 2. Unix-style $CI_VAR
    for gl_var, gh_var in VARIABLE_MAP.items():
        text = text.replace(gl_var, gh_var)
    # 3. Replace remaining $VARIABLE_NAME → ${{ env.VARIABLE_NAME }}
    text = re.sub(
        r"\$([A-Z_][A-Z0-9_]*)",
        lambda m: f"${{{{ env.{m.group(1)} }}}}",
        text,
    )
    # 4. Restore protected expressions
    for i, original in enumerate(_placeholders):
        text = text.replace(f"__GHA_EXPR_{i}__", original)
    return text


def _sanitise_id(name: str) -> str:
    """GitHub Actions job IDs must be [a-zA-Z_][a-zA-Z0-9_-]*."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", name)


# =====================================================================
# Enterprise sub-converters
# =====================================================================


def _convert_tags(tags: list[str]) -> str | list[str]:
    """Convert GitLab runner ``tags:`` to a GitHub ``runs-on:`` value.

    Known tags (windows, linux, macos, docker) map to GitHub-hosted
    runners.  If *any* tag is unrecognised the job is assumed to
    target self-hosted runners and all tags are emitted as labels::

        tags: [windows, dotnet]  →  runs-on: [self-hosted, windows, dotnet]
        tags: [linux]            →  runs-on: ubuntu-latest
        tags: [gpu, cuda]        →  runs-on: [self-hosted, gpu, cuda]
    """
    if len(tags) == 1 and tags[0].lower() in TAG_RUNNER_MAP:
        return TAG_RUNNER_MAP[tags[0].lower()]

    # Check if every tag maps to a known hosted runner
    all_known = all(t.lower() in TAG_RUNNER_MAP for t in tags)
    if all_known and tags:
        # Return the runner for the most specific tag (first wins)
        return TAG_RUNNER_MAP[tags[0].lower()]

    # Mix of known and unknown → self-hosted with all tags as labels
    labels = ["self-hosted"] + [t.lower() for t in tags]
    return labels


def _convert_parallel(parallel: Any) -> dict | None:
    """Convert GitLab ``parallel:`` to GitHub Actions ``strategy:``."""
    if not parallel:
        return None

    # Simple integer parallel → fan-out via matrix index
    if isinstance(parallel, int):
        return {
            "matrix": {"PARALLEL_INDEX": list(range(1, parallel + 1))},
            "fail-fast": False,
        }

    # parallel: matrix: [...]
    if isinstance(parallel, dict) and "matrix" in parallel:
        gl_matrix = parallel["matrix"]
        # GitLab matrix is a list of dicts; GitHub matrix is a single dict
        # of lists.  We need to union them.
        gh_matrix: dict[str, list] = {}
        for entry in gl_matrix:
            for var, vals in entry.items():
                if var not in gh_matrix:
                    gh_matrix[var] = []
                if isinstance(vals, list):
                    for v in vals:
                        if v not in gh_matrix[var]:
                            gh_matrix[var].append(v)
                elif vals not in gh_matrix[var]:
                    gh_matrix[var].append(vals)
        return {"matrix": gh_matrix, "fail-fast": False}

    return None


def _convert_timeout(timeout: str | None) -> int | None:
    """Convert GitLab ``timeout:`` string to integer minutes.

    Supports: ``"30 minutes"``, ``"1h 30m"``, ``"2 hours"``, ``"90m"``, etc.
    """
    if not timeout:
        return None
    if isinstance(timeout, (int, float)):
        return int(timeout)

    m = _TIMEOUT_RE.match(str(timeout))
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = int(m.group(3) or 0)
    total = hours * 60 + minutes + (1 if seconds > 0 else 0)
    return total if total > 0 else None


def _convert_concurrency(
    resource_group: str | None, interruptible: bool = False
) -> dict | None:
    """Convert ``resource_group:`` / ``interruptible:`` to GHA ``concurrency:``."""
    if not resource_group:
        if interruptible:
            return {"group": "${{ github.workflow }}-${{ github.ref }}", "cancel-in-progress": True}
        return None
    return {
        "group": _substitute_vars(resource_group),
        "cancel-in-progress": interruptible,
    }


_CMD_PATTERNS = re.compile(
    r"(?:"
    r"[A-Z]:\\|"             # Drive letter path e.g. D:\, C:\
    r"^[A-Z]:$|"             # Bare drive switch e.g. D: on its own line
    r"\bcopy\b|"             # cmd copy
    r"\bxcopy\b|"            # cmd xcopy
    r"\bdel\b|"              # cmd del
    r"\bmkdir\b|"            # cmd mkdir (also valid bash but combined with other signals)
    r"\bset\s+[A-Z]|"        # cmd set VAR=
    r"\bcall\b|"             # cmd call
    r"\becho\.\b|"           # cmd echo.
    r"\brd\b|"               # cmd rd (remove dir)
    r"\.\\[A-Za-z]|"         # .\executable (Windows relative backslash)
    r"(?:^|\s|[\"(])%[A-Z_]+%" # cmd %VAR% expansion (after space, quote, paren, or start)
    r")",
    re.IGNORECASE | re.MULTILINE,
)


_WIN_PATH_RE = re.compile(r"[A-Z]:[/\\]", re.IGNORECASE)


def _is_windows_cmd(job: CIJob) -> bool:
    """Heuristic: detect if a job's scripts use Windows cmd syntax.

    Also considers the job's variable *values* — if they contain Windows
    drive-letter paths (``C:\\softwares\\…``) the job is clearly
    targeting a Windows runner even when scripts are short.
    """
    all_lines = (job.before_script or []) + (job.script or []) + (job.after_script or [])
    text = "\n".join(str(l) for l in all_lines)
    matches = _CMD_PATTERNS.findall(text)
    score = len(matches)

    # Boost: variable values containing Windows paths (e.g. C:\softwares)
    for val in job.variables.values():
        if isinstance(val, str) and _WIN_PATH_RE.search(val):
            score += 1

    # Require at least 2 cmd-like signals to avoid false positives
    return score >= 2


def _handle_trigger(job: CIJob, gha: dict) -> None:
    """Add warnings / comments for ``trigger:`` (child/multi-project pipelines)."""
    trigger = job.trigger
    if isinstance(trigger, str):
        job.warnings.append(
            f"Multi-project trigger '{trigger}' — convert to a "
            f"reusable workflow (workflow_call) in the target repo"
        )
    elif isinstance(trigger, dict):
        include = trigger.get("include")
        project = trigger.get("project")
        if include:
            job.warnings.append(
                f"Child pipeline trigger (include: {include}) — convert to "
                f"reusable workflow with `uses: ./.github/workflows/<file>.yml`"
            )
        if project:
            job.warnings.append(
                f"Multi-project trigger (project: {project}) — convert to "
                f"repository_dispatch or reusable workflow (workflow_call)"
            )
        strategy_val = trigger.get("strategy")
        if strategy_val == "depend":
            job.warnings.append(
                "trigger:strategy:depend — the parent waits for child; "
                "use a reusable workflow call (not dispatch) to preserve this"
            )
    # Replace steps with a placeholder comment
    gha.setdefault("steps", []).insert(0, {
        "name": "TODO: Convert trigger to reusable workflow call",
        "run": "echo 'This job was a GitLab trigger — needs manual conversion'",
    })


def _handle_retry(job: CIJob, gha: dict) -> None:
    """Convert ``retry:`` to step-level retry-on-failure wrapper."""
    retry = job.retry
    max_retries = 2
    if isinstance(retry, int):
        max_retries = retry
    elif isinstance(retry, dict):
        max_retries = retry.get("max", 2)
        when = retry.get("when")
        if when:
            job.warnings.append(
                f"retry:when:{when} — GitHub Actions doesn't natively "
                f"support conditional retry; consider nick-fields/retry action"
            )

    # Wrap the main script step with nick-fields/retry
    for step in gha.get("steps", []):
        if step.get("name", "").startswith("Run "):
            original_run = step.pop("run", "")
            step.pop("name", None)
            step["name"] = f"Run {job.name} (with retry)"
            step["uses"] = "nick-fields/retry@v3"
            step["with"] = {
                "max_attempts": max_retries,
                "timeout_minutes": gha.get("timeout-minutes", 30),
                "command": original_run,
            }
            break


# -- GH Actions Importer: docker build → docker/build-push-action ----

_DOCKER_BUILD_RE = re.compile(
    r"docker\s+build\b", re.IGNORECASE,
)
_DOCKER_PUSH_RE = re.compile(
    r"docker\s+push\b", re.IGNORECASE,
)


def _inject_docker_build_push(job: CIJob, gha: dict) -> None:
    """Replace inline ``docker build`` / ``docker push`` with the
    recommended ``docker/build-push-action@v5``.

    GH Actions Importer guideline: use the official Docker actions for
    build caching (GHCR layer cache), provenance attestation, and
    multi-platform support.
    """
    all_script = "\n".join(job.script or [])
    has_build = bool(_DOCKER_BUILD_RE.search(all_script))
    has_push = bool(_DOCKER_PUSH_RE.search(all_script))
    if not has_build:
        return

    # Find and replace the main run step with docker/build-push-action
    for i, step in enumerate(gha.get("steps", [])):
        if step.get("name", "").startswith("Run ") and "run" in step:
            # Insert GHCR login + build-push before the run step
            login_step = {
                "name": "Log in to GHCR",
                "uses": "docker/login-action@v3",
                "with": {
                    "registry": "ghcr.io",
                    "username": "${{ github.actor }}",
                    "password": "${{ secrets.GITHUB_TOKEN }}",
                },
            }
            build_step = {
                "name": "Build and push Docker image",
                "uses": "docker/build-push-action@v5",
                "with": {
                    "context": ".",
                    "push": has_push,
                    "tags": "ghcr.io/${{ github.repository }}:${{ github.sha }},ghcr.io/${{ github.repository }}:latest",
                    "cache-from": "type=gha",
                    "cache-to": "type=gha,mode=max",
                },
            }
            # Replace the inline docker run step
            gha["steps"][i] = login_step
            gha["steps"].insert(i + 1, build_step)
            # Add permissions for packages
            gha.setdefault("permissions", {})
            if isinstance(gha["permissions"], dict):
                gha["permissions"]["packages"] = "write"
            job.warnings.append(
                "Docker build/push → replaced with docker/build-push-action@v5 "
                "and docker/login-action@v3 (GH Actions Importer best practice)"
            )
            break


# =====================================================================
# CI/CD Migration Stage (orchestrator)
# =====================================================================

class CICDMigrationStage:
    """
    For each project in the audit report, parses .gitlab-ci.yml,
    converts to GitHub Actions, and writes output workflows.

    Handles **per-branch CI** — if ``.gitlab-ci.yml`` differs across
    branches the stage emits a separate workflow file for each unique
    variant (``ci.yml`` for the default branch, ``ci-<branch>.yml``
    for others).  Also migrates CI variables to a secrets manifest.
    """

    def __init__(self, config):
        self.config = config
        gitlab_cfg = config.get("gitlab", {})
        self.gitlab_url = gitlab_cfg.get("url", "").rstrip("/")
        self.gitlab_token = gitlab_cfg.get("token", "")
        self.output_dir = Path(config.get("output_dir", "output"))
        self.dry_run = config.get("options", {}).get("dry_run", True)

    def execute(self) -> bool:
        logger.info("[CICD] Starting CI/CD conversion …")
        audit = self._load_audit()
        if not audit:
            logger.error("[CICD] No audit_report.json — run discovery first.")
            return False

        projects = audit.get("projects", [])
        project_cicd = audit.get("project_cicd", {})
        repo_details = audit.get("repo_details", {})
        results: list[dict] = []

        for p in projects:
            pid = str(p["id"])
            repo_name = _github_repo_name(p)
            cicd_info = project_cicd.get(pid, {})

            if not cicd_info.get("has_ci_file"):
                results.append({"repo": repo_name, "status": "no_ci_file"})
                continue

            ci_parsed = cicd_info.get("ci_parsed")

            # ---- Preserve original .gitlab-ci.yml in old/ directory ---
            ci_raw = cicd_info.get("ci_raw")
            if ci_raw:
                self._write_original_ci(repo_name, ci_raw)

            # ---- Handle parse errors with raw-YAML fallback -----------
            if not ci_parsed or ci_parsed.get("_parse_error"):
                # Try raw YAML with backslash fix (Windows paths)
                if ci_raw:
                    try:
                        fixed_yaml = ci_raw.replace('\\', '/')
                        ci_parsed = yaml.safe_load(fixed_yaml)
                        if ci_parsed:
                            logger.info("[CICD] Recovered %s via backslash-fix parse", repo_name)
                        else:
                            results.append({"repo": repo_name, "status": "parse_error"})
                            continue
                    except yaml.YAMLError:
                        results.append({"repo": repo_name, "status": "parse_error"})
                        continue
                else:
                    results.append({"repo": repo_name, "status": "parse_error"})
                    continue

            # ---- Default branch workflow --------------------------------
            ci_yaml = yaml.dump(ci_parsed, default_flow_style=False)
            default_hash = hash(ci_yaml)
            all_warnings: list[str] = []

            try:
                pipeline = parse_gitlab_ci(ci_yaml)
                workflow = convert_pipeline(pipeline)
                self._write_workflow(repo_name, workflow, filename="ci.yml")
                all_warnings.extend(pipeline.warnings)
                all_warnings.extend(w for j in pipeline.jobs for w in j.warnings)
            except Exception as exc:
                logger.exception("[CICD] Failed to convert default-branch CI for %s", repo_name)
                results.append({"repo": repo_name, "status": "error", "error": str(exc)})
                continue

            # ---- Per-branch CI variants ---------------------------------
            branch_ci = self._fetch_branch_ci_variants(
                int(pid), p, repo_details.get(pid, {}), default_hash
            )
            for branch_name, branch_yaml in branch_ci.items():
                try:
                    bp = parse_gitlab_ci(branch_yaml)
                    bw = convert_pipeline(bp)
                    # Scope the workflow trigger to this branch
                    bw["on"] = {
                        "push": {"branches": [branch_name]},
                        "pull_request": {"branches": [branch_name]},
                    }
                    bw["name"] = f"CI ({branch_name})"
                    safe_branch = re.sub(r"[^a-zA-Z0-9_-]", "_", branch_name)
                    self._write_workflow(repo_name, bw, filename=f"ci-{safe_branch}.yml")
                    all_warnings.append(
                        f"Branch '{branch_name}' has a different .gitlab-ci.yml — "
                        f"generated ci-{safe_branch}.yml"
                    )
                except Exception as exc:
                    logger.warning("[CICD] Failed to convert CI for branch '%s' of %s: %s",
                                   branch_name, repo_name, exc)
                    all_warnings.append(
                        f"Branch '{branch_name}' CI conversion failed: {exc}"
                    )

            # Variables → secrets manifest
            self._write_secrets_manifest(repo_name, cicd_info.get("variables", []))

            # ---- Modular split: extract reusable workflows -------------
            self._split_modular_workflows(repo_name, workflow, pipeline)

            status = "converted"
            if all_warnings:
                status = "converted_with_warnings"

            results.append({
                "repo": repo_name,
                "status": status,
                "warnings": all_warnings,
            })

        self._write_report(results)
        logger.info("[CICD] CI/CD conversion complete.")
        return True

    # ------------------------------------------------------------------
    # Branch-level CI detection
    # ------------------------------------------------------------------

    def _fetch_branch_ci_variants(
        self,
        project_id: int,
        project: dict,
        rd: dict,
        default_hash: int,
    ) -> dict[str, str]:
        """Return ``{branch_name: ci_yaml}`` for branches whose
        ``.gitlab-ci.yml`` differs from the default branch.

        Skips the query entirely when the GitLab URL / token are
        unavailable (e.g. offline conversion from a cached audit).
        """
        if not self.gitlab_url or not self.gitlab_token:
            return {}

        branch_count = rd.get("branch_count", 1)
        if branch_count <= 1:
            return {}

        import requests as _requests

        session = _requests.Session()
        session.headers.update({"Private-Token": self.gitlab_token})

        variants: dict[str, str] = {}
        page = 1
        while True:
            resp = session.get(
                f"{self.gitlab_url}/api/v4/projects/{project_id}/repository/branches",
                params={"per_page": 100, "page": page},
            )
            if resp.status_code != 200:
                break
            branches = resp.json()
            if not branches:
                break

            default_branch = project.get("default_branch", "main")
            for b in branches:
                bname = b.get("name", "")
                if bname == default_branch:
                    continue
                # Fetch .gitlab-ci.yml for this branch
                file_resp = session.get(
                    f"{self.gitlab_url}/api/v4/projects/{project_id}/repository/files/"
                    f"{_requests.utils.quote('.gitlab-ci.yml', safe='')}/raw",
                    params={"ref": bname},
                )
                if file_resp.status_code != 200:
                    continue
                branch_yaml = file_resp.text
                if hash(branch_yaml) != default_hash:
                    variants[bname] = branch_yaml

            nxt = resp.headers.get("x-next-page", "")
            if not nxt:
                break
            page = int(nxt)

        return variants

    # ------------------------------------------------------------------

    def _load_audit(self) -> dict | None:
        path = self.output_dir / "audit_report.json"
        if not path.exists():
            return None
        with open(path) as f:
            return json.load(f)

    def _write_workflow(self, repo_name: str, workflow: dict,
                        filename: str = "ci.yml") -> None:
        out_dir = self.output_dir / "workflows" / repo_name / ".github" / "workflows"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / filename
        with open(path, "w") as f:
            yaml.dump(workflow, f, default_flow_style=False, sort_keys=False)
        logger.info("[CICD] Workflow → %s", path)

    def _write_original_ci(self, repo_name: str, raw_yaml: str) -> None:
        """Preserve the original .gitlab-ci.yml under ``old/`` for reference."""
        out_dir = self.output_dir / "workflows" / repo_name / "old"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / ".gitlab-ci.yml"
        with open(path, "w") as f:
            f.write(raw_yaml)
        logger.info("[CICD] Original CI preserved → %s", path)

    def _split_modular_workflows(
        self,
        repo_name: str,
        workflow: dict,
        pipeline: CIPipeline,
    ) -> None:
        """Split a monolithic workflow into modular stage-based files.

        GitHub Actions Importer best practice: large pipelines should be
        split into per-stage reusable workflows called from an
        orchestrator, rather than one giant file.

        Only splits when the workflow has 4+ jobs.
        """
        jobs = workflow.get("jobs", {})
        if len(jobs) < 4:
            return

        # Group jobs by their GitLab stage
        stage_jobs: dict[str, dict] = {}
        for jname, jdata in jobs.items():
            # Find the original pipeline job to get its stage
            stage = "default"
            for pj in pipeline.jobs:
                if _sanitise_id(pj.name) == jname:
                    stage = pj.stage or "default"
                    break
            stage_jobs.setdefault(stage, {})[jname] = jdata

        # Only worth splitting if we have 2+ distinct stages
        if len(stage_jobs) < 2:
            return

        wf_dir = self.output_dir / "workflows" / repo_name / ".github" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)

        # Write per-stage reusable workflows
        stage_filenames: dict[str, str] = {}
        for stage_name, stage_job_map in stage_jobs.items():
            safe = re.sub(r"[^a-zA-Z0-9_-]", "_", stage_name)
            filename = f"_stage-{safe}.yml"
            stage_filenames[stage_name] = filename

            stage_wf: dict = {
                "name": f"Stage: {stage_name}",
                "on": {"workflow_call": {}},
                "permissions": {"contents": "read"},
                "jobs": stage_job_map,
            }
            # Remove cross-stage needs from reusable workflow jobs
            # (the orchestrator handles ordering)
            for jdata in stage_job_map.values():
                stage_local_jobs = set(stage_job_map.keys())
                if "needs" in jdata:
                    jdata["needs"] = [
                        n for n in jdata["needs"] if n in stage_local_jobs
                    ]
                    if not jdata["needs"]:
                        del jdata["needs"]

            path = wf_dir / filename
            with open(path, "w") as f:
                yaml.dump(stage_wf, f, default_flow_style=False, sort_keys=False)
            logger.info("[CICD] Modular stage workflow → %s", path)

        # Write orchestrator workflow that calls each stage
        stage_order = pipeline.stages or list(stage_jobs.keys())
        orchestrator_jobs: dict = {}
        prev_stage_id: str | None = None
        for stage_name in stage_order:
            if stage_name not in stage_filenames:
                continue
            safe = re.sub(r"[^a-zA-Z0-9_-]", "_", stage_name)
            job_entry: dict = {
                "uses": f"./.github/workflows/{stage_filenames[stage_name]}",
                "secrets": "inherit",
            }
            if prev_stage_id:
                job_entry["needs"] = [prev_stage_id]
            orchestrator_jobs[safe] = job_entry
            prev_stage_id = safe

        orchestrator: dict = {
            "name": "CI Pipeline",
            "on": workflow.get("on", {}),
            "permissions": {"contents": "read"},
            "concurrency": workflow.get("concurrency", {
                "group": "${{ github.workflow }}-${{ github.ref }}",
                "cancel-in-progress": True,
            }),
            "jobs": orchestrator_jobs,
        }
        path = wf_dir / "pipeline.yml"
        with open(path, "w") as f:
            yaml.dump(orchestrator, f, default_flow_style=False, sort_keys=False)
        logger.info("[CICD] Modular orchestrator → %s", path)

    def _write_secrets_manifest(self, repo_name: str, variables: list[dict]) -> None:
        if not variables:
            return
        out_dir = self.output_dir / "workflows" / repo_name
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest = []
        for v in variables:
            entry = {
                "key": v.get("key", ""),
                "scope": "repo",
                "protected": v.get("protected", False),
                "masked": v.get("masked", False),
                "note": "Migrate as GitHub Secret"
                if v.get("masked")
                else "Migrate as GitHub Variable",
            }
            manifest.append(entry)
        path = out_dir / "secrets_manifest.json"
        with open(path, "w") as f:
            json.dump(manifest, f, indent=2)
        logger.info("[CICD] Secrets manifest → %s", path)

    def _write_report(self, results: list[dict]) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # JSON
        json_path = self.output_dir / "cicd_conversion_report.json"
        with open(json_path, "w") as f:
            json.dump(results, f, indent=2)

        # Markdown
        md_path = self.output_dir / "cicd_conversion_report.md"
        lines = ["# CI/CD Conversion Report\n"]
        converted = sum(1 for r in results if r["status"].startswith("converted"))
        errors = sum(1 for r in results if r["status"] in ("error", "parse_error"))
        skipped = sum(1 for r in results if r["status"] == "no_ci_file")
        lines.append(f"**Converted:** {converted}  |  **Errors:** {errors}  |  **No CI:** {skipped}\n")
        lines.append("| Repo | Status | Warnings |")
        lines.append("|------|--------|----------|")
        for r in results:
            warns = "; ".join(r.get("warnings", []) or [r.get("error", "")])
            lines.append(f"| {r['repo']} | {r['status']} | {warns} |")
        with open(md_path, "w") as f:
            f.write("\n".join(lines))
        logger.info("[CICD] Report → %s, %s", json_path, md_path)

