#!/usr/bin/env python3
"""Static contract for the manual read-only diagnostic workflows."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = (
    ".github/workflows/read-only-overflow-windows.yml",
    ".github/workflows/read-only-trace-breakdown.yml",
    ".github/workflows/read-only-operator-idle.yml",
    ".github/workflows/read-only-fruit-workbench-tools.yml",
)
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
HEX32 = re.compile(r"\b[a-f0-9]{32}\b")
UUID = re.compile(r"\b[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\b")


def main() -> None:
    for rel in WORKFLOWS:
        path = ROOT / rel
        text = path.read_text(encoding="utf-8")
        assert "workflow_dispatch:" in text, f"{rel}: must be manual dispatch"
        for trigger in ("push:", "pull_request", "schedule:", "pull_request_target"):
            assert trigger not in text, f"{rel}: forbidden trigger {trigger}"
        assert "permissions: {}" in text, f"{rel}: permissions must be empty"
        assert "runs-on: [self-hosted, mypc, prod-build]" in text, f"{rel}: runner label"

        steps_text = text.split("    steps:\n", 1)[1]
        assert steps_text.startswith("      - name: Refuse root runner"), f"{rel}: root guard must be the first step"
        assert 'if [[ "$(id -u)" == "0" ]]' in text and "runner is root, stop" in text, f"{rel}: root guard body"

        for block in re.findall(r"run: \|\n((?:          .*\n|\n)+)", text):
            assert "${{" not in block, f"{rel}: inputs must reach the shell through env, not inline"

        assert "SELECT *" not in text.upper(), f"{rel}: no wildcard select"
        assert not EMAIL.search(text), f"{rel}: no e-mail literal"
        assert not HEX32.search(text), f"{rel}: no fixed trace id literal"
        assert not UUID.search(text), f"{rel}: no fixed request id literal"

    trace = (ROOT / WORKFLOWS[1]).read_text(encoding="utf-8")
    assert r"^[a-f0-9]{32}$" in trace, "trace id must be validated before use"
    assert "-v tid=" in trace and ":'tid'" in trace, "trace id must be a psql variable"
    assert "trace-rows.jsonl" in trace, "trace rows must be kept as an output file"

    overflow = (ROOT / WORKFLOWS[0]).read_text(encoding="utf-8")
    assert "Validate inputs" in overflow and "request_id must be a lowercase UUID" in overflow, "overflow inputs validated"

    idle = (ROOT / WORKFLOWS[2]).read_text(encoding="utf-8")
    assert "operator_idle_over_30min=" in idle, "idle check prints one line"
    assert "\\getenv emp OP_EMPLOYEE_ID" in idle and ":'emp'" in idle, "operator ids read inside psql from env"
    assert "-e OP_EMPLOYEE_ID" in idle and "-v emp=" not in idle, "no identifier on the command line"
    assert "no_matching_records" in idle and "fruit_v4_runtime" in idle and "tenant_id = :'tenant'" in idle, "three-state, tenant filter, runtime role"
    assert idle.index("matched_rows=") < idle.index('operator_idle_over_30min=$state'), "matched rows printed before the decision"
    assert 'if [[ "$n" == "0" ]]' in idle and idle.index('if [[ "$n" == "0" ]]') < idle.index('operator_idle_over_30min=$state'), "zero rows never yes"
    assert "max_number=" in overflow and 'echo "$hits"' not in overflow, "overflow prints counts and maximum only"
    assert "if: always()" in trace and "rm -f trace-rows.jsonl" in trace, "trace rows file removed"

    for rel in WORKFLOWS:
        assert "vars." not in (ROOT / rel).read_text(encoding="utf-8"), f"{rel}: identifiers come from secrets, not variables"
    assert "secrets.DIAG_OPERATOR_LEDGER" in idle and "secrets.DIAG_OPERATOR_TENANT" in idle, "idle identifiers from secrets"
    assert "request_line_count=" in overflow and "session" not in overflow.lower().split("count shard log lines")[-1], "shard step prints a count only"

    tools_wf = (ROOT / ".github/workflows/read-only-fruit-workbench-tools.yml").read_text(encoding="utf-8")
    assert 'docker exec -i "$SHARD_CONTAINER" python3 -I -' in tools_wf, "tool check runs its program inside the shard"
    assert 'echo "$SHARD_CONTAINER"' not in tools_wf and 'printf \'%s\' "$logs"' not in tools_wf, "no container name or raw log output"
    assert "present:" in tools_wf and "registered_count=" in tools_wf, "tool check prints presence and counts"

    span_re = r"^([A-Za-z_.:-]|[vV]4)+$"
    trace_wf = (ROOT / ".github/workflows/read-only-trace-breakdown.yml").read_text(encoding="utf-8")
    assert span_re in trace_wf and "length(e.span) <= 80" in trace_wf, "span shape rule in the trace query"

    def span_allowed(value):
        return len(value) <= 80 and re.fullmatch(span_re, value) is not None

    assert span_allowed("hermes.agent.run"), "letters, dots, allowed"
    assert span_allowed("fruit-v4-workbench"), "v4 token allowed"
    assert span_allowed("runtime:facade_v4"), "colon and underscore allowed"
    assert not span_allowed("step 2"), "space refused"
    assert not span_allowed("hermes-步骤"), "chinese refused"
    assert not span_allowed("span9"), "other digits refused"
    assert not span_allowed("a" * 81), "over 80 refused"

    tools_wf = (ROOT / ".github/workflows/read-only-fruit-workbench-tools.yml").read_text(encoding="utf-8")
    assert "mcp_schema_cache.json" in tools_wf and "HERMES_HOME" in tools_wf, "cache path from source"
    assert "_configured" in tools_wf and "include" in tools_wf and "exclude" in tools_wf, "include and exclude flags"
    assert '"absent"' not in tools_wf and "absent" not in tools_wf.split("PY", 1)[1].lower(), "unreadable fields are unknown, never absent"
    assert "registered_count=" in tools_wf and "from_schema_cache_count=" in tools_wf, "startup counts"

    print("read-only diagnostic workflow contract: ok")


if __name__ == "__main__":
    main()
