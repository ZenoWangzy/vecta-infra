#!/usr/bin/env python3
"""Regression tests for the exact-SHA VectA Postsubmit evidence gate."""

from __future__ import annotations

import argparse
import contextlib
import http.client
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError


MODULE_PATH = Path(__file__).with_name("verify-vecta-postsubmit.py")
SPEC = importlib.util.spec_from_file_location("verify_vecta_postsubmit", MODULE_PATH)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


SHA = "0123456789abcdef0123456789abcdef01234567"


def run(
    *,
    run_id: int = 10,
    sha: str = SHA,
    branch: str = "main",
    event: str = "push",
    workflow_path: str = ".github/workflows/ci.yml",
    status: str = "completed",
    created_at: str = "2026-08-25T00:00:00Z",
) -> dict[str, object]:
    return {
        "id": run_id,
        "head_sha": sha,
        "head_branch": branch,
        "event": event,
        "path": workflow_path,
        "status": status,
        "created_at": created_at,
    }


def job(
    *,
    job_id: int = 20,
    name: str = "Postsubmit validate",
    status: str = "completed",
    conclusion: str = "success",
) -> dict[str, object]:
    return {
        "id": job_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
    }


class PostsubmitEvidenceTests(unittest.TestCase):
    def find(self, runs: list[dict[str, object]], jobs: dict[int, list[dict[str, object]]]):
        return MODULE.find_evidence(
            runs,
            lambda run_id: jobs.get(run_id, []),
            sha=SHA,
            branch="main",
        )

    def test_accepts_only_completed_successful_exact_job(self) -> None:
        self.assertEqual(self.find([run()], {10: [job()]}), (10, 20))

    def test_accepts_manual_postsubmit_revalidation(self) -> None:
        self.assertEqual(self.find([run(event="workflow_dispatch")], {10: [job()]}), (10, 20))

    def test_rejects_wrong_sha_branch_event_or_status(self) -> None:
        cases = [
            run(sha="f" * 40),
            run(branch="develop"),
            run(event="pull_request"),
            run(event="schedule"),
            run(workflow_path=".github/workflows/pipeline-suites.yml"),
            run(status="in_progress"),
        ]
        for candidate in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.find([candidate], {10: [job()]}))

    def test_rejects_skipped_cancelled_failed_or_incomplete_job(self) -> None:
        cases = [
            job(conclusion="skipped"),
            job(conclusion="cancelled"),
            job(conclusion="failure"),
            job(status="in_progress", conclusion="success"),
            job(name="Build declared packages"),
        ]
        for event in ('push', 'workflow_dispatch'):
            for candidate in cases:
                with self.subTest(event=event, candidate=candidate):
                    self.assertIsNone(self.find([run(event=event)], {10: [candidate]}))

    def test_accepts_exact_sha_train_dispatch(self) -> None:
        train = run(branch="train/b3", event="workflow_dispatch")
        self.assertEqual(self.find([train], {10: [job()]}), (10, 20))

    def test_rejects_train_push_and_lookalike_branches(self) -> None:
        for candidate in [
            run(branch="train/b3", event="push"),
            run(branch="trains/b3", event="workflow_dispatch"),
        ]:
            with self.subTest(candidate=candidate):
                self.assertIsNone(self.find([candidate], {10: [job()]}))

    def test_newest_completed_verdict_wins(self) -> None:
        older = run(run_id=10, branch="train/b3", event="workflow_dispatch", created_at="2026-10-25T15:00:00Z")
        newer = run(run_id=11, created_at="2026-10-25T15:30:00Z")
        self.assertIsNone(self.find([older, newer], {10: [job()], 11: [job(job_id=21, conclusion="failure")]}))
        self.assertEqual(
            self.find([older, newer], {10: [job(conclusion="failure")], 11: [job(job_id=21)]}),
            (11, 21),
        )
        self.assertEqual(
            self.find([older, newer], {10: [job()], 11: [job(job_id=21, conclusion="cancelled")]}),
            (10, 20),
        )

    def test_pending_manual_run_does_not_bury_older_push_success(self) -> None:
        # A revalidation still queued or in flight carries no verdict, so the
        # previous completed success stays the evidence (3603 acceptance:
        # pending must not bury a valid completed result).
        older_push = run(run_id=10, event="push", created_at="2026-08-25T01:00:00Z")
        for pending_status in ("queued", "in_progress"):
            with self.subTest(status=pending_status):
                newer_dispatch = run(
                    run_id=11,
                    event="workflow_dispatch",
                    status=pending_status,
                    created_at="2026-08-25T02:00:00Z",
                )
                self.assertEqual(
                    self.find([older_push, newer_dispatch], {10: [job()], 11: [job(job_id=21)]}),
                    (10, 20),
                )

    def test_uses_an_older_exact_run_when_newest_lacks_the_job(self) -> None:
        newest = run(run_id=11, created_at="2026-08-25T02:00:00Z")
        older = run(run_id=10, created_at="2026-08-25T01:00:00Z")
        self.assertEqual(
            self.find([older, newest], {11: [], 10: [job()]}),
            (10, 20),
        )


