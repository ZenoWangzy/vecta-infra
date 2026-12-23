#!/usr/bin/env python3
"""Static contract for the manually dispatched mypc release workflow."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
RELEASE_PATH = ROOT / ".github/workflows/mypc-release.yml"
BUILD_PATH = ROOT / ".github/workflows/build-mypc-images.yml"
FETCH_SCRIPT_PATH = ROOT / "scripts/fetch-vecta-source.sh"
RELEASE = RELEASE_PATH.read_text()
BUILD = BUILD_PATH.read_text()
GITHUB_VECTA = "https://github.com/ZenoWangzy/vecta.git"
CREDENTIAL_HELPER = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'


def require(fragment: str, source: str = RELEASE) -> None:
    assert fragment in source, fragment


def git_env(rules: list[tuple[str, str]], token: str) -> dict[str, str]:
    env = {**os.environ, "GH_TOKEN": token, "GIT_CONFIG_COUNT": str(len(rules))}
    for index, (key, value) in enumerate(rules):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def git_run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], env=env, text=True, capture_output=True)


def ref_exists(repo: Path, ref: str) -> bool:
    return git_run(["--git-dir", str(repo), "show-ref", "--verify", "-q", ref]).returncode == 0


def git_mechanism_proof() -> None:
    """Fetch reads the warm cache; push goes to the GitHub remote. file:// stands in for GitHub."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        seed, github, cache, work = root / "seed", root / "github.git", root / "cache.git", root / "work"
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        assert git_run(["init", "-q", "-b", "main", str(seed)]).returncode == 0
        assert git_run(["-C", str(seed), *identity, "commit", "-q", "--allow-empty", "-m", "seed"]).returncode == 0
        sha = git_run(["-C", str(seed), "rev-parse", "HEAD"]).stdout.strip()
        for bare in (github, cache):
            assert git_run(["init", "-q", "--bare", str(bare)]).returncode == 0
            assert git_run(["-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main"]).returncode == 0
        # Only the cache has this ref, so a successful fetch proves the read went to the cache.
        assert git_run(["-C", str(seed), "push", "-q", str(cache), f"{sha}:refs/heads/cache-only"]).returncode == 0
        assert git_run(["init", "-q", str(work)]).returncode == 0
        github_url = f"file://{github}"
        assert git_run(["-C", str(work), "remote", "add", "origin", github_url]).returncode == 0

        fixed = [(f"url.{cache}.insteadOf", github_url), (f"url.{github_url}.pushInsteadOf", github_url)]
        env = git_env(fixed, "fake-token")
        fetched = git_run(
            ["-C", str(work), "fetch", "-q", "origin", "refs/heads/cache-only:refs/remotes/origin/cache-only"], env
        )
        assert fetched.returncode == 0, fetched.stderr
        pushed = git_run(["-C", str(work), "push", "-q", "origin", f"{sha}:refs/heads/train/release-572"], env)
        assert pushed.returncode == 0, pushed.stderr
        assert ref_exists(github, "refs/heads/train/release-572"), "push must land on GitHub"
        assert not ref_exists(cache, "refs/heads/train/release-572"), "push must not land in the cache"

        # The insteadOf-only rules that #135 shipped: this is the bug the contract blocks.
        old = git_env([(f"url.{cache}.insteadOf", github_url)], "fake-token")
        assert git_run(["-C", str(work), "push", "-q", "origin", f"{sha}:refs/heads/train/release-old"], old).returncode == 0
        assert ref_exists(cache, "refs/heads/train/release-old"), "old rules send the push into the cache"
        assert not ref_exists(github, "refs/heads/train/release-old")


def credential_fill_proof() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "work"
        assert git_run(["init", "-q", str(work)]).returncode == 0
        env = git_env([("credential.https://github.com.helper", CREDENTIAL_HELPER)], "fake-token")
        result = subprocess.run(
            ["git", "-C", str(work), "credential", "fill"], env=env, text=True,
            input="protocol=https\nhost=github.com\n\n", capture_output=True,
        )
        assert result.returncode == 0, result.stderr
        assert "username=x-access-token" in result.stdout.splitlines(), result.stdout
        assert "password=fake-token" in result.stdout.splitlines(), result.stdout


def parse_workflow_yaml(source: str) -> dict[str, object]:
    if yaml is not None:
        parsed = yaml.safe_load(source)
    else:
        parser = (
            "const YAML = require('yaml'); "
            "const parsed = YAML.parse(require('fs').readFileSync(0, 'utf8')); "
            "process.stdout.write(JSON.stringify(parsed));"
        )
        result = subprocess.run(
            ["node", "-e", parser], input=source, text=True, capture_output=True, check=True
        )
        parsed = json.loads(result.stdout)
    assert isinstance(parsed, dict)
    return parsed


def steps_for(workflow: dict[str, object], job_name: str) -> list[dict[str, object]]:
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    job = jobs[job_name]
    assert isinstance(job, dict)
    steps = job["steps"]
    assert isinstance(steps, list)
    return steps


def release_preparation_workflow_contract(workflow: dict[str, object]) -> None:
    steps = steps_for(workflow, "deploy")
    names = [step.get("name") for step in steps]
    name = "Prepare release tools and pinned Vecta engine pack"
    step = steps[names.index(name)]
    assert names.index("Fetch selected Vecta source and main history") < names.index(name)
    assert names.index(name) < names.index("Prepare authenticated acceptance credentials")
    assert names.index(name) < names.index("Deploy or print dry-run plan")
    assert step.get("if") is None
    assert step.get("env", {}).get("SCOPED_MANIFEST") == "${{ inputs.scoped_manifest }}"
    assert "REQUESTED_IMAGES" not in step.get("env", {})
    run = str(step.get("run", ""))
    publisher = run.index('bash scripts/prepare-scoped-fruit-publisher.sh "$PWD/vecta"')
    engine_fetch = run.index("bash scripts/resilient-fetch.sh")
    engine_build = run.index("bash vecta/.zenoforge/build/engine-sync.sh --build")
    publisher_wait = run.index('wait "$publisher_pid"')
    assert "if [[ -z \"$SCOPED_MANIFEST\" ]]" in run
    assert publisher < engine_fetch < engine_build < publisher_wait
    assert "RELEASE-PREP step=%s seconds=%s rc=%s" in run
    assert "run_timed fruit-publisher" in run
    assert "run_timed engine-fetch" in run
    assert "run_timed engine-pack" in run
    assert '[[ "$publisher_status" -eq 0 ]] || exit "$publisher_status"' in run
    assert '[[ "$engine_status" -eq 0 ]] || exit "$engine_status"' in run


