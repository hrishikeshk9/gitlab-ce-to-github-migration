#!/usr/bin/env python3
"""Demo: Convert adaptive-repo1 .gitlab-ci.yml → GitHub Actions."""
import sys, yaml
sys.path.insert(0, ".")

from migration_framework.stages.cicd_migration import parse_gitlab_ci, convert_pipeline
from migration_framework.stages.repo_migration import _github_repo_name

# ── 1. Repo naming ──────────────────────────────────────────────────
project = {
    "name": "adaptive-repo1",
    "path_with_namespace": "group1/subgroup2/adaptive-repo1",
}
github_name = _github_repo_name(project)
print(f"=== REPO NAMING ===")
print(f"GitLab: {project['path_with_namespace']}")
print(f"GitHub: {github_name}")
print()

# ── 2. The .gitlab-ci.yml ──────────────────────────────────────────
CI_YAML = r"""
variables:
  SW_ROOT: "C:\\softwares"
  ADAPTIVE_SDK: "C:\\softwares\\Adaptive_SDK_2024_01"
  BUILD_DIR: "D:\\CI_BUILD_ROOT\\%CI_PIPELINE_ID%"
  ARCHIVE_DIR: "E:\\AUTOSAR_RELEASES\\%CI_PROJECT_NAME%"
  VALGRIND_PATH: "C:\\softwares\\Valgrind-Win\\bin\\valgrind.exe"
  CMAKE_OPTS: "-G Ninja -DCMAKE_BUILD_TYPE=Release"
  ARA_COM_BINDER: "%ADAPTIVE_SDK%\\tools\\ara_com_gen.exe"
  MANIFEST_TOOL: "%ADAPTIVE_SDK%\\tools\\manifest_validator.exe"

stages:
  - prebuild_setup
  - fetch_deps
  - psite_init
  - manifest_gen
  - ara_integration
  - compile
  - static_analysis
  - unit_test
  - dynamic_analysis
  - deploy_cleanup

.pre_setup: &pre_setup
  before_script:
    - 'echo [PRE-STAGE] Validating Drive D: availability...'
    - 'if not exist "D:\" (echo D: Drive Missing && exit 1)'
    - if not exist "%BUILD_DIR%" mkdir "%BUILD_DIR%"

.post_archive: &post_archive
  after_script:
    - echo [POST-STAGE] Syncing logs to %ARCHIVE_DIR%
    - if not exist "%ARCHIVE_DIR%\%CI_JOB_NAME%" mkdir "%ARCHIVE_DIR%\%CI_JOB_NAME%"
    - xcopy /Y /S "build\logs\*" "%ARCHIVE_DIR%\%CI_JOB_NAME%\"

.pre_compile: &pre_compile
  before_script:
    - echo [PRE-COMPILE] Setting up Tasking/LLVM environment...
    - call "%SW_ROOT%\\Compilers\\set_env.bat"

.post_compile: &post_compile
  after_script:
    - echo [POST-COMPILE] Verifying ELF/Executable headers...
    - 'if not exist "bin\*.exe" (echo Build Failed && exit 1)'

.pre_valgrind: &pre_valgrind
  before_script:
    - echo [PRE-DYNAMIC] Checking instrumentation for %MODULE_NAME%
    - if not exist "%VALGRIND_PATH%" exit 1

.base_adaptive_module:
  tags: [autosar-windows-runner]
  variables:
    ARA_DOMAIN: "Platform"

.asw_module:
  extends: .base_adaptive_module
  variables:
    ARA_DOMAIN: "Application"
    SECURITY_LEVEL: "HIGH"

.middleware_module:
  extends: .base_adaptive_module
  variables:
    ARA_DOMAIN: "Middleware"

init_workspace:
  stage: prebuild_setup
  <<: *pre_setup
  script:
    - D:
    - cd %BUILD_DIR%
    - echo Initializing Workspace for Adaptive Stack...
    - '"%SW_ROOT%\\Tools\\workspace_init.exe --clean"'

fetch_ara_core:
  stage: fetch_deps
  extends: .middleware_module
  script:
    - D:
    - cd %BUILD_DIR%
    - git clone --depth 1 %CI_REPOSITORY_URL% ara-core
    - xcopy /E /I /Y "%SW_ROOT%\\BSW_Templates" "ara-core\\templates"

fetch_swc_navigation:
  stage: fetch_deps
  extends: .asw_module
  script:
    - D:
    - cd %BUILD_DIR%
    - git clone %REPO_NAV_URL% swc-navigation

psite_validation_core:
  stage: psite_init
  script:
    - '"%SW_ROOT%\\Psite\\psite.exe --check %BUILD_DIR%\\ara-core"'

psite_validation_nav:
  stage: psite_init
  script:
    - '"%SW_ROOT%\\Psite\\psite.exe --check %BUILD_DIR%\\swc-navigation"'

gen_machine_manifest:
  stage: manifest_gen
  script:
    - D:
    - cd %BUILD_DIR%
    - '"%MANIFEST_TOOL% --type machine --in ./models/machine.arxml --out ./gen/machine.json"'

gen_sw_manifest:
  stage: manifest_gen
  parallel:
    matrix:
      - MODULE: [nav, diag, com, phm]
  script:
    - '"%MANIFEST_TOOL% --type component --in ./models/%MODULE%.arxml --out ./gen/%MODULE%.json"'

ara_com_binding:
  stage: ara_integration
  script:
    - D:
    - cd %BUILD_DIR%
    - '"%ARA_COM_BINDER% --service-interface ./models/Services.arxml --gen-cpp ./ara-core/src/gen"'

.compile_macro: &compile_macro
  script:
    - D:
    - cd %BUILD_DIR%/%MODULE_NAME%
    - if not exist "build" mkdir "build"
    - cd build
    - cmake %CMAKE_OPTS% ..
    - cmake --build . --target all

compile_ara_core:
  stage: compile
  <<: *pre_compile
  variables: { MODULE_NAME: "ara-core" }
  <<: *compile_macro
  <<: *post_compile

compile_swc_navigation:
  stage: compile
  <<: *pre_compile
  variables: { MODULE_NAME: "swc-navigation" }
  <<: *compile_macro
  <<: *post_compile

compile_swc_telemetry:
  stage: compile
  <<: *pre_compile
  variables: { MODULE_NAME: "swc-telemetry" }
  <<: *compile_macro
  <<: *post_compile

static_analysis_navigation:
  stage: static_analysis
  script:
    - '"%SW_ROOT%\\CppCheck\\cppcheck.exe --enable=all --xml %BUILD_DIR%\\swc-navigation 2> nav_static.xml"'
  artifacts:
    paths: [nav_static.xml]

unit_test_navigation:
  stage: unit_test
  script:
    - D:
    - cd %BUILD_DIR%\\swc-navigation\\build\\tests
    - .\\nav_unit_tests.exe --gtest_output=xml:report.xml

.dynamic_macro: &dynamic_macro
  stage: dynamic_analysis
  <<: *pre_valgrind
  script:
    - D:
    - cd %BUILD_DIR%/%MODULE_NAME%/build/bin
    - '"%VALGRIND_PATH% --leak-check=full --xml=yes --xml-file=valgrind_%MODULE_NAME%.xml .\\%EXE_NAME%"'
  <<: *post_archive

dynamic_nav:
  extends: .asw_module
  variables: { MODULE_NAME: "swc-navigation", EXE_NAME: "nav_app.exe" }
  <<: *dynamic_macro

dynamic_telemetry:
  extends: .asw_module
  variables: { MODULE_NAME: "swc-telemetry", EXE_NAME: "telemetry_app.exe" }
  <<: *dynamic_macro

dynamic_ara_com:
  extends: .middleware_module
  variables: { MODULE_NAME: "ara-core", EXE_NAME: "com_daemon.exe" }
  <<: *dynamic_macro

phm_compile:
  stage: compile
  variables: { MODULE_NAME: "phm-module" }
  <<: *compile_macro

phm_dynamic:
  variables: { MODULE_NAME: "phm-module", EXE_NAME: "phm_daemon.exe" }
  <<: *dynamic_macro

sm_compile:
  stage: compile
  variables: { MODULE_NAME: "state-manager" }
  <<: *compile_macro

sm_dynamic:
  variables: { MODULE_NAME: "state-manager", EXE_NAME: "sm_app.exe" }
  <<: *dynamic_macro

em_compile:
  stage: compile
  variables: { MODULE_NAME: "exec-manager" }
  <<: *compile_macro

ucm_compile:
  stage: compile
  variables: { MODULE_NAME: "ucm-module" }
  <<: *compile_macro

per_compile:
  stage: compile
  variables: { MODULE_NAME: "per-module" }
  <<: *compile_macro

iam_compile:
  stage: compile
  variables: { MODULE_NAME: "iam-module" }
  <<: *compile_macro

crypto_compile:
  stage: compile
  variables: { MODULE_NAME: "crypto-module" }
  <<: *compile_macro

diag_compile:
  stage: compile
  variables: { MODULE_NAME: "diag-module" }
  <<: *compile_macro

final_deployment:
  stage: deploy_cleanup
  script:
    - echo [DEPLOY] Finalizing AUTOSAR Release...
    - if not exist "%ARCHIVE_DIR%\RELEASES" mkdir "%ARCHIVE_DIR%\RELEASES"
    - xcopy /E /Y "%BUILD_DIR%\*\bin\*.exe" "%ARCHIVE_DIR%\RELEASES\"
    - xcopy /E /Y "%BUILD_DIR%\gen\*.json" "%ARCHIVE_DIR%\RELEASES\manifests\"

purge_workspace:
  stage: deploy_cleanup
  script:
    - 'echo [CLEANUP] Deleting Pipeline Workspace: %BUILD_DIR%'
    - rd /s /q "%BUILD_DIR%"
  when: always
"""

