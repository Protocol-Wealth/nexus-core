#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
set -euo pipefail

# Ready can be True before any instance starts, so require ContainerHealthy too.
# Initial check plus 300 seconds of retries for the 240-second /health startup probe.
attempts=${READY_ATTEMPTS:-31}
interval=${READY_INTERVAL:-10}
pending=" Neither Ready nor ContainerHealthy was checked."
for ((attempt = 1; attempt <= attempts; attempt++)); do
  revision=$(gcloud run revisions describe "$NEW_REVISION" \
    --region="$REGION" --project="$PROJECT_ID" --format=json)
  if ! jq -e '.spec.containers[0].startupProbe.httpGet.path == "/health"' <<<"$revision" >/dev/null; then
    echo "::error::$NEW_REVISION has no HTTP startup probe on /health and traffic was not moved"
    exit 1
  fi
  pending=""
  for type in Ready ContainerHealthy; do
    condition=$(jq -c --arg type "$type" '.status.conditions[]? | select(.type == $type)' <<<"$revision")
    case $(jq -r '.status' <<<"$condition") in
      True) continue ;;
      False)
        echo "::error::$NEW_REVISION $type failed: $(jq -r '.message' <<<"$condition")"
        exit 1
        ;;
      *) pending+=" $type was not True." ;;
    esac
  done
  if [[ -z "$pending" ]]; then
    echo "$NEW_REVISION is Ready and ContainerHealthy"
    exit 0
  fi
  if ((attempt < attempts)); then
    sleep "$interval"
  fi
done
echo "::error::Waiting for $NEW_REVISION timed out.$pending"
exit 1