class EvidenceQueryTests(unittest.TestCase):
    """The runs query must filter server-side by head_sha.

    Fetching the last 100 completed push runs in full is about 1.2 MB, which a
    slow link truncates (http.client.IncompleteRead), failing the gate for a
    commit whose Postsubmit is green.
    """

    def test_runs_query_filters_by_head_sha(self) -> None:
        recorded: list[tuple[str, dict[str, str]]] = []

        class FakeClient:
            def __init__(self, *, api_url: str, token: str) -> None:
                pass

            def get_json(self, path: str, query: dict[str, str]) -> dict[str, object]:
                recorded.append((path, query))
                if path.endswith("/jobs"):
                    return {"jobs": [job()]}
                if "/compare/" in path:
                    return {"status": "identical"}
                return {"workflow_runs": [run()]}

        original = MODULE.GitHubClient
        MODULE.GitHubClient = FakeClient
        try:
            evidence = MODULE.verify(
                repo="ZenoWangzy/vecta",
                sha=SHA,
                branch="main",
                token="t",
                api_url="https://api.github.com",
            )
        finally:
            MODULE.GitHubClient = original

        self.assertEqual(evidence, MODULE.EvidenceResult(10, 20, SHA))
        runs_query = next(q for path, q in recorded if path.endswith("/actions/workflows/ci.yml/runs"))
        self.assertEqual(runs_query.get("head_sha"), SHA)

    def test_manual_evidence_query_uses_ci_workflow_without_push_filter(self) -> None:
        recorded: list[tuple[str, dict[str, str]]] = []

        class FakeClient:
            def __init__(self, **kwargs) -> None:
                pass

            def get_json(self, path, query):
                recorded.append((path, query))
                if path.endswith('/jobs'):
                    return {'jobs': [job()]}
                if '/compare/' in path:
                    return {'status': 'identical'}
                if path.endswith('/actions/workflows/ci.yml/runs') and 'event' not in query:
                    return {'workflow_runs': [run(event='workflow_dispatch')]}
                return {'workflow_runs': []}

        original = MODULE.GitHubClient
        MODULE.GitHubClient = FakeClient
        try:
            result = MODULE.verify(repo='ZenoWangzy/vecta', sha=SHA, branch='main', token='fixture', api_url='https://api.github.com')
        finally:
            MODULE.GitHubClient = original
        self.assertEqual(result, MODULE.EvidenceResult(10, 20, SHA))
        query = next(query for path, query in recorded if path.endswith('/runs'))
        self.assertEqual(query, {'head_sha': SHA, 'per_page': '100'})

    def test_train_evidence_builds_only_a_sha_main_reached(self) -> None:
        for status, accepted in [('identical', True), ('ahead', True), ('behind', False), ('diverged', False)]:
            class FakeClient:
                def __init__(self, **kwargs) -> None:
                    pass

                def get_json(self, path, query):
                    if '/compare/' in path:
                        assert path.endswith(f'/compare/{SHA}...main')
                        assert query == {'per_page': '1', 'page': '2'}
                        return {'status': status}
                    if path.endswith('/jobs'):
                        return {'jobs': [job()]}
                    return {'workflow_runs': [run(branch='train/b3', event='workflow_dispatch')]}

            original = MODULE.GitHubClient
            MODULE.GitHubClient = FakeClient
            try:
                with self.subTest(status=status):
                    if accepted:
                        self.assertEqual(
                            MODULE.verify(repo='ZenoWangzy/vecta', sha=SHA, branch='main', token='t', api_url='https://api.github.com'),
                            MODULE.EvidenceResult(10, 20, SHA),
                        )
                    else:
                        with self.assertRaises(MODULE.EvidenceError):
                            MODULE.verify(repo='ZenoWangzy/vecta', sha=SHA, branch='main', token='t', api_url='https://api.github.com')
            finally:
                MODULE.GitHubClient = original

    def test_unreadable_evidence_and_invalid_requested_identity_fail_closed(self) -> None:
        reads = []
        class UnreadableClient:
            def __init__(self, **kwargs) -> None:
                pass

            def get_json(self, path, query):
                reads.append(path)
                raise MODULE.EvidenceError('fixture unreadable')

        original = MODULE.GitHubClient
        MODULE.GitHubClient = UnreadableClient
        try:
            for sha, branch in [(SHA, 'main'), (SHA[:12], 'main'), (SHA, 'develop')]:
                before = len(reads)
                with self.subTest(sha=sha, branch=branch), self.assertRaises(MODULE.EvidenceError):
                    MODULE.verify(repo='ZenoWangzy/vecta', sha=sha, branch=branch, token='fixture', api_url='https://api.github.com')
                self.assertEqual(len(reads), before + (sha == SHA and branch == 'main'))
        finally:
            MODULE.GitHubClient = original


