#!/usr/bin/env bash
# Night Watch logs on Azure.
#   bash deploy/logs.sh             live stream (last 100 lines, then follow)
#   bash deploy/logs.sh history 2h  stored logs from Log Analytics (arrive a few minutes late)
#   bash deploy/logs.sh errors 24h  only non-200 answers and warnings
set -euo pipefail
RG=${RG:-nightwatch-rg}
APP=${APP:-night-watch}
LAW=${LAW:-nightwatch-logs}
MODE=${1:-live}
SINCE=${2:-1h}

if [ "$MODE" = "live" ]; then
  exec az containerapp logs show -g "$RG" -n "$APP" --follow --tail 100 --format text
fi

WS=$(az monitor log-analytics workspace show -g "$RG" -n "$LAW" --query customerId -o tsv)
FILTER=""
if [ "$MODE" = "errors" ]; then
  FILTER='| where Log_s !has "status=200" or Log_s has "WARNING" or Log_s has "ERROR"'
fi
az monitor log-analytics query -w "$WS" -o tsv --analytics-query \
  "ContainerAppConsoleLogs_CL | where TimeGenerated > ago($SINCE) $FILTER | order by TimeGenerated asc | project TimeGenerated, Log_s"
