#!/usr/bin/env bash
# Shared retry policy for network operations in the release workflow.

function network_retry_delay() {
  local attempt="$1" base="${VECTA_NETWORK_RETRY_BASE_SECONDS:-10}" delay jitter
  [[ "$base" =~ ^[0-9]+$ ]] || base=10
  delay=$((base << (attempt - 1)))
  jitter=$((RANDOM * (base + 1) / 32768))
  sleep "$((delay + jitter))"
}

function network_error_is_deterministic() {
  grep -Eiq 'Authentication failed|HTTP Basic: Access denied|could not read Username|terminal prompts disabled|unauthorized|not authorized|no basic auth credentials|pull access denied|requested access to the resource is denied|HTTP[^[:digit:]]*(401|403|404|422)|returned error: (401|403|404|422)|not our ref|couldn.t find remote ref|does not appear to be a git repository|Repository not found|manifest unknown|unknown manifest|manifest for .* not found|name unknown' <<<"$1"
}

function network_retry_command() {
  local label="$1"
  shift
  local attempt output status

  for attempt in 1 2 3; do
    status=0
    output="$("$@" 2>&1)" || status=$?
    if [ "$status" -eq 0 ]; then
      [ -z "$output" ] || printf '%s\n' "$output"
      return 0
    fi

    [ -z "$output" ] || printf '%s\n' "$output" >&2
    if network_error_is_deterministic "$output"; then
      echo "$label failed with a deterministic error; not retrying" >&2
      return "$status"
    fi
    if [ "$attempt" -eq 3 ]; then
      echo "$label failed after 3 attempts" >&2
      return "$status"
    fi

    echo "$label attempt $attempt failed; retrying with backoff" >&2
    network_retry_delay "$attempt"
  done
}