print("=== PARSING .gitlab-ci.yml ===")
pipeline = parse_gitlab_ci(CI_YAML)

print(f"Stages ({len(pipeline.stages)}): {pipeline.stages}")
print(f"Global variables: {list(pipeline.global_variables.keys())}")
print(f"Jobs parsed: {len(pipeline.jobs)}")
for j in pipeline.jobs:
    extras = []
    if j.tags: extras.append(f"tags={j.tags}")
    if j.parallel: extras.append(f"parallel={j.parallel}")
    if j.when: extras.append(f"when={j.when}")
    extra_str = f" ({', '.join(extras)})" if extras else ""
    print(f"  - {j.name} [stage={j.stage}]{extra_str}")
print(f"Pipeline warnings: {pipeline.warnings}")
print()

print("=== CONVERTING TO GITHUB ACTIONS ===")
workflow = convert_pipeline(pipeline)

all_warnings = list(pipeline.warnings)
for j in pipeline.jobs:
    for w in j.warnings:
        all_warnings.append(f"[{j.name}] {w}")

print(f"Total warnings: {len(all_warnings)}")
for w in all_warnings:
    print(f"  ⚠ {w}")
print()

# Check key conversion properties
jobs = workflow["jobs"]
print("=== CONVERSION SUMMARY ===")
print(f"GitHub Jobs: {len(jobs)}")
for name, job in jobs.items():
    runs_on = job.get("runs-on", "?")
    has_cmd = any(s.get("shell") == "cmd" for s in job.get("steps", []))
    needs = job.get("needs", [])
    matrix = "strategy" in job
    job_if = job.get("if", "")
    extras = []
    if has_cmd: extras.append("shell:cmd")
    if matrix: extras.append("matrix")
    if job_if: extras.append(f"if:{job_if}")
    extra_str = f" [{', '.join(extras)}]" if extras else ""
    print(f"  {name}: runs-on={runs_on}, needs={needs}{extra_str}")

print()
print("=== GENERATED WORKFLOW (.github/workflows/ci.yml) ===")
print(yaml.dump(workflow, default_flow_style=False, sort_keys=False, width=120))
