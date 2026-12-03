#!/usr/bin/env bash
# Fetch one exact commit from a GitHub repo with a bounded, slow-link-aware retry (mypc release).
# Usage: FETCH_TOKEN=<token> bash scripts/resilient-fetch.sh <repo-url> <sha> <dir> [warm-cache]
#        FETCH_TOKEN=<token> bash scripts/resilient-fetch.sh --select-route <repo-url>   (prints the chosen proxy URL, empty = direct)
# Route: before a GitHub fetch, one ls-remote probe (15 s cap) per route, in order: local squid bridge 127.0.0.1:3129,
# VPS tinyproxy 10.67.0.1:8888 (slow, fallback), then direct. The first that answers is used for this command only
# (git -c http.proxy), never written to a gitconfig. mypc direct git smart-HTTP stalls while github.com still answers (2026-11-20).
# GitHub steps (probe and fetch) run with GIT_CONFIG_GLOBAL/SYSTEM=/dev/null: github-runner's ~/.gitconfig includeIf rewrites
# the zenoforge and vecta-infra URLs to hand-fed local mirrors that lack new pins ("not our ref", run 44660078292).
# The warm-cache fetch is a local path and keeps the normal config.
# This file is downloaded alone to bootstrap the infra checkout, so it must not source sibling scripts.
# Worst case 14 min: 2 x 15 s probes + 3 x 4 min attempts + 20 s and 40 s backoff. RESILIENT_FETCH_BACKOFF scales the backoff (tests set 0).
# The token is read by the askpass helper only; it is never echoed or put in argv.

set -euo pipefail

select_route_only=false
if [ "${1:-}" = --select-route ]; then
  select_route_only=true
  shift
fi
repo_url="${1:?repo url is required}"
if [ "$select_route_only" = false ]; then
  sha="${2:?sha is required}"
  dir="${3:?target dir is required}"
  warm_cache="${4:-}"
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "sha must be a full 40-character lowercase Git SHA" >&2; exit 64; }
fi
: "${FETCH_TOKEN:?FETCH_TOKEN is required}"
command -v timeout >/dev/null || { echo "timeout is required" >&2; exit 1; }

function resilient_fetch_delay() {
  local attempt="$1" scale="${RESILIENT_FETCH_BACKOFF:-10}" base
  base=$((10 << (attempt - 1)))
  base=$((base * scale / 10))
  sleep "$((base + (RANDOM * (base + 1) / 32768)))"
}

function is_deterministic_fetch_error() {
  grep -Eiq 'Authentication failed|HTTP Basic: Access denied|could not read Username|terminal prompts disabled|unauthorized|HTTP 401|HTTP 403|Repository not found|not our ref|could not find remote ref|does not appear to be a git repository' <<<"$1"
}

askpass="$(mktemp)"
trap 'rm -f "$askpass"' EXIT
chmod 700 "$askpass"
cat > "$askpass" <<'ASKPASS'
#!/bin/sh
case "$1" in
  *Username*) printf '%s\n' x-access-token ;;
  *Password*) printf '%s\n' "$FETCH_TOKEN" ;;
  *) exit 1 ;;
esac
ASKPASS

egress_args=()
select_route() {
  case "$repo_url" in https://*|http://*) ;; *) return 0 ;; esac
  local proxy
  for proxy in http://127.0.0.1:3129 http://10.67.0.1:8888; do
    if GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_ASKPASS="$askpass" GIT_TERMINAL_PROMPT=0 timeout 15 git -c "http.proxy=$proxy" ls-remote "$repo_url" HEAD >/dev/null 2>&1; then
      egress_args=(-c "http.proxy=$proxy")
      echo "git route: proxy ${proxy#*://}" >&2
      return 0
    fi
    echo "git route: proxy ${proxy#*://} did not answer" >&2
  done
  echo "git route: direct (no proxy answered)" >&2
}

if [ "$select_route_only" = true ]; then
  select_route
  [ "${#egress_args[@]}" -eq 0 ] || printf '%s\n' "${egress_args[1]#http.proxy=}"
  exit 0
fi

git init -q "$dir"
git -C "$dir" config remote.origin.url "$repo_url"
fetched=false
# The cache fetch sits in the `if` condition so a cache with the commit but a missing tree or blob
# (cat-file passes, fetch fails) falls through to GitHub instead of exiting under `set -e`.
if [ -n "$warm_cache" ] && [ -d "$warm_cache" ] \
  && git -C "$warm_cache" cat-file -e "$sha^{commit}" 2>/dev/null \
  && git -C "$dir" fetch -q --depth=1 "$warm_cache" "$sha"; then
  fetched=true
  echo "Using warm source cache for $sha"
else
  [ -z "$warm_cache" ] || echo "warm source cache unusable for $sha; fetching from $repo_url" >&2
  select_route
  for attempt in 1 2 3; do
    fetch_output=''
    fetch_status=0
    fetch_output="$(GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null \
      GIT_HTTP_LOW_SPEED_LIMIT=1024 GIT_HTTP_LOW_SPEED_TIME=60 \
      GIT_ASKPASS="$askpass" GIT_TERMINAL_PROMPT=0 \
      timeout 4m git "${egress_args[@]}" -C "$dir" fetch -q --depth=1 origin "$sha" 2>&1)" || fetch_status=$?
    if [ "$fetch_status" -eq 0 ]; then
      fetched=true
      break
    fi
    printf '%s\n' "$fetch_output" >&2
    echo "fetch attempt $attempt failed: $repo_url $sha" >&2
    if is_deterministic_fetch_error "$fetch_output"; then
      echo 'fetch error is deterministic; not retrying' >&2
      break
    fi
    [ "$attempt" -eq 3 ] || resilient_fetch_delay "$attempt"
  done
fi
[ "$fetched" = true ] || { echo "fetch $repo_url $sha failed after $attempt attempt(s) (max 3)" >&2; exit 1; }
git -C "$dir" checkout -q --detach --force "$sha"
test "$(git -C "$dir" rev-parse HEAD)" = "$sha"
[ -z "$(git -C "$dir" status --porcelain --untracked-files=all)" ]