class GitHubRequestRetryTests(unittest.TestCase):
    def test_incomplete_read_retries_then_verify_succeeds(self) -> None:
        calls = 0

        def open_response(request, timeout):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise http.client.IncompleteRead(b"partial", 1)
            if "/compare/" in request.full_url:
                return io.BytesIO(b'{"status":"identical"}')
            if "/actions/workflows/ci.yml/runs?" in request.full_url:
                return io.BytesIO(json.dumps({"workflow_runs": [run()]}).encode())
            if "/actions/runs/10/jobs" in request.full_url:
                return io.BytesIO(json.dumps({"jobs": [job()]}).encode())
            raise AssertionError(f"unexpected request {request.full_url}")

        with patch.object(MODULE, "urlopen", side_effect=open_response), patch("time.sleep"):
            result = MODULE.verify(
                repo="ZenoWangzy/vecta",
                sha=SHA,
                branch="main",
                token="fixture",
                api_url="https://api.github.com",
            )

        self.assertEqual(result, MODULE.EvidenceResult(10, 20, SHA))
        self.assertEqual(calls, 5)

    def test_persistent_incomplete_read_fails_closed_after_three_attempts(self) -> None:
        calls = 0
        error_output = io.StringIO()
        args = argparse.Namespace(
            repo="ZenoWangzy/vecta",
            sha=SHA,
            branch="main",
            vecta_checkout=None,
        )

        def open_incomplete(request, timeout):
            nonlocal calls
            calls += 1
            raise http.client.IncompleteRead(b"partial", 1)

        with (
            patch.object(MODULE, "parse_args", return_value=args),
            patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
            patch.object(MODULE, "urlopen", side_effect=open_incomplete),
            patch("time.sleep"),
            contextlib.redirect_stderr(error_output),
        ):
            exit_code = MODULE.main()

        self.assertEqual(calls, 3)
        self.assertEqual(exit_code, 1)
        self.assertIn("postsubmit evidence rejected:", error_output.getvalue())
        self.assertNotIn("Traceback", error_output.getvalue())

    def test_retries_network_decode_and_http_5xx_errors(self) -> None:
        failures = [
            lambda url: http.client.IncompleteRead(b"partial", 1),
            lambda url: URLError("network down"),
            lambda url: TimeoutError("timed out"),
            lambda url: json.JSONDecodeError("invalid JSON", "", 0),
            lambda url: HTTPError(url, 503, "service unavailable", None, io.BytesIO()),
        ]

        for failure in failures:
            with self.subTest(failure=failure):
                calls = 0

                def open_once_then_succeed(request, timeout):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise failure(request.full_url)
                    return io.BytesIO(b'{"ok":true}')

                with patch.object(MODULE, "urlopen", side_effect=open_once_then_succeed), patch("time.sleep"):
                    self.assertEqual(
                        MODULE.GitHubClient(api_url="https://api.github.com", token="fixture").get_json(
                            "/retry", {}
                        ),
                        {"ok": True},
                    )
                self.assertEqual(calls, 2)

    def test_auth_and_not_found_errors_are_not_retried(self) -> None:
        client = MODULE.GitHubClient(api_url="https://api.github.com", token="fixture")
        for status in (401, 403, 404):
            with self.subTest(status=status):
                calls = 0

                def reject_request(request, timeout):
                    nonlocal calls
                    calls += 1
                    raise HTTPError(request.full_url, status, "rejected", None, io.BytesIO())

                with patch.object(MODULE, "urlopen", side_effect=reject_request), patch("time.sleep"):
                    with self.assertRaises(MODULE.EvidenceError):
                        client.get_json("/protected", {})
                self.assertEqual(calls, 1)