def fruit_publisher_preparation_contract() -> None:
    helper = ROOT / "scripts/prepare-scoped-fruit-publisher.sh"
    source = helper.read_text()
    assert "pnpm --filter '@vecta/fruit-industry-pack...' install" in source
    assert "pnpm --silent --filter-prod '@vecta/fruit-industry-pack^...' build" in source
    assert "platform:publish-v4-workbench" not in source
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        binary = root / "bin"
        home = root / "home"
        checkout = root / "vecta"
        binary.mkdir()
        home.mkdir()
        checkout.mkdir()
        pnpm = binary / "pnpm"
        pnpm.write_text(
            '#!/usr/bin/env bash\nset -e\n'
            'printf "%s\\n" "$*" >> "$HOME/pnpm.log"\n'
            '[[ ! -e "$HOME/fail-pnpm" ]]\n'
            '[[ "$*" != *platform:publish-v4-workbench* ]]\n'
        )
        pnpm.chmod(0o755)
        env = {**os.environ, "PATH": f"{binary}:{os.environ['PATH']}", "HOME": str(home)}
        result = subprocess.run(["bash", str(helper), str(checkout)], env=env, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        calls = (home / "pnpm.log").read_text().splitlines()
        assert len(calls) == 2, calls
        assert " install " in f" {calls[0]} "
        assert calls[1].endswith(" build")
        (home / "fail-pnpm").touch()
        (home / "pnpm.log").unlink()
        failed = subprocess.run(["bash", str(helper), str(checkout)], env=env, text=True, capture_output=True)
        assert failed.returncode != 0, "publisher dependency failure must stop release preparation"
        assert len((home / "pnpm.log").read_text().splitlines()) == 1


class PublisherPreparationTests(unittest.TestCase):
    def test_release_preparation_contract(self) -> None:
        release_preparation_workflow_contract(parse_workflow_yaml(RELEASE))
        fruit_publisher_preparation_contract()

    def test_timed_engine_preparation_calls_exit_on_failure(self) -> None:
        workflow = parse_workflow_yaml(RELEASE)
        steps = steps_for(workflow, "deploy")
        step = next(
            step for step in steps if step.get("name") == "Prepare release tools and pinned Vecta engine pack"
        )
        run = str(step.get("run", ""))
        fetch_start = run.index("run_timed engine-fetch")
        pack_start = run.index("run_timed engine-pack")
        version_start = run.index("vecta_rev()")
        fetch = run[fetch_start:pack_start].rstrip()
        pack = run[pack_start:version_start].rstrip()
        self.assertTrue(fetch.endswith("/home/github-runner/.cache/zenoforge.git || exit"))
        self.assertTrue(pack.endswith('"$SOURCE_SHA" --out "$AGENT_HOME/engine-versions" || exit'))


def release_outcome_workflow_proof(workflow: dict[str, object]) -> None:
    validate_steps = steps_for(workflow, "validate")
    postsubmit = next(
        step for step in validate_steps
        if step.get("name") == "Select newest green Postsubmit SHA and validate source"
    )
    assert postsubmit.get("id") == "postsubmit"
    postsubmit_run = str(postsubmit.get("run", ""))
    for fragment in (
        'tee "$log"',
        "PIPESTATUS[0]",
        'bash scripts/report-postsubmit-failure.sh "$log" "$rc"',
        "exit \"$rc\"",
    ):
        assert fragment in postsubmit_run, fragment
    failure_report = (ROOT / "scripts/report-postsubmit-failure.sh").read_text()
    for fragment in (
        "IncompleteRead",
        "timed out waiting for",
        "等待 Postsubmit validate 完成后重新运行发布工作流",
        "重新运行发布工作流（HTTP 读取已有自动重试）",
        "修复报告的校验问题后重新运行发布工作流",
        "$GITHUB_STEP_SUMMARY",
    ):
        assert fragment in failure_report, fragment

    deploy_steps = steps_for(workflow, "deploy")
    release = next(step for step in deploy_steps if step.get("name") == "Deploy or print dry-run plan")
    release_run = str(release.get("run", ""))
    assert release.get("id") == "release"
    for fragment in (
        'GITHUB_STEP_SUMMARY="$release_summary"',
        "grep -E 'IncompleteRead|TimeoutError|HTTPError|URLError|failed|error' \"$filtered_log\"",
        "重新运行发布工作流（HTTP 读取已有自动重试）",
        "Postsubmit 验证失败",
        "acceptance_hold_only()",
        "write_release_outcome_flags()",
        "release_acceptance_hold=",
        'write_release_outcome_flags "$release_summary" "$release_rc"',
        "release_after_step_failure=",
        "summary_first_line",
        "已上线 ",
        'exit "$release_rc"',
    ):
        assert fragment in release_run, fragment
    deployed_branch = release_run.index("if [[ \"$summary_first_line\" == '已上线 '* ]]; then")
    assert release_run.index('write_release_outcome_flags "$release_summary" "$release_rc"') < deployed_branch
    assert release_run.index("exit 0", deployed_branch) < release_run.index('exit "$release_rc"', deployed_branch)

    cleanup_index = next(i for i, step in enumerate(deploy_steps) if step.get("name") == "Remove authenticated acceptance credentials")
    warning_index = next(i for i, step in enumerate(deploy_steps) if step.get("name") == "Warn when release acceptance is held")
    failure_index = next(i for i, step in enumerate(deploy_steps) if step.get("name") == "Fail job when a release after-step remains incomplete")
    warning_step = deploy_steps[warning_index]
    failure_step = deploy_steps[failure_index]
    assert cleanup_index < warning_index < failure_index
    assert warning_step.get("if") == "always() && steps.release.outputs.release_acceptance_hold == 'true'"
    assert "::warning" in str(warning_step.get("run", ""))
    assert failure_step.get("if") == (
        "always() && steps.release.outputs.release_after_step_failure == 'true' "
        "&& steps.release.outputs.release_acceptance_hold != 'true'"
    )
    assert "exit 1" in str(failure_step.get("run", ""))


def release_source_plan_proof(workflow: dict[str, object]) -> None:
    validate_steps = steps_for(workflow, "validate")
    names = [str(step.get("name", "")) for step in validate_steps]
    select_index = names.index("Select release source SHA")
    live_index = names.index("Resolve latest successful production Deployment SHA")
    fetch_index = names.index("Fetch selected Vecta source and main history")
    evidence_index = names.index("Select newest green Postsubmit SHA and validate source")
    plan_index = names.index("Print diff-derived service plan")
    drift_index = names.index("Verify production file hotfix ancestry")
    assert select_index < live_index < fetch_index < evidence_index < plan_index < drift_index
    drift = validate_steps[drift_index]
    assert drift["env"]["SOURCE_SHA"] == "${{ steps.postsubmit.outputs.sha }}"
    assert drift["env"]["GH_TOKEN"] == "${{ secrets.VECTA_PRODUCTION_READ_TOKEN }}"
    assert workflow["jobs"]["build"]["needs"] == "validate"
    drift_run = drift["run"]
    assert "set -euo pipefail" in drift_run
    assert "/data/ocee/release-drift-carried.tsv" in drift_run
    assert 'release-drift-carried.sh vecta ZenoWangzy/vecta "$SOURCE_SHA"' in drift_run
    comparison = drift_run[drift_run.index('expected="$(awk'):]
    path = "/app/packages/fruit-industry-pack/dist/v4/action-service.js"
    key = f"vecta-fruit-industry-pack-canary\t{path}"
    registry = f"{key}\t9719\t/pr\n{key}\tinstalled_from=8c287c5b4918132e2600996ad1c91703fec09880\t/main"
    registry += "\nimage\tfleet-gateway\tsha256:abc\t9719"
    for label, expected_rc in (("", 1), ("--carried", 0), ("--carried-main", 0)):
        carriers = f"{label}\nvecta-fruit-industry-pack-canary:{path}=/copy" if label else ""
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", comparison],
            env={**os.environ, "registry": registry, "carriers": carriers, "SOURCE_SHA": "c6d1a8ba"},
            capture_output=True, text=True,
        )
        assert result.returncode == expected_rc, (label, result.stderr)

    candidate = validate_steps[evidence_index]
    assert candidate.get("id") == "postsubmit"
    assert candidate.get("timeout-minutes") == 160
    candidate_run = str(candidate.get("run", ""))
    for fragment in (
        "git -C vecta rev-list --first-parent --max-count=30",
        "git -C vecta merge-base --is-ancestor",
        "--candidate-shas",
        "--live-sha",
        "--wait-seconds 600 --poll-seconds 15",
        "bash scripts/report-postsubmit-failure.sh \"$log\" \"$rc\"",
        "git -C vecta checkout --detach \"$selected_sha\"",
        "printf 'sha=%s\\n' \"$selected_sha\" >> \"$GITHUB_OUTPUT\"",
    ):
        assert fragment in candidate_run, fragment

    live = validate_steps[live_index]
    live_run = str(live.get("run", ""))
    assert "deployments?environment=production" in live_run
    assert 'select((try .payload.lane catch null) != "dist-hot-install")' in live_run
    assert "statuses?per_page=1" in live_run
    assert "printf 'sha=%s\\n' \"$live_sha\" >> \"$GITHUB_OUTPUT\"" in live_run

    plan = validate_steps[plan_index]
    assert plan.get("if") == "inputs.scoped_manifest == ''"
    assert plan.get("id") == "plan"
    plan_run = str(plan.get("run", ""))
    for fragment in (
        "--baseline-sha \"$PREVIOUS_SHA\" --plan-only",
        "bash vecta/scripts/release/mypc-release.sh",
        "grep -qE '^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z )?services='",
        "sed -nE 's/^([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z )?services=//p' <<< \"$plan_output\" | tail -n 1",
        "printf 'services=%s\\n' \"$derived_services\" >> \"$GITHUB_OUTPUT\"",
    ):
        assert fragment in plan_run, fragment

    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    validate = jobs["validate"]
    build = jobs["build"]
    assert isinstance(validate, dict) and isinstance(build, dict)
    assert validate.get("outputs", {}).get("source_sha") == "${{ steps.postsubmit.outputs.sha }}"
    assert validate.get("outputs", {}).get("services") == "${{ steps.plan.outputs.services }}"
    assert build.get("with", {}).get("source_sha") == "${{ needs.validate.outputs.source_sha }}"
    expected_services = "${{ inputs.scoped_manifest != '' && inputs.services || needs.validate.outputs.services }}"
    expected_images = "${{ inputs.scoped_manifest != '' && inputs.services || needs.validate.outputs.image_names }}"
    build_if = " ".join(str(build.get("if", "")).split())
    assert build_if == (
        "inputs.dry_run != true && "
        "(inputs.scoped_manifest != '' && inputs.services != '' || "
        "inputs.scoped_manifest == '' && "
        "(needs.validate.outputs.services != '' || needs.validate.outputs.build_full_image_set == 'true'))"
    )
    assert build.get("with", {}).get("image_names") == expected_images
    deploy_step = next(
        step for step in steps_for(workflow, "deploy")
        if step.get("name") == "Deploy or print dry-run plan"
    )
    assert deploy_step.get("env", {}).get("RELEASE_SERVICES") == expected_services


