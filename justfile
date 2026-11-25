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

# Run opt-in Tier 3 live LLM benchmark evals (EVAL-01..06)
eval filter="":
    uv run pytest backend/tests/eval_benchmark.py -m live_eval -v -s {{ if filter != "" { "-k '" + filter + "'" } else { "" } }}

# Reset the live bundled demo_target SQLite database
reset-target url="http://127.0.0.1:8081":
    curl -sf -X POST "{{url}}/reset" && echo ""

# Provision Azure Resource Group + PostgreSQL 16 Flexible Server (Standard_B1ms) and print PROD_DATABASE_URL
provision-azure-db:
    #!/usr/bin/env bash
    set -euo pipefail
    RG="${AZURE_RESOURCE_GROUP:-chaosqa-rg}"
    LOC="${AZURE_LOCATION:-swedencentral}"
    PG_SERVER="${AZURE_PG_SERVER_NAME:?Set AZURE_PG_SERVER_NAME (globally unique, lowercase) in .env}"
    PG_USER="${AZURE_PG_ADMIN_USER:-chaosqa}"
    PG_PASS="${AZURE_PG_ADMIN_PASSWORD:?Set AZURE_PG_ADMIN_PASSWORD in .env}"
    PG_DB="${AZURE_PG_DB_NAME:-chaosqa}"

    ensure_provider() {
        local ns="$1"
        local state
        state="$(az provider show --namespace "$ns" --query registrationState -o tsv 2>/dev/null || echo NotRegistered)"
        if [ "$state" != "Registered" ]; then
            echo "==> Registering Azure provider $ns..."
            az provider register --namespace "$ns" --wait
        fi
    }

    ensure_provider "Microsoft.DBforPostgreSQL"

    echo "==> Ensuring resource group $RG in $LOC..."
    az group create --name "$RG" --location "$LOC" --output none

    if ! az postgres flexible-server show --resource-group "$RG" --name "$PG_SERVER" >/dev/null 2>&1; then
        echo "==> Provisioning Azure PostgreSQL 16 Flexible Server ($PG_SERVER, Standard_B1ms)..."
        az postgres flexible-server create \
            --resource-group "$RG" \
            --name "$PG_SERVER" \
            --location "$LOC" \
            --version 16 \
            --tier Burstable \
            --sku-name Standard_B1ms \
            --storage-size 32 \
            --admin-user "$PG_USER" \
            --admin-password "$PG_PASS" \
            --public-access 0.0.0.0 \
            --yes \
            --output none
    else
        echo "==> Azure PostgreSQL server '$PG_SERVER' already exists."
    fi

    if ! az postgres flexible-server db show --resource-group "$RG" --server-name "$PG_SERVER" --name "$PG_DB" >/dev/null 2>&1; then
        echo "==> Creating database '$PG_DB' on $PG_SERVER..."
        az postgres flexible-server db create \
            --resource-group "$RG" \
            --server-name "$PG_SERVER" \
            --name "$PG_DB" \
            --output none
    else
        echo "==> Database '$PG_DB' already exists on $PG_SERVER."
    fi

    echo ""
    echo "Azure Postgres ready! Paste this into PROD_DATABASE_URL in your .env:"
    echo "PROD_DATABASE_URL=postgresql://${PG_USER}:${PG_PASS}@${PG_SERVER}.postgres.database.azure.com:5432/${PG_DB}?sslmode=require"