class LastStageCopyPrefixTests(unittest.TestCase):
    def test_follows_final_stage_and_derives_src_from_dist(self) -> None:
        dockerfile = """
FROM node:20 AS builder
COPY packages/foo packages/foo
RUN build

FROM node:20
COPY --from=builder /app/packages/foo/dist packages/foo/dist
COPY --from=builder /app/packages/foo/package.json packages/foo/
COPY --from=builder /usr/local/bin/node /usr/local/bin/node
COPY scripts/entrypoint.sh /app/entrypoint.sh
"""
        self.assertEqual(
            sorted(MODULE._last_stage_copy_prefixes(dockerfile)),
            sorted(
                [
                    "packages/foo",
                    "packages/foo/src",
                    "packages/foo/package.json",
                    "scripts/entrypoint.sh",
                ]
            ),
        )

    def test_follows_from_and_numbered_stages_but_skips_unrelated_stages(self) -> None:
        dockerfile = """
FROM node AS base
ADD shared/ /app/shared/
FROM node AS unused
COPY unrelated/ /app/
FROM base AS builder
COPY build/ /app/build/
FROM node
COPY --from=2 /app/build /app/build
"""
        prefixes = MODULE._last_stage_copy_prefixes(dockerfile)
        self.assertIn("shared", prefixes)
        self.assertIn("build", prefixes)
        self.assertNotIn("unrelated", prefixes)

    def test_open_webui_build_stage_patches_affect_image(self) -> None:
        dockerfile = (Path(__file__).parent / "fixtures" / "open-webui.Dockerfile").read_text()
        prefixes = [("open-webui", prefix) for prefix in MODULE._last_stage_copy_prefixes(dockerfile)]
        path = "infra/open-webui/source-patches/example.patch"
        self.assertIn(("open-webui", "infra/open-webui/source-patches"), prefixes)
        self.assertEqual(MODULE.diff_affects_image([path], prefixes, set()), [path])


class LoadPrefixTableTests(unittest.TestCase):
    def test_reads_contract_and_dockerfiles_from_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts" / "production-image-contract.json").write_text(
                json.dumps(
                    {"images": [{"name": "demo", "dockerfile": "packages/demo/Dockerfile"}]}
                )
            )
            (root / "packages" / "demo").mkdir(parents=True)
            (root / "packages" / "demo" / "Dockerfile").write_text(
                "FROM node:20\nCOPY packages/demo packages/demo\n"
            )
            prefixes, recipe_paths = MODULE.load_prefix_table(root)
        self.assertIn(("demo", "packages/demo"), prefixes)
        self.assertEqual(
            recipe_paths,
            {"scripts/production-image-contract.json", "packages/demo/Dockerfile"},
        )


class DiffAffectsImageTests(unittest.TestCase):
    def test_matches_prefix_directory_or_recipe_file_only(self) -> None:
        prefixes = [("demo", "packages/demo/src")]
        recipe_paths = {"scripts/production-image-contract.json"}
        paths = [
            "packages/demo/src/index.ts",  # inside the prefix dir -> hit
            "packages/demo/src2/index.ts",  # look-alike prefix -> not a hit
            "docs/readme.md",  # unrelated -> not a hit
            "scripts/production-image-contract.json",  # the recipe itself -> hit
        ]
        self.assertEqual(
            MODULE.diff_affects_image(paths, prefixes, recipe_paths),
            ["packages/demo/src/index.ts", "scripts/production-image-contract.json"],
        )


class SelectEvidencedAncestorTests(unittest.TestCase):
    def test_returns_first_ancestor_with_evidence(self) -> None:
        self.assertEqual(
            MODULE.select_evidenced_ancestor(
                ["a", "b", "c"], lambda s: {"b": (1, 2)}.get(s)
            ),
            ("b", 1, 2),
        )

    def test_returns_none_when_no_ancestor_has_evidence(self) -> None:
        self.assertIsNone(MODULE.select_evidenced_ancestor(["a"], lambda s: None))