class ReleaseAcceptanceOutcomeTests(unittest.TestCase):
    def run_outcome_probe(self, summary: str, release_rc: int) -> tuple[int, dict[str, str], str]:
        workflow = parse_workflow_yaml(RELEASE)
        release_step = next(
            step for step in steps_for(workflow, "deploy")
            if step.get("name") == "Deploy or print dry-run plan"
        )
        release_run = str(release_step.get("run", ""))
        functions = []
        for name in ("acceptance_hold_only", "write_release_outcome_flags"):
            match = re.search(rf"(?ms)^{re.escape(name)}\(\) \{{\n.*?^\}}", release_run)
            if match:
                functions.append(match.group(0))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary_path = root / "summary.md"
            output_path = root / "output"
            summary_path.write_text(summary)
            env = {**os.environ, "GITHUB_OUTPUT": str(output_path)}
            script = "\n".join(functions) + '\nwrite_release_outcome_flags "$1" "$2"'
            result = subprocess.run(
                ["bash", "-c", script, "outcome-probe", str(summary_path), str(release_rc)],
                env=env,
                text=True,
                capture_output=True,
            )
            flags = {}
            if output_path.exists():
                flags = dict(line.split("=", 1) for line in output_path.read_text().splitlines())
            return result.returncode, flags, result.stderr

    def assert_outcome(self, summary: str, release_rc: int, failure: str, hold: str) -> None:
        result, flags, stderr = self.run_outcome_probe(summary, release_rc)
        self.assertEqual(result, 0, stderr)
        self.assertEqual(flags.get("release_after_step_failure"), failure)
        self.assertEqual(flags.get("release_acceptance_hold"), hold)

    def test_deployed_batch_regression_is_an_acceptance_hold(self) -> None:
        self.assert_outcome(
            "已上线 " + "a" * 40 + "\n"
            "后续步骤未完成：批次验收回归（ACCEPTANCE REGRESSION fail=1）；下一步：修复验收回归后重新运行该 SHA 的验收\n",
            1,
            "true",
            "true",
        )

    def test_deployed_demo_set_regression_hold_is_an_acceptance_hold(self) -> None:
        self.assert_outcome(
            "已上线 " + "b" * 40 + "\n"
            "后续步骤未完成：批次验收 HOLD（DEMO_SET status=regression，cases=source-sha）；下一步：在 WSL 启动 vecta-autopilot-scheduler.service，让 release-events-sync 消费待确认验收事件\n",
            1,
            "true",
            "true",
        )

    def test_deployed_demo_set_hold_is_an_acceptance_hold(self) -> None:
        self.assert_outcome(
            "已上线 " + "c" * 40 + "\n"
            "后续步骤未完成：批次验收 HOLD（DEMO_SET status=hold）；下一步：在 WSL 启动 vecta-autopilot-scheduler.service，让 release-events-sync 消费待确认验收事件\n",
            1,
            "true",
            "true",
        )

    def test_deployed_batch_acceptance_hold_is_an_acceptance_hold(self) -> None:
        self.assert_outcome(
            "已上线 " + "d" * 40 + "\n"
            "后续步骤未完成：批次验收 HOLD（生产 E2E runner unavailable）；下一步：在 WSL 启动 vecta-autopilot-scheduler.service，让 release-events-sync 消费待确认验收事件\n",
            1,
            "true",
            "true",
        )

    def test_deployed_publication_failure_remains_a_job_failure(self) -> None:
        self.assert_outcome(
            "已上线 " + "e" * 40 + "\n"
            "后续步骤未完成：Fruit V4 workbench publication failed；下一步：修复 Fruit V4 发布器错误后重新运行发布工作流\n",
            1,
            "true",
            "false",
        )

    def test_acceptance_hold_with_a_second_failure_remains_a_job_failure(self) -> None:
        self.assert_outcome(
            "已上线 " + "f" * 40 + "\n"
            "后续步骤未完成：批次验收 HOLD（DEMO_SET status=regression）；下一步：消费待确认验收事件\n"
            "后续步骤未完成：批次结果事件未能记账；下一步：修复事件记账\n",
            1,
            "true",
            "false",
        )

    def test_undeployed_release_stays_a_job_failure(self) -> None:
        self.assert_outcome(
            "未上线\n后续步骤未完成：批次验收 HOLD；下一步：处理发布错误\n",
            1,
            "false",
            "false",
        )

    def test_acceptance_hold_warns_and_skips_the_failure_step(self) -> None:
        workflow = parse_workflow_yaml(RELEASE)
        deploy_steps = steps_for(workflow, "deploy")
        warning = next(
            (step for step in deploy_steps if step.get("name") == "Warn when release acceptance is held"),
            None,
        )
        self.assertIsNotNone(warning)
        self.assertEqual(
            warning.get("if"),
            "always() && steps.release.outputs.release_acceptance_hold == 'true'",
        )
        self.assertIn("::warning", str(warning.get("run", "")))
        failure = next(
            step for step in deploy_steps
            if step.get("name") == "Fail job when a release after-step remains incomplete"
        )
        self.assertIn("steps.release.outputs.release_acceptance_hold != 'true'", str(failure.get("if", "")))


