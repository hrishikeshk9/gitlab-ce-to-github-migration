# GitLab CE → GitHub Enterprise Migration Framework

## Overview

Automated, phased migration of **100+ repositories** from a self-hosted **GitLab CE 14.0.12** instance to **GitHub** (Organization or personal account) — including code, branches, tags, merge requests, issues, CI/CD pipelines, users, and permissions.

The system ships as a Docker Compose stack with a **web-based UI** for triggering, monitoring, reviewing, and managing migrations.

## Architecture

```
┌──────────────────────────────────────────────────────────────────────────────┐
│  Browser  →  http://localhost:9090                                           │
│  ┌──────────────┐  ┌──────────────────┐  ┌───────────────────────────┐      │
│  │  Landing Page │  │   Migrate Form   │  │   Dashboard (real-time)   │      │
│  │  index.html   │  │  migrate.html    │  │   dashboard.html          │      │
│  └──────────────┘  └────────┬─────────┘  └──────────┬────────────────┘      │
│                              │ POST /api/migrate      │ GET /api/migrations   │
│                              │                        │ SSE /api/events       │
│                              ▼                        ▼                       │
│  ┌───────────────────────────────────────────────────────────────────┐       │
│  │               Migration API  (port 5555)                          │       │
│  │   Orchestrator  →  Discovery → Users → Repos → CICD → Validation │       │
│  │                          → Review Gate (pause) → Resume           │       │
│  └───────────────────────────────────────────────────────────────────┘       │
│                      │                          │                            │
│              ┌───────▼───────┐          ┌───────▼───────┐                    │
│              │  GitLab CE    │          │   GitHub API   │                    │
│              │  :8929        │          │   github.com   │                    │
│              └───────────────┘          └────────────────┘                    │
└──────────────────────────────────────────────────────────────────────────────┘
```

### Migration Stages

| # | Stage | Description |
|---|-------|-------------|
| 1 | **Discovery** | Enumerates groups, projects, members, CI/CD variables, `.gitlab-ci.yml`, LFS usage. Outputs `audit_report.json` + `.md`. |
| 2 | **Users / Teams** | Maps GitLab groups → GitHub Teams, users → handles, roles → permissions. Creates teams and sets membership. |
| 3 | **Repo Migration** | Bare-clone + `push --mirror` with LFS support. Creates GitHub repos automatically. Migrates MRs → PRs, Issues, labels, milestones. Parallel (4 workers), idempotent. |
| 4 | **CI/CD Conversion** | Parses `.gitlab-ci.yml` (nested includes) → GitHub Actions workflows. Maps stages, images, services, cache, artifacts, variables. Preserves original as `.gitlab-ci.yml.bak`. |
| 5 | **Validation** | Compares commit SHAs, branch/tag counts, issue/MR counts. Lints generated workflows. Produces final report. |
| 6 | **Review Gate** | Generates a detailed CSV (17 columns) with per-repo status. **Pauses migration** for human review. Reviewer downloads CSV, edits it, optionally uploads the reviewed version, then clicks Resume. |

## Quick Start

### Prerequisites

- Docker & Docker Compose
- GitLab CE personal access token (scopes: `api`, `read_repository`)
- GitHub PAT (scopes: `repo`, `admin:org`, `workflow`)

### 1. Start the stack

```bash
docker compose -f gitlab-ce-traefik-docker-compose.yaml up -d
```

This starts:

| Service | URL | Purpose |
|---------|-----|---------|
| **GitLab CE** | `http://localhost:8929` | Source GitLab instance |
| **Migration API** | `http://localhost:5555` | REST API + orchestrator |
| **Landing / UI** | `http://localhost:9090` | Web UI (landing, migrate form, dashboard) |

Wait ~3 minutes for GitLab to initialize. Default credentials: `root` / `password123`.

### 2. Trigger a migration via the UI

1. Open **http://localhost:9090** → click **Start Migration**
2. Fill in the form:
   - **GitLab URL**: `http://localhost:8929` (or your GitLab instance)
   - **GitLab Token**: your PAT
   - **GitLab Group**: the top-level group to migrate (e.g. `org-alpha`)
   - **GitHub Org/User**: target GitHub org or username
   - **GitHub Token**: your GitHub PAT
   - **Destination Type**: `org` or `personal`
   - **Dry Run**: toggle on/off (on = no writes to GitHub)
   - **Stages**: select which stages to run
