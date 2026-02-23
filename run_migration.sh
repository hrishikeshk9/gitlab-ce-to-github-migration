#!/bin/bash
set -euo pipefail

CONFIG_PATH="${1:-migration_framework/sample_config.yaml}"
OUTPUT_DIR="${2:-output}"
STAGE="${3:-}"   # optional: discovery | users | repos | cicd | validation
DRY_RUN="${4:-}" # pass --dry-run as 4th arg to force dry-run

mkdir -p "$OUTPUT_DIR"

echo "==> Building migration container …"
docker build -t gitlab-github-migrator .

ARGS=(--config /app/config.yaml)
[[ -n "$STAGE" ]] && ARGS+=(--stage "$STAGE")
[[ -n "$DRY_RUN" ]] && ARGS+=(--dry-run)

echo "==> Running migration (${STAGE:-all stages}) …"
docker run --rm \
  -v "$(pwd)/$CONFIG_PATH":/app/config.yaml:ro \
  -v "$(pwd)/$OUTPUT_DIR":/app/output \
  gitlab-github-migrator "${ARGS[@]}"
