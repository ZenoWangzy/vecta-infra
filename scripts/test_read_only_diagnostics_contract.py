#!/usr/bin/env python3
"""Static and behavioural contract for the manual read-only diagnostic workflows."""

import os
import re
import stat
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github/workflows"
OVERFLOW = WF / "read-only-overflow-windows.yml"
TRACE = WF / "read-only-trace-breakdown.yml"
IDLE = WF / "read-only-ledger-idle.yml"
TOOLS = WF / "read-only-fruit-workbench-tools.yml"
DISK = WF / "read-only-mypc-build-disk.yml"
WORKFLOWS = (OVERFLOW, TRACE, IDLE, TOOLS, DISK)

SPAN_RE = r"^(hermes[.]|fleet[.]|channel[.]|fruit|mcp__|tool|runtime|model|llm)([A-Za-z_.:-]|[vV]4)*$"
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
HEX32 = re.compile(r"\b[a-f0-9]{32}\b")
UUID = re.compile(r"\b[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\b")
ROOT_GUARD = "Refuse root runner"


def span_value(value):
    """Mirror of the SQL rule: keep the span only when it is short and has a known prefix and shape."""
    if len(value) <= 80 and re.fullmatch(SPAN_RE, value) is not None:
        return value
    return "other"


def step_block(text, name):
    lines = text.split("\n")
    start = next(i for i, line in enumerate(lines) if line == f"      - name: {name}")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("      - name:")), len(lines))
    run = next(i for i in range(start, end) if lines[i] == "        run: |")
    body = lines[run + 1:end]
    return "\n".join(line[10:] if line.startswith("          ") else "" for line in body)


def run_with_fake_docker(script, fail_logs, extra_env=None):
    work = Path(tempfile.mkdtemp())
    fake = work / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "logs" ] && [ "${FAKE_DOCKER_FAIL:-0}" = "1" ]; then echo boom >&2; exit 1; fi\n'
        'if [ "$1" = "logs" ]; then printf "%s\\n" "context window exceeded: maximum context 128000 tokens, request 200000 tokens" "unrelated line"; exit 0; fi\n'
        'if [ "$1" = "ps" ]; then echo vecta-shard-fake; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    script_path = work / "step.sh"
    script_path.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "PATH": f"{work}:{env['PATH']}",
        "WINDOW_A_SINCE": "2026-01-01T00:00:00Z",
        "WINDOW_A_UNTIL": "2026-01-01T00:01:00Z",
        "WINDOW_B_SINCE": "2026-01-01T00:02:00Z",
        "WINDOW_B_UNTIL": "2026-01-01T00:03:00Z",
        "REQUEST_ID": "00000000-0000-4000-8000-000000000000",
        "FAKE_DOCKER_FAIL": "1" if fail_logs else "0",
    })
    if extra_env:
        env.update(extra_env)
    return subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=60)


def check_static(path, text):
    assert "workflow_dispatch:" in text, f"{path.name}: must be manual dispatch"
    for trigger in ("push:", "pull_request", "schedule:", "pull_request_target"):
        assert trigger not in text, f"{path.name}: forbidden trigger {trigger}"
    assert "permissions: {}" in text, f"{path.name}: permissions must be empty"
    assert "runs-on: [self-hosted, mypc, prod-build]" in text, f"{path.name}: runner label"
    steps = text.split("    steps:\n", 1)[1]
    assert steps.startswith("      - name: " + ROOT_GUARD), f"{path.name}: root guard must be the first step"
    assert 'if [[ "$(id -u)" == "0" ]]' in text and "runner is root, stop" in text, f"{path.name}: root guard body"
    for block in re.findall(r"run: \|\n((?:          .*\n|\n)+)", text):
        assert "${{" not in block, f"{path.name}: inputs must reach the shell through env"
    assert "SELECT *" not in text.upper(), f"{path.name}: no wildcard select"
    assert not EMAIL.search(text), f"{path.name}: no e-mail literal"
    assert not HEX32.search(text), f"{path.name}: no fixed trace id literal"
    assert not UUID.search(text), f"{path.name}: no fixed request id literal"


def run_idle_with_fake_docker(script, exec_out, exec_fail):
    work = Path(tempfile.mkdtemp())
    fake = work / "docker"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$FAKE_EXEC_FAIL" = "1" ]; then echo boom >&2; exit 1; fi\n'
        'printf "%s\\n" "$FAKE_EXEC_OUT"; exit 0\n',
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    script_path = work / "step.sh"
    script_path.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "PATH": f"{work}:{env['PATH']}",
        "OP_TENANT_ID": "00000000-0000-4000-8000-000000000002",
        "OP_LEDGER_ID": "00000000-0000-4000-8000-000000000003",
        "FAKE_EXEC_OUT": exec_out,
        "FAKE_EXEC_FAIL": "1" if exec_fail else "0",
    })
    return subprocess.run(["bash", str(script_path)], env=env, capture_output=True, text=True, timeout=60)


