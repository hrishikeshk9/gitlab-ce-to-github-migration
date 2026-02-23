FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    git git-lfs openssh-client curl \
  && git lfs install \
  && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install runtime dependencies directly (no Poetry needed in container)
RUN pip install --no-cache-dir PyYAML>=6.0 requests>=2.28

COPY migration_framework/ ./migration_framework/
COPY scripts/ ./scripts/
COPY tests/ ./tests/

ENTRYPOINT ["python", "-m", "migration_framework.cli"]