# Build linux/amd64 image in Azure Container Registry (with local docker buildx fallback) and deploy to Azure Container Apps
deploy-azure:
    #!/usr/bin/env bash
    set -euo pipefail
    RG="${AZURE_RESOURCE_GROUP:-chaosqa-rg}"
    LOC="${AZURE_LOCATION:-swedencentral}"
    ACR="${AZURE_ACR_NAME:?Set AZURE_ACR_NAME (alphanumeric, globally unique) in .env}"
    ENV_NAME="${AZURE_CONTAINER_APP_ENV:-chaosqa-env}"
    APP_NAME="${AZURE_CONTAINER_APP_NAME:-chaosqa}"
    PROD_DB="${PROD_DATABASE_URL:?Set PROD_DATABASE_URL in .env (run 'just provision-azure-db' first)}"
    AOAI_KEY="${AZURE_OPENAI_API_KEY:?Set AZURE_OPENAI_API_KEY in .env}"
    AOAI_URL="${AZURE_OPENAI_BASE_URL:?Set AZURE_OPENAI_BASE_URL in .env}"
    AOAI_MODEL="${AZURE_OPENAI_MODEL:-gpt-6-luna}"
    IMAGE_TAG="$(git rev-parse --short HEAD 2>/dev/null || date +%Y%m%d%H%M%S)"

    ensure_provider() {
        local ns="$1"
        local state
        state="$(az provider show --namespace "$ns" --query registrationState -o tsv 2>/dev/null || echo NotRegistered)"
        if [ "$state" != "Registered" ]; then
            echo "==> Registering Azure provider $ns..."
            az provider register --namespace "$ns" --wait
        fi
    }

    ensure_provider "Microsoft.ContainerRegistry"
    ensure_provider "Microsoft.App"
    ensure_provider "Microsoft.OperationalInsights"

    echo "==> Ensuring resource group $RG in $LOC..."
    az group create --name "$RG" --location "$LOC" --output none

    echo "==> Ensuring Azure Container Registry $ACR..."
    if ! az acr show --resource-group "$RG" --name "$ACR" >/dev/null 2>&1; then
        az acr create --resource-group "$RG" --name "$ACR" --location "$LOC" --sku Basic --admin-enabled true --output none
    fi
    ACR_SERVER="$(az acr show --resource-group "$RG" --name "$ACR" --query loginServer -o tsv)"
    ACR_USER="$(az acr credential show --resource-group "$RG" --name "$ACR" --query username -o tsv)"
    ACR_PASS="$(az acr credential show --resource-group "$RG" --name "$ACR" --query 'passwords[0].value' -o tsv)"
    IMAGE_REF="${ACR_SERVER}/chaosqa:${IMAGE_TAG}"

    echo "==> Building linux/amd64 image in ACR ($IMAGE_REF)..."
    if ! az acr build --registry "$ACR" --image "chaosqa:${IMAGE_TAG}" --platform linux/amd64 .; then
        echo "==> ACR cloud build unavailable on this subscription; falling back to local linux/amd64 docker buildx push..."
        echo "$ACR_PASS" | docker login "$ACR_SERVER" -u "$ACR_USER" --password-stdin
        docker buildx build --platform linux/amd64 -t "$IMAGE_REF" --push .
    fi

    echo "==> Ensuring Azure Container Apps environment $ENV_NAME..."
    if ! az containerapp env show --resource-group "$RG" --name "$ENV_NAME" >/dev/null 2>&1; then
        az containerapp env create --resource-group "$RG" --name "$ENV_NAME" --location "$LOC" --output none
    fi

    echo "==> Deploying Container App $APP_NAME (2 vCPU / 4 GiB, min-replicas 0, max-replicas 1)..."
    if az containerapp show --resource-group "$RG" --name "$APP_NAME" >/dev/null 2>&1; then
        az containerapp secret set \
            --resource-group "$RG" \
            --name "$APP_NAME" \
            --secrets "prod-database-url=$PROD_DB" "azure-openai-api-key=$AOAI_KEY" \
            --output none
        FQDN="$(az containerapp update \
            --resource-group "$RG" \
            --name "$APP_NAME" \
            --image "$IMAGE_REF" \
            --cpu 2.0 \
            --memory 4.0Gi \
            --min-replicas 0 \
            --max-replicas 1 \
            --set-env-vars \
                "DATABASE_URL=secretref:prod-database-url" \
                "AZURE_OPENAI_API_KEY=secretref:azure-openai-api-key" \
                "AZURE_OPENAI_BASE_URL=$AOAI_URL" \
                "AZURE_OPENAI_MODEL=$AOAI_MODEL" \
                "AZURE_REASONING_EFFORT=${AZURE_REASONING_EFFORT:-low}" \
                "LLM_INPUT_COST_PER_MILLION=${LLM_INPUT_COST_PER_MILLION:-0.10}" \
                "LLM_OUTPUT_COST_PER_MILLION=${LLM_OUTPUT_COST_PER_MILLION:-0.50}" \
                "MAX_ACTIVE_RUNS=${MAX_ACTIVE_RUNS:-1}" \
                "MAX_DAILY_COST_USD=${MAX_DAILY_COST_USD:-2.00}" \
                "LANGGRAPH_STRICT_MSGPACK=true" \
                "DEMO_TARGET_HOST=127.0.0.1" \
                "DEMO_TARGET_PORT=8081" \
                "DEMO_TARGET_REPO_PATH=/tmp/demo_target_repo" \
                "MANAGE_DEMO_TARGET=true" \
            --query properties.configuration.ingress.fqdn \
            -o tsv)"
    else
        FQDN="$(az containerapp create \
            --resource-group "$RG" \
            --name "$APP_NAME" \
            --environment "$ENV_NAME" \
            --image "$IMAGE_REF" \
            --registry-server "$ACR_SERVER" \
            --registry-username "$ACR_USER" \
            --registry-password "$ACR_PASS" \
            --target-port 8080 \
            --ingress external \
            --cpu 2.0 \
            --memory 4.0Gi \
            --min-replicas 0 \
            --max-replicas 1 \
            --secrets "prod-database-url=$PROD_DB" "azure-openai-api-key=$AOAI_KEY" \
            --env-vars \
                "DATABASE_URL=secretref:prod-database-url" \
                "AZURE_OPENAI_API_KEY=secretref:azure-openai-api-key" \
                "AZURE_OPENAI_BASE_URL=$AOAI_URL" \
                "AZURE_OPENAI_MODEL=$AOAI_MODEL" \
                "AZURE_REASONING_EFFORT=${AZURE_REASONING_EFFORT:-low}" \
                "LLM_INPUT_COST_PER_MILLION=${LLM_INPUT_COST_PER_MILLION:-0.10}" \
                "LLM_OUTPUT_COST_PER_MILLION=${LLM_OUTPUT_COST_PER_MILLION:-0.50}" \
                "MAX_ACTIVE_RUNS=${MAX_ACTIVE_RUNS:-1}" \
                "MAX_DAILY_COST_USD=${MAX_DAILY_COST_USD:-2.00}" \
                "LANGGRAPH_STRICT_MSGPACK=true" \
                "DEMO_TARGET_HOST=127.0.0.1" \
                "DEMO_TARGET_PORT=8081" \
                "DEMO_TARGET_REPO_PATH=/tmp/demo_target_repo" \
                "MANAGE_DEMO_TARGET=true" \
            --query properties.configuration.ingress.fqdn \
            -o tsv)"
    fi

    if [ -z "${FQDN:-}" ]; then
        sleep 3
        FQDN="$(az containerapp show --resource-group "$RG" --name "$APP_NAME" --query properties.configuration.ingress.fqdn -o tsv || true)"
    fi
    echo ""
    if [ -n "${FQDN:-}" ]; then
        echo "Deployed! Live URL: https://${FQDN}"
        echo "Health check:       https://${FQDN}/health"
    else
        echo "Deployed! Run: az containerapp show -g $RG -n $APP_NAME --query properties.configuration.ingress.fqdn -o tsv"
    fi

# Delete the entire ChaosQA Azure resource group (Container App, ACR, Log Analytics, and Azure Postgres)
destroy-azure:
    #!/usr/bin/env bash
    set -euo pipefail
    RG="${AZURE_RESOURCE_GROUP:-chaosqa-rg}"
    echo "==> Deleting Azure resource group '$RG' and ALL resources inside it (AI Foundry in its own RG is untouched)..."
    az group delete --name "$RG" --yes --no-wait
    echo "Deletion initiated. Verify with: az group show --name $RG"
