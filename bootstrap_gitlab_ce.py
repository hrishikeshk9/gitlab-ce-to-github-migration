#!/usr/bin/env python3
"""
bootstrap_gitlab_ce.py
======================
Populates a GitLab CE instance with **large-scale** realistic demo data
for migration testing.

Scale
-----
  - 10 root groups  (org-alpha … org-kappa)
  -  5 sub-groups each  (infra, backend, frontend, data, devops)
  - 10-12 projects per sub-group  ~= 500-600 total repos
  - Each project gets:
      • README.md + source files
      • A complex .gitlab-ci.yml (some Windows/pwsh, some Linux/bash)
      • 3+ feature branches
      • 2 issues (open + closed)
      • 1 merge request
  - CI templates: multi-stage, matrix, services, caches, artifacts,
    environments, rules, include-like structure.

Usage
-----
  GITLAB_URL=http://localhost:8929  GITLAB_TOKEN=xxx  python3 bootstrap_gitlab_ce.py

All API calls are idempotent — safe to re-run.
"""

import json
import os
import sys
import time
import requests

# --------------------------------------------------------------------------- #
# Config — override via env vars
# --------------------------------------------------------------------------- #
GITLAB_URL   = os.environ.get("GITLAB_URL",   "http://localhost:8929")
GITLAB_TOKEN = os.environ.get("GITLAB_TOKEN",  "idczTEweFZwLiVrunNPZ")

session = requests.Session()
session.headers.update({"Private-Token": GITLAB_TOKEN})
API = f"{GITLAB_URL}/api/v4"

# --------------------------------------------------------------------------- #
# 10 root groups
# --------------------------------------------------------------------------- #
ROOT_GROUPS = [
    ("org-alpha",   "Alpha Corp"),
    ("org-bravo",   "Bravo Systems"),
    ("org-charlie", "Charlie Labs"),
    ("org-delta",   "Delta Software"),
    ("org-echo",    "Echo Networks"),
    ("org-foxtrot", "Foxtrot Analytics"),
    ("org-golf",    "Golf Platforms"),
    ("org-hotel",   "Hotel Services"),
    ("org-india",   "India Cloud"),
    ("org-kappa",   "Kappa Robotics"),
]

# 5 sub-groups under each root
SUB_GROUPS = ["infra", "backend", "frontend", "data", "devops"]

# 10-12 project templates per sub-group (varies by sub-group type)
PROJECT_TEMPLATES: dict[str, list[dict]] = {
    "infra": [
        {"name": "terraform-core",       "lang": "hcl",     "os": "linux",   "desc": "Core infrastructure Terraform modules"},
        {"name": "ansible-playbooks",    "lang": "yaml",    "os": "linux",   "desc": "Configuration management playbooks"},
        {"name": "docker-base-images",   "lang": "docker",  "os": "linux",   "desc": "Base Docker images for CI"},
        {"name": "k8s-manifests",        "lang": "yaml",    "os": "linux",   "desc": "Kubernetes deployment manifests"},
        {"name": "packer-templates",     "lang": "hcl",     "os": "linux",   "desc": "VM image build templates"},
        {"name": "helm-charts",          "lang": "yaml",    "os": "linux",   "desc": "Helm chart repository"},
        {"name": "monitoring-stack",     "lang": "yaml",    "os": "linux",   "desc": "Prometheus/Grafana/Alertmanager stack"},
        {"name": "vault-config",         "lang": "hcl",     "os": "linux",   "desc": "HashiCorp Vault configuration"},
        {"name": "network-automation",   "lang": "python",  "os": "linux",   "desc": "Network config automation scripts"},
        {"name": "backup-tooling",       "lang": "bash",    "os": "linux",   "desc": "Backup and disaster recovery scripts"},
        {"name": "dns-manager",          "lang": "go",      "os": "linux",   "desc": "DNS zone management service"},
        {"name": "cert-manager-config",  "lang": "yaml",    "os": "linux",   "desc": "TLS certificate automation"},
        {"name": "ecu-build-infra",      "lang": "autosar", "os": "windows", "desc": "AUTOSAR ECU build infrastructure (HighTec/DaVinci)"},
    ],
    "backend": [
        {"name": "api-gateway",          "lang": "go",      "os": "linux",   "desc": "API gateway / BFF service"},
        {"name": "auth-service",         "lang": "python",  "os": "linux",   "desc": "Authentication & OAuth2 provider"},
        {"name": "user-service",         "lang": "java",    "os": "linux",   "desc": "User management microservice"},
        {"name": "order-service",        "lang": "csharp",  "os": "windows", "desc": ".NET order processing service"},
        {"name": "payment-service",      "lang": "csharp",  "os": "windows", "desc": ".NET payment gateway integration"},
        {"name": "notification-service", "lang": "python",  "os": "linux",   "desc": "Email/SMS/push notification service"},
        {"name": "search-service",       "lang": "java",    "os": "linux",   "desc": "Elasticsearch-backed search API"},
        {"name": "cache-layer",          "lang": "go",      "os": "linux",   "desc": "Redis caching layer service"},
        {"name": "file-service",         "lang": "python",  "os": "linux",   "desc": "S3/MinIO file upload service"},
        {"name": "scheduler-service",    "lang": "csharp",  "os": "windows", "desc": ".NET background job scheduler"},
    ],
    "frontend": [
        {"name": "web-app",              "lang": "node",    "os": "linux",   "desc": "React SPA main application"},
        {"name": "admin-dashboard",      "lang": "node",    "os": "linux",   "desc": "Admin panel (Vue.js)"},
        {"name": "mobile-api-bff",       "lang": "node",    "os": "linux",   "desc": "Backend for frontend — mobile"},
        {"name": "marketing-site",       "lang": "node",    "os": "linux",   "desc": "Next.js marketing + CMS site"},
        {"name": "component-library",    "lang": "node",    "os": "linux",   "desc": "Shared Storybook component lib"},
        {"name": "design-tokens",        "lang": "node",    "os": "linux",   "desc": "Design system token output (CSS/SCSS/JSON)"},
        {"name": "e2e-tests",            "lang": "node",    "os": "linux",   "desc": "Playwright end-to-end tests"},
        {"name": "desktop-app",          "lang": "node",    "os": "windows", "desc": "Electron desktop client (Windows build)"},
        {"name": "docs-site",            "lang": "node",    "os": "linux",   "desc": "Docusaurus documentation portal"},
        {"name": "perf-benchmarks",      "lang": "node",    "os": "linux",   "desc": "Lighthouse CI perf benchmarks"},
    ],
    "data": [
        {"name": "etl-pipeline",         "lang": "python",  "os": "linux",   "desc": "Airflow ETL data pipeline"},
        {"name": "data-warehouse",       "lang": "sql",     "os": "linux",   "desc": "dbt warehouse transformations"},
        {"name": "ml-training",          "lang": "python",  "os": "linux",   "desc": "ML model training framework"},
        {"name": "ml-inference",         "lang": "python",  "os": "linux",   "desc": "Model serving / inference API"},
        {"name": "spark-jobs",           "lang": "scala",   "os": "linux",   "desc": "Apache Spark batch processing"},
        {"name": "kafka-consumers",      "lang": "java",    "os": "linux",   "desc": "Kafka stream consumer services"},
        {"name": "feature-store",        "lang": "python",  "os": "linux",   "desc": "ML feature store (Feast)"},
        {"name": "dashboard-analytics",  "lang": "python",  "os": "linux",   "desc": "Metabase/Superset analytics dashboards"},
        {"name": "data-quality",         "lang": "python",  "os": "linux",   "desc": "Great Expectations data validation"},
        {"name": "reporting-service",    "lang": "csharp",  "os": "windows", "desc": ".NET SSRS reporting backend"},
    ],
    "devops": [
        {"name": "ci-templates",         "lang": "yaml",    "os": "linux",   "desc": "Shared CI/CD template library"},
        {"name": "release-automation",   "lang": "python",  "os": "linux",   "desc": "Semantic release + changelog automation"},
        {"name": "chatops-bot",          "lang": "python",  "os": "linux",   "desc": "Slack/Teams ChatOps bot"},
        {"name": "security-scanner",     "lang": "go",      "os": "linux",   "desc": "SAST/DAST pipeline scanner"},
        {"name": "cost-tracker",         "lang": "python",  "os": "linux",   "desc": "Cloud cost tracking & alerts"},
        {"name": "incident-manager",     "lang": "python",  "os": "linux",   "desc": "PagerDuty/OpsGenie integration"},
        {"name": "infra-tests",          "lang": "go",      "os": "linux",   "desc": "Terratest infrastructure testing"},
        {"name": "dependency-updater",   "lang": "python",  "os": "linux",   "desc": "Automated dependency bump bot"},
        {"name": "windows-runner-setup", "lang": "pwsh",    "os": "windows", "desc": "Windows CI runner bootstrap scripts"},
        {"name": "deploy-scripts",       "lang": "bash",    "os": "linux",   "desc": "Deployment shell scripts"},
    ],
}

# --------------------------------------------------------------------------- #
# Complex CI template generators (Linux / Windows variants)
# --------------------------------------------------------------------------- #


