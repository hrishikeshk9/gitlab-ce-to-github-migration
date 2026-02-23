Requirements: GitLab CE 14.0.12 to GitHub Enterprise Migration
1. Project Overview
This document outlines the technical and operational requirements for migrating source code, metadata, and CI/CD pipelines from an on-premises GitLab Community Edition (v14.0.12) to GitHub Enterprise.
2. Infrastructure & Access Requirements
2.1 Source Environment (GitLab On-Prem)
Version: GitLab CE 14.0.12.
Network Connectivity: Ensure the migration workstation has bi-directional connectivity to the GitLab server. If GitHub Enterprise Cloud is the target, ensure outbound access to *.github.com.
API Access: A GitLab Personal Access Token (PAT) with read_api and read_repository scopes is required for all administrative users performing the migration.
2.2 Target Environment (GitHub Enterprise)
Organization Readiness: Target GitHub Organizations must be created and licensed before migration begins.
Authentication: A GitHub Personal Access Token (classic) with repo, workflow, and admin:org scopes is required.
Identity Provider (IdP): SAML or SCIM must be configured to map GitLab users to GitHub accounts to maintain commit attribution.
3. Tooling Requirements
3.1 GitHub Actions Importer
Used to automate the conversion of .gitlab-ci.yml files into GitHub Actions workflows.
Prerequisites:
Docker CLI installed and running on the migration workstation.
GitHub CLI (gh) installed.
GitHub Actions Importer extension installed via gh extension install github/gh-actions-importer.
3.2 Repository Migration Tools
Manual CLI (Mirroring): Use git clone --bare and git push --mirror for standard repository transfers to preserve all branches, tags, and history.
GitHub Enterprise Importer (GHEI): Recommended for large-scale migrations requiring higher fidelity (e.g., migrating issues and PRs).
4. Migration Scope & Data Requirements
4.1 Data to be Migrated
Source Code: All branches, tags, and full commit history.
Git LFS: Audit and migrate large files using Git LFS to avoid GitHub's 100MB file limit.
Collaboration Metadata: Issues, Merge Requests (to be converted to Pull Requests), and Wikis (requires GHEI or specialized scripts).
4.2 CI/CD Pipeline Conversion
Mapping: GitLab "stages" must be mapped to GitHub Actions "jobs".
Secrets: GitLab CI/CD variables (project and group level) must be manually recreated in GitHub as Repository or Organization Secrets.
Runners: Evaluate if self-hosted GitHub Runners are required to match the capabilities of existing GitLab Runners (e.g., access to internal networks).
5. Implementation Phases (Execution Requirements)
Phase 1: Discovery & Inventory
Repository Audit: Generate a list of all repositories including size, contributor count, and last activity date.
Mapping Matrix: Create a CSV mapping GitLab users to their corresponding GitHub accounts.
Phase 2: Pre-Migration Prep
Dry Run: Perform a dry run migration for every repository to identify potential data loss or timeout issues.
Actions Audit: Use gh actions-importer audit to forecast the effort required to convert pipelines.
Phase 3: The Cutover
Code Freeze: Announce and enforce a read-only window on GitLab.
Final Sync: Perform the final git push --mirror to ensure the most recent commits are captured.
Metadata Transfer: Run migration scripts/tools for Issues and Pull Requests.
Phase 4: Validation & Post-Migration
Verification: Compare branch counts and commit SHAs between GitLab and GitHub.
Redirects: Provide developers with the Git Remote URL update commands.
Archival: Set GitLab repositories to "Archived" status once migration is confirmed successful.
6. Acceptance Criteria
100% of repository history (commits, branches, tags) is present in GitHub.
Critical CI/CD pipelines are converted and passing in GitHub Actions.
All mapped users have appropriate Permission Levels in the new organization.
Security secrets are successfully rotated or updated in GitHub.