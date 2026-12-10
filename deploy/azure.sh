#!/usr/bin/env bash
# Deploy Night Watch to Azure Container Apps with no container registry (free-tier sized).
#
# The committed code at HEAD is packed into a secret; the container starts from the public
# python image, unpacks it, installs requirements and runs one uvicorn worker. The live app is
# therefore pinned to one commit and later pushes never change it.
#
#   bash deploy/azure.sh            # create or update
#   GEMINI_API_KEYS must be in the environment or in .env
set -euo pipefail
cd "$(dirname "$0")/.."

RG=${RG:-nightwatch-rg}
LOC=${LOC:-southeastasia}
ENVNAME=${ENVNAME:-nightwatch-env}
APP=${APP:-night-watch}
LAW=${LAW:-nightwatch-logs}
TMP=${TMPDIR:-/tmp}/nightwatch-deploy
mkdir -p "$TMP"

if [ -z "${GEMINI_API_KEYS:-}" ] && [ -f .env ]; then
  GEMINI_API_KEYS=$(grep -E '^GEMINI_API_KEYS=' .env | head -1 | cut -d= -f2-)
fi
[ -n "${GEMINI_API_KEYS:-}" ] || { echo "GEMINI_API_KEYS missing"; exit 1; }
# Backup provider (optional). An Azure secret cannot be empty, so "none" stands for no key.
if [ -z "${OPENROUTER_API_KEYS:-}" ] && [ -f .env ]; then
  OPENROUTER_API_KEYS=$(grep -E '^OPENROUTER_API_KEYS?=' .env | head -1 | cut -d= -f2-)
fi
OPENROUTER_API_KEYS=${OPENROUTER_API_KEYS:-none}

if [ -n "$(git status --porcelain -- app requirements.txt)" ]; then
  echo "app/ or requirements.txt has uncommitted changes; commit first"; exit 1
fi
SHA=$(git rev-parse --short HEAD)
BUNDLE=$(git archive --format=tar.gz HEAD app requirements.txt | base64 -w0)
echo "commit $SHA, bundle ${#BUNDLE} chars"

az provider register -n Microsoft.App --wait >/dev/null
az group create -n "$RG" -l "$LOC" -o none

if ! az monitor log-analytics workspace show -g "$RG" -n "$LAW" -o none 2>/dev/null; then
  # 30-day retention is free; daily cap keeps ingestion inside the free 5 GB/month
  az monitor log-analytics workspace create -g "$RG" -n "$LAW" -l "$LOC" \
    --retention-time 30 --quota 0.1 -o none
fi
LAW_ID=$(az monitor log-analytics workspace show -g "$RG" -n "$LAW" --query customerId -o tsv)
LAW_KEY=$(az monitor log-analytics workspace get-shared-keys -g "$RG" -n "$LAW" --query primarySharedKey -o tsv)

if ! az containerapp env show -g "$RG" -n "$ENVNAME" -o none 2>/dev/null; then
  az containerapp env create -g "$RG" -n "$ENVNAME" -l "$LOC" \
    --logs-workspace-id "$LAW_ID" --logs-workspace-key "$LAW_KEY" -o none
fi
ENV_ID=$(az containerapp env show -g "$RG" -n "$ENVNAME" --query id -o tsv)

START='set -e; mkdir -p /srv; cd /srv; python -c "import base64,io,os,tarfile; tarfile.open(fileobj=io.BytesIO(base64.b64decode(os.environ[\"APP_BUNDLE\"])),mode=\"r:gz\").extractall(\"/srv\",filter=\"data\")"; pip install --no-cache-dir --disable-pip-version-check -q -r requirements.txt; exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive 75 --no-access-log'

YAML="$TMP/app.yaml"
umask 077
cat > "$YAML" <<EOF
location: $LOC
name: $APP
type: Microsoft.App/containerApps
properties:
  managedEnvironmentId: $ENV_ID
  configuration:
    activeRevisionsMode: Single
    ingress:
      external: true
      targetPort: 8000
      transport: auto
      allowInsecure: false
    secrets:
      - name: app-bundle
        value: "$BUNDLE"
      - name: gemini-keys
        value: "$GEMINI_API_KEYS"
      - name: openrouter-key
        value: "$OPENROUTER_API_KEYS"
  template:
    revisionSuffix: c$SHA-$(date +%H%M%S)
    containers:
      - name: $APP
        image: docker.io/library/python:3.13-slim
        command: ["sh", "-c"]
        args:
          - '$START'
        env:
          - name: APP_BUNDLE
            secretRef: app-bundle
          - name: GEMINI_API_KEYS
            secretRef: gemini-keys
          - name: OPENROUTER_API_KEYS
            secretRef: openrouter-key
          - name: APP_COMMIT
            value: "$SHA"
          - name: PYTHONUNBUFFERED
            value: "1"
        resources:
          cpu: 0.25
          memory: 0.5Gi
        probes:
          - type: Startup
            httpGet: { path: /health, port: 8000 }
            initialDelaySeconds: 10
            periodSeconds: 15
            timeoutSeconds: 5
            failureThreshold: 10
          - type: Readiness
            httpGet: { path: /health, port: 8000 }
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 6
          - type: Liveness
            httpGet: { path: /health, port: 8000 }
            periodSeconds: 60
            timeoutSeconds: 10
            failureThreshold: 5
    scale:
      minReplicas: 1
      maxReplicas: 1
EOF

if az containerapp show -g "$RG" -n "$APP" -o none 2>/dev/null; then
  az containerapp update -g "$RG" -n "$APP" --yaml "$YAML" -o none
else
  az containerapp create -g "$RG" -n "$APP" --yaml "$YAML" -o none
fi
rm -f "$YAML"

# Keep exactly one running copy: deactivate every revision without traffic.
LATEST=$(az containerapp show -g "$RG" -n "$APP" --query properties.latestRevisionName -o tsv)
for REV in $(az containerapp revision list -g "$RG" -n "$APP" --query "[?properties.active].name" -o tsv); do
  [ "$REV" = "$LATEST" ] || az containerapp revision deactivate -g "$RG" -n "$APP" --revision "$REV" -o none
done

FQDN=$(az containerapp show -g "$RG" -n "$APP" --query properties.configuration.ingress.fqdn -o tsv)
echo "URL: https://$FQDN"
for i in $(seq 1 40); do
  if curl -fsS "https://$FQDN/health" 2>/dev/null; then echo; echo "healthy"; exit 0; fi
  sleep 5
done
echo "not healthy yet; check: bash deploy/logs.sh"