def release_acceptance_outcome_tests() -> bool:
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(ReleaseAcceptanceOutcomeTests)
    )
    return result.wasSuccessful()


def main() -> None:
    release = parse_workflow_yaml(RELEASE)
    build = parse_workflow_yaml(BUILD)
    release_preparation_workflow_contract(release)
    fruit_publisher_preparation_contract()
    release_outcome_workflow_proof(release)
    release_source_plan_proof(release)
    if not release_acceptance_outcome_tests():
        raise SystemExit(1)

    for name in ("source_sha", "mode", "services", "dry_run"):
        require(f"      {name}:")
    require("workflow_dispatch:")
    require("type: choice\n        required: true\n        default: release")
    require("          - release\n          - hotfix")
    require("type: boolean")
    require("default: false")
    require("runs-on: [self-hosted, mypc, prod-build]")
    require("environment: production")
    require("source_sha must be a full lowercase 40-character SHA when supplied; required for hotfix or scoped release")
    require("scripts/verify-vecta-postsubmit.py")
    require("--branch main")
    require("--candidate-shas")
    require("--live-sha")
    require("gh api repos/ZenoWangzy/vecta/commits/main --jq .sha")
    require("inputs.source_sha == ''")
    require("source_sha: ${{ steps.postsubmit.outputs.sha }}")
    require("source_sha: ${{ needs.validate.outputs.source_sha }}")
    require("uses: ./.github/workflows/build-mypc-images.yml")
    require("image_names: ${{ inputs.scoped_manifest != '' && inputs.services || needs.validate.outputs.image_names }}")
    require("MYPC_NEXUS_ADMIN_PASSWORD: ${{ secrets.MYPC_NEXUS_ADMIN_PASSWORD }}")
    require("VECTA_READ_TOKEN: ${{ secrets.VECTA_READ_TOKEN }}")
    require("DEPLOY_HOST: root@127.0.0.1")
    require("ssh -o BatchMode=yes -o ConnectTimeout=5 root@127.0.0.1 true")
    require("openssh-client")
    require("bash vecta/scripts/release/mypc-release.sh")
    require("RELEASE_BUILD_ALREADY_COMPLETED:")
    require("$HOME/.vecta-agent/mypc-release")
    require('[[ -e "$AGENT_HOME/FIX-FORWARD" ]] || : > "$AGENT_HOME/FIX-FORWARD"')
    require("secrets.VECTA_PRODUCTION_ACCEPTANCE_ENV")
    require("secrets.VECTA_PRODUCTION_RELEASE_TOKEN")
    require("secrets.VECTA_PRODUCTION_READ_TOKEN")
    require("Remove authenticated acceptance credentials")
    require("inputs.dry_run == true")
    require("without acquiring the production lock or changing containers")
    require("workflow_call:\n    inputs:", BUILD)
    require(
        "secrets:\n      MYPC_NEXUS_ADMIN_PASSWORD:\n        required: true\n"
        "      VECTA_READ_TOKEN:\n        required: true",
        BUILD,
    )
    require("github.event_name == 'workflow_call'", BUILD)

    vecta_checkouts = []
    for job_name in ("validate", "deploy"):
        for step in steps_for(release, job_name):
            options = step.get("with", {})
            if isinstance(options, dict) and options.get("repository") == "ZenoWangzy/vecta":
                vecta_checkouts.append(step)
                assert options.get("fetch-depth") not in (0, "0"), step
    assert not vecta_checkouts, "VectA source must use the shared fetch script, not actions/checkout"

    # actions/checkout has no slow-link retry (runs 44391317843, 44417360328, 44442533925).
    assert "uses: actions/checkout" not in RELEASE, "every GitHub fetch must go through scripts/resilient-fetch.sh"
    # Every GitHub git fetch goes through the shared script; the workflows never call git fetch themselves.
    for source, label in ((RELEASE, "mypc-release.yml"), (BUILD, "build-mypc-images.yml")):
        assert not re.search(r"\bgit\b[^\n]*\bfetch\b", source), label
    # vecta-infra checkout: the script lives in the infra checkout, so validate/deploy fetch it first (curl, bounded).
    for job_name in ("validate", "deploy"):
        infra_checkouts = [
            step for step in steps_for(release, job_name)
            if str(step.get("name", "")).startswith("Checkout infra")
        ]
        assert len(infra_checkouts) == 1, job_name
        assert "uses" not in infra_checkouts[0], infra_checkouts[0]
        infra_step = infra_checkouts[0]
        assert infra_step.get("env", {}).get("FETCH_TOKEN") == "${{ github.token }}", job_name
        infra_run = str(infra_step.get("run", ""))
        for fragment in (
            'boot="$(mktemp)"',
            'https://api.github.com/repos/ZenoWangzy/vecta-infra/contents/scripts/resilient-fetch.sh?ref=$GITHUB_SHA',
            'bash "$boot" https://github.com/ZenoWangzy/vecta-infra.git "$GITHUB_SHA" "$target"',
            'test "$(git -C "$target" rev-parse HEAD)" = "$GITHUB_SHA"',
        ):
            assert fragment in infra_run, (job_name, fragment)
        assert "extraheader" not in infra_run and "git config --global" not in infra_run
    validate_steps = {str(step.get("name", "")): step for step in steps_for(release, "validate")}
    step_budgets = {
        "Checkout infra contract": 18,
        "Fetch selected Vecta source and main history": 30,
    }
    step_cap_total = 0
    for name, minimum in step_budgets.items():
        cap = validate_steps.get(name, {}).get("timeout-minutes")
        assert isinstance(cap, int) and cap >= minimum, (name, cap)
        step_cap_total += cap
    validate_cap = release["jobs"]["validate"].get("timeout-minutes")
    candidate_scan_minutes = 30 * 3 * 3 * 30 / 60
    evidence_wait_minutes = 600 / 60
    final_probe_minutes = 3 * 3 * 30 / 60
    required_with_margin = (
        step_cap_total + candidate_scan_minutes + evidence_wait_minutes + final_probe_minutes + 10
    )
    assert isinstance(validate_cap, int) and validate_cap >= required_with_margin, (
        validate_cap,
        required_with_margin,
    )
    assert validate_steps["Select newest green Postsubmit SHA and validate source"].get("timeout-minutes", 0) >= (
        candidate_scan_minutes + evidence_wait_minutes + final_probe_minutes + 10
    )

    engine_preparation_steps = [
        step for step in steps_for(release, "deploy")
        if step.get("name") == "Prepare release tools and pinned Vecta engine pack"
    ]
    assert len(engine_preparation_steps) == 1
    engine_run = str(engine_preparation_steps[0].get("run", ""))
    assert 'FETCH_TOKEN="$FETCH_TOKEN" bash scripts/resilient-fetch.sh' in engine_run
    assert 'https://github.com/ZenoWangzy/zenoforge "$engine_sha" "$GITHUB_WORKSPACE/zenoforge"' in engine_run
    assert engine_preparation_steps[0].get("env", {}).get("FETCH_TOKEN") == "${{ github.token }}"

    for job_name in ("validate", "deploy"):
        fetch_steps = [
            step for step in steps_for(release, job_name)
            if "bash scripts/fetch-vecta-source.sh" in str(step.get("run", ""))
        ]
        assert len(fetch_steps) == 1, f"{job_name} must fetch VectA source and main history with the shared script"

    engine_build_steps = [
        step for step in steps_for(release, "deploy")
        if step.get("name") == "Prepare release tools and pinned Vecta engine pack"
    ]
    assert len(engine_build_steps) == 1
    engine_build_run = str(engine_build_steps[0].get("run", ""))
    assert 'VECTA_DIR="$GITHUB_WORKSPACE/vecta"' in engine_build_run
    assert 'ZF_TARGET_CHECKOUT="$GITHUB_WORKSPACE/vecta"' in engine_build_run
    # engine-versions persists across runs; picking a dir by name prefix can return an older pack of the same engine pin.
    assert "-print -quit" not in engine_build_run
    assert 'find "$AGENT_HOME/engine-versions"' not in engine_build_run
    assert 'version_dir="$AGENT_HOME/engine-versions/$version_id"' in engine_build_run
    assert "$(vecta_rev .zenoforge/build/pack)" in engine_build_run

    assert FETCH_SCRIPT_PATH.is_file(), FETCH_SCRIPT_PATH
    build_fetch_steps = [
        step for step in steps_for(build, "build")
        if "Download selected VectA source" in str(step.get("name", ""))
    ]
    assert len(build_fetch_steps) == 1
    assert "bash scripts/fetch-vecta-source.sh" in str(build_fetch_steps[0].get("run", ""))

    deploy = RELEASE.split("  deploy:", 1)[1]
    first_deploy_step = deploy.split("    steps:\n", 1)[1].lstrip().splitlines()[0]
    assert first_deploy_step == "- name: Preflight root SSH to local runner"
    assert RELEASE.count("ssh -o BatchMode=yes -o ConnectTimeout=5 root@127.0.0.1 true") == 1
    assert "secrets: inherit" not in RELEASE
    assert "RELEASE_DEPLOY_LOCK_SCRIPT" not in RELEASE
    assert "9222" not in RELEASE
    assert RELEASE.count("run-release.sh") == 1
    assert RELEASE.count("--confirm-unsafe-migrations") == 1
    assert "runs-on: [self-hosted, mypc, prod-build]" in RELEASE
    assert RELEASE.count("secrets.VECTA_PRODUCTION_ACCEPTANCE_ENV") == 1
    assert "secrets.VECTA_RELEASE_TOKEN" not in RELEASE
    # run-release's git_fetch_bounded fetches origin main from GitHub; the runner has no git credential
    # for it, so the deploy step must rewrite that URL to the warm cache, env only, never a gitconfig.
    deploy_run = next(
        str(step.get("run", "")) for step in steps_for(release, "deploy")
        if step.get("name") == "Deploy or print dry-run plan"
    )
    require("cache=/home/github-runner/.cache/vecta-release-source.git", deploy_run)
    require('export GIT_CONFIG_COUNT=3 GIT_CONFIG_KEY_0="url.$cache.insteadOf"', deploy_run)
    require(f"GIT_CONFIG_VALUE_0={GITHUB_VECTA}", deploy_run)
    # insteadOf also rewrites pushes (#135 sent release pushes into the cache). Pushes must go back to GitHub,
    # and GitHub needs a credential that reads GH_TOKEN from the step env.
    require(f"GIT_CONFIG_KEY_1=url.{GITHUB_VECTA}.pushInsteadOf GIT_CONFIG_VALUE_1={GITHUB_VECTA}", deploy_run)
    require(f"GIT_CONFIG_KEY_2=credential.https://github.com.helper GIT_CONFIG_VALUE_2='{CREDENTIAL_HELPER}'", deploy_run)
    assert deploy_run.index("GIT_CONFIG_COUNT") < deploy_run.index("bash vecta/scripts/release/mypc-release.sh")
    git_mechanism_proof()
    credential_fill_proof()
    require('cache="/home/github-runner/.cache/vecta-release-source.git"', FETCH_SCRIPT_PATH.read_text())
    assert "git config --global" not in RELEASE and "extraheader" not in RELEASE
    print("mypc release workflow contract: PASS")


