"""End-to-end verification: convert a realistic AUTOSAR pipeline and verify
all GitHub best-practices are applied."""

import textwrap
import yaml
from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
from migration_framework.stages.workflow_validator import validate_workflow, validate_and_report

ci_yaml = textwrap.dedent("""\
stages:
  - prebuild_setup
  - compile
  - static_analysis
  - unit_test
  - integration_test
  - deploy

variables:
  SW_ROOT: 'C:\\softwares'
  BUILD_DIR: 'D:\\CI_BUILD_ROOT\\builds'
  ARCHIVE_DIR: 'E:\\AUTOSAR_RELEASES'

.base_autosar:
  tags: [autosar-windows-runner, dotnet]
  before_script:
    - 'call "%SW_ROOT%\\Compilers\\set_env.bat"'
    - mkdir build

prebuild_check:
  extends: .base_autosar
  stage: prebuild_setup
  script:
    - "D:"
    - 'cd "%BUILD_DIR%"'
    - cmake --version

compile_main:
  extends: .base_autosar
  stage: compile
  script:
    - cd build
    - cmake -G Ninja ..
    - cmake --build . --target all
  artifacts:
    paths: [build/]
  cache:
    key:
      files: [CMakeLists.txt]
      prefix: cmake-cache
    paths: [build/CMakeCache.txt]

static_check:
  extends: .base_autosar
  stage: static_analysis
  script:
    - 'call "%SW_ROOT%\\CppCheck\\cppcheck.exe" src/'
  needs: [compile_main]

unit_test:
  extends: .base_autosar
  stage: unit_test
  image: python:3.11
  script:
    - cd build
    - ctest --output-on-failure
  needs: [compile_main]
  artifacts:
    paths: [build/test-results/]
    reports:
      junit: build/test-results/*.xml

deploy_release:
  extends: .base_autosar
  stage: deploy
  script:
    - 'xcopy build\\release "%ARCHIVE_DIR%\\latest" /E /Y'
  when: manual
  environment: production
  needs: [unit_test, static_check]
""")

pipe = parse_gitlab_ci(ci_yaml)
wf = convert_pipeline(pipe)

print("=== Generated Workflow YAML ===")
print(yaml.dump(wf, default_flow_style=False, sort_keys=False, width=120))

print()
print("=== Validation Report ===")
print(validate_and_report(wf, "ci.yml"))

# Verify best practices
print()
print("=== Best Practice Checks ===")
checks = []
checks.append(("permissions block", "permissions" in wf))
checks.append(("concurrency block", "concurrency" in wf))
checks.append(("cancel-in-progress", wf.get("concurrency", {}).get("cancel-in-progress", False)))

build_job = wf["jobs"].get("compile_main", {})
checkout = build_job.get("steps", [{}])[0]
checks.append(("checkout@v4", "actions/checkout@v4" in checkout.get("uses", "")))
checks.append(("persist-credentials false", checkout.get("with", {}).get("persist-credentials") is False))

cache_step = [s for s in build_job.get("steps", []) if "cache" in s.get("uses", "")]
if cache_step:
    checks.append(("hashFiles in cache key", "hashFiles" in cache_step[0].get("with", {}).get("key", "")))
    checks.append(("restore-keys present", "restore-keys" in cache_step[0].get("with", {})))

upload_steps = [s for s in build_job.get("steps", []) if "upload-artifact" in s.get("uses", "")]
if upload_steps:
    checks.append(("retention-days on artifacts", "retention-days" in upload_steps[0].get("with", {})))

# download-artifact on dependent job
test_job = wf["jobs"].get("unit_test", {})
download = [s for s in test_job.get("steps", []) if "download-artifact" in s.get("uses", "")]
checks.append(("download-artifact for dependency", len(download) > 0))

# setup action for python image
setup = [s for s in test_job.get("steps", []) if "setup-python" in s.get("uses", "")]
checks.append(("setup-python for image:python", len(setup) > 0))

# manual deploy gets environment
deploy_job = wf["jobs"].get("deploy_release", {})
checks.append(("manual job has environment", "environment" in deploy_job))

for name, ok in checks:
    print(f'  {"✅" if ok else "❌"} {name}')

print(f'\nAll {len(checks)} checks: {"✅ PASS" if all(c[1] for c in checks) else "❌ FAIL"}')
