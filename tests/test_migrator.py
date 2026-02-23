"""
Tests for the GitLab → GitHub migration framework.

Covers: config loading, migrator orchestration, CI/CD converter logic,
and variable substitution.
"""

import json
import textwrap
from pathlib import Path

import pytest
import yaml

from migration_framework.config import MigrationConfig
from migration_framework.migrator import Migrator, STAGE_ORDER


# =====================================================================
# Helpers
# =====================================================================


class DummyStage:
    """Tracks whether execute() was called and always succeeds."""

    def __init__(self, config):
        self.config = config
        self.executed = False

    def execute(self):
        self.executed = True
        return True


class FailingStage(DummyStage):
    def execute(self):
        self.executed = True
        return False


# =====================================================================
# Config tests
# =====================================================================


class TestConfig:
    def test_load_sample_config(self):
        config = MigrationConfig("migration_framework/sample_config.yaml")
        assert config.get("gitlab") is not None
        assert config.get("github") is not None
        assert config.get("options", {}).get("dry_run") is True

    def test_get_default(self):
        config = MigrationConfig("migration_framework/sample_config.yaml")
        assert config.get("nonexistent", "fallback") == "fallback"


# =====================================================================
# Migrator orchestration tests
# =====================================================================


class TestMigrator:
    def test_runs_all_stages(self, monkeypatch):
        config = MigrationConfig("migration_framework/sample_config.yaml")
        from migration_framework import migrator

        monkeypatch.setattr(migrator, "DiscoveryStage", DummyStage)
        monkeypatch.setattr(migrator, "UserMigrationStage", DummyStage)
        monkeypatch.setattr(migrator, "RepoMigrationStage", DummyStage)
        monkeypatch.setattr(migrator, "CICDMigrationStage", DummyStage)
        monkeypatch.setattr(migrator, "ValidationStage", DummyStage)
        # Also patch STAGE_MAP so Migrator.__init__ picks up dummy classes
        monkeypatch.setattr(migrator, "STAGE_MAP", {
            "discovery": DummyStage,
            "users": DummyStage,
            "repos": DummyStage,
            "cicd": DummyStage,
            "validation": DummyStage,
        })

        m = Migrator(config)
        result = m.run()

        assert result is True
        for name in STAGE_ORDER:
            assert m.stages[name].executed

    def test_stops_on_failure(self, monkeypatch):
        config = MigrationConfig("migration_framework/sample_config.yaml")
        from migration_framework import migrator

        monkeypatch.setattr(migrator, "STAGE_MAP", {
            "discovery": FailingStage,
            "users": DummyStage,
            "repos": DummyStage,
            "cicd": DummyStage,
            "validation": DummyStage,
        })

        m = Migrator(config)
        result = m.run()

        assert result is False
        assert m.stages["discovery"].executed
        assert not m.stages["users"].executed  # should not have run

    def test_run_single_stage(self, monkeypatch):
        config = MigrationConfig("migration_framework/sample_config.yaml")
        from migration_framework import migrator

        monkeypatch.setattr(migrator, "STAGE_MAP", {
            "discovery": DummyStage,
            "users": DummyStage,
            "repos": DummyStage,
            "cicd": DummyStage,
            "validation": DummyStage,
        })

        m = Migrator(config)
        result = m.run_stage("discovery")

        assert result is True
        assert m.stages["discovery"].executed
        assert not m.stages["repos"].executed


# =====================================================================
# CI/CD converter tests
# =====================================================================