def ci_linux_python(proj: str) -> str:
    return f"""\
stages:
  - lint
  - test
  - build
  - security
  - deploy

variables:
  PIP_CACHE_DIR: "$CI_PROJECT_DIR/.cache/pip"
  APP_NAME: "{proj}"
  PYTHON_VERSION: "3.11"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}"
  paths:
    - .cache/pip
    - .venv/

.python_base:
  image: python:${{PYTHON_VERSION}}-slim
  before_script:
    - python -m venv .venv
    - source .venv/bin/activate
    - pip install --upgrade pip setuptools wheel
    - pip install -r requirements.txt

lint:
  extends: .python_base
  stage: lint
  script:
    - pip install ruff mypy
    - ruff check src/
    - mypy src/ --ignore-missing-imports
  allow_failure: true

test:unit:
  extends: .python_base
  stage: test
  script:
    - pip install pytest pytest-cov
    - pytest tests/ -v --cov=src --cov-report=xml --cov-report=term
  coverage: '/^TOTAL.+?(\\d+\\.?\\d*)%/'
  artifacts:
    reports:
      coverage_report:
        coverage_format: cobertura
        path: coverage.xml
    paths:
      - coverage.xml
    expire_in: 30 days

test:integration:
  extends: .python_base
  stage: test
  services:
    - name: postgres:15
      alias: db
    - name: redis:7
      alias: cache
  variables:
    POSTGRES_DB: testdb
    POSTGRES_USER: test
    POSTGRES_PASSWORD: test
    DATABASE_URL: "postgresql://test:test@db:5432/testdb"
    REDIS_URL: "redis://cache:6379"
  script:
    - pip install pytest
    - pytest tests/integration/ -v --timeout=120
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

build:docker:
  stage: build
  image: docker:24
  services:
    - docker:24-dind
  variables:
    DOCKER_TLS_CERTDIR: "/certs"
  script:
    - docker build -t $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA .
    - docker tag $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA $CI_REGISTRY_IMAGE:latest
    - docker login -u $CI_REGISTRY_USER -p $CI_REGISTRY_PASSWORD $CI_REGISTRY
    - docker push $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA
    - docker push $CI_REGISTRY_IMAGE:latest
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'

sast:
  stage: security
  image: python:${{PYTHON_VERSION}}-slim
  script:
    - pip install bandit safety
    - bandit -r src/ -f json -o bandit-report.json || true
    - safety check --json --output safety-report.json || true
  artifacts:
    paths:
      - bandit-report.json
      - safety-report.json
    expire_in: 7 days
  allow_failure: true

deploy:staging:
  stage: deploy
  image: alpine:3.18
  script:
    - apk add --no-cache curl
    - echo "Deploying $APP_NAME to staging..."
    - 'curl -X POST -H "Authorization: Bearer $DEPLOY_TOKEN" https://deploy.example.com/api/deploy -d "app=$APP_NAME&env=staging&sha=$CI_COMMIT_SHA"'
  environment:
    name: staging
    url: https://staging.$APP_NAME.example.com
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:production:
  stage: deploy
  image: alpine:3.18
  script:
    - apk add --no-cache curl
    - echo "Deploying $APP_NAME to production..."
    - 'curl -X POST -H "Authorization: Bearer $DEPLOY_TOKEN" https://deploy.example.com/api/deploy -d "app=$APP_NAME&env=production&sha=$CI_COMMIT_SHA"'
  environment:
    name: production
    url: https://$APP_NAME.example.com
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+\\.\\d+\\.\\d+$/'
"""


def ci_linux_go(proj: str) -> str:
    return f"""\
stages:
  - lint
  - test
  - build
  - release

variables:
  GOPATH: "$CI_PROJECT_DIR/.go"
  APP_NAME: "{proj}"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-go"
  paths:
    - .go/pkg/mod/

lint:
  stage: lint
  image: golangci/golangci-lint:v1.55
  script:
    - golangci-lint run --timeout 5m ./...
  allow_failure: true

test:
  stage: test
  image: golang:1.21-alpine
  script:
    - go test -race -coverprofile=coverage.out ./...
    - go tool cover -func=coverage.out
  coverage: '/total:\\s+\\(statements\\)\\s+(\\d+\\.\\d+)%/'
  artifacts:
    paths:
      - coverage.out

build:
  stage: build
  image: golang:1.21-alpine
  script:
    - CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w -X main.version=$CI_COMMIT_TAG" -o bin/$APP_NAME ./cmd/$APP_NAME
  artifacts:
    paths:
      - bin/
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'

build:multi-arch:
  stage: build
  image: golang:1.21-alpine
  parallel:
    matrix:
      - GOOS: [linux, darwin, windows]
        GOARCH: [amd64, arm64]
  script:
    - CGO_ENABLED=0 go build -ldflags="-s -w" -o bin/$APP_NAME-$GOOS-$GOARCH ./cmd/$APP_NAME
  artifacts:
    paths:
      - bin/
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'

release:
  stage: release
  image: registry.gitlab.com/gitlab-org/release-cli:latest
  script:
    - echo "Creating release for $CI_COMMIT_TAG"
  release:
    name: "Release $CI_COMMIT_TAG"
    tag_name: "$CI_COMMIT_TAG"
    description: "Automated release"
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_node(proj: str) -> str:
    return f"""\
stages:
  - install
  - lint
  - test
  - build
  - deploy

variables:
  NODE_VERSION: "20"
  APP_NAME: "{proj}"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-node"
  paths:
    - node_modules/
    - .npm/

.node_base:
  image: node:${{NODE_VERSION}}-alpine
  before_script:
    - npm ci --cache .npm --prefer-offline

install:
  extends: .node_base
  stage: install
  script:
    - npm ci --cache .npm --prefer-offline
  artifacts:
    paths:
      - node_modules/
    expire_in: 1 hour

lint:
  extends: .node_base
  stage: lint
  script:
    - npx eslint 'src/**/*.{{ts,tsx,js,jsx}}' --max-warnings 0
    - npx prettier --check 'src/**/*.{{ts,tsx,css,json}}'
  allow_failure: true

test:unit:
  extends: .node_base
  stage: test
  script:
    - npx jest --ci --coverage --reporters=default --reporters=jest-junit
  coverage: '/All files[^|]*\\|[^|]*\\s+([\\d\\.]+)/'
  artifacts:
    reports:
      junit: junit.xml
    paths:
      - coverage/
    expire_in: 30 days

test:e2e:
  stage: test
  image: mcr.microsoft.com/playwright:v1.40.0-jammy
  script:
    - npm ci
    - npx playwright install --with-deps
    - npx playwright test --reporter=html
  artifacts:
    paths:
      - playwright-report/
    expire_in: 7 days
    when: always
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

build:
  extends: .node_base
  stage: build
  script:
    - npm run build
    - echo "Build output size:" && du -sh dist/
  artifacts:
    paths:
      - dist/
    expire_in: 7 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'

deploy:preview:
  stage: deploy
  image: node:${{NODE_VERSION}}-alpine
  script:
    - npx netlify-cli deploy --dir=dist --alias=$CI_COMMIT_REF_SLUG
  environment:
    name: preview/$CI_COMMIT_REF_SLUG
    url: https://$CI_COMMIT_REF_SLUG--$APP_NAME.netlify.app
    on_stop: stop:preview
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'

stop:preview:
  stage: deploy
  script:
    - echo "Tearing down preview for $CI_COMMIT_REF_SLUG"
  when: manual
  environment:
    name: preview/$CI_COMMIT_REF_SLUG
    action: stop

deploy:production:
  stage: deploy
  image: node:${{NODE_VERSION}}-alpine
  script:
    - npx netlify-cli deploy --dir=dist --prod
  environment:
    name: production
    url: https://$APP_NAME.example.com
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_java(proj: str) -> str:
    return f"""\
stages:
  - build
  - test
  - quality
  - package
  - deploy

variables:
  MAVEN_OPTS: "-Dmaven.repo.local=$CI_PROJECT_DIR/.m2/repository"
  APP_NAME: "{proj}"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-maven"
  paths:
    - .m2/repository/

.maven:
  image: maven:3.9-eclipse-temurin-17

build:
  extends: .maven
  stage: build
  script:
    - mvn compile -B

test:
  extends: .maven
  stage: test
  script:
    - mvn verify -B -Dmaven.test.failure.ignore=false
  artifacts:
    reports:
      junit:
        - target/surefire-reports/TEST-*.xml
    paths:
      - target/site/jacoco/
    expire_in: 30 days

sonarqube:
  extends: .maven
  stage: quality
  script:
    - mvn sonar:sonar -Dsonar.host.url=$SONAR_HOST -Dsonar.token=$SONAR_TOKEN
  allow_failure: true
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

package:jar:
  extends: .maven
  stage: package
  script:
    - mvn package -DskipTests -B
  artifacts:
    paths:
      - target/*.jar
    expire_in: 7 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'

package:docker:
  stage: package
  image: docker:24
  services:
    - docker:24-dind
  script:
    - docker build -t $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA .
    - docker login -u $CI_REGISTRY_USER -p $CI_REGISTRY_PASSWORD $CI_REGISTRY
    - docker push $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:staging:
  stage: deploy
  image: bitnami/kubectl:latest
  script:
    - kubectl set image deployment/$APP_NAME $APP_NAME=$CI_REGISTRY_IMAGE:$CI_COMMIT_SHA -n staging
    - kubectl rollout status deployment/$APP_NAME -n staging --timeout=300s
  environment:
    name: staging
    url: https://staging.$APP_NAME.example.com
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:production:
  stage: deploy
  image: bitnami/kubectl:latest
  script:
    - kubectl set image deployment/$APP_NAME $APP_NAME=$CI_REGISTRY_IMAGE:$CI_COMMIT_SHA -n production
    - kubectl rollout status deployment/$APP_NAME -n production --timeout=300s
  environment:
    name: production
    url: https://$APP_NAME.example.com
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_windows_csharp(proj: str) -> str:
    """Windows-based .NET CI using pwsh shell and windows runners."""
    return f"""\
