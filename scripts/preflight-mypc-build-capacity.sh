#!/usr/bin/env bash
set -euo pipefail

minimum_kb=62914560
service=cihost-build-capacity-reclaim.service
docker_lock=/var/lib/vecta-docker-lock/build.lock

read_available_kb() {
  df -Pk . | awk 'NR == 2 { if ($4 ~ /^[0-9]+$/) print $4; else exit 1 }'
}

initial_kb="$(read_available_kb)"
if [ "$initial_kb" -ge "$minimum_kb" ]; then
  exit 0
fi

systemctl start --wait "$service"
after_service_kb="$(read_available_kb)"
if [ "$after_service_kb" -ge "$minimum_kb" ]; then
  exit 0
fi

flock "$docker_lock" docker builder prune --force --filter until=2h
after_prune_kb="$(read_available_kb)"
if [ "$after_prune_kb" -ge "$minimum_kb" ]; then
  exit 0
fi

printf 'at least 60GiB free disk is required; available readings: initial=%sKiB after_service=%sKiB after_prune=%sKiB\n' \
  "$initial_kb" "$after_service_kb" "$after_prune_kb" >&2
exit 1
