set dotenv-load
set shell := ["bash", "-euo", "pipefail", "-c"]

# List available recipes
default:
    @just --list

# Start local Postgres (--wait) and run ChaosQA with auto-reload; stops Postgres on Ctrl+C
dev:
    #!/usr/bin/env bash
    set -euo pipefail
    trap 'echo "Stopping local Postgres..."; docker compose stop postgres >/dev/null 2>&1 || true' EXIT
    docker compose up -d --wait postgres
    uv run uvicorn backend.app.main:app --host 0.0.0.0 --port 8080 --reload

# Build and run the full containerized stack (app + Postgres) in the foreground
up:
    docker compose up --build

# Stop and remove Docker Compose containers (preserves Postgres data volume)
down:
    docker compose down

# Stop containers, wipe Postgres volume, and clear /tmp demo_target runtime files
clean:
    docker compose down -v
    rm -rf /tmp/demo_target_repo /tmp/demo_target_live.db

# Tail Docker Compose logs
logs:
    docker compose logs -f

# Run demo_target baseline tests and backend Tier 1/2 tests
test:
    uv run pytest demo_target/tests
    uv run pytest backend/tests

# Reset the live bundled demo_target SQLite database
reset-target url="http://127.0.0.1:8081":
    curl -sf -X POST "{{url}}/reset" && echo ""

# Single-command deploy to Google Cloud Run (single-instance, no CPU throttling)
deploy:
    gcloud run deploy "${CLOUD_RUN_SERVICE:-chaosqa}" \
        --source . \
        --project "${GCP_PROJECT_ID:?Set GCP_PROJECT_ID in .env}" \
        --region "${GCP_REGION:-europe-west1}" \
        --allow-unauthenticated \
        --max-instances=1 \
        --cpu=2 \
        --memory=4Gi \
        --timeout=300 \
        --no-cpu-throttling \
        --set-env-vars="OPENROUTER_MODEL=${OPENROUTER_MODEL:-google/gemini-3.8-flash},LANGGRAPH_STRICT_MSGPACK=true,DEMO_TARGET_HOST=127.0.0.1,DEMO_TARGET_PORT=8081,DEMO_TARGET_REPO_PATH=/tmp/demo_target_repo,MANAGE_DEMO_TARGET=true,DATABASE_URL=${PROD_DATABASE_URL:?Set PROD_DATABASE_URL in .env},OPENROUTER_API_KEY=${OPENROUTER_API_KEY:?Set OPENROUTER_API_KEY in .env}"