stages:
  - restore
  - build
  - test
  - package
  - deploy

variables:
  DOTNET_VERSION: "8.0"
  SOLUTION_FILE: "{proj}.sln"
  APP_NAME: "{proj}"
  NUGET_PACKAGES: "$CI_PROJECT_DIR\\.nuget"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-dotnet"
  paths:
    - .nuget/

.windows_runner:
  tags:
    - windows
    - dotnet
  before_script:
    - Write-Host "Building $env:APP_NAME on Windows"
    - dotnet --version

restore:
  extends: .windows_runner
  stage: restore
  script:
    - dotnet restore $env:SOLUTION_FILE --packages $env:NUGET_PACKAGES
  artifacts:
    paths:
      - .nuget/
    expire_in: 1 hour

build:
  extends: .windows_runner
  stage: build
  script:
    - dotnet build $env:SOLUTION_FILE --configuration Release --no-restore
  artifacts:
    paths:
      - "**/bin/Release/"
    expire_in: 1 day

test:unit:
  extends: .windows_runner
  stage: test
  script:
    - dotnet test $env:SOLUTION_FILE --configuration Release --no-build --logger "junit;LogFilePath=TestResults/results.xml" --collect:"XPlat Code Coverage"
  artifacts:
    reports:
      junit: "**/TestResults/results.xml"
    paths:
      - "**/TestResults/"
    expire_in: 30 days

test:integration:
  extends: .windows_runner
  stage: test
  variables:
    ConnectionStrings__Default: "Server=localhost;Database=TestDb;Trusted_Connection=True;TrustServerCertificate=True"
  script:
    - dotnet test tests/${{APP_NAME}}.IntegrationTests --configuration Release --filter "Category=Integration"
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

package:nuget:
  extends: .windows_runner
  stage: package
  script:
    - dotnet pack $env:SOLUTION_FILE --configuration Release --no-build -o nupkgs/
    - dotnet nuget push nupkgs/*.nupkg --source $env:NUGET_FEED --api-key $env:NUGET_API_KEY
  artifacts:
    paths:
      - nupkgs/
    expire_in: 7 days
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'

package:docker:
  extends: .windows_runner
  stage: package
  script:
    - docker build -t $env:CI_REGISTRY_IMAGE:$env:CI_COMMIT_SHA -f Dockerfile.windows .
    - docker login -u $env:CI_REGISTRY_USER -p $env:CI_REGISTRY_PASSWORD $env:CI_REGISTRY
    - docker push $env:CI_REGISTRY_IMAGE:$env:CI_COMMIT_SHA
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:staging:
  extends: .windows_runner
  stage: deploy
  script:
    - Write-Host "Deploying $env:APP_NAME to staging IIS..."
    - |
      Invoke-WebRequest -Uri "https://deploy.example.com/api/deploy" `
        -Method Post `
        -Headers @{{ Authorization = "Bearer $env:DEPLOY_TOKEN" }} `
        -Body @{{ app = $env:APP_NAME; env = "staging"; sha = $env:CI_COMMIT_SHA }}
  environment:
    name: staging
    url: https://staging.$APP_NAME.example.com
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:production:
  extends: .windows_runner
  stage: deploy
  script:
    - Write-Host "Deploying $env:APP_NAME to production IIS..."
    - |
      Invoke-WebRequest -Uri "https://deploy.example.com/api/deploy" `
        -Method Post `
        -Headers @{{ Authorization = "Bearer $env:DEPLOY_TOKEN" }} `
        -Body @{{ app = $env:APP_NAME; env = "production"; sha = $env:CI_COMMIT_SHA }}
  environment:
    name: production
    url: https://$APP_NAME.example.com
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_windows_pwsh(proj: str) -> str:
    """Windows PowerShell-heavy CI for infra/devops tooling."""
    return f"""\
stages:
  - validate
  - test
  - build
  - publish

variables:
  APP_NAME: "{proj}"

.win:
  tags:
    - windows
    - powershell

validate:syntax:
  extends: .win
  stage: validate
  script:
    - |
      Get-ChildItem -Recurse -Filter *.ps1 | ForEach-Object {{
        $errors = $null
        [System.Management.Automation.PSParser]::Tokenize((Get-Content $_.FullName -Raw), [ref]$errors) | Out-Null
        if ($errors) {{ Write-Error "Syntax errors in $($_.Name)"; exit 1 }}
      }}

validate:pssa:
  extends: .win
  stage: validate
  script:
    - Install-Module PSScriptAnalyzer -Force -Scope CurrentUser
    - Invoke-ScriptAnalyzer -Path . -Recurse -Severity Error -EnableExit
  allow_failure: true

test:pester:
  extends: .win
  stage: test
  script:
    - Install-Module Pester -Force -Scope CurrentUser -MinimumVersion 5.0
    - |
      $config = New-PesterConfiguration
      $config.Run.Path = "./tests"
      $config.Output.Verbosity = "Detailed"
      $config.CodeCoverage.Enabled = $true
      $config.TestResult.Enabled = $true
      $config.TestResult.OutputPath = "testresults.xml"
      Invoke-Pester -Configuration $config
  artifacts:
    reports:
      junit: testresults.xml
    expire_in: 30 days

build:module:
  extends: .win
  stage: build
  script:
    - New-Item -ItemType Directory -Force -Path output
    - Copy-Item -Recurse src/* output/
    - |
      $manifest = @{{
        RootModule        = '{proj}.psm1'
        ModuleVersion     = if ($env:CI_COMMIT_TAG) {{ $env:CI_COMMIT_TAG -replace '^v' }} else {{ '0.0.1' }}
        Author            = 'DevOps Team'
        Description       = '{proj} PowerShell module'
        FunctionsToExport = '*'
      }}
      New-ModuleManifest @manifest -Path "output/{proj}.psd1"
  artifacts:
    paths:
      - output/
    expire_in: 7 days

publish:gallery:
  extends: .win
  stage: publish
  script:
    - Publish-Module -Path output/ -NuGetApiKey $env:PS_GALLERY_KEY -Repository PSGallery
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_docker(proj: str) -> str:
    return f"""\
stages:
  - lint
  - build
  - scan
  - push

variables:
  APP_NAME: "{proj}"

lint:hadolint:
  stage: lint
  image: hadolint/hadolint:latest-debian
  script:
    - hadolint Dockerfile --failure-threshold warning
  allow_failure: true

build:
  stage: build
  image: docker:24
  services:
    - docker:24-dind
  script:
    - docker build --build-arg VERSION=$CI_COMMIT_SHA -t $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA .
    - docker save $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA -o image.tar
  artifacts:
    paths:
      - image.tar
    expire_in: 1 day

scan:trivy:
  stage: scan
  image: aquasec/trivy:latest
  script:
    - trivy image --input image.tar --exit-code 1 --severity HIGH,CRITICAL --format json -o trivy-report.json
  artifacts:
    paths:
      - trivy-report.json
    expire_in: 7 days
  allow_failure: true

push:registry:
  stage: push
  image: docker:24
  services:
    - docker:24-dind
  script:
    - docker load -i image.tar
    - docker login -u $CI_REGISTRY_USER -p $CI_REGISTRY_PASSWORD $CI_REGISTRY
    - docker push $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA
    - docker tag $CI_REGISTRY_IMAGE:$CI_COMMIT_SHA $CI_REGISTRY_IMAGE:latest
    - docker push $CI_REGISTRY_IMAGE:latest
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
"""


def ci_linux_hcl(proj: str) -> str:
    return f"""\
stages:
  - validate
  - plan
  - apply
  - destroy

variables:
  TF_ROOT: "$CI_PROJECT_DIR"
  APP_NAME: "{proj}"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-terraform"
  paths:
    - .terraform/

.tf_base:
  image: hashicorp/terraform:1.6
  before_script:
    - cd $TF_ROOT
    - terraform init -backend-config="key=$APP_NAME/$CI_COMMIT_REF_SLUG"

validate:
  extends: .tf_base
  stage: validate
  script:
    - terraform validate
    - terraform fmt -check -recursive

plan:
  extends: .tf_base
  stage: plan
  script:
    - terraform plan -out=plan.tfplan -input=false
  artifacts:
    paths:
      - plan.tfplan
    expire_in: 3 days
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

apply:
  extends: .tf_base
  stage: apply
  script:
    - terraform apply -auto-approve plan.tfplan
  dependencies:
    - plan
  environment:
    name: infrastructure/$CI_COMMIT_REF_SLUG
  when: manual
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

destroy:
  extends: .tf_base
  stage: destroy
  script:
    - terraform destroy -auto-approve
  environment:
    name: infrastructure/$CI_COMMIT_REF_SLUG
    action: stop
  when: manual
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
"""


def ci_linux_yaml(proj: str) -> str:
    """For YAML-heavy config repos (k8s, helm, ansible)."""
    return f"""\
stages:
  - lint
  - validate
  - test
  - deploy

variables:
  APP_NAME: "{proj}"

lint:yaml:
  stage: lint
  image: cytopia/yamllint:latest
  script:
    - yamllint -d relaxed .

lint:kube:
  stage: lint
  image: garethr/kubeval:latest
  script:
    - find . -name '*.yaml' -path '*/k8s/*' -exec kubeval {{}} \\;
  allow_failure: true

validate:
  stage: validate
  image: alpine:3.18
  script:
    - echo "Validating structure for $APP_NAME..."
    - test -f README.md
    - find . -name '*.yaml' | wc -l

test:dry-run:
  stage: test
  image: bitnami/kubectl:latest
  script:
    - kubectl apply --dry-run=client -f k8s/ -R
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'

deploy:staging:
  stage: deploy
  image: bitnami/kubectl:latest
  script:
    - kubectl apply -f k8s/ -n staging -R
  environment:
    name: staging
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:production:
  stage: deploy
  image: bitnami/kubectl:latest
  script:
    - kubectl apply -f k8s/ -n production -R
  environment:
    name: production
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_scala(proj: str) -> str:
    return f"""\
stages:
  - compile
  - test
  - package
  - deploy

variables:
  SBT_OPTS: "-Dsbt.global.base=$CI_PROJECT_DIR/.sbt -Dsbt.ivy.home=$CI_PROJECT_DIR/.ivy2"
  APP_NAME: "{proj}"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-sbt"
  paths:
    - .ivy2/
    - .sbt/
    - target/

.sbt:
  image: sbtscala/scala-sbt:eclipse-temurin-17.0.9_9_1.9.7_3.3.1

compile:
  extends: .sbt
  stage: compile
  script:
    - sbt compile

test:
  extends: .sbt
  stage: test
  script:
    - sbt test
  artifacts:
    reports:
      junit: target/test-reports/*.xml

package:assembly:
  extends: .sbt
  stage: package
  script:
    - sbt assembly
  artifacts:
    paths:
      - target/scala-*/*-assembly-*.jar
    expire_in: 7 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'

