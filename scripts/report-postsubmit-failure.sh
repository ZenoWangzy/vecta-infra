#!/usr/bin/env bash
set -euo pipefail

log_file="${1:?postsubmit log path is required}"
exit_code="${2:?postsubmit exit code is required}"
[[ -r "$log_file" ]] || { echo "postsubmit log is unreadable: $log_file" >&2; exit 64; }
[[ "$exit_code" =~ ^[1-9][0-9]*$ ]] || { echo 'postsubmit exit code must be positive' >&2; exit 64; }
[[ -n "${GITHUB_STEP_SUMMARY:-}" ]] || { echo 'GITHUB_STEP_SUMMARY is required' >&2; exit 78; }

reason="$(grep -E 'IncompleteRead|TimeoutError|HTTPError|URLError|failed|error|timed out' "$log_file" | tail -n 1 | tr '\r\n' '  ' | sed -E 's/[[:space:]]+/ /g; s/^ | $//g' | cut -c1-240 || true)"
[[ -n "$reason" ]] || reason="Postsubmit evidence check failed (exit=$exit_code)"
action='修复报告的校验问题后重新运行发布工作流'
if [[ "$reason" == *IncompleteRead* || "$reason" == *TimeoutError* || "$reason" == *URLError* ]]; then
  action='重新运行发布工作流（HTTP 读取已有自动重试）'
elif [[ "$reason" == *'timed out waiting for'* ]]; then
  action='等待 Postsubmit validate 完成后重新运行发布工作流'
fi
printf '未上线\n后续步骤未完成：Postsubmit 验证失败（%s）；下一步：%s\n' \
  "$reason" "$action" >> "$GITHUB_STEP_SUMMARY"
