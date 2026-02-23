# Requirements

## Epic: GitLab CE (14.0.12) → GitHub Enterprise Migration Framework

**Scope:** Migrate 100+ repositories (10+ major projects) from a self-hosted GitLab CE 14.0.12 instance to a single GitHub Organization, including code, branches, tags, MRs, issues, CI/CD, users, and permissions.

---

### Task 1: Local Dev Environment (Bootstrap GitLab CE)

- **1.1** Docker Compose setup for GitLab CE 14.0.12, Traefik reverse proxy, and init container
- **1.2** Configure GitLab CE (omnibus config, secrets, SSH keys, trusted certs)
- **1.3** Automate initial root password & personal access token provisioning
- **1.4** Bootstrap script: create demo group, 10 projects with branches and `.gitlab-ci.yml`
- **1.5** Verification script to validate bootstrap output

---

### Task 2: Phase 1 — Pre-Migration Audit & Discovery

- **2.1** Enumerate all groups, subgroups, and projects via GitLab v4 API (paginated)
- **2.2** List all group/project members with roles (Owner/Maintainer/Developer/Reporter/Guest)
- **2.3** Inventory CI/CD variables (group-level and project-level), protected branches, deploy keys
- **2.4** Detect `.gitlab-ci.yml` presence per project; parse `include:`, `image:`, `services:`, `cache:`, `artifacts:`
- **2.5** Detect Git LFS usage per repository
- **2.6** Export audit report as JSON + human-readable Markdown summary

---

### Task 3: Phase 2 — Infrastructure & Identity Mapping

- **3.1** Map GitLab groups/subgroups → GitHub Teams (with nested team hierarchy)
- **3.2** Map GitLab project visibility → GitHub repo visibility (private/internal/public)
- **3.3** Map GitLab user accounts → GitHub user handles (configurable YAML mapping)
- **3.4** Map GitLab roles → GitHub team roles (admin/maintain/write/triage/read)
- **3.5** Create GitHub Teams and set membership via GitHub API
- **3.6** Provision GitHub repository-level settings (branch protection, merge rules)

---

### Task 4: Phase 3 — Data Migration (Repositories, MRs, Issues)

- **4.1** Bash script: bare-clone each GitLab repo, push --mirror to GitHub (preserves all branches, tags, history)
- **4.2** Handle Git LFS objects: fetch LFS, re-push to GitHub LFS
- **4.3** Migrate open & closed Merge Requests → GitHub Pull Requests (title, description, comments, labels)
- **4.4** Migrate open & closed Issues → GitHub Issues (title, description, comments, labels, assignees)
- **4.5** Migrate labels and milestones
- **4.6** Parallel/batch execution with configurable concurrency for 100+ repos
- **4.7** Idempotent re-run support (skip already-migrated repos, resume on failure)

---

### Task 5: Phase 4 — CI/CD Conversion (High Priority)

- **5.1** Parse `.gitlab-ci.yml` (including nested `include:` local/remote/template) into an intermediate representation
- **5.2** Map GitLab `stages:` → GitHub Actions `jobs:` with `needs:` dependency graph
- **5.3** Convert `image:` → GitHub Actions container or `runs-on:` + Docker action
- **5.4** Convert `services:` (e.g., docker-in-docker, postgres, redis) → GitHub Actions service containers
- **5.5** Convert `cache:` and `artifacts:` → `actions/cache` and `actions/upload-artifact`/`download-artifact`
- **5.6** Migrate GitLab CI variables → GitHub Secrets (org/repo level) and Variables
- **5.7** Convert `include:` templates → GitHub composite actions or reusable workflows (`uses:`)
- **5.8** Convert `rules:`/`only:`/`except:` → GitHub Actions `on:` triggers and `if:` conditions
- **5.9** Convert `before_script:`/`after_script:` → `pre`/`post` steps
- **5.10** Generate `.github/workflows/*.yml` output files per project
- **5.11** Produce conversion report: fully-converted vs. needs-manual-review

---

### Task 6: Phase 5 — Validation & Cutover

- **6.1** Post-migration validation: compare repo commit SHAs, branch counts, tag counts between GitLab and GitHub
- **6.2** Validate issue/MR counts and content checksums
- **6.3** Validate GitHub Actions workflow syntax (`actionlint` or API)
- **6.4** Final delta-sync procedure: re-mirror repos pushed after initial migration
- **6.5** DNS/redirect cutover plan (update clone URLs, CI webhooks)
- **6.6** Generate final migration report (JSON + Markdown)

---

### Task 7: Testing

- **7.1** Unit tests for discovery, mapping, repo migration, CI/CD converter, and validation modules
- **7.2** Integration tests: run full pipeline against bootstrapped GitLab CE → GitHub (or mock)
- **7.3** End-to-end test on 2–3 pilot repositories before full migration

---

### Task 8: Documentation

- **8.1** README with architecture overview, setup, and usage instructions
- **8.2** Migration runbook: step-by-step operator guide
- **8.3** CI/CD conversion reference: GitLab ↔ GitHub Actions mapping table
- **8.4** Troubleshooting & FAQ

---

### Constraints & Notes

- GitLab version 14.0.12 — some v4 API endpoints may differ from latest; test all calls
- Pagination required for all list endpoints (100+ repos)
- GitHub API rate limits: use token rotation or throttling
- All scripts run inside Docker (no host dependencies beyond Docker)
- Dry-run mode must be supported for all destructive operations