#!/usr/bin/env bash
# =============================================================================
# mirror_repos.sh — Bare-clone all GitLab repos and push --mirror to GitHub
#
# Usage:
#   ./scripts/mirror_repos.sh <GITLAB_URL> <GITLAB_TOKEN> <GITHUB_ORG> <GITHUB_TOKEN> [GROUP] [CONCURRENCY]
#
# Example:
#   ./scripts/mirror_repos.sh http://gitlab.localhost glpat-xxxx my-org ghp_xxxx migration-demo-group 4
# =============================================================================
set -euo pipefail

GITLAB_URL="${1:?Usage: $0 <GITLAB_URL> <GITLAB_TOKEN> <GITHUB_ORG> <GITHUB_TOKEN> [GROUP] [CONCURRENCY]}"
GITLAB_TOKEN="${2:?Missing GITLAB_TOKEN}"
GITHUB_ORG="${3:?Missing GITHUB_ORG}"
GITHUB_TOKEN="${4:?Missing GITHUB_TOKEN}"
GROUP="${5:-}"
CONCURRENCY="${6:-4}"

WORKDIR="$(mktemp -d -t gl2gh_mirror_XXXXXX)"
trap 'rm -rf "$WORKDIR"' EXIT

echo "==> Work directory: $WORKDIR"
echo "==> Concurrency:    $CONCURRENCY"

# ---------------------------------------------------------------------------
# Fetch all project clone URLs from GitLab (paginated)
# ---------------------------------------------------------------------------
fetch_projects() {
  local page=1
  local per_page=100
  local endpoint

  if [[ -n "$GROUP" ]]; then
    # Resolve group ID first
    local gid
    gid=$(curl -sS --header "Private-Token: $GITLAB_TOKEN" \
      "$GITLAB_URL/api/v4/groups?search=$GROUP&per_page=1" | python3 -c "import sys,json; print(json.load(sys.stdin)[0]['id'])")
    endpoint="$GITLAB_URL/api/v4/groups/$gid/projects?include_subgroups=true"
  else
    endpoint="$GITLAB_URL/api/v4/projects"
  fi

  while true; do
    local data
    data=$(curl -sS --header "Private-Token: $GITLAB_TOKEN" \
      "$endpoint&per_page=$per_page&page=$page")

    local count
    count=$(echo "$data" | python3 -c "import sys,json; print(len(json.load(sys.stdin)))" 2>/dev/null || echo 0)
    [[ "$count" -eq 0 ]] && break

    echo "$data" | python3 -c "
import sys, json
for p in json.load(sys.stdin):
    # Use path_with_namespace (e.g. 'org/backend/api') with / -> - to
    # avoid collisions in GitHub's flat namespace.
    full = p.get('path_with_namespace', p['path'])
    gh_name = full.replace('/', '-')
    print(gh_name, p['http_url_to_repo'])
"
    page=$((page + 1))
  done
}

# ---------------------------------------------------------------------------
# Mirror a single repo
# ---------------------------------------------------------------------------
mirror_one() {
  local name="$1"
  local gl_url="$2"
  local gh_url="https://${GITHUB_TOKEN}@github.com/${GITHUB_ORG}/${name}.git"
  local clone_dir="$WORKDIR/$name.git"

  echo "  [clone]  $name"
  git clone --bare "$gl_url" "$clone_dir" 2>/dev/null

  # LFS (best-effort)
  if [[ -f "$clone_dir/info/lfs" ]] || git -C "$clone_dir" lfs ls-files 2>/dev/null | grep -q .; then
    echo "  [lfs]    $name — fetching LFS objects"
    git -C "$clone_dir" lfs fetch --all 2>/dev/null || true
  fi

  echo "  [push]   $name → $GITHUB_ORG/$name"
  git -C "$clone_dir" push --mirror "$gh_url" 2>/dev/null

  # Push LFS
  git -C "$clone_dir" lfs push --all "$gh_url" 2>/dev/null || true

  echo "  [done]   $name ✓"
  rm -rf "$clone_dir"
}

export -f mirror_one
export WORKDIR GITHUB_TOKEN GITHUB_ORG

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
echo "==> Fetching project list from GitLab …"
PROJECTS=$(fetch_projects)
TOTAL=$(echo "$PROJECTS" | wc -l)
echo "==> Found $TOTAL projects to mirror"

echo "$PROJECTS" | xargs -P "$CONCURRENCY" -I {} bash -c '
  set -euo pipefail
  name=$(echo "{}" | cut -d" " -f1)
  url=$(echo "{}" | cut -d" " -f2)
  mirror_one "$name" "$url"
'

echo "==> All $TOTAL repos mirrored successfully."
