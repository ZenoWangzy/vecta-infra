#!/usr/bin/env python3
"""Require a successful exact-SHA VectA Postsubmit job before image builds.

Ticket 141: a non-code commit (typically `[skip ci]`) at main's tip never
gets its own Postsubmit run, which used to deadlock every promotion once it
landed at HEAD -- the tip has no evidence and never will, and the commit
that does have evidence isn't the tip. `verify()` now falls back to the
newest ancestor commit that does carry exact-SHA evidence, but only when
the diff between that ancestor and the requested sha touches no path a
production Dockerfile's final stage or its dependencies copy into an image. That
path->image mapping (`load_prefix_table`) is re-derived from
scripts/production-image-contract.json and its Dockerfiles on every call,
never a hand-copied table that can silently go stale. It's a lean port of
the same idea in vecta's
.scratch/fruit-v41-daily-reconciliation/merge-artefacts.sh prefix_table()
-- that script also does far more (production revision probing over SSH,
etc.) which is irrelevant here, so this keeps only the COPY-parsing core.
Unlike that script, it does not exempt test files inside a /src prefix:
this gate only needs a strict yes/no on "could the image differ", and
erring toward "yes" costs nothing worse than an avoidable exact-SHA wait.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
POSTSUBMIT_JOB_NAME = "Postsubmit validate"
POSTSUBMIT_WORKFLOW_PATH = ".github/workflows/ci.yml"
IMAGE_CONTRACT_PATH = "scripts/production-image-contract.json"
API_REQUEST_TIMEOUT_SECONDS = 30
API_REQUEST_ATTEMPTS = 3
MAX_RELEASE_CANDIDATES = 30
# ponytail: one page of ancestor history covers every deadlock actually
# seen (the tip is one or two non-code commits past real evidence).
# Paginate further only if a real gap is ever observed deeper than this.
MAX_ANCESTOR_LOOKBACK = 100
# GitHub's compare API caps the files list; past that we can't prove the
# diff is image-safe, so treat it as image-affecting rather than guess.
MAX_COMPARABLE_FILES = 300


class EvidenceError(RuntimeError):
    """The requested release evidence is missing or cannot be verified."""


class EvidencePending(EvidenceError):
    """The evidence job has not produced a completed verdict yet."""


class EvidenceMissing(EvidencePending):
    """No exact-SHA verdict or pending run exists, and ancestor evidence is unsafe."""


class EvidenceRejected(EvidenceError):
    """The exact-SHA evidence job completed without success."""


class EvidenceTimeout(EvidenceError):
    """Evidence stayed pending until the configured deadline."""


class EvidenceResult(NamedTuple):
    run_id: int
    job_id: int
    sha: str  # the commit that actually carries the Postsubmit evidence


def _is_evidence_run(run: dict[str, Any], *, sha: str, branch: str) -> bool:
    head_branch = str(run.get("head_branch") or "")
    event = run.get("event")
    return (
        run.get("head_sha") == sha
        and run.get("path") == POSTSUBMIT_WORKFLOW_PATH
        and (
            (head_branch == branch and event in {"push", "workflow_dispatch"})
            or (head_branch.startswith("train/") and event == "workflow_dispatch")
        )
    )


def find_evidence_verdict(
    runs: list[dict[str, Any]],
    jobs_for_run: Callable[[int], list[dict[str, Any]]],
    *,
    sha: str,
    branch: str,
) -> tuple[int, int, str] | None:
    """Return the newest completed exact Postsubmit job verdict, if any.

    A main push/dispatch run or an exact-SHA train/* dispatch (vecta's merge
    train validates the batch SHA before main fast-forwards to it) counts. The
    newest run whose Postsubmit job completed decides: an older success cannot
    override a newer failure. Runs without a completed, non-skipped,
    non-cancelled Postsubmit job carry no verdict and are passed over.
    """

    candidates = sorted(
        (
            run
            for run in runs
            if _is_evidence_run(run, sha=sha, branch=branch)
            and run.get("status") == "completed"
        ),
        key=lambda run: str(run.get("created_at", "")),
        reverse=True,
    )
    for run in candidates:
        run_id = run.get("id")
        if not isinstance(run_id, int):
            continue
        for job in jobs_for_run(run_id):
            if (
                job.get("name") != POSTSUBMIT_JOB_NAME
                or job.get("status") != "completed"
                or job.get("conclusion") in {"skipped", "cancelled"}
            ):
                continue
            conclusion = job.get("conclusion")
            if isinstance(job.get("id"), int) and isinstance(conclusion, str) and conclusion:
                return run_id, job["id"], conclusion
    return None


def find_evidence(
    runs: list[dict[str, Any]],
    jobs_for_run: Callable[[int], list[dict[str, Any]]],
    *,
    sha: str,
    branch: str,
) -> tuple[int, int] | None:
    """Return the newest exact Postsubmit run/job pair if it passed."""
    verdict = find_evidence_verdict(runs, jobs_for_run, sha=sha, branch=branch)
    if verdict is not None and verdict[2] == "success":
        return verdict[0], verdict[1]
    return None


def _last_stage_copy_prefixes(dockerfile_text: str) -> list[str]:
    """Collect COPY/ADD sources from the final stage and its dependencies.

    Keep the existing /app and dist-to-src mapping for stage copies, while
    following named and numbered stages to their build-context inputs.
    """
    stages: list[tuple[list[str], list[str]]] = []
    names: dict[str, int] = {}
    for line in dockerfile_text.splitlines():
        match = re.match(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", line, re.IGNORECASE)
        if match:
            base, name = match.groups()
            stages.append(([], [base]))
            if name:
                names[name.lower()] = len(stages) - 1
            continue
        match = re.match(r"^\s*(?:COPY|ADD)\s+(.*)$", line, re.IGNORECASE)
        if not match or not stages:
            continue
        from_stage: str | None = None
        args: list[str] = []
        for token in match.group(1).split():
            if token.startswith("--from="):
                from_stage = token[len("--from=") :]
            elif not token.startswith("--"):
                args.append(token)
        if len(args) < 2:
            continue
        if from_stage is not None:
            stages[-1][1].append(from_stage)
        for source in args[:-1]:
            prefix = source
            if from_stage is not None:
                if not prefix.startswith("/app/"):
                    continue
                prefix = prefix[len("/app/") :]
                if prefix.endswith("/dist"):
                    prefix = prefix[: -len("/dist")] + "/src"
            prefix = prefix.rstrip("/")
            if prefix:
                stages[-1][0].append(prefix)

    prefixes: list[str] = []
    pending = [len(stages) - 1] if stages else []
    visited: set[int] = set()
    while pending:
        index = pending.pop()
        if index in visited:
            continue
        visited.add(index)
        sources, dependencies = stages[index]
        prefixes.extend(sources)
        for dependency in dependencies:
            target = names.get(dependency.lower())
            if dependency.isdigit():
                target = int(dependency)
            if target is not None and 0 <= target < index:
                pending.append(target)
    return prefixes


def load_prefix_table(vecta_root: Path) -> tuple[list[tuple[str, str]], set[str]]:
    """Derive (image_name, path_prefix) pairs and the build recipe's own files.

    Re-parsed from the contract and its Dockerfiles on every call -- never
    a hand-copied table that can go stale.
    """
    contract_file = vecta_root / IMAGE_CONTRACT_PATH
    contract = json.loads(contract_file.read_text())
    recipe_paths = {IMAGE_CONTRACT_PATH}
    prefixes: list[tuple[str, str]] = []
    for image in contract["images"]:
        dockerfile_rel = image["dockerfile"]
        recipe_paths.add(dockerfile_rel)
        text = (vecta_root / dockerfile_rel).read_text()
        prefixes.extend(
            (image["name"], prefix) for prefix in _last_stage_copy_prefixes(text)
        )
    return prefixes, recipe_paths


def diff_affects_image(
    paths: Iterable[str],
    prefixes: list[tuple[str, str]],
    recipe_paths: set[str],
) -> list[str]:
    """Paths (in input order) that would change a built image's content.

    A path affects an image if a Dockerfile's final stage or a dependency copies it
    (exact prefix match or inside a prefix directory), or if it's the
    build recipe itself (the contract or one of its Dockerfiles) -- a
    changed recipe invalidates any classification derived from it.
    """
    hits = []
    for path in paths:
        if path in recipe_paths or any(
            path == prefix or path.startswith(prefix + "/") for _, prefix in prefixes
        ):
            hits.append(path)
    return hits


def select_evidenced_ancestor(
    ancestor_shas: list[str],
    evidence_for_sha: Callable[[str], tuple[int, int] | None],
) -> tuple[str, int, int] | None:
    """First (newest-first) ancestor with exact-SHA evidence, or None."""
    for candidate in ancestor_shas:
        evidence = evidence_for_sha(candidate)
        if evidence is not None:
            return candidate, evidence[0], evidence[1]
    return None


def select_newest_green_sha(
    candidate_shas: list[str],
    live_sha: str,
    evidence_for_sha: Callable[[str], EvidenceResult],
) -> tuple[str | None, str | None]:
    """Select the first evidenced SHA newer than live, retaining newest pending SHA."""
    saw_newer_sha = False
    pending_sha = None
    for candidate_sha in candidate_shas:
        if candidate_sha == live_sha:
            return (None, pending_sha) if pending_sha else (live_sha, None)
        saw_newer_sha = True
        try:
            evidence_for_sha(candidate_sha)
        except EvidencePending:
            if pending_sha is None:
                pending_sha = candidate_sha
        except EvidenceRejected:
            continue
        else:
            return candidate_sha, None
    return (None, pending_sha) if saw_newer_sha else (live_sha, None)


def select_newest_green_sha_with_wait(
    candidate_shas: list[str],
    live_sha: str,
    evidence_for_sha: Callable[[str], EvidenceResult],
    *,
    wait_seconds: int,
    poll_seconds: int,
) -> str:
    if wait_seconds < 0 or poll_seconds <= 0:
        raise EvidenceError("wait_seconds must be non-negative and poll_seconds must be positive")
    deadline = time.monotonic() + wait_seconds
    while True:
        selected_sha, pending_sha = select_newest_green_sha(
            candidate_shas, live_sha, evidence_for_sha
        )
        if selected_sha is not None:
            return selected_sha
        if pending_sha is None:
            raise EvidenceError(
                f"no successful exact-SHA {POSTSUBMIT_JOB_NAME!r} job newer than live SHA {live_sha}"
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise EvidenceTimeout(
                f"timed out waiting for a successful exact-SHA {POSTSUBMIT_JOB_NAME!r} "
                f"job newer than live SHA {live_sha}; latest pending SHA is {pending_sha}"
            )
        delay = min(poll_seconds, remaining)
        print(
            f"waiting for {POSTSUBMIT_JOB_NAME} on SHA {pending_sha}; no newer-than-live "
            f"green SHA is available; checking again in {delay:g}s "
            f"(timeout in {remaining:.0f}s)",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(delay)
        try:
            evidence_for_sha(pending_sha)
        except EvidencePending:
            if time.monotonic() >= deadline:
                raise EvidenceTimeout(
                    f"timed out waiting for a successful exact-SHA {POSTSUBMIT_JOB_NAME!r} "
                    f"job newer than live SHA {live_sha}; latest pending SHA is {pending_sha}"
                )
            continue
        except EvidenceRejected:
            continue
        return pending_sha


class GitHubClient:
    def __init__(self, *, api_url: str, token: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.token = token

    def _request(self, path: str, query: dict[str, str]) -> Any:
        url = f"{self.api_url}{path}?{urlencode(query)}"
        request = Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "vecta-infra-postsubmit-gate",
            },
        )
        last_error: Exception | None = None
        for attempt in range(API_REQUEST_ATTEMPTS):
            try:
                with urlopen(request, timeout=API_REQUEST_TIMEOUT_SECONDS) as response:
                    return json.load(response)
            except HTTPError as error:
                if not 500 <= error.code < 600:
                    raise EvidenceError("GitHub evidence API request failed") from error
                last_error = error
            except (
                http.client.IncompleteRead,
                URLError,
                TimeoutError,
                json.JSONDecodeError,
            ) as error:
                last_error = error
            if attempt + 1 < API_REQUEST_ATTEMPTS:
                time.sleep(0.1 * (attempt + 1))
        raise EvidenceError(
            f"GitHub evidence API request failed after {API_REQUEST_ATTEMPTS} attempts"
        ) from last_error

    def get_json(self, path: str, query: dict[str, str]) -> dict[str, Any]:
        payload = self._request(path, query)
        if not isinstance(payload, dict):
            raise EvidenceError("GitHub evidence API returned an invalid payload")
        return payload

    def get_json_list(self, path: str, query: dict[str, str]) -> list[Any]:
        payload = self._request(path, query)
        if not isinstance(payload, list):
            raise EvidenceError("GitHub evidence API returned an invalid payload")
        return payload


def client_for_main_sha(
    *, repo: str, sha: str, branch: str, token: str, api_url: str
) -> GitHubClient:
    if not REPO_RE.fullmatch(repo):
        raise EvidenceError("repo must be owner/name")
    if not SHA_RE.fullmatch(sha):
        raise EvidenceError("sha must be a full lowercase Git SHA")
    if branch != "main":
        raise EvidenceError("branch must be main")
    if not token:
        raise EvidenceError("VECTA_READ_TOKEN is required")

    client = GitHubClient(api_url=api_url, token=token)

    # Train evidence is produced before main contains the SHA; only a SHA that
    # main reached may be built.
    on_main = client.get_json(
        f"/repos/{repo}/compare/{sha}...{branch}",
        {"per_page": "1", "page": "2"},
    )
    if on_main.get("status") not in {"ahead", "identical"}:
        raise EvidenceError(
            f"{sha} is not on {branch} (compare status={on_main.get('status')!r})"
        )
    return client


def verify(
    *,
    repo: str,
    sha: str,
    branch: str,
    token: str,
    api_url: str,
    vecta_root: Path | None = None,
    live_first: bool = False,
) -> EvidenceResult:
    client = client_for_main_sha(
        repo=repo, sha=sha, branch=branch, token=token, api_url=api_url
    )

    def runs_for(candidate_sha: str) -> list[dict[str, Any]]:
        # head_sha filters server-side to the runs for this exact commit. Without
        # it GitHub returns the last 100 completed runs in full — about 1.2 MB
        # — to find the one or two that matter, and on a slow link that response
        # arrives truncated (http.client.IncompleteRead), failing the gate for a
        # commit whose Postsubmit is green. Retain the exact-SHA filter, including
        # pending runs so absence is distinct from work in flight; manual and
        # train revalidations are included. find_evidence re-checks
        # identity/branch/event/job.
        payload = client.get_json(
            f"/repos/{repo}/actions/workflows/ci.yml/runs",
            {
                "head_sha": candidate_sha,
                "per_page": "100",
            },
        )
        runs = payload.get("workflow_runs")
        if not isinstance(runs, list):
            raise EvidenceError("GitHub evidence API omitted workflow_runs")
        return runs

    def jobs_for_run(run_id: int) -> list[dict[str, Any]]:
        payload = client.get_json(
            f"/repos/{repo}/actions/runs/{run_id}/jobs",
            {"filter": "latest", "per_page": "100"},
        )
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise EvidenceError("GitHub evidence API omitted jobs")
        return jobs

    exact_runs = [
        run for run in runs_for(sha) if _is_evidence_run(run, sha=sha, branch=branch)
    ]
    missing_evidence = (
        EvidencePending
        if any(run.get("status") != "completed" for run in exact_runs)
        else EvidenceMissing
    )
    exact_verdict = find_evidence_verdict(
        exact_runs, jobs_for_run, sha=sha, branch=branch
    )
    if exact_verdict is not None:
        run_id, job_id, conclusion = exact_verdict
        if conclusion == "success":
            return EvidenceResult(run_id, job_id, sha)
        missing_evidence = EvidenceRejected
        if vecta_root is None:
            raise EvidenceRejected(
                f"exact-SHA {POSTSUBMIT_JOB_NAME!r} job concluded {conclusion!r}"
            )

    if vecta_root is None or (live_first and missing_evidence is EvidencePending):
        raise missing_evidence(
            f"successful exact-SHA {POSTSUBMIT_JOB_NAME!r} job for SHA {sha}"
        )

    ancestors_payload = client.get_json_list(
        f"/repos/{repo}/commits",
        {"sha": sha, "per_page": str(MAX_ANCESTOR_LOOKBACK)},
    )
    ancestor_shas = [
        commit["sha"]
        for commit in ancestors_payload
        if isinstance(commit, dict) and isinstance(commit.get("sha"), str)
    ]
    if ancestor_shas and ancestor_shas[0] == sha:
        ancestor_shas = ancestor_shas[1:]  # sha itself, already checked above

    selected = select_evidenced_ancestor(
        ancestor_shas,
        lambda candidate: find_evidence(
            runs_for(candidate), jobs_for_run, sha=candidate, branch=branch
        ),
    )
    if selected is None:
        raise missing_evidence(
            f"successful exact-SHA {POSTSUBMIT_JOB_NAME!r} job for SHA {sha} "
            f"(checked {len(ancestor_shas)} ancestors)"
        )
    ancestor_sha, run_id, job_id = selected

    compare = client.get_json(f"/repos/{repo}/compare/{ancestor_sha}...{sha}", {})
    if compare.get("status") != "ahead":
        raise EvidenceError(
            f"ancestor {ancestor_sha} is not a strict ancestor of {sha} "
            f"(compare status={compare.get('status')!r})"
        )
    files = compare.get("files")
    if not isinstance(files, list):
        raise EvidenceError(
            f"GitHub compare API omitted files for {ancestor_sha}...{sha}"
        )
    if len(files) >= MAX_COMPARABLE_FILES:
        raise EvidenceError(
            f"{ancestor_sha}...{sha} touches {len(files)} files, too many to "
            "prove none are image-affecting"
        )
    paths = [
        entry["filename"]
        for entry in files
        if isinstance(entry, dict) and isinstance(entry.get("filename"), str)
    ]
    if len(paths) != len(files):
        raise EvidenceError(
            f"GitHub compare API returned a malformed file entry for "
            f"{ancestor_sha}...{sha}"
        )

    prefixes, recipe_paths = load_prefix_table(vecta_root)
    offending = diff_affects_image(paths, prefixes, recipe_paths)
    if offending:
        raise missing_evidence(
            f"ancestor {ancestor_sha} has postsubmit evidence but "
            f"the exact-SHA {POSTSUBMIT_JOB_NAME!r} job for {sha} is still missing; "
            "image-affecting path(s) are not covered by ancestor evidence: "
            + ", ".join(offending[:10])
            + (" ..." if len(offending) > 10 else "")
        )

    return EvidenceResult(run_id, job_id, ancestor_sha)


def verify_with_wait(
    *, wait_seconds: int, poll_seconds: int, live_first: bool = False, **kwargs: Any
) -> EvidenceResult | None:
    if wait_seconds < 0 or poll_seconds <= 0:
        raise EvidenceError("wait_seconds must be non-negative and poll_seconds must be positive")
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return verify(live_first=live_first, **kwargs)
        except EvidencePending as error:
            if live_first and not isinstance(error, EvidenceMissing):
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise EvidenceTimeout(f"timed out waiting for {error}") from error
            delay = min(poll_seconds, remaining)
            print(
                f"waiting for {error}; checking again in {delay:g}s "
                f"(timeout in {remaining:.0f}s)",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha")
    parser.add_argument(
        "--candidate-shas",
        help="newline-separated first-parent candidates for normal release selection",
    )
    parser.add_argument("--live-sha")
    parser.add_argument("--branch", required=True)
    parser.add_argument("--wait-seconds", type=int, default=600)
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument(
        "--vecta-checkout",
        default=None,
        help=(
            "Local VectA checkout at --sha, used to fall back to the newest "
            "evidenced ancestor when --sha itself (e.g. a [skip ci] commit) "
            "has none. Omit to require exact-SHA evidence only."
        ),
    )
    parser.add_argument(
        "--before-postsubmit",
        action="store_true",
        help=(
            "Image prebuild only: require --sha to be on main and do not wait for "
            "Postsubmit. A release checks the evidence itself before it deploys."
        ),
    )
    parser.add_argument(
        "--live-first",
        action="store_true",
        help=(
            "Do not wait for a Postsubmit run that is still in progress. A run that "
            "already failed still stops the release."
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        token = os.environ.get("VECTA_READ_TOKEN", "")
        api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
        candidate_shas_arg = getattr(args, "candidate_shas", None)
        if candidate_shas_arg is not None:
            if getattr(args, "sha", None):
                raise EvidenceError("--sha cannot be combined with --candidate-shas")
            live_sha = getattr(args, "live_sha", None)
            if not isinstance(live_sha, str) or not SHA_RE.fullmatch(live_sha):
                raise EvidenceError("--live-sha must be a full lowercase Git SHA")
            candidate_shas = [sha.strip() for sha in candidate_shas_arg.splitlines() if sha.strip()]
            if len(candidate_shas) > MAX_RELEASE_CANDIDATES:
                raise EvidenceError(
                    f"--candidate-shas is limited to {MAX_RELEASE_CANDIDATES} commits"
                )
            if any(not SHA_RE.fullmatch(sha) for sha in candidate_shas):
                raise EvidenceError("--candidate-shas must contain full lowercase Git SHAs")

            evidence_cache: dict[str, EvidenceResult | EvidenceRejected] = {}

            def evidence_for_sha(candidate_sha: str) -> EvidenceResult:
                cached = evidence_cache.get(candidate_sha)
                if isinstance(cached, EvidenceRejected):
                    raise cached
                if cached is not None:
                    return cached
                try:
                    result = verify(
                        repo=args.repo,
                        sha=candidate_sha,
                        branch=args.branch,
                        token=token,
                        api_url=api_url,
                        vecta_root=Path(args.vecta_checkout) if args.vecta_checkout else None,
                    )
                except EvidenceMissing as error:
                    rejection = EvidenceRejected(str(error))
                    evidence_cache[candidate_sha] = rejection
                    raise rejection from error
                except EvidenceRejected as error:
                    evidence_cache[candidate_sha] = error
                    raise
                evidence_cache[candidate_sha] = result
                return result

            selected_sha = select_newest_green_sha_with_wait(
                candidate_shas,
                live_sha,
                evidence_for_sha,
                wait_seconds=getattr(args, "wait_seconds", 600),
                poll_seconds=getattr(args, "poll_seconds", 15),
            )
            print(f"selected Vecta release source SHA: {selected_sha}")
            return 0

        sha = getattr(args, "sha", None)
        if not isinstance(sha, str) or not sha:
            raise EvidenceError("either --sha or --candidate-shas is required")
        if getattr(args, "before_postsubmit", False):
            client_for_main_sha(
                repo=args.repo, sha=sha, branch=args.branch, token=token, api_url=api_url
            )
            print(f"prebuild without postsubmit evidence: {sha} is on {args.branch}")
            return 0
        result = verify_with_wait(
            repo=args.repo,
            sha=sha,
            branch=args.branch,
            token=token,
            api_url=api_url,
            vecta_root=Path(args.vecta_checkout) if args.vecta_checkout else None,
            wait_seconds=getattr(args, "wait_seconds", 600),
            poll_seconds=getattr(args, "poll_seconds", 15),
            live_first=getattr(args, "live_first", False),
        )
    except EvidenceTimeout as error:
        print(f"postsubmit evidence wait timed out: {error}", file=sys.stderr)
        return 1
    except EvidenceError as error:
        print(f"postsubmit evidence rejected: {error}", file=sys.stderr)
        return 1
    if result is None:
        print(f"release goes ahead of {POSTSUBMIT_JOB_NAME}: its run for {sha} is not finished")
        return 0
    if result.sha != sha:
        print(
            f"postsubmit evidence verified via ancestor {result.sha} "
            f"(no image-affecting changes between it and {sha}): "
            f"run_id={result.run_id} job_id={result.job_id}"
        )
    else:
        print(
            f"postsubmit evidence verified: run_id={result.run_id} "
            f"job_id={result.job_id}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