3. Click **Start Migration**

### 3. Monitor in the Dashboard

Open **http://localhost:9090/dashboard.html** — see all migrations with:
- Real-time progress via Server-Sent Events (SSE)
- Per-stage swimlane visualization
- Live log streaming
- Error details
- Action buttons (Stop, Download CSV, Upload CSV, Resume)

### 4. Review Gate workflow

When a migration reaches the **review_gate** stage, it **pauses**:

1. **Download** the review CSV from the dashboard (📥 button)
2. **Open** in Excel / Google Sheets
3. **Review each row** — key columns:
   - `repo_migration_status` — change from `pending_review` to `approved` / `rejected` / `needs_attention`
   - `repo_migration_comment` — add reviewer notes
   - `repo_migration_action_todos` — list follow-up actions
   - `is_cicd_migrated` / `is_cicd_dry_run_validated` — CI/CD conversion results
   - `are_users_mapped` / `are_all_branches_migrated` — data quality flags
4. **Upload** the edited CSV back via the dashboard (📤 button) — stored as `migration_review_updated.csv` alongside the original
5. Click **▶ Resume** to finalize the migration

### 5. Stop a migration

Running or paused (`awaiting_review`) migrations can be stopped:
- Click the **■ Stop** button in the dashboard
- Or `POST /api/migrations/{id}/stop`

The migration will be marked as `cancelled` immediately.

### 6. Alternative: CLI usage

```bash
pip install poetry && poetry install

# All stages (dry-run)
python -m migration_framework.cli --config config.yaml --dry-run

# Single stage
python -m migration_framework.cli --config config.yaml --stage discovery

# All stages for real
python -m migration_framework.cli --config config.yaml
```

### 7. Alternative: Docker script

```bash
./run_migration.sh config.yaml output --dry-run
./run_migration.sh config.yaml output
```

### 8. Standalone bash mirror (no Python needed)

```bash
./scripts/mirror_repos.sh http://localhost:8929 glpat-xxx my-org ghp_xxx my-group 4
```

### 9. Run tests

```bash
python3 -m pytest tests/ -v
# Currently: 114 tests passing
```

## API Reference

### Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Health check |
| `GET` | `/api/migrations` | List all migrations |
| `GET` | `/api/migrations/{id}` | Get migration details |
| `GET` | `/api/migrations/{id}/events` | SSE stream for a specific migration |
| `GET` | `/api/migrations/{id}/review-csv` | Download the review CSV |
| `GET` | `/api/events` | Global SSE event stream |
| `POST` | `/api/migrate` | Start a new migration |
| `POST` | `/api/rollback` | Rollback a completed migration |
| `POST` | `/api/migrations/{id}/resume` | Resume a paused migration |
| `POST` | `/api/migrations/{id}/stop` | Stop a running/paused migration |
| `POST` | `/api/migrations/{id}/upload-csv` | Upload edited review CSV |
| `DELETE` | `/api/migrations/{id}` | Delete migration from history |

### Request: Start Migration

```bash
curl -X POST http://localhost:5555/api/migrate \
  -H 'Content-Type: application/json' \
  -d '{
    "gitlab_url": "http://localhost:8929",
    "gitlab_token": "glpat-xxx",
    "gitlab_group": "org-alpha",
    "github_org": "my-org",
    "github_token": "ghp_xxx",
    "github_dest_type": "org",
    "dry_run": false,
    "stages": ["discovery", "repos", "cicd", "validation"]
  }'
```

### Request: Upload Reviewed CSV

```bash
curl -X POST http://localhost:5555/api/migrations/{id}/upload-csv \
  -H 'Content-Type: text/csv' \
  --data-binary @migration_review_updated.csv
```

## Output Files

All output is persisted in `./migration-data/` (Docker volume mounted to `/data` in the container):