class ReviewRoundTwoWorkflowTests(unittest.TestCase):
    def run_step(self, name, env, scripts):
        workflow = parse_workflow_yaml(RELEASE)
        step = next(step for step in steps_for(workflow, "validate") if step.get("name") == name)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            for relative, content in scripts.items():
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                target.chmod(0o755)
            output = root / "output"
            probe = root / "probe"
            result = subprocess.run(
                ["bash", "-c", step["run"]], cwd=root, text=True, capture_output=True,
                env={**os.environ, "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
                     "GITHUB_OUTPUT": str(output), "RUNNER_TEMP": str(root), "PROBE": str(probe), **env},
            )
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
            return result, outputs, probe.read_text() if probe.exists() else ""

    def run_release_step(self, release_script, filter_script=None):
        workflow = parse_workflow_yaml(RELEASE)
        step = next(
            step for step in steps_for(workflow, "deploy")
            if step.get("name") == "Deploy or print dry-run plan"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release_path = root / "vecta/scripts/release/mypc-release.sh"
            release_path.parent.mkdir(parents=True)
            release_path.write_text(release_script)
            release_path.chmod(0o755)
            if filter_script is not False:
                filter_path = root / "scripts/filter-release-output.py"
                filter_path.parent.mkdir(parents=True)
                if filter_script is None:
                    source_filter = ROOT / "scripts/filter-release-output.py"
                    if source_filter.is_file():
                        filter_path.write_text(source_filter.read_text())
                else:
                    filter_path.write_text(filter_script)
            output = root / "output"
            summary = root / "step-summary.md"
            log_mode_probe = root / "release-log-mode-before"
            release_env = {
                "GH_TOKEN": "fake-token",
                "SOURCE_SHA": "b" * 40,
                "RELEASE_MODE": "release",
                "RELEASE_SERVICES": "",
                "SCOPED_MANIFEST": "",
                "DRY_RUN": "false",
                "LIVE_SHA": "a" * 40,
                "REPO_DIR": str(root / "vecta"),
            }
            result = subprocess.run(
                ["bash", "-c", step["run"]], cwd=root, text=True, errors="replace", capture_output=True,
                env={**os.environ, "GITHUB_OUTPUT": str(output), "GITHUB_WORKSPACE": str(root),
                     "GITHUB_STEP_SUMMARY": str(summary), "RUNNER_TEMP": str(root),
                     "LOG_MODE_PROBE": str(log_mode_probe), **release_env},
            )
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
            summary_text = summary.read_text() if summary.exists() else ""
            log_path = root / "vecta-release-output.log"
            log_mode = log_path.stat().st_mode & 0o777 if log_path.exists() else None
            log_mode_before = int(log_mode_probe.read_text(), 8) if log_mode_probe.exists() else None
            return result, outputs, summary_text, log_mode, log_mode_before, str(root)

    def test_release_output_is_filtered_before_log_and_step_summary(self):
        commit = "a13987654321" + "b" * 28
        digest = "a13987654321" + "c" * 52
        release_script = f'''#!/bin/bash
set -euo pipefail
stat -c '%a' "$RUNNER_TEMP/vecta-release-output.log" > "$LOG_MODE_PROBE"
cat <<'LOG'
account: user@example.com
prefixed: t-1234abcd:user@example.com
quoted: "user@example.com"
mobile: 13800000000
digit-boundary: 913800000000
country-code: +8613800000000 and +86 138 0000 0000
encoded: https://example.test/users/user%40example.com
touching: user@example.com|user@example.com/user@example.com {commit}/user@example.com run_id=1|user@example.com
run-url: https://github.com/o/r/actions/runs/13987654321/job/13987654321
run-json: {{"run_id": 13987654321}}
image: ghcr.io/example/app@sha256:{digest}
run_id=13987654321 job_id=13987654321 commit={commit} time=2026-12-15T12:34:56Z
packages: @vecta/fleet-gateway package@1.2.3 user@users.noreply.github.com
LOG
cat <<'SUMMARY' > "$GITHUB_STEP_SUMMARY"
已上线 {commit}
后续步骤未完成：批次验收 HOLD（user@example.com）
SUMMARY
exit 1
'''
        result, outputs, summary, log_mode, log_mode_before, _ = self.run_release_step(release_script)
        self.assertEqual(result.returncode, 0, result.stderr)
        public_output = result.stdout + summary
        self.assertNotIn("user@example.com", public_output)
        self.assertNotRegex(public_output, r"(?<![0-9])13800000000(?![0-9])")
        self.assertEqual(log_mode, 0o600)
        self.assertEqual(log_mode_before, 0o600)
        self.assertEqual(outputs.get("release_after_step_failure"), "true")
        self.assertEqual(outputs.get("release_acceptance_hold"), "true")
        self.assertEqual(summary.splitlines()[0], "已上线 " + commit)
        self.assertIn("account: <account>", result.stdout)
        self.assertIn("prefixed: t-1234abcd:<account>", result.stdout)
        self.assertIn('quoted: "<account>"', result.stdout)
        self.assertIn("mobile: <phone>", result.stdout)
        self.assertIn("digit-boundary: 913800000000\n", result.stdout)
        self.assertIn("country-code: <phone> and <phone>\n", result.stdout)
        self.assertNotIn("user%40example.com", public_output)
        self.assertIn("touching: <account> <account> <account>\n", result.stdout)
        self.assertIn("run-url: https://github.com/o/r/actions/runs/13987654321/job/13987654321\n", result.stdout)
        self.assertIn('run-json: {"run_id": 13987654321}\n', result.stdout)
        self.assertIn(f"image: ghcr.io/example/app@sha256:{digest}", result.stdout)
        self.assertIn(f"run_id=13987654321 job_id=13987654321 commit={commit} time=2026-12-15T12:34:56Z", result.stdout)
        self.assertIn("@vecta/fleet-gateway package@1.2.3 user@users.noreply.github.com", result.stdout)
        self.assertIn("后续步骤未完成：批次验收 HOLD（<account>）", summary)
        self.assertEqual(result.stdout.count("Filtered account identifiers:"), 1)
        self.assertIn("Filtered account identifiers: 13", result.stdout)

    def test_filter_keeps_undecodable_bytes_and_the_release_umask(self):
        release_script = '''#!/bin/bash
printf 'release umask: %s\\n' "$(umask)"
printf 'before \\xff after user@example.com\\n'
printf '已上线\\n' > "$GITHUB_STEP_SUMMARY"
'''
        old_umask = os.umask(0o022)
        try:
            result, _, _, _, _, _ = self.run_release_step(release_script)
        finally:
            os.umask(old_umask)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("release umask: 0022", result.stdout)
        self.assertIn("after <account>", result.stdout)
        self.assertNotIn("withheld", result.stdout)

    def test_failure_reason_is_filtered_before_it_is_cut(self):
        release_script = '''#!/bin/bash
printf 'failed: %s user@corp.example.com\\n' "$(printf 'x%.0s' {1..222})"
exit 7
'''
        result, _, summary, _, _, _ = self.run_release_step(release_script)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("未上线", summary)
        self.assertIn("failed: xxx", summary)
        self.assertNotIn("user@", result.stdout + summary)

    def test_filter_time_stays_linear_on_one_long_line(self):
        for text in ("a/" * 500_000, "a1/+" * 250_000, "a@" * 500_000, "a." * 500_000, "a@" + "b." * 500_000):
            with self.subTest(start=text[:4]):
                result = subprocess.run(
                    ["python3", str(ROOT / "scripts/filter-release-output.py")],
                    input=text, text=True, capture_output=True, timeout=30,
                )
                self.assertEqual(result.stdout, text)

    def assert_filter_failure_withholds_release_output(self, filter_script=None):
        release_script = '''#!/bin/bash
set -euo pipefail
stat -c '%a' "$RUNNER_TEMP/vecta-release-output.log" > "$LOG_MODE_PROBE"
printf 'account: user@example.com\\n'
printf '未上线 user@example.com\\n' > "$GITHUB_STEP_SUMMARY"
exit 7
'''
        result, outputs, summary, log_mode, log_mode_before, runner_temp = self.run_release_step(release_script, filter_script)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(outputs.get("release_after_step_failure"), "false")
        self.assertEqual(outputs.get("release_acceptance_hold"), "false")
        self.assertNotIn("user@example.com", result.stdout + summary)
        self.assertEqual(result.stdout.count("Release output withheld; runner file:"), 2)
        self.assertIn(f"Release output withheld; runner file: {runner_temp}/vecta-release-output.log", result.stdout)
        self.assertIn(f"Release output withheld; runner file: {runner_temp}/vecta-release-summary.md", summary)
        self.assertEqual(log_mode, 0o600)
        self.assertEqual(log_mode_before, 0o600)

    def test_missing_release_output_filter_withholds_raw_text(self):
        self.assert_filter_failure_withholds_release_output(False)

    def test_failed_release_output_filter_withholds_raw_text(self):
        self.assert_filter_failure_withholds_release_output(
            "import sys\nsys.stdout.write(sys.stdin.read())\nraise SystemExit(1)\n"
        )

    def test_explicit_source_is_retained_and_empty_input_selects_newest_green(self):
        requested, head, green, live = (digit * 40 for digit in "1234")
        workflow = parse_workflow_yaml(RELEASE)
        source_input = workflow["on"]["workflow_dispatch"]["inputs"]["source_sha"]
        self.assertFalse(source_input["required"])
        candidate = next(step for step in steps_for(workflow, "validate") if step.get("id") == "postsubmit")
        self.assertEqual(candidate["env"]["SELECT_FROM_MAIN"],
                         "${{ inputs.mode == 'release' && inputs.scoped_manifest == '' && inputs.source_sha == '' }}")
        for explicit, expected in ((requested, requested), ("", green)):
            with self.subTest(source_sha=explicit):
                env = {"REQUESTED_SOURCE_SHA": explicit, "RELEASE_MODE": "release", "SCOPED_MANIFEST": ""}
                result, selected, _ = self.run_step("Select release source SHA", env, {
                    "bin/gh": f"#!/bin/bash\nprintf '%s\\n' '{head}'\n",
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(selected["sha"], explicit or head)
                result, verified, arguments = self.run_step(
                    "Select newest green Postsubmit SHA and validate source",
                    {"SOURCE_SHA": selected["sha"], "LIVE_SHA": live,
                     "SELECT_FROM_MAIN": "false" if explicit else "true"},
                    {
                        "bin/git": f'#!/bin/bash\nif [[ "$3" == rev-list ]]; then printf "%s\\n" {head} {green} {live}; fi\n',
                        "bin/python3": f'#!/bin/bash\nprintf "%s\\n" "$@" > "$PROBE"\necho "selected Vecta release source SHA: {expected}"\n',
                    },
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(verified["sha"], expected)
                self.assertIn("--vecta-checkout\nvecta", arguments)
                self.assertIn("--sha\n" + requested if explicit else "--candidate-shas\n", arguments)

    def test_malformed_explicit_source_is_rejected(self):
        result, _, _ = self.run_step("Validate workflow inputs", {
            "REQUESTED_SOURCE_SHA": "invalid", "RELEASE_MODE": "release", "SCOPED_MANIFEST": "",
        }, {})
        self.assertEqual(result.returncode, 64)
        self.assertIn("source_sha must be a full lowercase 40-character SHA", result.stderr)

    def test_legacy_controller_builds_full_image_set_and_preserves_input_services(self):
        for requested in ("", "admin-console"):
            with self.subTest(services=requested):
                result, output, _ = self.run_step("Print diff-derived service plan", {
                    "REQUESTED_SERVICES": requested,
                }, {"vecta/scripts/release/mypc-release.sh": "#!/bin/bash\nexit 64\n"})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, {"services": requested, "image_names": "", "build_full_image_set": "true"})
                self.assertEqual(len(result.stderr.splitlines()), 1)
                self.assertIn("building full image set", result.stderr)

    def test_supported_controller_uses_derived_images_and_services(self):
        result, output, _ = self.run_step("Print diff-derived service plan", {
            "SOURCE_SHA": "1" * 40, "PREVIOUS_SHA": "2" * 40,
            "RELEASE_MODE": "release", "REQUESTED_SERVICES": "admin-console",
        }, {"vecta/scripts/release/mypc-release.sh":
            '#!/bin/bash\nwhile (($#)); do\ncase "$1" in\n--plan-only) echo services=admin-console,employee-runtime; exit 0;;\nesac\nshift\ndone\nexit 64\n'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, {"services": "admin-console,employee-runtime", "image_names": "admin-console,employee-runtime"})

    def test_empty_service_plan_explains_why_nothing_is_deployed_in_log_and_summary(self):
        selected = "1" * 40
        for live, reason in (
            (selected, f"selected {selected} equals live"),
            ("2" * 40, f"derived service plan is empty for selected {selected} (live {'2' * 40})"),
        ):
            with self.subTest(live=live), tempfile.TemporaryDirectory() as tmp:
                summary = Path(tmp) / "summary.md"
                result, output, _ = self.run_step("Print diff-derived service plan", {
                    "SOURCE_SHA": selected, "PREVIOUS_SHA": live,
                    "RELEASE_MODE": "release", "REQUESTED_SERVICES": "",
                    "GITHUB_STEP_SUMMARY": str(summary),
                }, {"vecta/scripts/release/mypc-release.sh":
                    '#!/bin/bash\nwhile (($#)); do\ncase "$1" in\n--plan-only) echo services=; exit 0;;\nesac\nshift\ndone\nexit 64\n'})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output, {"services": "", "image_names": ""})
                expected = f"nothing to deploy: {reason}\n"
                self.assertIn(expected, result.stdout)
                self.assertEqual(summary.read_text(), expected)

    def test_current_workflow_contract(self):
        release_source_plan_proof(parse_workflow_yaml(RELEASE))


class UnsafeMigrationConfirmationWorkflowTests(unittest.TestCase):
    def test_dispatch_confirmation_is_bound_to_selected_candidate_before_release(self):
        workflow = parse_workflow_yaml(RELEASE)
        inputs = workflow["on"]["workflow_dispatch"]["inputs"]
        confirmation_input = inputs["confirm_unsafe_migrations"]
        self.assertEqual(confirmation_input["type"], "string")
        self.assertFalse(confirmation_input["required"])
        self.assertEqual(confirmation_input["default"], "")
        self.assertEqual(
            confirmation_input["description"],
            "Full 40-hex candidate SHA whose confirm-at-release migrations the dispatcher confirms",
        )

        validate = workflow["jobs"]["validate"]
        self.assertEqual(validate["outputs"]["live_sha"], "${{ steps.live.outputs.sha }}")
        live_step = next(
            step for step in steps_for(workflow, "validate")
            if step.get("name") == "Resolve latest successful production Deployment SHA"
        )
        self.assertEqual(
            live_step["if"],
            "inputs.scoped_manifest == '' || inputs.confirm_unsafe_migrations != ''",
        )

        deploy_steps = steps_for(workflow, "deploy")
        names = [step.get("name") for step in deploy_steps]
        confirm_step = next(
            step for step in deploy_steps if step.get("name") == "Confirm unsafe migrations for selected candidate"
        )
        release_step = next(
            step for step in deploy_steps if step.get("name") == "Deploy or print dry-run plan"
        )
        self.assertEqual(confirm_step["if"], "inputs.confirm_unsafe_migrations != ''")
        self.assertLess(
            names.index("Prepare release tools and pinned Vecta engine pack"), names.index(confirm_step["name"])
        )
        self.assertLess(names.index(confirm_step["name"]), names.index(release_step["name"]))

        confirm_env = confirm_step["env"]
        release_env = release_step["env"]
        for key in (
            "GH_TOKEN", "RELEASE_BUILD_ALREADY_COMPLETED", "SOURCE_SHA", "RELEASE_MODE",
            "RELEASE_SERVICES", "SCOPED_MANIFEST", "DRY_RUN", "DEPLOY_HOST", "LIVE_SHA", "REPO_DIR",
        ):
            self.assertEqual(confirm_env[key], release_env[key], key)
        self.assertEqual(confirm_env["SOURCE_SHA"], "${{ needs.validate.outputs.source_sha }}")
        self.assertEqual(confirm_env["LIVE_SHA"], "${{ needs.validate.outputs.live_sha }}")
        self.assertEqual(confirm_env["CONFIRM_UNSAFE_MIGRATIONS_INPUT"], "${{ inputs.confirm_unsafe_migrations }}")

        run = str(confirm_step["run"])
        regex_check = '[[ "$CONFIRM_UNSAFE_MIGRATIONS_INPUT" =~ ^[0-9a-f]{40}$ ]]'
        candidate_check = '[[ "$CONFIRM_UNSAFE_MIGRATIONS_INPUT" == "$SOURCE_SHA" ]]'
        confirmation_call = (
            'bash "$REPO_DIR/scripts/release/run-release.sh" '
            '--confirm-unsafe-migrations "$LIVE_SHA" "$SOURCE_SHA"'
        )
        self.assertIn(regex_check, run)
        self.assertIn(candidate_check, run)
        self.assertLess(run.index(candidate_check), run.index(confirmation_call))
        self.assertIn(confirmation_call, run)
        self.assertIn("select(.commit == $sha) | .migrations[]", run)
        self.assertIn('if [ -f "$record_file" ]; then', run)
        self.assertIn("${{ github.actor }}", str(confirm_step["env"]))
        self.assertIn("GITHUB_SERVER_URL", run)
        self.assertIn("GITHUB_RUN_ID", run)


class ReviewRoundOneWorkflowTests(unittest.TestCase):
    def test_timeout_reason_is_written_to_the_workflow_step_summary(self) -> None:
        workflow = parse_workflow_yaml(RELEASE)
        candidate_step = next(
            step for step in steps_for(workflow, "validate")
            if step.get("name") == "Select newest green Postsubmit SHA and validate source"
        )
        self.assertIn(
            'bash scripts/report-postsubmit-failure.sh "$log" "$rc"',
            str(candidate_step.get("run", "")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "postsubmit.log"
            summary = root / "summary.md"
            log.write_text(
                "postsubmit evidence wait timed out: timed out waiting for a successful exact-SHA "
                "Postsubmit validate job newer than live SHA " + "a" * 40 + "\n"
            )
            result = subprocess.run(
                ["bash", str(ROOT / "scripts/report-postsubmit-failure.sh"), str(log), "1"],
                env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary)},
                text=True,
                capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            summary_text = summary.read_text()
        self.assertIn("timed out waiting for a successful exact-SHA", summary_text)
        self.assertIn("等待 Postsubmit validate 完成后重新运行发布工作流", summary_text)
        self.assertIn("a" * 40, summary_text)


if __name__ == "__main__":
    main()
    review_result = unittest.TextTestRunner(verbosity=2).run(
        unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case) for case in (
            ReviewRoundOneWorkflowTests, ReviewRoundTwoWorkflowTests,
            UnsafeMigrationConfirmationWorkflowTests,
        ))
    )
    if not review_result.wasSuccessful():
        raise SystemExit(1)
