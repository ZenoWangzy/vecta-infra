#!/usr/bin/env python3
"""Run fetch-vecta-source.sh against a local upstream: cold cache, warm cache, new commit, unknown commit."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GITHUB_SOURCE = "https://github.com/ZenoWangzy/vecta.git"
CACHE_LINE = 'cache="/home/github-runner/.cache/vecta-release-source.git"'


def git(*arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=Cache contract",
         "-c", "user.email=cache-contract@example.invalid", *arguments],
        check=True, text=True, capture_output=True,
    ).stdout.strip()


def main() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        upstream = root / "upstream"
        nested = upstream / "nested" / "deeper" / "migration.sql"
        nested.parent.mkdir(parents=True)
        git("init", "-q", "-b", "main", str(upstream))

        def commit(text: str) -> str:
            nested.write_text(text)
            git("-C", str(upstream), "add", ".")
            git("-C", str(upstream), "commit", "-q", "-m", text.strip())
            return git("-C", str(upstream), "rev-parse", "HEAD")

        first, second = commit("first\n"), commit("second\n")
        scripts = root / "scripts"
        scripts.mkdir()
        script = (ROOT / "scripts/fetch-vecta-source.sh").read_text()
        assert CACHE_LINE in script
        (scripts / "fetch-vecta-source.sh").write_text(
            script.replace(CACHE_LINE, f'cache="{root}/cache/vecta.git"').replace(GITHUB_SOURCE, f"file://{upstream}")
        )
        (scripts / "resilient-fetch.sh").write_text('printf "%s\\n" route >> "$ROUTE_CALLS"\n')
        routes = root / "routes"
        routes.write_text("")

        def fetch(label: str, sha: str) -> subprocess.CompletedProcess[str]:
            workspace = root / label
            workspace.mkdir()
            env = {**os.environ, "SOURCE_SHA": sha, "VECTA_READ_TOKEN": "contract-token", "ROUTE_CALLS": str(routes)}
            return subprocess.run(
                ["bash", str(scripts / "fetch-vecta-source.sh")], cwd=workspace, env=env,
                preexec_fn=lambda: os.umask(0o022), check=False, text=True, capture_output=True,
            )

        def expect(label: str, sha: str, text: str, main_tip: str, network_calls: int) -> None:
            result = fetch(label, sha)
            assert result.returncode == 0, (label, result.stdout, result.stderr)
            assert "contract-token" not in result.stdout + result.stderr, label
            checkout = root / label / "vecta"
            assert git("-C", str(checkout), "rev-parse", "HEAD") == sha, label
            assert git("-C", str(checkout), "rev-parse", "refs/remotes/origin/main") == main_tip, label
            assert git("-C", str(checkout), "remote", "get-url", "origin") == f"file://{upstream}", label
            assert git("-C", str(checkout), "status", "--porcelain", "--untracked-files=all") == "", label
            target = checkout / "nested" / "deeper" / "migration.sql"
            assert target.read_text() == text, label
            assert target.stat().st_mode & 0o777 == 0o644, label
            assert target.parent.stat().st_mode & 0o777 == 0o755, label
            assert len(routes.read_text().splitlines()) == network_calls, label

        expect("cold", second, "second\n", second, 1)
        expect("warm-older", first, "first\n", second, 1)
        third = commit("third\n")
        expect("new-commit", third, "third\n", third, 2)

        git("-C", str(upstream), "switch", "-q", "-c", "side")
        side = commit("side\n")
        git("-C", str(upstream), "switch", "-q", "main")
        for label, sha in (("side", side), ("unknown", "f" * 40)):
            refused = fetch(label, sha)
            assert refused.returncode != 0, label
            assert "source_sha must be an ancestor of the current VectA main HEAD" in refused.stderr, refused.stderr
            assert not (root / label / "vecta").exists(), label
    print("fetch-vecta-source cache contract: PASS")


if __name__ == "__main__":
    main()