| File | Stage | Description |
|------|-------|-------------|
| `migration_history.json` | All | Persistent record of all migrations (survives container restarts) |
| `output/{id}/audit_report.json` / `.md` | Discovery | Full inventory of groups, projects, members, CI/CD |
| `output/{id}/identity_mapping.json` | Users | Team & user mapping applied |
| `output/{id}/migration_state.json` | Repos | Idempotent state tracker for repo mirrors |
| `output/{id}/workflows/{repo}/.github/workflows/ci.yml` | CI/CD | Generated GitHub Actions workflows |
| `output/{id}/workflows/{repo}/secrets_manifest.json` | CI/CD | CI variables to migrate as GitHub Secrets |
| `output/{id}/cicd_conversion_report.json` / `.md` | CI/CD | Conversion status per repo |
| `output/{id}/validation_report.json` / `.md` | Validation | Branch/tag/SHA/issue/MR comparison |
| `output/{id}/migration_review.csv` | Review Gate | Generated CSV for human review (17 columns) |
| `output/{id}/migration_review_updated.csv` | Review Gate | Uploaded edited CSV from reviewer |

## Review CSV Columns

| Column | Description |
|--------|-------------|
| `gitlab_repo` | GitLab project name |
| `gitlab_repo_path` | Full path (e.g. `org-alpha/backend/api-gateway`) |
| `group_id` | GitLab namespace ID |
| `group_name` | GitLab group name |
| `github_repo` | Target GitHub repo name (flattened: `org-alpha-backend-api-gateway`) |
| `github_org` | Target GitHub org/user |
| `github_repo_path` | Full GitHub path (`org/repo`) |
| `is_cicd_migrated` | Whether CI/CD was converted |
| `is_cicd_dry_run_validated` | Whether CI/CD validation passed |
| `gitlab_users_access_json_str` | JSON array of users with access levels |
| `are_users_mapped` | Whether all GitLab users have GitHub mappings |
| `are_all_branches_migrated` | Whether branch counts match |
| `LFS_count` | Number of LFS objects |
| `ineligible_file_paths_str` | Files requiring special handling |
| `repo_migration_status` | `pending_review` / `approved` / `rejected` / `needs_attention` |
| `repo_migration_comment` | Reviewer notes |
| `repo_migration_action_todos` | Follow-up action items |

## CI/CD Conversion Reference

| GitLab CI | GitHub Actions |
|-----------|---------------|
| `stages:` | `jobs:` with `needs:` |
| `image:` | `container:` or `runs-on:` |
| `services:` | `services:` (service containers) |
| `cache:` | `actions/cache@v4` |
| `artifacts:` | `actions/upload-artifact@v4` |
| `include:` | Reusable workflows / composite actions |
| `rules:` / `only:` / `except:` | `on:` triggers + `if:` conditions |
| `before_script:` / `after_script:` | Pre/post steps |
| `$CI_COMMIT_SHA` | `${{ github.sha }}` |
| `$CI_COMMIT_BRANCH` | `${{ github.ref_name }}` |
| CI variables (masked) | GitHub Secrets |
| CI variables (plain) | GitHub Variables |

## Docker Compose Services

```yaml
services:
  gitlab-ce:       # GitLab CE 14.0.12 — ports 8929 (HTTP), 2222 (SSH)
  init-gitlab:     # One-shot bootstrap (creates groups, projects, PAT)
  landing:         # Nginx serving the UI — port 9090
  migration-api:   # Python API server — port 5555, network_mode: host
```

The `migration-api` container uses `network_mode: host` so it can directly reach GitLab at `localhost:8929`. Migration data is persisted via a Docker volume (`./migration-data:/data`).

## Configuration Reference

See [migration_framework/sample_config.yaml](migration_framework/sample_config.yaml) for all options.

## Key Design Decisions

- **Dry-run mode** is on by default — no writes to GitHub until toggled off
- **Idempotent**: re-running skips already-migrated repos (tracked in `migration_state.json`)
- **Persistent state**: migration history + output survives container restarts (`./migration-data/`)
- **Rate-limit resilient**: GitHub repo creation retries with exponential backoff on 403/429
- **Per-repo error isolation**: one repo failure doesn't crash the batch — failed repos are logged and skipped
- **Token redaction**: git commands log redacted URLs (no tokens in logs or error messages)
- **Real-time streaming**: SSE pushes stage transitions, log lines, and errors to the dashboard instantly
- **Human review gate**: CSV-based pause/review/resume workflow before finalizing migration