deploy:spark:
  stage: deploy
  image: bitnami/spark:3
  script:
    - spark-submit --master $SPARK_MASTER --deploy-mode cluster target/scala-*/*-assembly-*.jar
  environment:
    name: spark-cluster
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_sql(proj: str) -> str:
    return f"""\
stages:
  - lint
  - test
  - deploy

variables:
  APP_NAME: "{proj}"
  DBT_PROFILES_DIR: "$CI_PROJECT_DIR/profiles"

cache:
  key: "${{CI_COMMIT_REF_SLUG}}-dbt"
  paths:
    - dbt_packages/

.dbt:
  image: ghcr.io/dbt-labs/dbt-postgres:1.7.0
  before_script:
    - dbt deps

lint:sqlfluff:
  stage: lint
  image: sqlfluff/sqlfluff:latest
  script:
    - sqlfluff lint models/ --dialect postgres
  allow_failure: true

test:dbt:
  extends: .dbt
  stage: test
  services:
    - name: postgres:15
      alias: db
  variables:
    POSTGRES_DB: analytics
    POSTGRES_USER: dbt
    POSTGRES_PASSWORD: dbt
  script:
    - dbt debug
    - dbt run --target ci
    - dbt test --target ci

deploy:staging:
  extends: .dbt
  stage: deploy
  script:
    - dbt run --target staging --full-refresh
  environment:
    name: staging
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:production:
  extends: .dbt
  stage: deploy
  script:
    - dbt run --target production
  environment:
    name: production
  when: manual
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


def ci_linux_bash(proj: str) -> str:
    return f"""\
stages:
  - lint
  - test
  - package

variables:
  APP_NAME: "{proj}"

lint:shellcheck:
  stage: lint
  image: koalaman/shellcheck-alpine:stable
  script:
    - find . -name '*.sh' -exec shellcheck {{}} +
  allow_failure: true

test:bats:
  stage: test
  image: bats/bats:latest
  script:
    - bats tests/

package:tarball:
  stage: package
  image: alpine:3.18
  script:
    - apk add --no-cache tar gzip
    - tar -czf $APP_NAME-$CI_COMMIT_SHA.tar.gz --exclude='.git' .
  artifacts:
    paths:
      - "*.tar.gz"
    expire_in: 30 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_COMMIT_TAG'
"""


def ci_windows_autosar(proj: str) -> str:
    """10-stage Classic AUTOSAR C++ pipeline on Windows cmd runners.

    Covers: Clone, Configure, Psite, CodeGen, Build, Integrate,
    Static Analysis, Unit Test, Dynamic Analysis, Package/Deploy.

    Uses modular .templates (.autosar_base, .build_module, etc.)
    with parallel:matrix for dozens of AUTOSAR modules.
    Dependencies on shared drive C:\\softwares\\, cross-drive operations
    (build on D:\\, copy to E:\\).  Designed to scale to 8 000+ lines.
    """
    return f"""\
# =============================================================================
# Classic AUTOSAR C++ — 10-Stage CI Pipeline (Windows cmd runners)
#
# Project : {proj}
# Modules : BSW, SWC, RTE, OS, COM, MCAL, DCM, DEM, FEE, NVM, PDUR, CANIF
# Toolchain: C:\\softwares\\HighTec\\v4.9  /  C:\\softwares\\Vector\\DaVinci
# Build    : D:\\build\\{proj}  →  E:\\release\\{proj}
# =============================================================================

stages:
  - clone         # 1. Pre-build: checkout, dependency validation
  - configure     # 2. AUTOSAR configuration (DaVinci / Psite)
  - psite         # 3. Psite arxml import & consistency check
  - codegen       # 4. RTE / BSW code generation from ARXML
  - build         # 5. Compile C/C++ modules (HighTec / GreenHills)
  - integrate     # 6. Link & integrate ECU binary
  - static        # 7. Static analysis (PC-Lint, QAC, Polyspace)
  - unit-test     # 8. Unit tests (Google Test / VectorCAST)
  - dynamic       # 9. Dynamic analysis (Dr. Memory / Valgrind)
  - package       # 10. Package, archive & optional deploy

# ---------------------------------------------------------------------------
# Global variables
# ---------------------------------------------------------------------------
variables:
  PROJECT_NAME: "{proj}"
  AUTOSAR_VERSION: "4.4"
  TOOLCHAIN_ROOT: "C:\\\\softwares"
  HIGHTEC_HOME: "C:\\\\softwares\\\\HighTec\\\\v4.9"
  DAVINCI_HOME: "C:\\\\softwares\\\\Vector\\\\DaVinci"
  PSITE_HOME: "C:\\\\softwares\\\\Psite\\\\v3.2"
  PCLINT_HOME: "C:\\\\softwares\\\\PCLint\\\\v10"
  QAC_HOME: "C:\\\\softwares\\\\Perforce\\\\QAC\\\\v2024"
  VECTORCAST_HOME: "C:\\\\softwares\\\\VectorCAST\\\\v23"
  DRMEMORY_HOME: "C:\\\\softwares\\\\DrMemory\\\\v2.6"
  BUILD_DRIVE: "D:"
  RELEASE_DRIVE: "E:"
  BUILD_DIR: "D:\\\\build\\\\{proj}"
  RELEASE_DIR: "E:\\\\release\\\\{proj}"
  ARXML_DIR: "config\\\\arxml"
  GEN_DIR: "generated"

# ---------------------------------------------------------------------------
# Reusable templates
# ---------------------------------------------------------------------------
.autosar_base:
  tags:
    - windows
    - autosar
    - cmd
  before_script:
    - echo ===== %CI_JOB_NAME% starting on %COMPUTERNAME% =====
    - if not exist "%BUILD_DIR%" mkdir "%BUILD_DIR%"
    - set PATH=%HIGHTEC_HOME%\\bin;%DAVINCI_HOME%\\bin;%PATH%
  after_script:
    - echo ===== %CI_JOB_NAME% finished at %DATE% %TIME% =====
  retry:
    max: 2
    when:
      - runner_system_failure

.build_module:
  extends: .autosar_base
  stage: build
  timeout: 45 minutes
  script:
    - echo Building module %MODULE_NAME% variant %VARIANT%...
    - cd /d "%BUILD_DIR%"
    - call "%HIGHTEC_HOME%\\bin\\tricore-gcc.exe" -c -O2 -Wall -Werror -I"%GEN_DIR%\\include" -I"src\\%MODULE_NAME%\\include" -DAUTOSAR_%AUTOSAR_VERSION% -o "%BUILD_DIR%\\%MODULE_NAME%_%VARIANT%.o" "src\\%MODULE_NAME%\\src\\*.c"
    - echo Module %MODULE_NAME% (%VARIANT%) compiled OK
  artifacts:
    paths:
      - '%BUILD_DIR%\\*.o'
      - '%BUILD_DIR%\\*.map'
    expire_in: 7 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'

.analysis_base:
  extends: .autosar_base
  stage: static
  allow_failure: true
  timeout: 30 minutes
  artifacts:
    paths:
      - reports/
    expire_in: 30 days

.test_module:
  extends: .autosar_base
  stage: unit-test
  timeout: 20 minutes
  script:
    - echo Running unit tests for %MODULE_NAME%...
    - cd /d "%BUILD_DIR%"
    - call "%VECTORCAST_HOME%\\bin\\clicast.exe" -e "%CI_PROJECT_DIR%\\tests\\%MODULE_NAME%\\%MODULE_NAME%.vcm" -lc
    - copy /Y "%BUILD_DIR%\\test_results\\%MODULE_NAME%.xml" "%CI_PROJECT_DIR%\\reports\\junit\\"
  artifacts:
    reports:
      junit: reports/junit/%MODULE_NAME%.xml
    paths:
      - reports/
    expire_in: 30 days

# ============================================================================
# STAGE 1: Clone / Pre-build
# ============================================================================
clone:prebuild:
  extends: .autosar_base
  stage: clone
  script:
    - echo Validating toolchain dependencies on %TOOLCHAIN_ROOT%...
    - 'if not exist "%HIGHTEC_HOME%\\bin\\tricore-gcc.exe" (echo ERROR: HighTec compiler not found & exit /b 1)'
    - 'if not exist "%DAVINCI_HOME%\\bin\\DaVinciCfg.exe" (echo ERROR: DaVinci not found & exit /b 1)'
    - 'if not exist "%PSITE_HOME%\\psite.exe" (echo ERROR: Psite not found & exit /b 1)'
    - 'if not exist "%PCLINT_HOME%\\lint-nt.exe" (echo ERROR: PC-Lint not found & exit /b 1)'
    - echo All toolchain dependencies verified.
    - if not exist "%BUILD_DIR%" mkdir "%BUILD_DIR%"
    - if not exist "%RELEASE_DIR%" mkdir "%RELEASE_DIR%"
    - xcopy /E /I /Y "%CI_PROJECT_DIR%\\src" "%BUILD_DIR%\\src"
    - xcopy /E /I /Y "%CI_PROJECT_DIR%\\config" "%BUILD_DIR%\\config"
    - echo Pre-build checkout to %BUILD_DIR% complete.

# ============================================================================
# STAGE 2: Configure (DaVinci)
# ============================================================================
configure:davinci:
  extends: .autosar_base
  stage: configure
  needs: ["clone:prebuild"]
  timeout: 30 minutes
  resource_group: autosar-config
  script:
    - echo Loading AUTOSAR %AUTOSAR_VERSION% configuration...
    - cd /d "%BUILD_DIR%"
    - call "%DAVINCI_HOME%\\bin\\DaVinciCfg.exe" -project "%BUILD_DIR%\\config\\%PROJECT_NAME%.dpa" -generate -output "%BUILD_DIR%\\%GEN_DIR%"
    - echo DaVinci configuration generated.
    - dir "%BUILD_DIR%\\%GEN_DIR%" /s /b | find /c ".arxml" > nul && echo ARXML files present || (echo No ARXML output & exit /b 1)
  artifacts:
    paths:
      - '%BUILD_DIR%\\%GEN_DIR%\\'
    expire_in: 3 days

# ============================================================================
# STAGE 3: Psite (ARXML consistency)
# ============================================================================
psite:validate:
  extends: .autosar_base
  stage: psite
  needs: ["configure:davinci"]
  timeout: 20 minutes
  script:
    - echo Psite ARXML consistency check...
    - cd /d "%BUILD_DIR%"
    - call "%PSITE_HOME%\\psite.exe" --project "%BUILD_DIR%\\config\\%PROJECT_NAME%.psite" --check-all --arxml-dir "%BUILD_DIR%\\%GEN_DIR%\\arxml"
    - echo Psite validation passed.
  artifacts:
    paths:
      - '%BUILD_DIR%\\psite_report.html'
    expire_in: 7 days

psite:import:
  extends: .autosar_base
  stage: psite
  needs: ["configure:davinci"]
  timeout: 15 minutes
  script:
    - echo Importing external ARXML modules...
    - |
      for %%f in ("%ARXML_DIR%\\external\\*.arxml") do (
        echo Importing %%f...
        copy /Y "%%f" "%BUILD_DIR%\\%GEN_DIR%\\arxml\\external\\"
      )
    - call "%PSITE_HOME%\\psite.exe" --project "%BUILD_DIR%\\config\\%PROJECT_NAME%.psite" --import "%BUILD_DIR%\\%GEN_DIR%\\arxml\\external"
    - echo External module import complete.

# ============================================================================
# STAGE 4: Code Generation (RTE / BSW)
# ============================================================================
codegen:rte:
  extends: .autosar_base
  stage: codegen
  needs: ["psite:validate", "psite:import"]
  timeout: 30 minutes
  script:
    - echo Generating RTE code from ARXML...
    - cd /d "%BUILD_DIR%"
    - call "%DAVINCI_HOME%\\bin\\DaVinciCfg.exe" -project "%BUILD_DIR%\\config\\%PROJECT_NAME%.dpa" -generate-rte -output "%BUILD_DIR%\\%GEN_DIR%\\rte"
    - dir "%BUILD_DIR%\\%GEN_DIR%\\rte\\Rte*.c" > nul 2>&1 || (echo RTE generation failed & exit /b 1)
    - echo RTE code generation complete.
  artifacts:
    paths:
      - '%BUILD_DIR%\\%GEN_DIR%\\rte\\'
    expire_in: 3 days

codegen:bsw:
  extends: .autosar_base
  stage: codegen
  needs: ["psite:validate", "psite:import"]
  timeout: 30 minutes
  parallel:
    matrix:
      - BSW_MODULE:
          - Os
          - Com
          - Dcm
          - Dem
          - Fee
          - Nvm
          - PduR
          - CanIf
          - CanTp
          - EcuM
          - BswM
          - Det
  script:
    - echo Generating BSW code for %BSW_MODULE%...
    - cd /d "%BUILD_DIR%"
    - call "%DAVINCI_HOME%\\bin\\DaVinciCfg.exe" -project "%BUILD_DIR%\\config\\%PROJECT_NAME%.dpa" -generate-bsw %BSW_MODULE% -output "%BUILD_DIR%\\%GEN_DIR%\\bsw\\%BSW_MODULE%"
    - echo BSW %BSW_MODULE% code generation done.
  artifacts:
    paths:
      - '%BUILD_DIR%\\%GEN_DIR%\\bsw\\'
    expire_in: 3 days

# ============================================================================
# STAGE 5: Build (Compile C/C++ modules via parallel matrix)
# ============================================================================
build:bsw:
  extends: .build_module
  parallel:
    matrix:
      - MODULE_NAME: [Os, Com, Dcm, Dem, Fee, Nvm, PduR, CanIf, CanTp, EcuM, BswM, Det]
        VARIANT: [debug, release]
  needs: ["codegen:bsw"]

build:rte:
  extends: .build_module
  variables:
    MODULE_NAME: "Rte"
    VARIANT: "release"
  needs: ["codegen:rte"]

build:swc:
  extends: .build_module
  parallel:
    matrix:
      - MODULE_NAME: [SwcSensor, SwcActuator, SwcDiag, SwcComm, SwcGateway]
        VARIANT: [debug, release]
  needs: ["codegen:rte"]
  script:
    - echo Building SWC %MODULE_NAME% variant %VARIANT%...
    - cd /d "%BUILD_DIR%"
    - call "%HIGHTEC_HOME%\\bin\\tricore-g++.exe" -c -std=c++17 -O2 -Wall -Werror -I"%GEN_DIR%\\include" -I"%GEN_DIR%\\rte" -I"src\\swc\\%MODULE_NAME%\\include" -DAUTOSAR_%AUTOSAR_VERSION% -o "%BUILD_DIR%\\%MODULE_NAME%_%VARIANT%.o" "src\\swc\\%MODULE_NAME%\\src\\*.cpp"
    - echo SWC %MODULE_NAME% (%VARIANT%) compiled OK

build:mcal:
  extends: .build_module
  variables:
    MODULE_NAME: "Mcal"
    VARIANT: "release"
  needs: ["codegen:bsw"]
  timeout: 60 minutes
  script:
    - echo Building MCAL layer (hardware-specific)...
    - cd /d "%BUILD_DIR%"
    - call "%HIGHTEC_HOME%\\bin\\tricore-gcc.exe" -c -O2 -mmcu=tc397 -I"%GEN_DIR%\\include" -I"src\\mcal\\include" -I"%TOOLCHAIN_ROOT%\\Infineon\\TC39x\\include" -DAUTOSAR_%AUTOSAR_VERSION% -o "%BUILD_DIR%\\Mcal_release.o" "src\\mcal\\src\\*.c"
    - echo MCAL build complete.

# ============================================================================
# STAGE 6: Integrate (Link ECU binary)
# ============================================================================
integrate:link:
  extends: .autosar_base
  stage: integrate
  needs: ["build:bsw", "build:rte", "build:swc", "build:mcal"]
  timeout: 30 minutes
  resource_group: integration-lock
  script:
    - echo Linking ECU binary for %PROJECT_NAME%...
    - cd /d "%BUILD_DIR%"
    - dir /b *.o > obj_list.txt
    - call "%HIGHTEC_HOME%\\bin\\tricore-gcc.exe" @obj_list.txt -T "config\\linker\\%PROJECT_NAME%.ld" -Wl,-Map="%BUILD_DIR%\\%PROJECT_NAME%.map" -o "%BUILD_DIR%\\%PROJECT_NAME%.elf"
    - echo Generating S-Record...
    - call "%HIGHTEC_HOME%\\bin\\tricore-objcopy.exe" -O srec "%BUILD_DIR%\\%PROJECT_NAME%.elf" "%BUILD_DIR%\\%PROJECT_NAME%.s19"
    - 'echo Integration link complete.  Binary size:'
    - call "%HIGHTEC_HOME%\\bin\\tricore-size.exe" "%BUILD_DIR%\\%PROJECT_NAME%.elf"
  artifacts:
    paths:
      - '%BUILD_DIR%\\%PROJECT_NAME%.elf'
      - '%BUILD_DIR%\\%PROJECT_NAME%.s19'
      - '%BUILD_DIR%\\%PROJECT_NAME%.map'
    expire_in: 30 days

integrate:checksum:
  extends: .autosar_base
  stage: integrate
  needs: ["integrate:link"]
  script:
    - echo Computing CRC32 checksum for release...
    - certutil -hashfile "%BUILD_DIR%\\%PROJECT_NAME%.s19" SHA256 > "%BUILD_DIR%\\%PROJECT_NAME%.sha256"
    - type "%BUILD_DIR%\\%PROJECT_NAME%.sha256"

# ============================================================================
# STAGE 7: Static Analysis
# ============================================================================
static:pclint:
  extends: .analysis_base
  script:
    - echo Running PC-Lint Plus on all modules...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports" mkdir "reports"
    - 'call "%PCLINT_HOME%\\lint-nt.exe" -i"%PCLINT_HOME%\\lnt" "config\\lint\\%PROJECT_NAME%.lnt" -i"%GEN_DIR%\\include" +ffn -width(0) -hF1 -"format=%%(%f%)   %(%l%) %(%t%) %(%n%): %%m" -os("reports\\pclint_report.txt") "src\\*.c" "src\\*.cpp"'
    - echo PC-Lint analysis complete.

static:qac:
  extends: .analysis_base
  script:
    - echo Running QA-C / QA-C++ MISRA analysis...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports" mkdir "reports"
    - call "%QAC_HOME%\\bin\\qacli.exe" analyze --project "config\\qac\\%PROJECT_NAME%.prj" --output-format html --output "reports\\qac_report.html"
    - call "%QAC_HOME%\\bin\\qacli.exe" report --project "config\\qac\\%PROJECT_NAME%.prj" --compliance MISRA-C:2012 --output "reports\\misra_compliance.html"
    - echo QAC MISRA analysis complete.

static:cppcheck:
  extends: .analysis_base
  script:
    - echo Running Cppcheck on C/C++ sources...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports" mkdir "reports"
    - cppcheck --enable=all --std=c11 --suppress=missingInclude -I "%GEN_DIR%\\include" --xml "src\\" 2> "reports\\cppcheck_report.xml"
    - echo Cppcheck analysis complete.

# ============================================================================
# STAGE 8: Unit Tests (parallel per module)
# ============================================================================
test:bsw:
  extends: .test_module
  parallel:
    matrix:
      - MODULE_NAME: [Os, Com, Dcm, Dem, Fee, Nvm, PduR, CanIf]
  needs: ["integrate:link"]

test:swc:
  extends: .test_module
  parallel:
    matrix:
      - MODULE_NAME: [SwcSensor, SwcActuator, SwcDiag, SwcComm, SwcGateway]
  needs: ["integrate:link"]
  script:
    - echo Running C++ unit tests for SWC %MODULE_NAME%...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports\\junit" mkdir "reports\\junit"
    - call "%BUILD_DIR%\\test_%MODULE_NAME%.exe" --gtest_output=xml:"%CI_PROJECT_DIR%\\reports\\junit\\%MODULE_NAME%.xml"
  coverage: '/lines[.]+:\\s+(\\d+\\.?\\d*)%/'

test:integration:
  extends: .autosar_base
  stage: unit-test
  needs: ["integrate:link"]
  timeout: 60 minutes
  script:
    - echo Running integration tests (HIL simulation)...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports\\integration" mkdir "reports\\integration"
    - call "%VECTORCAST_HOME%\\bin\\clicast.exe" -e "tests\\integration\\%PROJECT_NAME%_integration.vcm" -lc
    - copy /Y "%BUILD_DIR%\\test_results\\integration_results.xml" "%CI_PROJECT_DIR%\\reports\\integration\\"
  artifacts:
    reports:
      junit: reports/integration/*.xml
    paths:
      - reports/
    expire_in: 30 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'

# ============================================================================
# STAGE 9: Dynamic Analysis
# ============================================================================
dynamic:drmemory:
  extends: .autosar_base
  stage: dynamic
  needs: ["integrate:link"]
  timeout: 90 minutes
  allow_failure: true
  script:
    - echo Running Dr. Memory on test binaries (Windows)...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports\\drmemory" mkdir "reports\\drmemory"
    - |
      for %%t in (test_Os test_Com test_SwcSensor test_SwcActuator) do (
        echo === Dr. Memory: %%t ===
        call "%DRMEMORY_HOME%\\bin\\drmemory.exe" -logdir "reports\\drmemory" -batch -brief -- "%BUILD_DIR%\\%%t.exe"
      )
    - echo Dr. Memory analysis complete. Check reports\\drmemory\\ for results.
  artifacts:
    paths:
      - reports/drmemory/
    expire_in: 30 days

dynamic:valgrind:
  extends: .autosar_base
  stage: dynamic
  needs: ["integrate:link"]
  timeout: 90 minutes
  tags:
    - linux
    - autosar
  allow_failure: true
  script:
    - echo Running Valgrind on x86 simulation binaries (Linux cross-check)...
    - mkdir -p reports/valgrind
    - for test_bin in test_Os test_Com test_SwcSensor test_SwcActuator; do
        echo "=== Valgrind $test_bin ==="
        valgrind --tool=memcheck --leak-check=full --xml=yes --xml-file="reports/valgrind/${{test_bin}}.xml" "./${{test_bin}}_x86" || true
      done
    - echo "Valgrind analysis complete."
  artifacts:
    paths:
      - reports/valgrind/
    expire_in: 30 days

dynamic:runtime-checks:
  extends: .autosar_base
  stage: dynamic
  needs: ["integrate:link"]
  timeout: 60 minutes
  allow_failure: true
  script:
    - echo Running runtime boundary and stack overflow checks...
    - cd /d "%BUILD_DIR%"
    - if not exist "reports\\runtime" mkdir "reports\\runtime"
    - call "%HIGHTEC_HOME%\\bin\\tricore-gcc.exe" -fsanitize=address,undefined -g -O1 -o "%BUILD_DIR%\\%PROJECT_NAME%_asan.elf" @obj_list.txt -T "config\\linker\\%PROJECT_NAME%.ld"
    - set ASAN_OPTIONS=detect_leaks=1:halt_on_error=0:log_path=reports\\runtime\\asan
    - call "%BUILD_DIR%\\%PROJECT_NAME%_asan.elf" --self-test
    - echo Runtime check complete.
  artifacts:
    paths:
      - reports/runtime/
    expire_in: 14 days

# ============================================================================
# STAGE 10: Package & Deploy
# ============================================================================
package:release:
  extends: .autosar_base
  stage: package
  needs: ["integrate:link", "static:pclint", "static:qac", "test:bsw", "test:swc"]
  timeout: 15 minutes
  interruptible: false
  script:
    - echo Packaging release for %PROJECT_NAME% v%CI_COMMIT_TAG%...
    - cd /d "%BUILD_DIR%"
    - if not exist "%RELEASE_DIR%\\%CI_COMMIT_TAG%" mkdir "%RELEASE_DIR%\\%CI_COMMIT_TAG%"
    - copy /Y "%BUILD_DIR%\\%PROJECT_NAME%.elf" "%RELEASE_DIR%\\%CI_COMMIT_TAG%\\"
    - copy /Y "%BUILD_DIR%\\%PROJECT_NAME%.s19" "%RELEASE_DIR%\\%CI_COMMIT_TAG%\\"
    - copy /Y "%BUILD_DIR%\\%PROJECT_NAME%.map" "%RELEASE_DIR%\\%CI_COMMIT_TAG%\\"
    - copy /Y "%BUILD_DIR%\\%PROJECT_NAME%.sha256" "%RELEASE_DIR%\\%CI_COMMIT_TAG%\\"
    - echo Release package at %RELEASE_DIR%\\%CI_COMMIT_TAG%
    - dir "%RELEASE_DIR%\\%CI_COMMIT_TAG%\\"
  artifacts:
    paths:
      - '%RELEASE_DIR%\\'
    expire_in: 365 days
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'

package:archive:
  extends: .autosar_base
  stage: package
  needs: ["integrate:link"]
  script:
    - echo Archiving build artifacts...
    - cd /d "%BUILD_DIR%"
    - 7z a -tzip "%BUILD_DIR%\\%PROJECT_NAME%_%CI_COMMIT_SHA%.zip" "%BUILD_DIR%\\%PROJECT_NAME%.elf" "%BUILD_DIR%\\%PROJECT_NAME%.s19" "%BUILD_DIR%\\%PROJECT_NAME%.map" "reports\\"
    - 'echo Archive created: %PROJECT_NAME%_%CI_COMMIT_SHA%.zip'
  artifacts:
    paths:
      - '%BUILD_DIR%\\*.zip'
    expire_in: 90 days
  rules:
    - if: '$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH'

deploy:flash:
  extends: .autosar_base
  stage: package
  needs: ["package:release"]
  when: manual
  environment:
    name: ecu-bench
    url: https://ecu-bench.internal.example.com
  resource_group: ecu-flash
  script:
    - echo Flashing ECU on test bench (manual trigger)...
    - call "%TOOLCHAIN_ROOT%\\Lauterbach\\t32marm.exe" -c config\\trace32\\flash_%PROJECT_NAME%.cmm
    - echo ECU flash complete.
  rules:
    - if: '$CI_COMMIT_TAG =~ /^v\\d+/'
"""


# Map language → CI generator
CI_GENERATORS: dict[str, callable] = {
    "python":  ci_linux_python,
    "go":      ci_linux_go,
    "node":    ci_linux_node,
    "java":    ci_linux_java,
    "csharp":  ci_windows_csharp,
    "pwsh":    ci_windows_pwsh,
    "docker":  ci_linux_docker,
    "hcl":     ci_linux_hcl,
    "yaml":    ci_linux_yaml,
    "scala":   ci_linux_scala,
    "sql":     ci_linux_sql,
    "bash":    ci_linux_bash,
    "autosar": ci_windows_autosar,
}


# --------------------------------------------------------------------------- #
# Source file templates (so projects aren't empty)
# --------------------------------------------------------------------------- #

SOURCE_FILES: dict[str, dict[str, str]] = {
    "python": {
        "src/main.py": '"""Main module."""\n\nimport logging\n\nlogger = logging.getLogger(__name__)\n\ndef main():\n    logger.info("Starting service…")\n\nif __name__ == "__main__":\n    main()\n',
        "requirements.txt": "flask>=3.0\nrequests>=2.31\npydantic>=2.5\nuvicorn>=0.24\n",
        "Dockerfile": "FROM python:3.11-slim\nWORKDIR /app\nCOPY requirements.txt .\nRUN pip install --no-cache-dir -r requirements.txt\nCOPY src/ src/\nCMD [\"python\", \"-m\", \"src.main\"]\n",
    },
    "go": {
        "cmd/main.go": 'package main\n\nimport "fmt"\n\nvar version = "dev"\n\nfunc main() {\n\tfmt.Printf("version=%s\\n", version)\n}\n',
        "go.mod": "module example.com/{proj}\n\ngo 1.21\n",
        "Dockerfile": "FROM golang:1.21-alpine AS build\nWORKDIR /app\nCOPY . .\nRUN CGO_ENABLED=0 go build -o /bin/app ./cmd/\n\nFROM alpine:3.18\nCOPY --from=build /bin/app /app\nENTRYPOINT [\"/app\"]\n",
    },
    "node": {
        "src/index.ts": 'console.log("Hello from {proj}");\n\nexport function greet(name: string): string {\n  return `Hello, ${name}!`;\n}\n',
        "package.json": '{\n  "name": "{proj}",\n  "version": "1.0.0",\n  "scripts": {\n    "build": "tsc",\n    "test": "jest",\n    "lint": "eslint src/"\n  }\n}\n',
        "tsconfig.json": '{\n  "compilerOptions": {\n    "target": "ES2022",\n    "module": "commonjs",\n    "outDir": "dist",\n    "strict": true\n  },\n  "include": ["src"]\n}\n',
    },
    "java": {
        "src/main/java/App.java": 'public class App {\n    public static void main(String[] args) {\n        System.out.println("Hello from {proj}");\n    }\n}\n',
        "pom.xml": '<project>\n  <modelVersion>4.0.0</modelVersion>\n  <groupId>com.example</groupId>\n  <artifactId>{proj}</artifactId>\n  <version>1.0.0</version>\n</project>\n',
    },
    "csharp": {
        "Program.cs": 'using System;\n\nnamespace {proj_safe}\n{\n    class Program\n    {\n        static void Main(string[] args)\n        {\n            Console.WriteLine("Hello from {proj}");\n        }\n    }\n}\n',
        "{proj}.csproj": '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n    <OutputType>Exe</OutputType>\n    <TargetFramework>net8.0</TargetFramework>\n  </PropertyGroup>\n</Project>\n',
    },
    "pwsh": {
        "src/{proj}.psm1": 'function Invoke-{proj_safe} {\n    [CmdletBinding()]\n    param([string]$Name = "World")\n    Write-Host "Hello from {proj}, $Name!"\n}\n\nExport-ModuleMember -Function Invoke-{proj_safe}\n',
        "tests/{proj}.Tests.ps1": "Describe '{proj}' {\n    It 'Should say hello' {\n        # placeholder test\n        $true | Should -Be $true\n    }\n}\n",
    },
    "docker": {
        "Dockerfile": "FROM alpine:3.18\nLABEL maintainer=\"devops@example.com\"\nRUN apk add --no-cache curl jq bash\nCOPY entrypoint.sh /entrypoint.sh\nRUN chmod +x /entrypoint.sh\nENTRYPOINT [\"/entrypoint.sh\"]\n",
        "entrypoint.sh": '#!/bin/bash\nset -euo pipefail\necho "Container started at $(date)"\nexec "$@"\n',
    },
    "hcl": {
        "main.tf": 'terraform {\n  required_version = ">= 1.5"\n  backend "s3" {}\n}\n\nvariable "environment" {\n  type    = string\n  default = "dev"\n}\n\nresource "null_resource" "example" {\n  triggers = {\n    always_run = timestamp()\n  }\n}\n',
        "variables.tf": 'variable "region" {\n  type    = string\n  default = "us-east-1"\n}\n\nvariable "instance_type" {\n  type    = string\n  default = "t3.micro"\n}\n',
    },
    "yaml": {
        "k8s/deployment.yaml": 'apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: {proj}\nspec:\n  replicas: 2\n  selector:\n    matchLabels:\n      app: {proj}\n  template:\n    metadata:\n      labels:\n        app: {proj}\n    spec:\n      containers:\n        - name: {proj}\n          image: registry.example.com/{proj}:latest\n          ports:\n            - containerPort: 8080\n',
        "k8s/service.yaml": 'apiVersion: v1\nkind: Service\nmetadata:\n  name: {proj}\nspec:\n  selector:\n    app: {proj}\n  ports:\n    - port: 80\n      targetPort: 8080\n',
    },
    "scala": {
        "build.sbt": 'name := "{proj}"\nversion := "0.1.0"\nscalaVersion := "3.3.1"\n\nlibraryDependencies ++= Seq(\n  "org.apache.spark" %% "spark-core" % "3.5.0" % "provided",\n  "org.scalatest" %% "scalatest" % "3.2.17" % Test\n)\n',
        "src/main/scala/Main.scala": 'object Main extends App {\n  println(s"Starting {proj}...")\n}\n',
    },
    "sql": {
        "models/example.sql": "-- {proj} model\nSELECT\n    id,\n    created_at,\n    updated_at\nFROM {{ source('raw', 'events') }}\nWHERE created_at >= CURRENT_DATE - INTERVAL '30 days'\n",
        "dbt_project.yml": "name: {proj}\nversion: '1.0.0'\nprofile: default\nmodel-paths: ['models']\ntest-paths: ['tests']\n",
    },
    "bash": {
        "scripts/deploy.sh": '#!/bin/bash\nset -euo pipefail\n\nAPP_NAME="{proj}"\nENV="${1:-staging}"\n\necho "Deploying $APP_NAME to $ENV..."\necho "Done."\n',
        "tests/test_deploy.bats": "#!/usr/bin/env bats\n\n@test 'deploy script exists' {\n  [ -f scripts/deploy.sh ]\n}\n\n@test 'deploy script is executable' {\n  [ -x scripts/deploy.sh ]\n}\n",
    },
    "autosar": {
        "src/bsw/Os/src/Os.c": '/* AUTOSAR OS BSW Module */\n#include "Os.h"\n#include "Os_Cfg.h"\n\nvoid Os_Init(const Os_ConfigType *ConfigPtr) {\n    /* Initialize OS */\n}\n\nvoid Os_Start(void) {\n    /* Start scheduler */\n}\n',
        "src/bsw/Os/include/Os.h": '#ifndef OS_H\n#define OS_H\n\n#include "Std_Types.h"\n\ntypedef struct { uint8 dummy; } Os_ConfigType;\nvoid Os_Init(const Os_ConfigType *ConfigPtr);\nvoid Os_Start(void);\n\n#endif /* OS_H */\n',
        "src/swc/SwcSensor/src/SwcSensor.cpp": '/* AUTOSAR SWC — Sensor Acquisition */\n#include "SwcSensor.h"\n#include "Rte_SwcSensor.h"\n\nvoid SwcSensor_MainFunction(void) {\n    Std_ReturnType ret;\n    float32 value = 0.0f;\n    ret = Rte_Read_SensorPort_Value(&value);\n    if (ret == E_OK) { Rte_Write_ProcessedPort_Value(value * 1.0f); }\n}\n',
        "src/swc/SwcSensor/include/SwcSensor.h": '#ifndef SWC_SENSOR_H\n#define SWC_SENSOR_H\n\n#include "Std_Types.h"\nvoid SwcSensor_MainFunction(void);\n\n#endif\n',
        "src/mcal/src/Mcal_Adc.c": '/* MCAL ADC Driver */\n#include "Adc.h"\n\nvoid Adc_Init(const Adc_ConfigType *ConfigPtr) {\n    /* HW-specific init */\n}\n\nStd_ReturnType Adc_ReadGroup(Adc_GroupType Group, Adc_ValueGroupType *DataBufferPtr) {\n    return E_OK;\n}\n',
        "config/arxml/SwcSensor.arxml": '<?xml version="1.0" encoding="UTF-8"?>\\n<AUTOSAR xmlns="http://autosar.org/schema/r4.0">\\n  <AR-PACKAGES>\\n    <AR-PACKAGE><SHORT-NAME>SwcSensor</SHORT-NAME></AR-PACKAGE>\\n  </AR-PACKAGES>\\n</AUTOSAR>\\n',
        "config/linker/{proj}.ld": '/* Linker script for TriCore TC397 */\\nMEMORY {\\n  PFLASH (rx) : ORIGIN = 0x80000000, LENGTH = 4M\\n  DSRAM (rw)  : ORIGIN = 0x70000000, LENGTH = 256K\\n}\\nSECTIONS {\\n  .text : { *(.text*) } > PFLASH\\n  .data : { *(.data*) } > DSRAM\\n  .bss  : { *(.bss*)  } > DSRAM\\n}\\n',
        "README.md": '# {proj}\\n\\nClassic AUTOSAR C++ ECU project.\\n\\n## Toolchain\\n- HighTec TriCore v4.9\\n- Vector DaVinci Developer/Configurator\\n- Psite ARXML consistency checker\\n\\n## Build\\n```\\nD:\\\\build\\\\{proj}\\n```\\n',
    },
}


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #

def log(msg: str):
    print(f"[bootstrap] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# API helpers
# --------------------------------------------------------------------------- #

def api_post(endpoint: str, **kwargs):
    resp = session.post(f"{API}{endpoint}", **kwargs)
    if resp.status_code == 409 or (resp.status_code == 400 and "already" in resp.text.lower()):
        return resp
    resp.raise_for_status()
    return resp


def api_get(endpoint: str, **kwargs):
    resp = session.get(f"{API}{endpoint}", **kwargs)
    resp.raise_for_status()
    return resp


def create_group(name: str, path: str, parent_id=None) -> int:
    payload = {"name": name, "path": path, "visibility": "internal"}
    if parent_id:
        payload["parent_id"] = parent_id
    resp = api_post("/groups", json=payload)
    if resp.status_code in (200, 201):
        gid = resp.json()["id"]
        log(f"  Group created: {path} (id={gid})")
        return gid
    groups = api_get("/groups", params={"search": path}).json()
    for g in groups:
        if g["path"] == path and (parent_id is None or g.get("parent_id") == parent_id):
            log(f"  Group exists:  {path} (id={g['id']})")
            return g["id"]
    raise RuntimeError(f"Cannot find or create group {path}")


def create_project(name: str, namespace_id: int) -> dict:
    resp = api_post("/projects", json={
        "name": name,
        "namespace_id": namespace_id,
        "visibility": "internal",
        "initialize_with_readme": True,
    })
    if resp.status_code in (200, 201):
        p = resp.json()
        log(f"    Project: {p['path_with_namespace']} (id={p['id']})")
        return p
    projects = api_get("/projects", params={"search": name}).json()
    for p in projects:
        if p["name"] == name and p.get("namespace", {}).get("id") == namespace_id:
            log(f"    Project exists: {p['path_with_namespace']} (id={p['id']})")
            return p
    raise RuntimeError(f"Cannot find or create project {name}")


def commit_file(project_id: int, file_path: str, content: str,
                branch: str = "main", message=None):
    msg = message or f"Add {file_path}"
    encoded = requests.utils.quote(file_path, safe='')
    resp = session.post(
        f"{API}/projects/{project_id}/repository/files/{encoded}",
        json={"branch": branch, "content": content, "commit_message": msg},
    )
    if resp.status_code == 400 and "already exists" in resp.text.lower():
        resp = session.put(
            f"{API}/projects/{project_id}/repository/files/{encoded}",
            json={"branch": branch, "content": content, "commit_message": msg},
        )
    return resp


def create_branch(project_id: int, branch: str, ref: str = "main"):
    api_post(f"/projects/{project_id}/repository/branches",
             json={"branch": branch, "ref": ref})


def create_issue(project_id: int, title: str, description: str = "",
                 state_event=None):
    resp = api_post(f"/projects/{project_id}/issues",
                    json={"title": title, "description": description})
    if resp.status_code not in (200, 201):
        return None
    iid = resp.json()["iid"]
    if state_event == "close":
        session.put(f"{API}/projects/{project_id}/issues/{iid}",
                    json={"state_event": "close"})
    return iid


def create_merge_request(project_id: int, source: str, target: str, title: str):
    commit_file(project_id, f"docs/{source.replace('/', '-')}.md",
                f"# Feature\n\nNotes for branch `{source}`.\n",
                branch=source, message=f"Add docs for {source}")
    resp = api_post(f"/projects/{project_id}/merge_requests", json={
        "source_branch": source, "target_branch": target, "title": title,
    })
    if resp.status_code in (200, 201):
        return resp.json()["iid"]
    return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main():
    log(f"GitLab URL: {GITLAB_URL}")
    log(f"Token:      {GITLAB_TOKEN[:8]}…")

    whoami = api_get("/user").json()
    log(f"Authenticated as: {whoami.get('username')} (id={whoami.get('id')})")

    total_groups = 0
    total_subgroups = 0
    total_projects = 0

    for root_path, root_name in ROOT_GROUPS:
        log(f"\n{'='*60}")
        log(f"Root group: {root_name} ({root_path})")
        log(f"{'='*60}")
        root_gid = create_group(root_name, root_path)
        total_groups += 1

        for sg_name in SUB_GROUPS:
            sg_gid = create_group(sg_name.capitalize(), sg_name, parent_id=root_gid)
            total_subgroups += 1

            templates = PROJECT_TEMPLATES[sg_name]
            log(f"  Sub-group: {root_path}/{sg_name} → {len(templates)} projects")

            for tmpl in templates:
                proj_name = tmpl["name"]
                lang = tmpl["lang"]
                proj_os = tmpl["os"]
                desc = tmpl["desc"]

                p = create_project(proj_name, sg_gid)
                pid = p["id"]
                total_projects += 1

                # --- CI config ---
                ci_gen = CI_GENERATORS.get(lang, ci_linux_bash)
                ci_content = ci_gen(proj_name)
                commit_file(pid, ".gitlab-ci.yml", ci_content,
                            message=f"Add complex .gitlab-ci.yml ({lang}/{proj_os})")

                # --- Source files ---
                proj_safe = proj_name.replace("-", "_").replace(".", "_")
                src_map = SOURCE_FILES.get(lang, {})
                for fpath_tmpl, content_tmpl in src_map.items():
                    fpath = fpath_tmpl.replace("{proj}", proj_name).replace("{proj_safe}", proj_safe)
                    content = content_tmpl.replace("{proj}", proj_name).replace("{proj_safe}", proj_safe)
                    commit_file(pid, fpath, content, message=f"Add {fpath}")

                # --- Branches ---
                for i in range(1, 4):
                    create_branch(pid, f"feature/issue-{i}", ref="main")

                # --- Issues ---
                create_issue(pid, f"[{proj_name}] Set up CI pipeline",
                             f"Configure {lang} build/test/deploy for {proj_os}.", state_event="close")
                create_issue(pid, f"[{proj_name}] Add monitoring & alerting",
                             f"Integrate observability stack into {proj_name}.")

                # --- Merge request ---
                create_merge_request(pid, "feature/issue-1", "main",
                                     f"feat: implement issue-1 for {proj_name}")

    log(f"\n{'='*60}")
    log(f"BOOTSTRAP COMPLETE")
    log(f"{'='*60}")
    log(f"  Root groups:  {total_groups}")
    log(f"  Sub-groups:   {total_subgroups}")
    log(f"  Projects:     {total_projects}")
    log(f"  Per project:  complex .gitlab-ci.yml, 3 branches, 2 issues, 1 MR")
    windows_count = sum(
        1 for sg_templates in PROJECT_TEMPLATES.values()
        for t in sg_templates if t["os"] == "windows"
    )
    log(f"  Windows CI:   {windows_count} projects (pwsh/dotnet)")
    log(f"  Linux CI:     {total_projects - windows_count} projects (bash)")


if __name__ == "__main__":
    main()
