#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
set -euo pipefail

# Initial check plus 300 seconds of retries for the 240-second /health startup probe.
attempts=${READY_ATTEMPTS:-31}
interval=${READY_INTERVAL:-10}
for ((attempt = 1; attempt <= attempts; attempt++)); do
  revision=$(gcloud run revisions describe "$NEW_REVISION" \
    --region="$REGION" --project="$PROJECT_ID" --format=json)
  if ! jq -e '.spec.containers[0].startupProbe.httpGet.path == "/health"' <<<"$revision" >/dev/null; then
    echo "::error::$NEW_REVISION has no HTTP startup probe on /health and traffic was not moved"
    exit 1
  fi
  ready=$(jq -c '.status.conditions[]? | select(.type == "Ready")' <<<"$revision")
  case $(jq -r '.status' <<<"$ready") in
    True)
      echo "$NEW_REVISION is Ready"
      exit 0
      ;;
    False)
      echo "::error::$NEW_REVISION failed readiness: $(jq -r '.message' <<<"$ready")"
      exit 1
      ;;
  esac
  if ((attempt < attempts)); then
    sleep "$interval"
  fi
done
echo "::error::Waiting for $NEW_REVISION to become Ready timed out."
exit 1