def check_idle_behaviour():
    text = IDLE.read_text(encoding="utf-8")
    step = step_block(text, "Ledger activity in the last 30 minutes (yes, no or unknown; no counts printed)")

    # output is "<ledger events total>|<ledger events in 30 min>|<drafts in 30 min as t or f>"
    unknown_cases = {
        "0|0|f": "no ledger events history: unknown",
        "0|0|t": "drafts without events history: unknown",
        "garbage": "malformed output: unknown",
    }
    for output, reason in unknown_cases.items():
        result = run_idle_with_fake_docker(step, output, exec_fail=False)
        assert result.returncode != 0, reason
        assert result.stdout.strip() == "active_30min=unknown", (reason, result.stdout)

    failed = run_idle_with_fake_docker(step, "", exec_fail=True)
    assert failed.returncode != 0 and failed.stdout.strip() == "active_30min=unknown", failed.stdout + failed.stderr

    quiet = run_idle_with_fake_docker(step, "3|0|f", exec_fail=False)
    assert quiet.returncode == 0 and quiet.stdout.strip() == "active_30min=no", quiet.stdout + quiet.stderr

    events = run_idle_with_fake_docker(step, "3|2|f", exec_fail=False)
    assert events.returncode == 0 and events.stdout.strip() == "active_30min=yes", events.stdout + events.stderr

    drafts = run_idle_with_fake_docker(step, "3|0|t", exec_fail=False)
    assert drafts.returncode == 0 and drafts.stdout.strip() == "active_30min=yes", drafts.stdout + drafts.stderr


def run_tools_program(text, hermes_home):
    body = step_block(text, "Per-profile schema cache, tool presence, config filters and startup log counts (flags and counts only)")
    lines = body.split("\n")
    start = lines.index(next(line for line in lines if "<<'PY'" in line)) + 1
    program = "\n".join(lines[start:lines.index("PY", start)]) + "\n"
    env = dict(os.environ)
    env["HERMES_HOME"] = str(hermes_home)
    return subprocess.run([sys.executable, "-I", "-"], input=program, env=env, capture_output=True, text=True, timeout=60)


def check_tools_behaviour():
    text = TOOLS.read_text(encoding="utf-8")
    work = Path(tempfile.mkdtemp())
    profile = work / "profiles" / "alpha"
    (profile / "cache").mkdir(parents=True)
    (profile / "logs").mkdir()
    (profile / "cache" / "mcp_schema_cache.json").write_text(json.dumps({
        "fruit-v4-workbench": {
            "tools": [{"name": "manageFruitV4BatchSheetIntake"}, {"name": "queryFruitV4StockCheckRowMarks"}],
            "written_at": 1767225600000,
            "ttl_ms": 60000,
        }
    }), encoding="utf-8")
    (profile / "logs" / "agent.log").write_text(
        "MCP: registered 7 tool(s) from config\n"
        "MCP server 'fruit-v4-workbench' (lazy): registered 5 tool(s) from schema cache\n",
        encoding="utf-8",
    )
    ok = run_tools_program(text, profile)
    assert ok.returncode == 0, ok.stderr
    lines = set(ok.stdout.splitlines())
    for expected in (
        "profiles_found=1",
        "profile_1.tool_count=2",
        "profile_1.present:manageFruitV4BatchSheetIntake=yes",
        "profile_1.present:manageFruitV4ReceiptEntry=no",
        "profile_1.cache_written_at=1767225600000",
        "profile_1.log_registered_count=7",
        "profile_1.log_from_schema_cache_count=5",
    ):
        assert expected in lines, (expected, ok.stdout)
    assert str(work) not in ok.stdout, "no paths in output"
    empty = run_tools_program(text, work / "empty")
    assert empty.returncode != 0 and "profiles_found=unknown" in empty.stdout.splitlines(), empty.stdout + empty.stderr


def check_temp_cleanup(text, fail_logs, step_name):
    step = step_block(text, step_name)
    custom = Path(tempfile.mkdtemp())
    failed = run_with_fake_docker(step, fail_logs=fail_logs, extra_env={"TMPDIR": str(custom)})
    assert failed.returncode != 0, failed.stdout + failed.stderr
    assert list(custom.iterdir()) == [], f"temp files left behind after failure: {step_name}"


def check_overflow_behaviour():
    text = OVERFLOW.read_text(encoding="utf-8")
    counting = step_block(text, "Overflow counts and maximum per window (no raw text)")
    ok = run_with_fake_docker(counting, fail_logs=False)
    assert ok.returncode == 0, ok.stderr
    assert "window=A matches=" in ok.stdout and "max_number=128000" in ok.stdout, ok.stdout
    assert "maximum context" not in ok.stdout and "tokens" not in ok.stdout, "no raw matched text in output"
    failed = run_with_fake_docker(counting, fail_logs=True)
    assert failed.returncode != 0, "docker failure must be red"
    assert "log_read_failed" in failed.stdout, failed.stdout + failed.stderr
    assert "matches=0" not in failed.stdout, "docker failure must never read as zero matches"
    check_temp_cleanup(text, True, "Overflow counts and maximum per window (no raw text)")

    shard = step_block(text, "Count shard log lines for the request in window A")
    ok_shard = run_with_fake_docker(shard, fail_logs=False)
    assert ok_shard.returncode == 0 and "request_line_count=" in ok_shard.stdout, ok_shard.stdout + ok_shard.stderr
    failed_shard = run_with_fake_docker(shard, fail_logs=True)
    assert failed_shard.returncode != 0 and "log_read_failed" in failed_shard.stdout, "shard docker failure must be red"
    check_temp_cleanup(text, True, "Count shard log lines for the request in window A")