class TestCICDConverter:
    def test_parse_simple_pipeline(self):
        from migration_framework.stages.cicd_migration import parse_gitlab_ci

        ci_yaml = textwrap.dedent("""\
            stages:
              - build
              - test

            build_job:
              stage: build
              image: python:3.11
              script:
                - echo "building"

            test_job:
              stage: test
              script:
                - echo "testing"
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        assert pipe.stages == ["build", "test"]
        assert len(pipe.jobs) == 2
        assert pipe.jobs[0].name == "build_job"
        assert pipe.jobs[0].image == "python:3.11"

    def test_convert_produces_valid_workflow(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci,
            convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - build
              - test

            build:
              stage: build
              image: node:18
              script:
                - npm ci
                - npm run build
              cache:
                paths:
                  - node_modules/
                key: node-cache

            test:
              stage: test
              image: node:18
              script:
                - npm test
              artifacts:
                paths:
                  - coverage/
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)

        assert "name" in workflow
        assert "on" in workflow
        assert "jobs" in workflow
        assert "build" in workflow["jobs"]
        assert "test" in workflow["jobs"]

        # build job should have cache step
        build_steps = workflow["jobs"]["build"]["steps"]
        cache_steps = [s for s in build_steps if s.get("uses", "").startswith("actions/cache")]
        assert len(cache_steps) == 1

        # test job should have upload-artifact step
        test_steps = workflow["jobs"]["test"]["steps"]
        upload_steps = [s for s in test_steps if s.get("uses", "").startswith("actions/upload-artifact")]
        assert len(upload_steps) >= 1

    def test_convert_services(self):
        from migration_framework.stages.cicd_migration import _convert_services

        services = [
            "postgres:14",
            {"name": "redis:7", "alias": "cache-redis"},
        ]
        result = _convert_services(services)
        assert "postgres" in result
        assert result["postgres"]["image"] == "postgres:14"
        assert "cache-redis" in result
        assert result["cache-redis"]["image"] == "redis:7"

    def test_variable_substitution(self):
        from migration_framework.stages.cicd_migration import _substitute_vars

        text = "echo $CI_COMMIT_SHA and $CI_COMMIT_BRANCH"
        result = _substitute_vars(text)
        assert "${{ github.sha }}" in result
        assert "${{ github.ref_name }}" in result

    def test_includes_produce_warnings(self):
        from migration_framework.stages.cicd_migration import parse_gitlab_ci

        ci_yaml = textwrap.dedent("""\
            include:
              - local: .ci/build.yml
              - remote: https://example.com/templates/deploy.yml

            stages:
              - build

            job1:
              stage: build
              script:
                - echo hi
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        assert len(pipe.includes) == 2
        assert any("include" in w.lower() for w in pipe.warnings)

    def test_sanitise_id(self):
        from migration_framework.stages.cicd_migration import _sanitise_id

        assert _sanitise_id("my-job") == "my-job"
        assert _sanitise_id("deploy:production") == "deploy_production"
        assert _sanitise_id("test job (lint)") == "test_job__lint_"


# =====================================================================
# Enterprise CI/CD converter features
# =====================================================================


class TestEnterpriseConverter:
    """Tests for extends, parallel, tags, timeout, retry, etc."""

    def test_extends_resolves_template(self):
        from migration_framework.stages.cicd_migration import parse_gitlab_ci

        ci_yaml = textwrap.dedent("""\
            stages:
              - build

            .base:
              image: python:3.11
              before_script:
                - pip install -r requirements.txt

            lint:
              extends: .base
              stage: build
              script:
                - ruff check .
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        assert len(pipe.jobs) == 1
        job = pipe.jobs[0]
        assert job.name == "lint"
        # Should inherit image and before_script from .base
        assert job.image == "python:3.11"
        assert "pip install -r requirements.txt" in job.before_script

    def test_extends_chain(self):
        from migration_framework.stages.cicd_migration import parse_gitlab_ci

        ci_yaml = textwrap.dedent("""\
            stages:
              - test

            .root:
              image: ubuntu:22.04
              variables:
                ROOT_VAR: "hello"

            .middle:
              extends: .root
              before_script:
                - echo "middle setup"

            job:
              extends: .middle
              stage: test
              script:
                - echo "running"
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        job = pipe.jobs[0]
        assert job.image == "ubuntu:22.04"
        assert any("middle setup" in s for s in job.before_script)
        assert job.variables.get("ROOT_VAR") == "hello"

    def test_extends_list(self):
        from migration_framework.stages.cicd_migration import parse_gitlab_ci

        ci_yaml = textwrap.dedent("""\
            stages:
              - build

            .image_tmpl:
              image: node:18

            .cache_tmpl:
              cache:
                paths:
                  - node_modules/

            build:
              extends:
                - .image_tmpl
                - .cache_tmpl
              stage: build
              script:
                - npm ci
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        job = pipe.jobs[0]
        assert job.image == "node:18"
        assert job.cache is not None

    def test_parallel_matrix(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - test

            test:
              stage: test
              parallel:
                matrix:
                  - PROVIDER: [aws, gcp]
                    STACK: [monitoring, alerting]
              script:
                - echo "test $PROVIDER $STACK"
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)
        test_job = workflow["jobs"]["test"]
        assert "strategy" in test_job
        matrix = test_job["strategy"]["matrix"]
        assert "PROVIDER" in matrix
        assert "aws" in matrix["PROVIDER"]
        assert "gcp" in matrix["PROVIDER"]
        assert "STACK" in matrix

    def test_parallel_integer(self):
        from migration_framework.stages.cicd_migration import _convert_parallel

        result = _convert_parallel(5)
        assert result is not None
        assert "matrix" in result
        assert len(result["matrix"]["PARALLEL_INDEX"]) == 5

    def test_tags_windows(self):
        from migration_framework.stages.cicd_migration import _convert_tags

        assert _convert_tags(["windows"]) == "windows-latest"

    def test_tags_self_hosted(self):
        from migration_framework.stages.cicd_migration import _convert_tags

        result = _convert_tags(["windows", "autosar", "cmd"])
        assert isinstance(result, list)
        assert "self-hosted" in result

    def test_timeout_conversion(self):
        from migration_framework.stages.cicd_migration import _convert_timeout

        assert _convert_timeout("30 minutes") == 30
        assert _convert_timeout("1h 30m") == 90
        assert _convert_timeout("2 hours") == 120
        assert _convert_timeout(None) is None

    def test_concurrency_resource_group(self):
        from migration_framework.stages.cicd_migration import _convert_concurrency

        result = _convert_concurrency("production", interruptible=False)
        assert result == {"group": "production", "cancel-in-progress": False}

    def test_concurrency_interruptible(self):
        from migration_framework.stages.cicd_migration import _convert_concurrency

        result = _convert_concurrency(None, interruptible=True)
        assert result is not None
        assert result["cancel-in-progress"] is True

    def test_windows_cmd_detection(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - build

            build:
              stage: build
              tags:
                - windows
              script:
                - set PATH=C:\\\\tools;%PATH%
                - cd /d D:\\\\build
                - copy /Y src\\\\*.c D:\\\\build\\\\
                - call compile.bat
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)
        build_steps = workflow["jobs"]["build"]["steps"]
        run_step = [s for s in build_steps if s.get("name", "").startswith("Run ")][0]
        assert run_step.get("shell") == "cmd"

    def test_trigger_produces_warning(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - downstream

            trigger_child:
              stage: downstream
              trigger:
                include: child-pipeline.yml
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)
        job = workflow["jobs"]["trigger_child"]
        assert any("workflow" in w.lower() for w in job.get("# WARNINGS", []))

    def test_retry_uses_action(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - test

            flaky_test:
              stage: test
              retry: 3
              script:
                - pytest tests/
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)
        steps = workflow["jobs"]["flaky_test"]["steps"]
        retry_steps = [s for s in steps if "nick-fields/retry" in s.get("uses", "")]
        assert len(retry_steps) == 1
        assert retry_steps[0]["with"]["max_attempts"] == 3

    def test_workflow_dispatch_for_manual_jobs(self):
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = textwrap.dedent("""\
            stages:
              - deploy

            deploy:prod:
              stage: deploy
              when: manual
              script:
                - echo deploying
        """)
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)
        assert "workflow_dispatch" in workflow["on"]

    def test_autosar_full_pipeline(self):
        """Smoke test: parse + convert the AUTOSAR CI template."""
        import sys
        sys.path.insert(0, ".")
        from bootstrap_gitlab_ce import ci_windows_autosar
        from migration_framework.stages.cicd_migration import (
            parse_gitlab_ci, convert_pipeline,
        )

        ci_yaml = ci_windows_autosar("ecu-build-infra")
        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)

        assert len(pipe.stages) == 10
        assert len(pipe.jobs) > 15  # many jobs due to parallel matrix
        assert "jobs" in workflow
        # Should have matrix strategies for build modules
        has_matrix = any(
            "strategy" in j for j in workflow["jobs"].values()
        )
        assert has_matrix, "AUTOSAR pipeline should have matrix strategies"
        # Should detect Windows cmd shell
        has_cmd_shell = any(
            any(s.get("shell") == "cmd" for s in j.get("steps", []))
            for j in workflow["jobs"].values()
        )
        assert has_cmd_shell, "AUTOSAR pipeline should detect Windows cmd shell"

    # ---- Edge case: YAML anchors + extends + Windows cmd ----

    def test_yaml_anchor_merge_with_extends(self):
        """YAML <<: *anchor merge keys combined with extends: templates."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        ci = textwrap.dedent("""\
            .pre_build: &pre_build
              before_script:
                - echo PRE

            .post_build: &post_build
              after_script:
                - echo POST

            .variant_a:
              variables:
                LAYER: "Alpha"

            stages: [build]

            build_job:
              stage: build
              <<: *pre_build
              extends: .variant_a
              script:
                - echo building
              <<: *post_build
        """)
        pipe = parse_gitlab_ci(ci)
        assert len(pipe.jobs) == 1
        job = pipe.jobs[0]
        assert job.variables.get("LAYER") == "Alpha"
        assert any("PRE" in s for s in job.before_script)
        assert any("POST" in s for s in job.after_script)

        workflow = convert_pipeline(pipe)
        gha_job = workflow["jobs"]["build_job"]
        assert gha_job["env"]["LAYER"] == "Alpha"

    def test_script_coercion_drive_letter(self):
        """YAML sees '- D:' as {D: None} — must coerce back to 'D:'."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        ci = textwrap.dedent("""\
            stages: [build]
            build:
              stage: build
              script:
                - D:
                - cd /d D:\\\\build
                - echo done
        """)
        pipe = parse_gitlab_ci(ci)
        assert pipe.jobs[0].script[0] == "D:"
        workflow = convert_pipeline(pipe)
        run_step = [s for s in workflow["jobs"]["build"]["steps"]
                    if s.get("name", "").startswith("Run ")][0]
        assert "D:" in run_step["run"]

    def test_cmd_detection_overrides_runs_on(self):
        """When cmd syntax detected but no tags, runs-on should be windows-latest."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        ci = textwrap.dedent("""\
            stages: [build]
            build:
              stage: build
              script:
                - if not exist "%BUILD_DIR%" mkdir "%BUILD_DIR%"
                - call compiler.exe src\\main.c
                - xcopy /Y output\\ deploy\\
        """)
        pipe = parse_gitlab_ci(ci)
        workflow = convert_pipeline(pipe)
        assert workflow["jobs"]["build"]["runs-on"] == "windows-latest"
        run_step = [s for s in workflow["jobs"]["build"]["steps"]
                    if s.get("name", "").startswith("Run ")][0]
        assert run_step.get("shell") == "cmd"

    def test_when_always_produces_job_if(self):
        """when: always should produce if: ${{ always() }} at job level."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        ci = textwrap.dedent("""\
            stages: [build, cleanup]
            build:
              stage: build
              script:
                - echo build
            cleanup:
              stage: cleanup
              when: always
              script:
                - echo clean
        """)
        pipe = parse_gitlab_ci(ci)
        workflow = convert_pipeline(pipe)
        assert workflow["jobs"]["cleanup"]["if"] == "${{ always() }}"

    def test_empty_stage_predecessor_skip(self):
        """If intermediate stages have no jobs, predecessors walk backward."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        ci = textwrap.dedent("""\
            stages: [a, b, c]
            job_a:
              stage: a
              script:
                - echo a
            job_c:
              stage: c
              script:
                - echo c
        """)
        pipe = parse_gitlab_ci(ci)
        workflow = convert_pipeline(pipe)
        # job_c should need job_a (skipping empty stage b)
        assert "job_a" in workflow["jobs"]["job_c"]["needs"]


# =====================================================================
# Discovery helpers
# =====================================================================


class TestDiscoveryHelpers:
    def test_extract_images(self):
        from migration_framework.stages.discovery import _extract_images

        ci = {
            "image": "ruby:3.2",
            "test": {"image": "python:3.11", "script": ["pytest"]},
        }
        images = _extract_images(ci)
        assert "ruby:3.2" in images
        assert "python:3.11" in images

    def test_extract_services(self):
        from migration_framework.stages.discovery import _extract_services

        ci = {
            "services": ["postgres:14"],
            "integration": {"services": ["redis:7"], "script": ["echo"]},
        }
        svcs = _extract_services(ci)
        assert "postgres:14" in svcs
        assert "redis:7" in svcs

    def test_extract_includes_string(self):
        from migration_framework.stages.discovery import _extract_includes

        assert _extract_includes({"include": "foo.yml"}) == ["foo.yml"]

    def test_extract_includes_list(self):
        from migration_framework.stages.discovery import _extract_includes

        result = _extract_includes({"include": [{"local": "a.yml"}, {"remote": "b.yml"}]})
        assert len(result) == 2


# =====================================================================
# User mapping helpers
# =====================================================================


class TestUserMapping:
    def test_role_map_keys(self):
        from migration_framework.stages.user_migration import ROLE_MAP, VISIBILITY_MAP

        assert "Guest" in ROLE_MAP
        assert "Owner" in ROLE_MAP
        assert "private" in VISIBILITY_MAP
        assert "public" in VISIBILITY_MAP


# =====================================================================
# Repo naming
# =====================================================================


class TestRepoNaming:
    """Verify _github_repo_name produces collision-free flat names."""

    def test_full_path_replaces_slashes(self):
        from migration_framework.stages.repo_migration import _github_repo_name

        p = {"path_with_namespace": "org-alpha/backend/api-gateway", "path": "api-gateway", "name": "api-gateway"}
        assert _github_repo_name(p) == "org-alpha-backend-api-gateway"

    def test_different_subgroups_produce_different_names(self):
        from migration_framework.stages.repo_migration import _github_repo_name

        p1 = {"path_with_namespace": "org-alpha/backend/api-gateway", "path": "api-gateway", "name": "api-gateway"}
        p2 = {"path_with_namespace": "org-alpha/frontend/api-gateway", "path": "api-gateway", "name": "api-gateway"}
        assert _github_repo_name(p1) != _github_repo_name(p2)

    def test_fallback_to_path(self):
        from migration_framework.stages.repo_migration import _github_repo_name

        p = {"path": "my-repo", "name": "my-repo"}
        assert _github_repo_name(p) == "my-repo"

    def test_fallback_to_name(self):
        from migration_framework.stages.repo_migration import _github_repo_name

        p = {"name": "last-resort"}
        assert _github_repo_name(p) == "last-resort"


# =====================================================================
# Group-Level Migration Framework Tests
# =====================================================================


class TestGroupCrawlerDataStructures:
    """Test the data structures and helpers in group_crawler.py."""

    def test_project_info_defaults(self):
        from migration_framework.stages.group_crawler import ProjectInfo

        pi = ProjectInfo(id=1, name="repo1", path="repo1", path_with_namespace="g/repo1")
        assert pi.conversion_status == "pending"
        assert pi.has_ci_file is False
        assert pi.ci_yaml_raw is None

    def test_group_node_structure(self):
        from migration_framework.stages.group_crawler import GroupNode

        parent = GroupNode(id=1, name="root", path="root", full_path="root")
        child = GroupNode(id=2, name="sub", path="sub", full_path="root/sub", parent_id=1)
        parent.children.append(child)
        assert len(parent.children) == 1
        assert parent.children[0].parent_id == 1

    def test_crawl_result_stats(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode, ProjectInfo

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        pi1 = ProjectInfo(id=10, name="r1", path="r1", path_with_namespace="root/r1",
                          has_ci_file=True, conversion_status="converted")
        pi2 = ProjectInfo(id=11, name="r2", path="r2", path_with_namespace="root/r2",
                          conversion_status="no_ci")
        root.projects = [pi1, pi2]

        result = CrawlResult(root_group=root)
        result.all_groups = [root]
        result.all_projects = [pi1, pi2]
        result.total_groups = 1
        result.total_projects = 2
        result.projects_with_ci = 1
        result.projects_converted = 1
        result.projects_no_ci = 1

        assert result.total_projects == 2
        assert result.projects_with_ci == 1

    def test_extract_anchor_names(self):
        from migration_framework.stages.group_crawler import _extract_anchor_names

        yaml_text = ".pre_build: &pre_build\n  script: echo\n.post: &post_check\n  after_script: echo"
        anchors = _extract_anchor_names(yaml_text)
        assert "pre_build" in anchors
        assert "post_check" in anchors

    def test_extract_template_names(self):
        from migration_framework.stages.group_crawler import _extract_template_names

        yaml_text = ".base_job:\n  image: ubuntu\n.compile_tmpl:\n  stage: build\njob1:\n  script: hi"
        templates = _extract_template_names(yaml_text)
        assert ".base_job" in templates
        assert ".compile_tmpl" in templates
        assert "job1" not in templates  # not dot-prefixed

    def test_github_repo_name(self):
        from migration_framework.stages.group_crawler import github_repo_name, ProjectInfo

        pi = ProjectInfo(id=1, name="my-repo", path="my-repo",
                         path_with_namespace="org/sub/my-repo")
        assert github_repo_name(pi) == "org-sub-my-repo"


class TestPatternAnalyzer:
    """Test shared pattern detection across synthetic projects."""

    def _make_pipeline(self, stages, jobs_data, global_vars=None,
                       before_script=None, after_script=None):
        """Build a synthetic CIPipeline."""
        from migration_framework.stages.cicd_migration import CIPipeline, CIJob
        pipe = CIPipeline()
        pipe.stages = stages
        pipe.global_variables = global_vars or {}
        pipe.global_before_script = before_script or []
        pipe.global_after_script = after_script or []
        for name, raw in jobs_data.items():
            pipe.jobs.append(CIJob(name, raw))
        return pipe

    def _make_projects(self, count, stages, global_vars=None,
                       before_script=None, after_script=None, script_lines=None):
        """Create `count` synthetic ProjectInfo objects with identical pipelines."""
        from migration_framework.stages.group_crawler import ProjectInfo

        projects = []
        for i in range(count):
            pi = ProjectInfo(
                id=100 + i,
                name=f"repo{i}",
                path=f"repo{i}",
                path_with_namespace=f"org/sub/repo{i}",
                has_ci_file=True,
                conversion_status="converted",
                stages_used=stages,
                variables_global=global_vars or {},
                tags_used=["autosar-windows-runner"] if i % 2 == 0 else [],
            )
            pi.ci_pipeline = self._make_pipeline(
                stages,
                {"job1": {"stage": stages[0], "script": script_lines or ["echo hi"]}},
                global_vars=global_vars,
                before_script=before_script,
                after_script=after_script,
            )
            projects.append(pi)
        return projects

    def test_stage_sequence_detection(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode
        from migration_framework.stages.composite_actions import PatternAnalyzer

        stages = ["prebuild_setup", "compile", "static_analysis", "unit_test", "deploy"]
        projects = self._make_projects(3, stages)

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        crawl = CrawlResult(root_group=root, all_projects=projects, all_groups=[root])

        analyzer = PatternAnalyzer(crawl, min_frequency=2)
        result = analyzer.analyze()

        stage_patterns = [p for p in result.shared_patterns if p.pattern_type == "stage_sequence"]
        assert len(stage_patterns) >= 1
        assert stage_patterns[0].frequency == 3

    def test_pre_hook_detection(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode
        from migration_framework.stages.composite_actions import PatternAnalyzer

        pre = ["echo PRE-SETUP", "mkdir build"]
        projects = self._make_projects(4, ["build"], before_script=pre)

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        crawl = CrawlResult(root_group=root, all_projects=projects, all_groups=[root])

        analyzer = PatternAnalyzer(crawl, min_frequency=2)
        result = analyzer.analyze()

        pre_patterns = [p for p in result.shared_patterns if p.pattern_type == "pre_hook"]
        assert len(pre_patterns) >= 1

    def test_variable_block_detection(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode
        from migration_framework.stages.composite_actions import PatternAnalyzer

        gvars = {"SW_ROOT": r"C:\softwares", "BUILD_DIR": r"D:\build"}
        projects = self._make_projects(3, ["build"], global_vars=gvars)

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        crawl = CrawlResult(root_group=root, all_projects=projects, all_groups=[root])

        analyzer = PatternAnalyzer(crawl, min_frequency=2)
        result = analyzer.analyze()

        var_patterns = [p for p in result.shared_patterns if p.pattern_type == "variable_block"]
        assert len(var_patterns) >= 1
        assert result.variable_frequency["SW_ROOT"] == 3

    def test_script_block_detection(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode
        from migration_framework.stages.composite_actions import PatternAnalyzer

        script = ["cmake -G Ninja ..", "cmake --build . --target all", "ctest --output-on-failure"]
        projects = self._make_projects(3, ["build"], script_lines=script)

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        crawl = CrawlResult(root_group=root, all_projects=projects, all_groups=[root])

        analyzer = PatternAnalyzer(crawl, min_frequency=2)
        result = analyzer.analyze()

        script_patterns = [p for p in result.shared_patterns if p.pattern_type == "script_block"]
        assert len(script_patterns) >= 1

    def test_runner_tag_frequency(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode
        from migration_framework.stages.composite_actions import PatternAnalyzer

        projects = self._make_projects(4, ["build"])

        root = GroupNode(id=1, name="root", path="root", full_path="root")
        crawl = CrawlResult(root_group=root, all_projects=projects, all_groups=[root])

        analyzer = PatternAnalyzer(crawl, min_frequency=2)
        result = analyzer.analyze()

        assert "autosar-windows-runner" in result.runner_tag_frequency


class TestCompositeActionGenerator:
    """Test composite action generation from shared patterns."""

    def test_generate_hook_action(self):
        from migration_framework.stages.composite_actions import (
            CompositeActionGenerator, AnalysisResult, SharedPattern,
        )

        analysis = AnalysisResult()
        analysis.shared_patterns = [
            SharedPattern(
                pattern_id="pre-hook-abc123",
                pattern_type="pre_hook",
                description="Shared pre hook",
                content='call "%SW_ROOT%\\Compilers\\set_env.bat"',
                frequency=5,
                project_paths=["a", "b", "c", "d", "e"],
            ),
        ]

        gen = CompositeActionGenerator(analysis)
        actions = gen.generate()

        pre_actions = [a for a in actions if "pre" in a.name]
        assert len(pre_actions) >= 1
        assert "cmd" in pre_actions[0].runs_steps[0].get("shell", "")
        assert pre_actions[0].yaml_content  # rendered YAML is non-empty

    def test_generate_env_setup_action(self):
        from migration_framework.stages.composite_actions import (
            CompositeActionGenerator, AnalysisResult, SharedPattern,
        )

        analysis = AnalysisResult()
        analysis.shared_patterns = [
            SharedPattern(
                pattern_id="var_block-xyz",
                pattern_type="variable_block",
                description="Shared vars",
                content={"SW_ROOT": r"C:\softwares", "BUILD_DIR": r"D:\build"},
                frequency=3,
                project_paths=["a", "b", "c"],
            ),
        ]

        gen = CompositeActionGenerator(analysis)
        actions = gen.generate()

        env_actions = [a for a in actions if "env" in a.name]
        assert len(env_actions) >= 1
        assert "sw-root" in env_actions[0].inputs

    def test_generate_lifecycle_actions(self):
        from migration_framework.stages.composite_actions import (
            CompositeActionGenerator, AnalysisResult, SharedPattern,
        )

        stages = ["prebuild_setup", "compile", "static_analysis", "unit_test", "deploy"]
        analysis = AnalysisResult()
        analysis.shared_patterns = [
            SharedPattern(
                pattern_id="stage_seq-abc",
                pattern_type="stage_sequence",
                description="5-stage AUTOSAR pipeline",
                content=stages,
                frequency=4,
                project_paths=["a", "b", "c", "d"],
            ),
        ]

        gen = CompositeActionGenerator(analysis)
        actions = gen.generate()

        # Should generate one composite action per stage
        lifecycle_actions = [a for a in actions if a.name.startswith("autosar-")]
        assert len(lifecycle_actions) == len(stages)
        assert lifecycle_actions[0].inputs.get("sw-root") is not None

    def test_rendered_yaml_is_valid(self):
        from migration_framework.stages.composite_actions import (
            CompositeActionGenerator, AnalysisResult, SharedPattern,
        )

        analysis = AnalysisResult()
        analysis.shared_patterns = [
            SharedPattern(
                pattern_id="pre-hook-test",
                pattern_type="pre_hook",
                description="test",
                content="echo hello",
                frequency=2,
                project_paths=["a", "b"],
            ),
        ]

        gen = CompositeActionGenerator(analysis)
        actions = gen.generate()
        for a in actions:
            parsed = yaml.safe_load(a.yaml_content)
            assert "runs" in parsed
            assert parsed["runs"]["using"] == "composite"


class TestReusableWorkflowGenerator:
    """Test reusable workflow extraction and refactoring."""

    def _make_crawl_with_converted_project(self, ci_yaml):
        """Build a CrawlResult with one project fully converted."""
        from migration_framework.stages.group_crawler import (
            CrawlResult, GroupNode, ProjectInfo,
        )
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline

        pipe = parse_gitlab_ci(ci_yaml)
        workflow = convert_pipeline(pipe)

        pi = ProjectInfo(
            id=1, name="repo1", path="repo1",
            path_with_namespace="org/sub/repo1",
            has_ci_file=True,
            conversion_status="converted",
        )
        pi.ci_pipeline = pipe
        pi.gha_workflow = workflow

        root = GroupNode(id=1, name="org", path="org", full_path="org")
        root.projects = [pi]

        return CrawlResult(
            root_group=root,
            all_groups=[root],
            all_projects=[pi],
        )

    def test_env_map_substitution(self):
        from migration_framework.stages.reusable_workflows import _apply_env_map

        text = r"path: C:\softwares\tools\bin"
        result = _apply_env_map(text, {r"C:\softwares": "${{ vars.SW_ROOT }}"})
        assert "${{ vars.SW_ROOT }}" in result
        assert r"C:\softwares" not in result

    def test_env_map_longest_match_first(self):
        from migration_framework.stages.reusable_workflows import _apply_env_map

        text = r"sdk: C:\softwares\Adaptive_SDK_2024_01"
        env_map = {
            r"C:\softwares": "${{ vars.SW_ROOT }}",
            r"C:\softwares\Adaptive_SDK_2024_01": "${{ vars.ADAPTIVE_SDK }}",
        }
        result = _apply_env_map(text, env_map)
        # Longer match should take precedence
        assert "${{ vars.ADAPTIVE_SDK }}" in result
        assert r"Adaptive_SDK_2024_01" not in result

    def test_refactor_generates_main_workflow(self):
        from migration_framework.stages.reusable_workflows import ReusableWorkflowGenerator
        from migration_framework.stages.composite_actions import AnalysisResult

        ci_yaml = textwrap.dedent("""\
            stages: [build, test]
            build:
              stage: build
              script:
                - echo building
            test:
              stage: test
              script:
                - echo testing
        """)
        crawl = self._make_crawl_with_converted_project(ci_yaml)
        analysis = AnalysisResult()

        gen = ReusableWorkflowGenerator(crawl, analysis, [], library_repo="my-org/actions-lib")
        results = gen.generate_all()

        assert len(results) == 1
        assert results[0].main_workflow is not None
        assert "jobs" in results[0].main_workflow


class TestImporterOrchestrator:
    """Test the full orchestration pipeline with synthetic data."""

    def _make_crawl_result(self, project_count=3):
        """Build a CrawlResult with multiple synthetic projects."""
        from migration_framework.stages.group_crawler import (
            CrawlResult, GroupNode, ProjectInfo,
        )
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline

        ci_yaml = textwrap.dedent("""\
            stages: [build, test, deploy]

            variables:
              SW_ROOT: "C:\\\\softwares"
              BUILD_DIR: "D:\\\\build"

            build:
              stage: build
              script:
                - mkdir build
                - cd build
                - cmake ..
                - cmake --build .

            test:
              stage: test
              script:
                - cd build
                - ctest --output-on-failure

            deploy:
              stage: deploy
              script:
                - echo deploying
        """)

        root = GroupNode(id=1, name="org", path="org", full_path="org")
        projects = []

        for i in range(project_count):
            pipe = parse_gitlab_ci(ci_yaml)
            workflow = convert_pipeline(pipe)

            pi = ProjectInfo(
                id=100 + i,
                name=f"repo{i}",
                path=f"repo{i}",
                path_with_namespace=f"org/sub/repo{i}",
                has_ci_file=True,
                conversion_status="converted",
                stages_used=pipe.stages,
                variables_global=dict(pipe.global_variables),
                tags_used=[],
            )
            pi.ci_pipeline = pipe
            pi.gha_workflow = workflow
            projects.append(pi)

        # Add one project without CI
        pi_no_ci = ProjectInfo(
            id=200, name="no-ci", path="no-ci",
            path_with_namespace="org/sub/no-ci",
            conversion_status="no_ci",
        )
        projects.append(pi_no_ci)

        root.projects = projects

        return CrawlResult(
            root_group=root,
            all_groups=[root],
            all_projects=projects,
            total_groups=1,
            total_projects=len(projects),
            projects_with_ci=project_count,
            projects_no_ci=1,
        )

    def test_full_orchestration(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator

        crawl = self._make_crawl_result(3)
        orch = ImporterOrchestrator(
            crawl,
            output_dir=str(tmp_path),
            mode="builtin",
            dry_run=True,
        )
        result = orch.run()

        assert result.elapsed_seconds > 0
        assert len(result.transform_entries) == 4  # 3 + 1 no_ci
        converted = [te for te in result.transform_entries if te.status == "converted"]
        no_ci = [te for te in result.transform_entries if te.status == "no_ci"]
        assert len(converted) == 3
        assert len(no_ci) == 1

    def test_actions_library_written(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator

        crawl = self._make_crawl_result(3)
        orch = ImporterOrchestrator(
            crawl,
            output_dir=str(tmp_path),
            library_repo="my-org/actions-lib",
        )
        result = orch.run()

        assert "README.md" in result.actions_library_files

    def test_workflow_files_written(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator

        crawl = self._make_crawl_result(2)
        orch = ImporterOrchestrator(crawl, output_dir=str(tmp_path))
        result = orch.run()

        # Check that ci.yml files were written
        for te in result.transform_entries:
            if te.status == "converted":
                assert len(te.workflow_files) >= 1
                for f in te.workflow_files:
                    assert Path(f).exists()


class TestDashboard:
    """Test dashboard generation."""

    def _make_orch_result(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator
        from migration_framework.stages.group_crawler import (
            CrawlResult, GroupNode, ProjectInfo,
        )
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline

        ci_yaml = textwrap.dedent("""\
            stages: [build, test]
            build:
              stage: build
              script:
                - cmake --build .
            test:
              stage: test
              script:
                - ctest
        """)

        root = GroupNode(id=1, name="org", path="org", full_path="org")
        projects = []
        for i in range(3):
            pipe = parse_gitlab_ci(ci_yaml)
            workflow = convert_pipeline(pipe)
            pi = ProjectInfo(
                id=100 + i, name=f"repo{i}", path=f"repo{i}",
                path_with_namespace=f"org/sub/repo{i}",
                has_ci_file=True, conversion_status="converted",
                stages_used=pipe.stages,
                variables_global=dict(pipe.global_variables),
            )
            pi.ci_pipeline = pipe
            pi.gha_workflow = workflow
            projects.append(pi)

        root.projects = projects
        crawl = CrawlResult(
            root_group=root, all_groups=[root], all_projects=projects,
            total_groups=1, total_projects=3,
        )
        orch = ImporterOrchestrator(crawl, output_dir=str(tmp_path))
        return orch.run()

    def test_dashboard_markdown(self, tmp_path):
        from migration_framework.stages.dashboard import DashboardBuilder

        result = self._make_orch_result(tmp_path)
        dash = DashboardBuilder(result)
        dash.build()
        md_path = tmp_path / "dashboard.md"
        content = dash.write_markdown(md_path)

        assert md_path.exists()
        assert "Migration Progress Dashboard" in content
        assert "repo0" in content
        assert "repo1" in content
        assert "repo2" in content

    def test_dashboard_csv(self, tmp_path):
        from migration_framework.stages.dashboard import DashboardBuilder

        result = self._make_orch_result(tmp_path)
        dash = DashboardBuilder(result)
        dash.build()
        csv_path = tmp_path / "dashboard.csv"
        content = dash.write_csv(csv_path)

        assert csv_path.exists()
        assert "gitlab_path" in content  # header
        assert "org/sub/repo0" in content

    def test_dashboard_stage_detail(self, tmp_path):
        from migration_framework.stages.dashboard import DashboardBuilder

        result = self._make_orch_result(tmp_path)
        dash = DashboardBuilder(result)
        dash.build()
        detail_path = tmp_path / "stage_detail.md"
        content = dash.write_stage_detail(detail_path)

        assert detail_path.exists()
        assert "Stage-Level Migration Detail" in content

    def test_dashboard_row_count(self, tmp_path):
        from migration_framework.stages.dashboard import DashboardBuilder

        result = self._make_orch_result(tmp_path)
        dash = DashboardBuilder(result)
        rows = dash.build()
        assert len(rows) == 3
        assert all(r.conversion_status == "converted" for r in rows)


# =====================================================================
# GitHub Best Practices Tests
# =====================================================================


class TestGHBestPracticesConverter:
    """Verify that convert_pipeline produces GH-best-practices-compliant output."""

    def _convert(self, ci_yaml: str) -> dict:
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        return convert_pipeline(parse_gitlab_ci(ci_yaml))

    def test_permissions_block_present(self):
        wf = self._convert("build:\n  script: echo hi")
        assert "permissions" in wf
        assert wf["permissions"] == {"contents": "read"}

    def test_concurrency_block_present(self):
        wf = self._convert("build:\n  script: echo hi")
        assert "concurrency" in wf
        assert wf["concurrency"]["cancel-in-progress"] is True
        assert "${{ github.workflow }}" in wf["concurrency"]["group"]

    def test_checkout_persist_credentials_false(self):
        wf = self._convert("build:\n  script: echo hi")
        job = list(wf["jobs"].values())[0]
        checkout = job["steps"][0]
        assert checkout["uses"] == "actions/checkout@v4"
        assert checkout["with"]["persist-credentials"] is False

    def test_setup_action_for_python_image(self):
        from migration_framework.stages.cicd_migration import _detect_setup_action
        step = _detect_setup_action("python:3.11")
        assert step is not None
        assert step["uses"] == "actions/setup-python@v5"
        assert step["with"]["python-version"] == "3.11"

    def test_setup_action_for_node_image(self):
        from migration_framework.stages.cicd_migration import _detect_setup_action
        step = _detect_setup_action("node:20-slim-bookworm")
        assert step is not None
        assert step["uses"] == "actions/setup-node@v4"
        assert step["with"]["node-version"] == "20"

    def test_setup_action_for_java_image(self):
        from migration_framework.stages.cicd_migration import _detect_setup_action
        step = _detect_setup_action("gradle:8.5-jdk21")
        assert step is not None
        assert step["uses"] == "actions/setup-java@v4"
        assert step["with"]["distribution"] == "temurin"

    def test_setup_action_none_for_unknown_image(self):
        from migration_framework.stages.cicd_migration import _detect_setup_action
        assert _detect_setup_action("my-custom-image:latest") is None
        assert _detect_setup_action(None) is None

    def test_cache_hashfiles_for_file_key(self):
        from migration_framework.stages.cicd_migration import _convert_cache
        cache = {"paths": ["node_modules"], "key": {"files": ["package-lock.json"], "prefix": "npm"}}
        step = _convert_cache(cache)
        assert step is not None
        assert "hashFiles" in step["with"]["key"]
        assert "package-lock.json" in step["with"]["key"]
        assert "restore-keys" in step["with"]

    def test_cache_plain_key_has_restore_keys(self):
        from migration_framework.stages.cicd_migration import _convert_cache
        cache = {"paths": [".cache"], "key": "my-cache-key"}
        step = _convert_cache(cache)
        assert step is not None
        assert "restore-keys" in step["with"]

    def test_artifact_retention_days(self):
        wf = self._convert(textwrap.dedent("""\
            build:
              script: make
              artifacts:
                paths: [build/]
        """))
        job = list(wf["jobs"].values())[0]
        upload = [s for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
        assert len(upload) == 1
        assert upload[0]["with"]["retention-days"] == 30

    def test_artifact_coverage_report_dict_format(self):
        """coverage_report uses dict format {coverage_format:..., path:...} — must not crash."""
        wf = self._convert(textwrap.dedent("""\
            test:
              image: python:3.12
              script:
                - pytest --cov
              artifacts:
                paths:
                  - coverage.xml
                reports:
                  coverage_report:
                    coverage_format: cobertura
                    path: coverage.xml
                  junit: test-results.xml
        """))
        job = list(wf["jobs"].values())[0]
        upload = [s for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
        assert len(upload) >= 1
        # Verify no crash and some path was captured
        first_upload = upload[0]
        assert "path" in first_upload["with"]

    def test_download_artifact_for_dependent_job(self):
        wf = self._convert(textwrap.dedent("""\
            stages: [build, test]
            build:
              stage: build
              script: make
              artifacts:
                paths: [out/]
            test:
              stage: test
              script: make test
              needs: [build]
        """))
        test_job = wf["jobs"]["test"]
        download = [s for s in test_job["steps"] if "download-artifact" in s.get("uses", "")]
        assert len(download) == 1
        assert download[0]["with"]["name"] == "build-artifacts"

    def test_manual_job_gets_environment(self):
        wf = self._convert(textwrap.dedent("""\
            deploy:
              script: deploy.sh
              when: manual
        """))
        job = wf["jobs"]["deploy"]
        assert job.get("environment") == "manual-approval"

    def test_manual_job_inherits_explicit_environment(self):
        wf = self._convert(textwrap.dedent("""\
            deploy:
              script: deploy.sh
              when: manual
              environment: production
        """))
        job = wf["jobs"]["deploy"]
        assert job["environment"] == "production"

    def test_substitute_vars_protects_existing_expressions(self):
        """${{ github.* }} tokens must not be clobbered by the $VAR→${{ env.VAR }} pass."""
        from migration_framework.stages.cicd_migration import _substitute_vars
        text = "ghcr.io/${{ github.repository }}:${{ github.sha }}"
        result = _substitute_vars(text)
        assert "${{ github.repository }}" in result
        assert "${{ github.sha }}" in result
        assert "env.github" not in result

    def test_docker_build_uses_build_push_action(self):
        """Docker build/push in script should be replaced with docker/build-push-action."""
        wf = self._convert(textwrap.dedent("""\
            build_docker:
              image: docker:24
              script:
                - docker build -t myimage .
                - docker push myimage
        """))
        job = wf["jobs"]["build_docker"]
        uses_list = [s.get("uses", "") for s in job["steps"]]
        assert any("docker/login-action" in u for u in uses_list)
        assert any("docker/build-push-action" in u for u in uses_list)

    def test_codecov_step_for_coverage_regex(self):
        """Jobs with coverage: regex should get a codecov/codecov-action step."""
        wf = self._convert(textwrap.dedent("""\
            test:
              image: python:3.11
              script: pytest --cov
              coverage: '/^TOTAL.+?(\\d+\\.?\\d*)%/'
        """))
        job = wf["jobs"]["test"]
        uses_list = [s.get("uses", "") for s in job["steps"]]
        assert any("codecov/codecov-action" in u for u in uses_list)

    def test_schedule_trigger_detected(self):
        """Pipelines with only: schedules should get on: schedule trigger."""
        wf = self._convert(textwrap.dedent("""\
            nightly:
              script: echo nightly
              only:
                - schedules
        """))
        assert "schedule" in wf["on"]

    def test_csharp_windows_backslash_paths(self):
        """C# templates with Windows backslash paths should parse after fix."""
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
        # Simulate the fixed YAML (backslashes replaced with forward slashes)
        ci = textwrap.dedent("""\
            variables:
              NUGET_PACKAGES: "$CI_PROJECT_DIR/.nuget"
            build:
              tags: [windows]
              script:
                - dotnet build MySolution.sln
        """)
        pipe = parse_gitlab_ci(ci)
        wf = convert_pipeline(pipe)
        assert "build" in wf["jobs"]
        assert wf["jobs"]["build"]["runs-on"] == "windows-latest"

    def test_modular_split_produces_stage_files(self):
        """Workflows with 4+ jobs across stages should get modular split files."""
        from migration_framework.stages.cicd_migration import (
            CICDMigrationStage, parse_gitlab_ci, convert_pipeline,
        )
        ci = textwrap.dedent("""\
            stages: [build, test, deploy, validate]
            build_app:
              stage: build
              script: make build
            test_unit:
              stage: test
              script: make test
            deploy_staging:
              stage: deploy
              script: make deploy
            validate_health:
              stage: validate
              script: make validate
        """)
        pipeline = parse_gitlab_ci(ci)
        workflow = convert_pipeline(pipeline)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            stage = CICDMigrationStage({"output_dir": td})
            stage._write_workflow("test-repo", workflow, "ci.yml")
            stage._split_modular_workflows("test-repo", workflow, pipeline)
            wf_dir = Path(td) / "workflows" / "test-repo" / ".github" / "workflows"
            files = list(wf_dir.iterdir())
            filenames = {f.name for f in files}
            assert "ci.yml" in filenames
            assert "pipeline.yml" in filenames
            # Should have at least 2 stage files
            stage_files = [f for f in filenames if f.startswith("_stage-")]
            assert len(stage_files) >= 2

    def test_original_ci_preserved_in_old_dir(self):
        """Original .gitlab-ci.yml should be written to old/ directory."""
        from migration_framework.stages.cicd_migration import CICDMigrationStage
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            stage = CICDMigrationStage({"output_dir": td})
            stage._write_original_ci("my-repo", "stages:\\n  - build\\n")
            old_path = Path(td) / "workflows" / "my-repo" / "old" / ".gitlab-ci.yml"
            assert old_path.exists()
            assert "stages" in old_path.read_text()


class TestWorkflowValidator:
    """Test the workflow validation module."""

    def test_valid_workflow_passes(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        wf = {
            "name": "CI",
            "on": {"push": {"branches": ["main"]}},
            "permissions": {"contents": "read"},
            "concurrency": {"group": "ci-${{ github.ref }}", "cancel-in-progress": True},
            "jobs": {
                "build": {
                    "runs-on": "ubuntu-latest",
                    "steps": [
                        {"uses": "actions/checkout@v4", "with": {"persist-credentials": False}},
                        {"name": "Build", "run": "make"},
                    ],
                }
            },
        }
        result = validate_workflow(wf)
        assert result.passed
        assert len(result.errors) == 0

    def test_missing_on_is_error(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        result = validate_workflow({"jobs": {"build": {"runs-on": "ubuntu-latest", "steps": [{"run": "echo"}]}}})
        assert not result.passed
        errors = [i for i in result.issues if i.code == "E001"]
        assert len(errors) >= 1

    def test_missing_jobs_is_error(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        result = validate_workflow({"name": "CI", "on": {"push": {}}})
        assert not result.passed
        errors = [i for i in result.issues if i.code == "E002"]
        assert len(errors) >= 1

    def test_missing_permissions_warning(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        wf = {
            "name": "CI",
            "on": {"push": {}},
            "jobs": {"build": {"runs-on": "ubuntu-latest", "steps": [{"uses": "actions/checkout@v4"}]}},
        }
        result = validate_workflow(wf)
        bp_issues = [i for i in result.issues if i.code == "BP001"]
        assert len(bp_issues) >= 1

    def test_action_version_pinning_warning(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        wf = {
            "name": "CI",
            "on": {"push": {}},
            "permissions": {"contents": "read"},
            "jobs": {
                "build": {
                    "runs-on": "ubuntu-latest",
                    "steps": [{"uses": "actions/checkout@main"}],
                }
            },
        }
        result = validate_workflow(wf)
        pin_issues = [i for i in result.issues if i.code == "BP011"]
        assert len(pin_issues) >= 1
        assert "pin" in pin_issues[0].message.lower()

    def test_invalid_needs_reference(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        wf = {
            "name": "CI",
            "on": {"push": {}},
            "permissions": {"contents": "read"},
            "jobs": {
                "test": {
                    "runs-on": "ubuntu-latest",
                    "needs": ["nonexistent"],
                    "steps": [{"run": "echo test"}],
                }
            },
        }
        result = validate_workflow(wf)
        need_errors = [i for i in result.issues if i.code == "E012"]
        assert len(need_errors) >= 1

    def test_upload_artifact_retention_info(self):
        from migration_framework.stages.workflow_validator import validate_workflow
        wf = {
            "name": "CI",
            "on": {"push": {}},
            "permissions": {"contents": "read"},
            "jobs": {
                "build": {
                    "runs-on": "ubuntu-latest",
                    "steps": [
                        {"uses": "actions/checkout@v4"},
                        {"uses": "actions/upload-artifact@v4", "with": {"name": "dist", "path": "dist/"}},
                    ],
                }
            },
        }
        result = validate_workflow(wf)
        retention_issues = [i for i in result.issues if i.code == "BP014"]
        assert len(retention_issues) >= 1

    def test_validate_and_report_markdown(self):
        from migration_framework.stages.workflow_validator import validate_and_report
        wf = {
            "name": "CI",
            "on": {"push": {}},
            "permissions": {"contents": "read"},
            "concurrency": {"group": "ci", "cancel-in-progress": True},
            "jobs": {
                "build": {
                    "runs-on": "ubuntu-latest",
                    "steps": [
                        {"uses": "actions/checkout@v4", "with": {"persist-credentials": False}},
                        {"run": "echo ok"},
                    ],
                }
            },
        }
        report = validate_and_report(wf)
        assert "Validation" in report
        assert "PASSED" in report


class TestGHSetupScripts:
    """Test the gh CLI setup script generator."""

    def test_generate_repo_script(self):
        from migration_framework.stages.gh_setup import SetupScriptGenerator, RepoSetupPlan

        gen = SetupScriptGenerator("my-org")
        plan = RepoSetupPlan(
            github_repo="my-org/my-repo",
            github_org="my-org",
            repo_name="my-repo",
            description="Test repo",
            environments=["manual-approval", "production"],
            secrets=[{"key": "DEPLOY_KEY"}],
            variables=[{"key": "SW_ROOT", "value": r"C:\softwares"}],
        )
        script = gen.generate_repo_script(plan)

        assert "#!/usr/bin/env bash" in script
        assert "gh repo create" in script
        assert "gh secret set" in script
        assert "gh variable set" in script
        assert "manual-approval" in script
        assert "production" in script
        assert "branch" in script.lower()  # branch protection section

    def test_generate_dependabot_yml(self):
        from migration_framework.stages.gh_setup import SetupScriptGenerator

        gen = SetupScriptGenerator("org")
        content = gen.generate_dependabot_yml()

        parsed = yaml.safe_load(content)
        assert parsed["version"] == 2
        assert len(parsed["updates"]) >= 1
        assert parsed["updates"][0]["package-ecosystem"] == "github-actions"

    def test_generate_codeowners(self):
        from migration_framework.stages.gh_setup import SetupScriptGenerator

        gen = SetupScriptGenerator("my-org")
        content = gen.generate_codeowners(teams=["@my-org/platform"])

        assert "@my-org/platform" in content
        assert ".github/" in content

    def test_batch_generate_writes_files(self, tmp_path):
        from migration_framework.stages.gh_setup import generate_migration_scripts, RepoSetupPlan

        plans = [
            RepoSetupPlan(
                github_repo="org/repo1", github_org="org", repo_name="repo1",
                environments=["staging"],
            ),
            RepoSetupPlan(
                github_repo="org/repo2", github_org="org", repo_name="repo2",
            ),
        ]
        files = generate_migration_scripts(plans, tmp_path / "scripts", github_org="org")

        assert "setup-repo1.sh" in files
        assert "setup-repo2.sh" in files
        assert "run-all-setup.sh" in files
        assert "dependabot.yml" in files
        assert "CODEOWNERS" in files
        assert (tmp_path / "scripts" / "run-all-setup.sh").exists()


class TestOrchestratorBestPractices:
    """Test that the orchestrator integrates validation and setup scripts."""

    def _make_crawl_result(self):
        from migration_framework.stages.group_crawler import CrawlResult, GroupNode, ProjectInfo
        from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline

        ci_yaml = textwrap.dedent("""\
            stages: [build, test]
            build:
              stage: build
              script:
                - make build
              artifacts:
                paths: [out/]
            test:
              stage: test
              script:
                - make test
              needs: [build]
        """)

        root = GroupNode(id=1, name="org", path="org", full_path="org")
        projects = []
        for i in range(2):
            pipe = parse_gitlab_ci(ci_yaml)
            workflow = convert_pipeline(pipe)
            pi = ProjectInfo(
                id=100 + i, name=f"repo{i}", path=f"repo{i}",
                path_with_namespace=f"org/sub/repo{i}",
                has_ci_file=True, conversion_status="converted",
                stages_used=pipe.stages,
                variables_global=dict(pipe.global_variables),
            )
            pi.ci_pipeline = pipe
            pi.gha_workflow = workflow
            projects.append(pi)

        root.projects = projects
        return CrawlResult(
            root_group=root, all_groups=[root], all_projects=projects,
            total_groups=1, total_projects=2, projects_with_ci=2,
        )

    def test_orchestrator_produces_validation(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator

        crawl = self._make_crawl_result()
        orch = ImporterOrchestrator(crawl, output_dir=str(tmp_path), github_org="test-org")
        result = orch.run()

        assert len(result.validation_results) >= 1
        # All our generated workflows should pass structural validation
        for vr in result.validation_results:
            assert vr.passed, f"{vr.filename} failed: {[e.message for e in vr.errors]}"

    def test_orchestrator_produces_setup_scripts(self, tmp_path):
        from migration_framework.stages.importer_orchestrator import ImporterOrchestrator

        crawl = self._make_crawl_result()
        orch = ImporterOrchestrator(crawl, output_dir=str(tmp_path), github_org="test-org")
        result = orch.run()

        assert len(result.setup_scripts) >= 3  # at least 2 repo scripts + run-all + dependabot + codeowners
        assert any("dependabot.yml" in k for k in result.setup_scripts)
        assert any("CODEOWNERS" in k for k in result.setup_scripts)
        assert any("run-all-setup.sh" in k for k in result.setup_scripts)


# =====================================================================
# Test: Migration API — Multi-migration tracking
# =====================================================================

class TestMigrationAPITracking:
    """Tests for the new multi-migration tracking in api.py."""

    def setup_method(self):
        """Reset global state between tests."""
        from migration_framework.api import _migrations, _sse_migration_subscribers, _lock
        with _lock:
            _migrations.clear()
            _sse_migration_subscribers.clear()

    def test_new_migration_creates_record(self):
        from migration_framework.api import _new_migration, _migrations

        rec = _new_migration({
            "gitlab_url": "http://localhost:8929",
            "gitlab_token": "test-token",
            "gitlab_group": "org-alpha",
            "github_org": "my-org",
            "dry_run": True,
            "stages": ["discovery", "cicd"],
        })

        assert rec["id"] in _migrations
        assert rec["status"] == "queued"
        assert rec["source"] == "http://localhost:8929"
        assert rec["source_group"] == "org-alpha"
        assert rec["target"] == "my-org"
        assert rec["dry_run"] is True
        assert rec["stages_requested"] == ["discovery", "cicd"]
        assert rec["stages_done"] == []
        assert rec["created_at"] is not None

    def test_multiple_migrations_tracked(self):
        from migration_framework.api import _new_migration, _migrations

        rec1 = _new_migration({"gitlab_token": "t1", "gitlab_group": "g1"})
        rec2 = _new_migration({"gitlab_token": "t2", "gitlab_group": "g2"})
        rec3 = _new_migration({"gitlab_token": "t3", "gitlab_group": "g3"})

        assert len(_migrations) == 3
        assert rec1["id"] != rec2["id"] != rec3["id"]

    def test_safe_record_strips_config(self):
        from migration_framework.api import _new_migration, _safe_record, _migrations, _lock

        rec = _new_migration({"gitlab_token": "secret"})
        with _lock:
            _migrations[rec["id"]]["config"] = {"gitlab": {"token": "secret"}}

        safe = _safe_record(_migrations[rec["id"]])
        assert "config" not in safe
        assert "_body" not in safe
        assert safe["id"] == rec["id"]

    def test_save_and_load_history(self, tmp_path):
        import migration_framework.api as api
        old_path = api.HISTORY_FILE
        api.HISTORY_FILE = tmp_path / "history.json"

        try:
            rec = api._new_migration({
                "gitlab_token": "test",
                "gitlab_group": "org-alpha",
                "github_org": "gh-org",
            })
            mid = rec["id"]
            api._save_history()

            assert api.HISTORY_FILE.exists()
            data = json.loads(api.HISTORY_FILE.read_text())
            assert len(data) == 1
            assert data[0]["id"] == mid

            # Clear and reload
            with api._lock:
                api._migrations.clear()
            api._load_history()

            assert mid in api._migrations
            assert api._migrations[mid]["source_group"] == "org-alpha"
        finally:
            api.HISTORY_FILE = old_path

    def test_running_migration_restored_as_failed(self, tmp_path):
        """If server restarts during a running migration, it should be marked failed."""
        import migration_framework.api as api
        old_path = api.HISTORY_FILE
        api.HISTORY_FILE = tmp_path / "history.json"

        try:
            rec = api._new_migration({"gitlab_token": "t"})
            mid = rec["id"]
            with api._lock:
                api._migrations[mid]["status"] = "running"
            api._save_history()

            # Clear and reload
            with api._lock:
                api._migrations.clear()
            api._load_history()

            assert api._migrations[mid]["status"] == "failed"
            assert "Server restarted" in api._migrations[mid]["error"]
        finally:
            api.HISTORY_FILE = old_path

    def test_build_config_personal_account(self):
        from migration_framework.api import _build_config

        cfg = _build_config({
            "gitlab_url": "http://localhost:8929",
            "gitlab_token": "test",
            "github_dest_type": "personal",
            "github_username": "johndoe",
            "github_token": "ghp_xxx",
        })

        assert cfg["github"]["dest_type"] == "personal"
        assert cfg["github"]["username"] == "johndoe"

    def test_migration_log_and_progress(self):
        from migration_framework.api import _new_migration, _mig_log, _mig_set_progress, _migrations, _lock

        rec = _new_migration({"gitlab_token": "t"})
        mid = rec["id"]

        _mig_log(mid, "Test log line 1")
        _mig_log(mid, "Test log line 2")
        _mig_set_progress(mid, "discovery", 50)

        with _lock:
            assert len(_migrations[mid]["log"]) == 2
            assert _migrations[mid]["log"][0] == "Test log line 1"
            assert _migrations[mid]["progress"] == 50
            assert _migrations[mid]["stage"] == "discovery"

    def test_stage_done_tracking(self):
        from migration_framework.api import _new_migration, _mig_set_stage_done, _migrations, _lock

        rec = _new_migration({"gitlab_token": "t"})
        mid = rec["id"]

        _mig_set_stage_done(mid, "discovery")
        _mig_set_stage_done(mid, "cicd")
        _mig_set_stage_done(mid, "discovery")  # duplicate — should not add twice

        with _lock:
            assert _migrations[mid]["stages_done"] == ["discovery", "cicd"]


# =====================================================================
# Review Gate — CSV generation
# =====================================================================


class TestReviewGate:
    """Tests for the human-review CSV generation stage."""

    def test_generate_review_csv_columns(self):
        from migration_framework.stages.review_gate import generate_review_csv, CSV_COLUMNS
        import csv
        from io import StringIO

        audit = {
            "groups": [{"id": 1, "name": "Alpha", "full_path": "alpha", "path": "alpha"}],
            "projects": [
                {
                    "id": 10,
                    "name": "my-app",
                    "path_with_namespace": "alpha/my-app",
                    "namespace": {"id": 1, "name": "alpha", "path": "alpha",
                                  "full_path": "alpha", "parent_id": None},
                }
            ],
            "project_members": {"10": [{"username": "dev1", "access_level": 30}]},
            "group_members": {},
            "project_cicd": {"10": {"has_ci_file": True, "ci_parsed": {}, "ci_raw": ""}},
            "repo_details": {"10": {"has_lfs": False, "branch_count": 3, "tag_count": 1}},
        }
        csv_text = generate_review_csv(audit, github_org="myorg")
        reader = csv.DictReader(StringIO(csv_text))
        rows = list(reader)
        assert len(rows) == 1
        assert set(reader.fieldnames) == set(CSV_COLUMNS)
        row = rows[0]
        assert row["gitlab_repo"] == "my-app"
        assert row["github_org"] == "myorg"
        assert "dev1" in row["gitlab_users_access_json_str"]

    def test_generate_review_csv_cicd_status(self):
        from migration_framework.stages.review_gate import generate_review_csv
        import csv
        from io import StringIO

        audit = {
            "groups": [{"id": 1, "name": "G", "path": "g"}],
            "projects": [
                {
                    "id": 20,
                    "name": "svc",
                    "path_with_namespace": "g/svc",
                    "namespace": {"id": 1, "name": "g", "path": "g", "full_path": "g", "parent_id": None},
                }
            ],
            "project_members": {},
            "group_members": {},
            "project_cicd": {"20": {"has_ci_file": True}},
            "repo_details": {"20": {"has_lfs": True, "branch_count": 2, "tag_count": 0}},
        }
        cicd = [{"repo": "g-svc", "status": "converted_with_warnings",
                 "warnings": ["coverage regex → codecov", "docker build → replaced"]}]
        validation = {"repos": [{"repo": "g-svc", "pass": True, "checks": {
            "branches": {"match": True}
        }}]}
        csv_text = generate_review_csv(audit, cicd_report=cicd,
                                        validation_report=validation, github_org="org")
        reader = csv.DictReader(StringIO(csv_text))
        row = list(reader)[0]
        assert row["is_cicd_migrated"] == "True"
        assert row["is_cicd_dry_run_validated"] == "True"
        assert row["LFS_count"] == "1"
        assert "LFS" in row["ineligible_file_paths_str"]
        assert "codecov" in row["repo_migration_action_todos"].lower() or \
               "CODECOV" in row["repo_migration_action_todos"]

    def test_review_gate_stage_writes_file(self):
        from migration_framework.stages.review_gate import ReviewGateStage
        import tempfile
        import json

        with tempfile.TemporaryDirectory() as td:
            # Write a minimal audit report
            audit = {
                "groups": [{"id": 1, "name": "G", "path": "g"}],
                "projects": [{
                    "id": 5, "name": "repo",
                    "path_with_namespace": "g/repo",
                    "namespace": {"id": 1, "name": "g", "path": "g",
                                  "full_path": "g", "parent_id": None},
                }],
                "project_members": {},
                "group_members": {},
                "project_cicd": {"5": {"has_ci_file": False}},
                "repo_details": {"5": {"has_lfs": False, "branch_count": 1, "tag_count": 0}},
            }
            (Path(td) / "audit_report.json").write_text(json.dumps(audit))

            cfg = {"output_dir": td, "options": {"dry_run": True}, "github": {"org": "test"}}
            stage = ReviewGateStage(cfg)
            ok = stage.execute()
            assert ok
            csv_path = Path(td) / "migration_review.csv"
            assert csv_path.exists()
            content = csv_path.read_text()
            assert "gitlab_repo" in content  # header
            assert "repo" in content  # data row


class TestStopMigration:
    """Tests for the stop-migration mechanism."""

    def test_stop_events_dict_exists(self):
        """_stop_events dict is present in api module."""
        from migration_framework import api
        assert hasattr(api, '_stop_events')
        assert isinstance(api._stop_events, dict)

    def test_stop_cancels_before_next_stage(self):
        """When stop_event is set, _run_migration marks the migration as cancelled."""
        import threading
        from migration_framework import api

        # Save originals
        orig_migrations = api._migrations.copy()
        orig_stop = api._stop_events.copy()
        orig_resume = api._resume_events.copy()

        try:
            mid = "test-stop-1"
            rec = {
                "id": mid, "status": "queued", "log": [],
                "stages_done": [], "stages_skipped": [],
                "stage": None, "progress": 0,
                "error": None, "started_at": None,
                "finished_at": None, "migrated_repos": [],
                "migrated_teams": [], "stages_requested": ["discovery"],
                "created_at": api._now_iso(),
            }
            api._migrations[mid] = rec
            api._sse_migration_subscribers[mid] = []

            # Pre-set the stop event so it triggers immediately
            stop_evt = threading.Event()
            stop_evt.set()
            api._stop_events[mid] = stop_evt

            body = {
                "gitlab_url": "http://localhost:8929",
                "gitlab_token": "fake",
                "github_org": "test",
                "github_token": "fake",
                "stages": ["discovery"],
                "dry_run": True,
            }

            # Run in thread so we can check result
            t = threading.Thread(target=api._run_migration, args=(mid, body))
            t.start()
            t.join(timeout=10)

            assert rec["status"] == "cancelled"
            assert rec["finished_at"] is not None
        finally:
            api._migrations = orig_migrations
            api._stop_events = orig_stop
            api._resume_events = orig_resume

    def test_handle_stop_rejects_non_running(self):
        """_handle_stop should reject migrations that aren't running/awaiting_review."""
        from migration_framework import api
        import io

        mid = "test-stop-2"
        api._migrations[mid] = {"id": mid, "status": "completed"}
        api._sse_migration_subscribers.setdefault(mid, [])

        # Create a mock handler
        class FakeHandler:
            def _send_json(self, data, status=200):
                self.response_data = data
                self.response_status = status

        handler = FakeHandler()
        api.MigrationAPIHandler._handle_stop(handler, mid)
        assert handler.response_status == 409
        assert "not stoppable" in handler.response_data.get("error", "")

        # Clean up
        del api._migrations[mid]