class AncestorFallbackVerifyTests(unittest.TestCase):
    """Ticket 141: a tip with no evidence falls back to an evidenced ancestor,
    but only when nothing between that ancestor and the tip is image-affecting.
    """

    SHA_TIP = "1" * 40
    SHA_ANCESTOR = "2" * 40

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        (root / "scripts").mkdir()
        (root / "scripts" / "production-image-contract.json").write_text(
            json.dumps(
                {"images": [{"name": "demo", "dockerfile": "packages/demo/Dockerfile"}]}
            )
        )
        (root / "packages" / "demo").mkdir(parents=True)
        (root / "packages" / "demo" / "Dockerfile").write_text(
            "FROM node:20 AS builder\n"
            "COPY packages/demo packages/demo\n"
            "FROM node:20\n"
            "COPY --from=builder /app/packages/demo/dist packages/demo/dist\n"
        )
        self.vecta_root = root

    def _fake_client(self, files: list[str]) -> type:
        tip, ancestor = self.SHA_TIP, self.SHA_ANCESTOR

        class FakeClient:
            def __init__(self, *, api_url: str, token: str) -> None:
                pass

            def get_json_list(self, path: str, query: dict[str, str]):
                assert path.endswith("/commits")
                assert query["sha"] == tip
                return [{"sha": tip}, {"sha": ancestor}]

            def get_json(self, path: str, query: dict[str, str]):
                if path.endswith("/actions/workflows/ci.yml/runs"):
                    if query["head_sha"] == ancestor:
                        return {"workflow_runs": [run(sha=ancestor)]}
                    return {"workflow_runs": []}
                if path.endswith("/jobs"):
                    return {"jobs": [job()]}
                if "/compare/" in path:
                    return {
                        "status": "ahead",
                        "files": [{"filename": f} for f in files],
                    }
                raise AssertionError(f"unexpected path {path}")

        return FakeClient

    def _verify(self, files: list[str]) -> MODULE.EvidenceResult:
        original = MODULE.GitHubClient
        MODULE.GitHubClient = self._fake_client(files)
        try:
            return MODULE.verify(
                repo="ZenoWangzy/vecta",
                sha=self.SHA_TIP,
                branch="main",
                token="t",
                api_url="https://api.github.com",
                vecta_root=self.vecta_root,
            )
        finally:
            MODULE.GitHubClient = original

    def test_accepts_ancestor_evidence_when_diff_is_docs_only(self) -> None:
        result = self._verify(["README.md", "docs/notes.md"])
        self.assertEqual(result, MODULE.EvidenceResult(10, 20, self.SHA_ANCESTOR))

    def test_rejects_ancestor_evidence_when_diff_touches_an_image_path(self) -> None:
        with self.assertRaises(MODULE.EvidenceError):
            self._verify(["packages/demo/src/index.ts"])

    def test_candidate_without_exact_run_uses_ancestor_or_older_green_without_waiting(self) -> None:
        for live_sha in (self.SHA_ANCESTOR, "3" * 40):
            for files, expected in (
                (["docs/notes.md", ".zenoforge/engine.lock"], self.SHA_TIP),
                (["packages/demo/src/index.ts"], self.SHA_ANCESTOR),
            ):
                with self.subTest(live_sha=live_sha, files=files):
                    args = argparse.Namespace(
                        repo="ZenoWangzy/vecta", sha=None, branch="main",
                        candidate_shas=f"{self.SHA_TIP}\n{self.SHA_ANCESTOR}\n{live_sha}",
                        live_sha=live_sha, vecta_checkout=str(self.vecta_root),
                        wait_seconds=600, poll_seconds=15,
                    )
                    output = io.StringIO()
                    with (
                        patch.object(MODULE, "parse_args", return_value=args),
                        patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
                        patch.object(MODULE, "GitHubClient", self._fake_client(files)),
                        patch.object(MODULE.time, "sleep", side_effect=AssertionError("must not wait")),
                        contextlib.redirect_stdout(output),
                    ):
                        self.assertEqual(MODULE.main(), 0)
                    self.assertIn(f"selected Vecta release source SHA: {expected}", output.getvalue())

    def test_candidate_with_unfinished_exact_run_waits_for_its_evidence(self) -> None:
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with self.subTest(status=status):
                now = [0.0]
                tip = self.SHA_TIP
                base_client = self._fake_client(["packages/demo/src/index.ts"])

                class PendingClient(base_client):
                    def get_json(self, path, query):
                        if path.endswith("/runs") and query["head_sha"] == tip:
                            self_status = "completed" if now[0] else status
                            return {"workflow_runs": [run(sha=tip, status=self_status)]}
                        return super().get_json(path, query)

                args = argparse.Namespace(
                    repo="ZenoWangzy/vecta", sha=None, branch="main",
                    candidate_shas=f"{tip}\n{self.SHA_ANCESTOR}",
                    live_sha=self.SHA_ANCESTOR, vecta_checkout=str(self.vecta_root),
                    wait_seconds=3, poll_seconds=1,
                )
                output = io.StringIO()
                with (
                    patch.object(MODULE, "parse_args", return_value=args),
                    patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
                    patch.object(MODULE, "GitHubClient", PendingClient),
                    patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]),
                    patch.object(MODULE.time, "sleep", side_effect=lambda delay: now.__setitem__(0, now[0] + delay)),
                    contextlib.redirect_stdout(output),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(MODULE.main(), 0)
                self.assertEqual(now[0], 1)
                self.assertIn(f"selected Vecta release source SHA: {tip}", output.getvalue())

    def test_candidate_without_countable_verdict_is_skipped_without_waiting(self) -> None:
        tip = self.SHA_TIP
        base_client = self._fake_client(["packages/demo/src/index.ts"])
        for candidate, jobs in (
            (run(run_id=30, sha=tip), [job(conclusion="cancelled")]),
            (run(run_id=30, sha=tip), [job(conclusion="skipped")]),
            (run(run_id=30, sha=tip, event="pull_request"), [job()]),
            (run(run_id=30, sha=tip), []),
            (run(run_id=30, sha=tip, event="pull_request", status="waiting"), []),
            (run(run_id=30, sha=tip, event="schedule", status="waiting"), []),
            (run(run_id=30, sha="f" * 40, status="waiting"), []),
            (run(run_id=30, sha=tip, branch="develop", status="waiting"), []),
            (run(run_id=30, sha=tip, branch="train/b3", status="waiting"), []),
            (run(run_id=30, sha=tip, workflow_path=".github/workflows/other.yml", status="waiting"), []),
        ):
            for fallback in ("exact-only", "no-ancestor", "image-diff"):
                for live_sha in (self.SHA_ANCESTOR, "3" * 40):
                    with self.subTest(candidate=candidate, jobs=jobs, fallback=fallback, live_sha=live_sha):
                        class CandidateClient(base_client):
                            def get_json(self, path, query):
                                if path.endswith("/runs") and query["head_sha"] == tip:
                                    return {"workflow_runs": [candidate]}
                                if path.endswith("/actions/runs/30/jobs"):
                                    return {"jobs": jobs}
                                return super().get_json(path, query)

                            def get_json_list(self, path, query):
                                if fallback == "no-ancestor":
                                    return []
                                return super().get_json_list(path, query)

                        args = argparse.Namespace(
                            repo="ZenoWangzy/vecta", sha=None, branch="main",
                            candidate_shas=f"{tip}\n{self.SHA_ANCESTOR}\n{live_sha}",
                            live_sha=live_sha,
                            vecta_checkout=None if fallback == "exact-only" else str(self.vecta_root),
                            wait_seconds=600, poll_seconds=15,
                        )
                        output = io.StringIO()
                        with (
                            patch.object(MODULE, "parse_args", return_value=args),
                            patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
                            patch.object(MODULE, "GitHubClient", CandidateClient),
                            patch.object(MODULE.time, "sleep", side_effect=AssertionError("must not wait")),
                            contextlib.redirect_stdout(output),
                            contextlib.redirect_stderr(io.StringIO()),
                        ):
                            self.assertEqual(MODULE.main(), 0)
                        self.assertIn(
                            f"selected Vecta release source SHA: {self.SHA_ANCESTOR}", output.getvalue()
                        )

    def test_failed_exact_candidate_without_safe_ancestor_is_skipped(self) -> None:
        tip = self.SHA_TIP
        base_client = self._fake_client(["packages/demo/src/index.ts"])

        class FailedClient(base_client):
            def get_json(self, path, query):
                if path.endswith("/runs") and query["head_sha"] == tip:
                    return {"workflow_runs": [run(run_id=30, sha=tip)]}
                if path.endswith("/actions/runs/30/jobs"):
                    return {"jobs": [job(conclusion="failure")]}
                return super().get_json(path, query)

        args = argparse.Namespace(
            repo="ZenoWangzy/vecta", sha=None, branch="main",
            candidate_shas=f"{tip}\n{self.SHA_ANCESTOR}",
            live_sha=self.SHA_ANCESTOR, vecta_checkout=str(self.vecta_root),
            wait_seconds=600, poll_seconds=15,
        )
        output = io.StringIO()
        with (
            patch.object(MODULE, "parse_args", return_value=args),
            patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
            patch.object(MODULE, "GitHubClient", FailedClient),
            patch.object(MODULE.time, "sleep", side_effect=AssertionError("must not wait")),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(MODULE.main(), 0)
        self.assertIn(f"selected Vecta release source SHA: {self.SHA_ANCESTOR}", output.getvalue())


class PostsubmitEvidenceWaitTests(unittest.TestCase):
    def test_pending_evidence_waits_then_passes(self) -> None:
        calls = 0
        now = [0.0]
        result = MODULE.EvidenceResult(11, 21, SHA)
        status_output = io.StringIO()

        def verify(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise MODULE.EvidencePending(f"Postsubmit validate job for SHA {SHA}")
            return result

        def sleep(seconds: float) -> None:
            now[0] += seconds

        with (
            patch.object(MODULE, "verify", side_effect=verify),
            patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(MODULE.time, "sleep", side_effect=sleep),
            contextlib.redirect_stderr(status_output),
        ):
            actual = MODULE.verify_with_wait(
                repo="ZenoWangzy/vecta",
                sha=SHA,
                branch="main",
                token="fixture",
                api_url="https://api.github.com",
                vecta_root=None,
                wait_seconds=10,
                poll_seconds=2,
            )

        self.assertEqual(actual, result)
        self.assertEqual(calls, 2)
        self.assertIn(f"waiting for Postsubmit validate job for SHA {SHA}", status_output.getvalue())

    def test_live_first_goes_ahead_of_an_unfinished_run_but_not_of_a_missing_or_red_one(self) -> None:
        def outcome(error):
            with (
                patch.object(MODULE, "verify", side_effect=error),
                patch.object(MODULE.time, "sleep"),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                return MODULE.verify_with_wait(wait_seconds=0, poll_seconds=1, live_first=True)

        self.assertIsNone(outcome(MODULE.EvidencePending("running")))
        with self.assertRaises(MODULE.EvidenceTimeout):
            outcome(MODULE.EvidenceMissing("no run"))
        with self.assertRaises(MODULE.EvidenceRejected):
            outcome(MODULE.EvidenceRejected("failed"))

    def test_pending_evidence_times_out_naming_the_missing_job(self) -> None:
        calls = 0
        now = [0.0]
        missing = f"Postsubmit validate job for SHA {SHA}"
        status_output = io.StringIO()

        def verify(**kwargs):
            nonlocal calls
            calls += 1
            raise MODULE.EvidencePending(missing)

        def sleep(seconds: float) -> None:
            now[0] += seconds

        with (
            patch.object(MODULE, "verify", side_effect=verify),
            patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(MODULE.time, "sleep", side_effect=sleep),
            contextlib.redirect_stderr(status_output),
        ):
            with self.assertRaises(MODULE.EvidenceTimeout) as caught:
                MODULE.verify_with_wait(
                    repo="ZenoWangzy/vecta",
                    sha=SHA,
                    branch="main",
                    token="fixture",
                    api_url="https://api.github.com",
                    vecta_root=None,
                    wait_seconds=3,
                    poll_seconds=1,
                )

        self.assertEqual(calls, 4)
        self.assertIn(missing, str(caught.exception))
        self.assertIn("timed out waiting for", str(caught.exception))
        self.assertIn("waiting for Postsubmit validate", status_output.getvalue())


class ReviewRoundOnePostsubmitTests(unittest.TestCase):
    def test_exact_failure_falls_back_to_green_ancestor_for_docs_only_diff(self) -> None:
        tip = "1" * 40
        ancestor = "2" * 40

        class FailedExactClient:
            def __init__(self, *, api_url: str, token: str) -> None:
                pass

            def get_json(self, path: str, query: dict[str, str]):
                if path.endswith(f"/compare/{tip}...main"):
                    return {"status": "ahead"}
                if path.endswith("/actions/workflows/ci.yml/runs"):
                    sha = query["head_sha"]
                    if sha == tip:
                        return {"workflow_runs": [run(run_id=30, sha=tip)]}
                    return {"workflow_runs": [run(run_id=10, sha=ancestor)]}
                if path.endswith("/actions/runs/30/jobs"):
                    return {"jobs": [job(job_id=40, conclusion="failure")]}
                if path.endswith("/actions/runs/10/jobs"):
                    return {"jobs": [job(job_id=20)]}
                if path.endswith(f"/compare/{ancestor}...{tip}"):
                    return {"status": "ahead", "files": [{"filename": "docs/readme.md"}]}
                raise AssertionError(f"unexpected path {path}")

            def get_json_list(self, path: str, query: dict[str, str]):
                if path.endswith("/commits"):
                    return [{"sha": tip}, {"sha": ancestor}]
                raise AssertionError(f"unexpected path {path}")

        with tempfile.TemporaryDirectory() as tmp:
            vecta_root = Path(tmp)
            (vecta_root / "scripts").mkdir()
            (vecta_root / "scripts" / "production-image-contract.json").write_text(
                json.dumps({"images": [{"name": "demo", "dockerfile": "packages/demo/Dockerfile"}]})
            )
            dockerfile = vecta_root / "packages" / "demo" / "Dockerfile"
            dockerfile.parent.mkdir(parents=True)
            dockerfile.write_text(
                "\n".join(["FROM node:20", "COPY packages/demo packages/demo", ""])
            )

            with patch.object(MODULE, "GitHubClient", FailedExactClient):
                result = MODULE.verify(
                    repo="ZenoWangzy/vecta",
                    sha=tip,
                    branch="main",
                    token="fixture",
                    api_url="https://api.github.com",
                    vecta_root=vecta_root,
                )

        self.assertEqual(result, MODULE.EvidenceResult(10, 20, ancestor))

    def test_selects_newest_green_sha_without_waiting_when_one_exists(self) -> None:
        checked: list[str] = []

        def evidence_for_sha(sha: str) -> MODULE.EvidenceResult:
            checked.append(sha)
            if sha == "head":
                raise MODULE.EvidencePending("head Postsubmit is pending")
            if sha == "red":
                raise MODULE.EvidenceRejected("head Postsubmit failed")
            return MODULE.EvidenceResult(10, 20, sha)

        with patch.object(MODULE.time, "sleep", side_effect=AssertionError("should not wait")):
            selected = MODULE.select_newest_green_sha_with_wait(
                ["head", "red", "green", "live", "older"],
                "live",
                evidence_for_sha,
                wait_seconds=600,
                poll_seconds=15,
            )

        self.assertEqual(selected, "green")
        self.assertEqual(checked, ["head", "red", "green"])

    def test_waits_for_evidence_only_when_no_newer_green_sha_exists(self) -> None:
        calls = 0
        now = [0.0]
        status_output = io.StringIO()

        def evidence_for_sha(sha: str) -> MODULE.EvidenceResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise MODULE.EvidencePending("Postsubmit is pending")
            return MODULE.EvidenceResult(11, 21, sha)

        def sleep(seconds: float) -> None:
            now[0] += seconds

        with (
            patch.object(MODULE.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(MODULE.time, "sleep", side_effect=sleep),
            contextlib.redirect_stderr(status_output),
        ):
            selected = MODULE.select_newest_green_sha_with_wait(
                ["pending", "live"],
                "live",
                evidence_for_sha,
                wait_seconds=3,
                poll_seconds=1,
            )

        self.assertEqual(selected, "pending")
        self.assertEqual(calls, 2)
        self.assertIn("no newer-than-live green SHA is available", status_output.getvalue())

    def test_main_maps_evidence_timeout_to_exit_one_with_timeout_summary(self) -> None:
        args = argparse.Namespace(
            repo="ZenoWangzy/vecta",
            sha=SHA,
            branch="main",
            vecta_checkout=None,
            wait_seconds=600,
            poll_seconds=15,
        )
        error_output = io.StringIO()

        with (
            patch.object(MODULE, "parse_args", return_value=args),
            patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
            patch.object(
                MODULE,
                "verify_with_wait",
                side_effect=MODULE.EvidenceTimeout("timed out waiting for Postsubmit validate"),
            ),
            contextlib.redirect_stderr(error_output),
        ):
            exit_code = MODULE.main()

        self.assertEqual(exit_code, 1)
        self.assertEqual(
            error_output.getvalue(),
            "postsubmit evidence wait timed out: timed out waiting for Postsubmit validate\n",
        )

    def test_prebuild_needs_the_sha_on_main_but_no_evidence(self) -> None:
        args = argparse.Namespace(
            repo="ZenoWangzy/vecta", sha=SHA, branch="main", vecta_checkout=None, before_postsubmit=True
        )
        for status, expected in (("ahead", 0), ("identical", 0), ("diverged", 1), ("behind", 1)):
            paths: list[str] = []

            class FakeClient:
                def __init__(self, **kwargs) -> None:
                    pass

                def get_json(self, path, query):
                    paths.append(path)
                    return {"status": status}

            with (
                self.subTest(status=status),
                patch.object(MODULE, "parse_args", return_value=args),
                patch.object(MODULE, "GitHubClient", FakeClient),
                patch.dict(os.environ, {"VECTA_READ_TOKEN": "fixture"}),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(MODULE.main(), expected)
                self.assertEqual(len(paths), 1)
                self.assertIn("/compare/", paths[0])


if __name__ == "__main__":
    unittest.main()