def main() -> None:
    texts = {path: path.read_text(encoding="utf-8") for path in WORKFLOWS}
    for path, text in texts.items():
        check_static(path, text)

    disk = texts[DISK]
    assert "timeout-minutes: 30" in disk, "disk scan needs room for a large root filesystem"
    assert "df -P -B1 /" in disk, "read root filesystem capacity in bytes"
    assert "docker system df --format" in disk, "classify Docker daemon usage"
    assert "du -x -B1 --max-depth=4 /" in disk, "classify root filesystem directories"
    for command in ("docker system prune", "docker builder prune", "docker image rm", "systemctl start"):
        assert command not in disk, f"disk diagnostic must not mutate production state: {command}"

    trace = texts[TRACE]
    assert "SET LOCAL ROLE fleet_runtime" in trace, "trace query runs as a non-superuser role"
    assert "-v tid=" in trace and ":'tid'" in trace, "trace id is a psql variable"
    assert "trace-rows.jsonl" in trace and "if: always()" in trace and "rm -f trace-rows.jsonl" in trace, "trace rows removed"
    assert SPAN_RE in trace and "length(e.span) <= 80" in trace, "span rule in the trace query"

    assert span_value("hermes.agent.run") == "hermes.agent.run", "hermes prefix kept"
    assert span_value("fleet.openai.chat") == "fleet.openai.chat", "fleet prefix kept"
    assert span_value("fruit-v4-workbench") == "fruit-v4-workbench", "fruit prefix with v4 token kept"
    assert span_value("channel.personal.outbound") == "channel.personal.outbound", "channel prefix kept"
    assert span_value("sample_person_a") == "other", "no known prefix becomes other"
    assert span_value("sample_person_b") == "other", "underscore name without prefix becomes other"
    assert span_value("step 2") == "other", "space becomes other"
    assert span_value("hermes-步骤") == "other", "chinese becomes other"
    assert span_value("hermes.span9") == "other", "other digits become other"
    assert span_value("fleet." + "a" * 80) == "other", "over 80 becomes other"

    idle = texts[IDLE]
    assert "SET LOCAL ROLE fruit_v4_runtime" in idle, "idle query runs as the runtime role"
    assert "\\getenv tenant OP_TENANT_ID" in idle and "\\getenv ledger OP_LEDGER_ID" in idle, "identifiers from env"
    assert "DIAG_OPERATOR_EMPLOYEE" not in idle and "DIAG_OPERATOR_LOGIN" not in idle, "no person identifier"
    assert "submitted_by_employee_id" not in idle and "created_by" not in idle, "no person filter on either leg"
    assert "active_30min=yes" in idle and "active_30min=no" in idle and "active_30min=unknown" in idle and "matched_rows" not in idle, "only the three states are printed"
    assert "fruit.processing_entry_drafts" in idle and "fruit.v4_controlled_entry_candidate_versions" in idle, "both draft tables read"
    assert "v4_business_policy_versions" not in idle, "rule version table is not a draft"
    assert idle.index("drafts_recent") < idle.index("SET LOCAL ROLE fruit_v4_runtime"), "draft leg runs before the runtime role is set"
    assert idle.index("rolbypassrls") < idle.index("fruit.processing_entry_drafts"), "connection identity is checked before any draft query"
    assert "rolsuper" in idle and "\\if :privileged" in idle and "SELECT 1/0" in idle, "unprivileged identity stops with unknown"
    assert "2>\"$err_file\"" in idle and "EXIT INT TERM" in idle, "psql errors go to a temp file"
    assert "interval '30 minutes'" in idle and "tenant_id = :'tenant'" in idle and "ledger_subject_id = :'ledger'" in idle, "ledger and tenant scope"

    tools = texts[TOOLS]
    assert "mcp_schema_cache.json" in tools and "HERMES_HOME" in tools, "cache path"
    assert "_configured" in tools and "include" in tools and "exclude" in tools, "include and exclude flags"
    assert "log_registered_count" in tools and "log_from_schema_cache_count" in tools, "startup log counts per profile"
    assert "from schema cache" in tools and "MCP: registered" in tools, "both startup log lines matched"
    assert "profiles_found" in tools and "/data/vecta/hermes/profiles" in tools, "profiles discovered by cache path, not a fixed name"
    assert '"absent"' not in tools and "absent" not in tools.split("PY", 1)[1].lower(), "unreadable fields unknown"

    assert "EXIT INT TERM" in texts[OVERFLOW], "overflow temp cleanup also on signals"
    check_overflow_behaviour()
    check_idle_behaviour()
    check_tools_behaviour()
    print("read-only diagnostic workflow contract: ok")


if __name__ == "__main__":
    main()
