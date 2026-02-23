#!/usr/bin/env python3
"""
Demo: Convert a real .gitlab-ci.yml from group1/subgroup2/repo1
through our migration framework and show exactly what comes out.
"""
import sys, yaml, json

sys.path.insert(0, ".")

from migration_framework.stages.cicd_migration import (
    parse_gitlab_ci, convert_pipeline,
)
from migration_framework.stages.repo_migration import _github_repo_name

# ── 1. Repo naming ──────────────────────────────────────────────────
project = {
    "name": "repo1",
    "path_with_namespace": "group1/subgroup2/repo1",
}
github_name = _github_repo_name(project)
print(f"=== REPO NAMING ===")
print(f"GitLab: {project['path_with_namespace']}")
print(f"GitHub: {github_name}")
print()

# ── 2. Parse + Convert the CI YAML ─────────────────────────────────
CI_YAML = r"""
variables:
  SW_REPO: "C:\\softwares"
  BUILD_DRIVE: "D:\\AUTOSAR_BUILD"
  EXPORT_DRIVE: "E:\\AUTOSAR_REPORTS"
  VALGRIND_BIN: "C:\\softwares\\valgrind-win\\valgrind.exe"
  COMPILER_PATH: "C:\\softwares\\Compilers\\Tasking_v6.3"

stages:
  - clone
  - psite
  - generate
  - integrate
  - compile
  - static_analysis
  - unit_test
  - dynamic_analysis
  - report
  - cleanup

.pre_clone: &pre_clone
  before_script:
    - if not exist "%BUILD_DRIVE%" mkdir "%BUILD_DRIVE%"
    - 'echo [PRE-CLONE] Cleaning drive %BUILD_DRIVE%...'
    - del /q /s "%BUILD_DRIVE%\*"

.post_clone: &post_clone
  after_script:
    - echo [POST-CLONE] Verification of submodules complete.

.pre_psite: &pre_psite
  before_script:
    - echo [PRE-PSITE] Loading project-specific environment from %SW_REPO%
    - call "%SW_REPO%\env_setup.bat"

.post_psite: &post_psite
  after_script:
    - echo [POST-PSITE] Psite validation logged.

.pre_integrate: &pre_integrate
  before_script:
    - echo [PRE-INTEGRATE] Checking RTE generation status...
    - if not exist "%BUILD_DRIVE%\RTE" exit 1

.post_integrate: &post_integrate
  after_script:
    - echo [POST-INTEGRATE] Integration mapping finalized.

.pre_static: &pre_static
  before_script:
    - 'echo [PRE-STATIC] Initializing MISRA C++:2008 Ruleset...'

.post_static: &post_static
  after_script:
    - xcopy /Y "static_results.xml" "%EXPORT_DRIVE%\StaticAnalysis\"

.pre_dynamic: &pre_dynamic
  before_script:
    - echo [PRE-DYNAMIC] Preparing Valgrind/Memcheck instrumentation...
    - if not exist "%EXPORT_DRIVE%\Dynamic" mkdir "%EXPORT_DRIVE%\Dynamic"

.post_dynamic: &post_dynamic
  after_script:
    - echo [POST-DYNAMIC] Archiving memory leak reports.

.bsw_template:
  variables:
    LAYER: "BSW"
    MEM_LIMIT: "0x4000"

.asw_template:
  variables:
    LAYER: "ASW"
    STRICT_VALGRIND: "true"

.mcal_template:
  variables:
    LAYER: "MCAL"
    TARGET_DRV: "Aurix_TC3xx"

clone_engine_control:
  stage: clone
  <<: *pre_clone
  extends: .asw_template
  script:
    - D:
    - cd %BUILD_DRIVE%
    - git clone --depth 1 %CI_REPOSITORY_URL% engine_swc
  <<: *post_clone

psite_engine_control:
  stage: psite
  <<: *pre_psite
  script:
    - cd /d %BUILD_DRIVE%
    - '"%SW_REPO%\\Psite\\psite_tool.exe --project engine_swc --cfg default"'
  <<: *post_psite

integrate_comm_stack:
  stage: integrate
  <<: *pre_integrate
  extends: .bsw_template
  script:
    - echo Merging BSW Arxml...
    - '"%SW_REPO%\\Davinci\\Configurator.exe -integrate -p %BUILD_DRIVE%\\engine_swc"'
    - xcopy /S /E /Y "%BUILD_DRIVE%\\engine_swc\\RTE" "%EXPORT_DRIVE%\\Integration\\RTE"
  <<: *post_integrate

static_analysis_engine:
  stage: static_analysis
  <<: *pre_static
  script:
    - '"%SW_REPO%\\CppCheck\\cppcheck.exe --addon=misra --xml %BUILD_DRIVE%\\engine_swc 2> static_results.xml"'
  <<: *post_static

dynamic_analysis_engine:
  stage: dynamic_analysis
  <<: *pre_dynamic
  extends: .asw_template
  script:
    - D:
    - cd %BUILD_DRIVE%\\engine_swc\\build
    - '"%VALGRIND_BIN% --tool=memcheck --leak-check=full --xml=yes --xml-file=valgrind_out.xml test_main.exe"'
    - xcopy /Y "valgrind_out.xml" "%EXPORT_DRIVE%\\Dynamic\\engine_swc\\"
  <<: *post_dynamic

clone_can_drv:
  stage: clone
  <<: *pre_clone
  extends: .mcal_template
  script:
    - D:
    - cd %BUILD_DRIVE%
    - git clone %CI_REPOSITORY_URL% can_stack
  <<: *post_clone

psite_can_drv:
  stage: psite
  <<: *pre_psite
  script:
    - '"%SW_REPO%\\Psite\\psite_tool.exe --module can_drv"'
  <<: *post_psite

integrate_can_drv:
  stage: integrate
  <<: *pre_integrate
  script:
    - echo Integrating CAN MCAL Drivers...
    - xcopy /Y "%BUILD_DRIVE%\\can_stack\\*.h" "E:\\Final_Build\\Include\\"
  <<: *post_integrate

compile_can_drv:
  stage: compile
  script:
    - '"%COMPILER_PATH%\\bin\\ccptc.exe -c %BUILD_DRIVE%\\can_stack\\src\\*.c"'

clone_mem_stack:
  stage: clone
  <<: *pre_clone
  extends: .bsw_template
  script:
    - git clone %CI_REPOSITORY_URL% mem_stack
  <<: *post_clone

generate_final_report:
  stage: report
  script:
    - echo Consolidating artifacts from E Drive...
    - '"%SW_REPO%\\Reporter\\report_gen.exe --input %EXPORT_DRIVE% --output .\\FinalReport.pdf"'
  artifacts:
    paths:
      - FinalReport.pdf
    expire_in: 1 week

cleanup_build_env:
  stage: cleanup
  script:
    - echo [CLEANUP] Purging temporary files on D and E
    - rd /s /q "%BUILD_DRIVE%"
    - rd /s /q "%EXPORT_DRIVE%"
  when: always
"""

print("=== PARSING .gitlab-ci.yml ===")
pipeline = parse_gitlab_ci(CI_YAML)

print(f"Stages: {pipeline.stages}")
print(f"Global variables: {list(pipeline.global_variables.keys())}")
print(f"Jobs parsed: {len(pipeline.jobs)}")
for j in pipeline.jobs:
    print(f"  - {j.name} (stage={j.stage}, vars={list(j.variables.keys())})")
print(f"Pipeline warnings: {pipeline.warnings}")
print()

print("=== CONVERTING TO GITHUB ACTIONS ===")
workflow = convert_pipeline(pipeline)

# Collect all warnings
all_warnings = list(pipeline.warnings)
for j in pipeline.jobs:
    for w in j.warnings:
        all_warnings.append(f"[{j.name}] {w}")

print(f"Total warnings: {len(all_warnings)}")
for w in all_warnings:
    print(f"  ⚠ {w}")
print()

print("=== GENERATED WORKFLOW (.github/workflows/ci.yml) ===")
print(yaml.dump(workflow, default_flow_style=False, sort_keys=False))
