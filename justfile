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

# Open an interactive psql shell in the local Docker Postgres container
db:
    docker compose up -d --wait postgres
    docker compose exec postgres psql -U "${POSTGRES_USER:-chaosqa}" -d "${POSTGRES_DB:-chaosqa}"

# Run demo_target baseline tests and backend Tier 1/2 tests ($0, no live LLM calls)
test:
    uv run pytest demo_target/tests
    uv run pytest backend/tests -m "not live_eval"

# Run opt-in Tier 3 live LLM benchmark evals (EVAL-01..05)
eval filter="":
    uv run pytest backend/tests/eval_benchmark.py -m live_eval -v -s {{ if filter != "" { "-k '" + filter + "'" } else { "" } }}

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
        --set-env-vars="LLM_PROVIDER=${LLM_PROVIDER:-auto},OPENROUTER_MODEL=${OPENROUTER_MODEL:-google/gemini-3.8-flash},GEMINI_MODEL=${GEMINI_MODEL:-gemini-3.8-flash},LANGGRAPH_STRICT_MSGPACK=true,DEMO_TARGET_HOST=127.0.0.1,DEMO_TARGET_PORT=8081,DEMO_TARGET_REPO_PATH=/tmp/demo_target_repo,MANAGE_DEMO_TARGET=true,DATABASE_URL=${PROD_DATABASE_URL:?Set PROD_DATABASE_URL in .env},OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-},GEMINI_API_KEY=${GEMINI_API_KEY:-}"
