#!/usr/bin/env python3
"""Executable contract for bounded release network retries."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
RETRY_HELPER = ROOT / "scripts" / "retry-network.sh"
SYNC_SCRIPT = ROOT / "scripts" / "sync-mypc-nexus-images.sh"


def helper_case(mode: str, directory: Path) -> tuple[subprocess.CompletedProcess[str], int, list[int]]:
    count_file = directory / f"{mode}.count"
    sleep_file = directory / f"{mode}.sleep"
    count_file.write_text("0\n")
    sleep_file.write_text("")
    fake_bin = directory / "bin"
    fake_bin.mkdir(exist_ok=True)
    fake_sleep = fake_bin / "sleep"
    fake_sleep.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" >> \"$RETRY_SLEEP_LOG\"\n")
    fake_sleep.chmod(0o755)
    script = """\
set -eu
source "$1"
fake_step() {
  count="$(cat "$RETRY_COUNT_FILE")"
  count=$((count + 1))
  printf '%s\\n' "$count" > "$RETRY_COUNT_FILE"
  case "$RETRY_MODE" in
    transient)
      if [ "$count" -le 2 ]; then echo 'temporary network error' >&2; return 1; fi
      echo recovered
      ;;
    auth) echo 'could not read Username' >&2; return 1 ;;
    missing) echo 'manifest for fixture:missing not found' >&2; return 1 ;;
  esac
}
network_retry_command 'contract probe' fake_step
"""
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "RETRY_COUNT_FILE": str(count_file),
        "RETRY_SLEEP_LOG": str(sleep_file),
        "RETRY_MODE": mode,
        "VECTA_NETWORK_RETRY_BASE_SECONDS": "10",
    }
    result = subprocess.run(
        ["bash", "-c", script, "retry-contract", str(RETRY_HELPER)],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    sleeps = [int(value) for value in sleep_file.read_text().splitlines()] if sleep_file.exists() else []
    return result, int(count_file.read_text()), sleeps


def sync_pull_case(mode: str, directory: Path) -> tuple[subprocess.CompletedProcess[str], int, list[int]]:
    fake_bin = directory / "docker-bin"
    fake_bin.mkdir(exist_ok=True)
    call_file = directory / f"docker-{mode}.calls"
    sleep_file = directory / f"docker-{mode}.sleep"
    docker = fake_bin / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "case \"$1\" in\n"
        "  image) exit 1 ;;\n"
        "  pull)\n"
        "    count=0\n"
        "    [ ! -f \"$DOCKER_PULL_CALLS\" ] || count=\"$(cat \"$DOCKER_PULL_CALLS\")\"\n"
        "    count=$((count + 1))\n"
        "    printf '%s\\n' \"$count\" > \"$DOCKER_PULL_CALLS\"\n"
        "    if [ \"$DOCKER_PULL_MODE\" = auth ]; then echo 'no basic auth credentials' >&2; exit 1; fi\n"
        "    if [ \"$count\" -le 2 ]; then echo 'temporary registry timeout' >&2; exit 1; fi\n"
        "    echo pulled\n"
        "    ;;\n"
        "  tag|push) exit 0 ;;\n"
        "  *) exit 89 ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)
    fake_sleep = fake_bin / "sleep"
    fake_sleep.write_text("#!/bin/sh\nprintf '%s\\n' \"$1\" >> \"$RETRY_SLEEP_LOG\"\n")
    fake_sleep.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "NEXUS_SYNC_ONLY": "library/redis:7-alpine",
        "DOCKER_PULL_CALLS": str(call_file),
        "DOCKER_PULL_MODE": mode,
        "RETRY_SLEEP_LOG": str(sleep_file),
        "VECTA_NETWORK_RETRY_BASE_SECONDS": "10",
    }
    result = subprocess.run(
        ["bash", str(SYNC_SCRIPT), "--execute"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    count = int(call_file.read_text()) if call_file.exists() else 0
    sleeps = [int(value) for value in sleep_file.read_text().splitlines()] if sleep_file.exists() else []
    return result, count, sleeps


def retry_policy_behavior() -> None:
    with tempfile.TemporaryDirectory(prefix="retry-network-contract-", dir=ROOT) as temporary:
        directory = Path(temporary)
        transient, count, sleeps = helper_case("transient", directory)
        assert transient.returncode == 0, transient.stdout + transient.stderr
        assert count == 3, count
        assert len(sleeps) == 2 and 10 <= sleeps[0] <= 20 and 20 <= sleeps[1] <= 40, sleeps
        assert "recovered" in transient.stdout
        print(f"shared retry: attempts={count}, backoff={sleeps} (exit code: {transient.returncode})")

        for mode in ("auth", "missing"):
            failed, count, sleeps = helper_case(mode, directory)
            assert failed.returncode != 0, failed.stdout + failed.stderr
            assert count == 1, count
            assert sleeps == [], sleeps
            print(f"shared {mode} failure: attempts={count} (exit code: {failed.returncode})")

        pull, count, sleeps = sync_pull_case("transient", directory)
        assert pull.returncode == 0, pull.stdout + pull.stderr
        assert count == 3, count
        assert len(sleeps) == 2, sleeps
        print(f"Nexus image pull: attempts={count}, backoff={sleeps} (exit code: {pull.returncode})")

        auth_pull, count, sleeps = sync_pull_case("auth", directory)
        assert auth_pull.returncode != 0, auth_pull.stdout + auth_pull.stderr
        assert count == 1, count
        assert sleeps == [], sleeps
        print(f"Nexus image pull auth refusal: attempts={count} (exit code: {auth_pull.returncode})")


if __name__ == "__main__":
    retry_policy_behavior()
