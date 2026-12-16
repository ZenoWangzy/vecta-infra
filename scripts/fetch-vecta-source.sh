#!/usr/bin/env bash
# Check out one VectA main commit with main's full history. The runner keeps a
# bare clone that only this script writes, so a fetch moves only new commits.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
: "${SOURCE_SHA:?SOURCE_SHA is required}"
[[ "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]] || {
  echo "source_sha must be a full 40-character lowercase Git SHA" >&2
  exit 1
}
case "${SOURCE_BRANCH:-main}" in
  main) ;;
  *) echo "source_branch must be main: $SOURCE_BRANCH" >&2; exit 1 ;;
esac
[ -n "${VECTA_READ_TOKEN:-}" ] || {
  echo "VECTA_READ_TOKEN secret is required" >&2
  exit 1
}
[ ! -e vecta ] || {
  echo "vecta source directory must not exist before fetch" >&2
  exit 1
}

remote="https://github.com/ZenoWangzy/vecta.git"
cache="/home/github-runner/.cache/vecta-release-source.git"
target=vecta
askpass="$(mktemp)"
keep_target=false
cleanup() {
  rm -f -- "$askpass"
  if [ "$keep_target" != true ]; then
    rm -rf -- "$target"
  fi
}
trap cleanup EXIT
chmod 700 "$askpass"
cat > "$askpass" <<'ASKPASS'
#!/bin/sh
case "$1" in
  *Username*) printf '%s\n' x-access-token ;;
  *Password*) printf '%s\n' "$VECTA_READ_TOKEN" ;;
  *) exit 1 ;;
esac
ASKPASS

cache_has_source() {
  git --git-dir="$cache" merge-base --is-ancestor "$SOURCE_SHA" refs/heads/main 2>/dev/null
}

mkdir -p "$(dirname "$cache")"
exec 9> "$cache.lock"
flock 9
git init --quiet --bare --initial-branch=main "$cache"
if cache_has_source; then
  echo "VectA source cache already has $SOURCE_SHA"
else
  # GitHub route (local proxy, VPS proxy, direct) comes from resilient-fetch.sh.
  proxy="$(FETCH_TOKEN="$VECTA_READ_TOKEN" bash "$SCRIPT_DIR/resilient-fetch.sh" --select-route "$remote")"
  for attempt in 1 2 3; do
    if GIT_HTTP_LOW_SPEED_LIMIT=0 LC_ALL=C GIT_ASKPASS="$askpass" GIT_ASKPASS_REQUIRE=force GIT_TERMINAL_PROMPT=0 \
      timeout 30m git ${proxy:+-c "http.proxy=$proxy"} --git-dir="$cache" fetch --no-tags "$remote" +refs/heads/main:refs/heads/main; then
      break
    fi
    if [ "$attempt" -eq 3 ]; then
      echo "VectA main fetch failed after 3 attempts" >&2
      exit 1
    fi
    echo "Retrying VectA main fetch after transient failure"
  done
  cache_has_source || {
    echo "source_sha must be an ancestor of the current VectA main HEAD" >&2
    exit 1
  }
fi

git clone --quiet --local --no-checkout --no-tags --branch main "$cache" "$target"
git -C "$target" remote set-url origin "$remote"
git -C "$target" switch --quiet --detach "$SOURCE_SHA"
keep_target=true
