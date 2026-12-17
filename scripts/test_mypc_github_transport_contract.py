#!/usr/bin/env python3

import re
from pathlib import Path
import sys

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIRECTORY = ROOT / ".github" / "workflows"
APPLY_RUNNER_WORKFLOW = WORKFLOW_DIRECTORY / "apply-ci-runners.yml"
FETCH_SCRIPT = "scripts/resilient-fetch.sh"


def runs_on_mypc(value: object) -> bool:
    if isinstance(value, str):
        return value == "mypc"
    if isinstance(value, list):
        return any(runs_on_mypc(item) for item in value)
    if isinstance(value, dict):
        return any(runs_on_mypc(item) for item in value.values())
    return False


def check_workflow(path: Path) -> None:
    workflow = yaml.safe_load(path.read_text())
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict):
        raise AssertionError(f"{path.name}: jobs must be a mapping")

    for job_name, job in jobs.items():
        if not isinstance(job, dict) or not runs_on_mypc(job.get("runs-on")):
            continue

        steps = job.get("steps", [])
        if not isinstance(steps, list):
            raise AssertionError(f"{path.name}: job {job_name} steps must be a list")

        for step in steps:
            if isinstance(step, dict) and re.match(r"^actions/checkout(?:@|$)", str(step.get("uses", ""))):
                raise AssertionError(
                    f"{path.name}: job {job_name} uses actions/checkout on mypc; use {FETCH_SCRIPT}"
                )

        run_sources = []
        for environment in (workflow.get("env"), job.get("env")):
            if isinstance(environment, dict):
                run_sources.extend(str(value) for value in environment.values())
        for step in steps:
            if not isinstance(step, dict):
                continue
            run_sources.append(str(step.get("run", "")))
            step_environment = step.get("env")
            if isinstance(step_environment, dict):
                run_sources.extend(str(value) for value in step_environment.values())
        job_source = "\n".join(run_sources)
        normalized_source = job_source.replace("\\\n", " ")
        direct_git_commands = [
            line for line in normalized_source.splitlines()
            if re.search(r"\bgit\b.*\b(fetch|clone)\b", line)
        ]
        if not direct_git_commands or "github.com" not in job_source.casefold():
            continue

        selected_route_variables = set(
            re.findall(
                rf"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"']?\$\([^)]*"
                rf"{re.escape(FETCH_SCRIPT)}\s+--select-route\b",
                normalized_source,
            )
        )
        route_selected = bool(selected_route_variables) or any(
            FETCH_SCRIPT in command
            and "--select-route" in command
            and "http.proxy" in command
            for command in direct_git_commands
        )
        route_applied = all(
            any(
                variable in selected_route_variables
                for variable in re.findall(
                    r"(?:http\.proxy|https?_proxy)\s*=\s*[\"']?\$\{?"
                    r"([A-Za-z_][A-Za-z0-9_]*)",
                    command,
                    flags=re.IGNORECASE,
                )
            )
            or (
                FETCH_SCRIPT in command
                and "--select-route" in command
                and "http.proxy" in command
            )
            for command in direct_git_commands
        )
        if not route_selected or not route_applied:
            raise AssertionError(
                f"{path.name}: job {job_name} fetches or clones from github.com without the route selected by {FETCH_SCRIPT}"
            )


def main() -> None:
    if len(sys.argv) > 1:
        workflow_paths = [Path(argument) for argument in sys.argv[1:]]
    else:
        workflow_paths = sorted(
            [*WORKFLOW_DIRECTORY.glob("*.yml"), *WORKFLOW_DIRECTORY.glob("*.yaml")]
        )
        if APPLY_RUNNER_WORKFLOW not in workflow_paths:
            raise AssertionError(f"{APPLY_RUNNER_WORKFLOW.name}: workflow is missing")

    for workflow_path in workflow_paths:
        check_workflow(workflow_path)

    print("mypc GitHub transport contract: PASS")


if __name__ == "__main__":
    main()
