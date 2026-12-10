"""Run enabled deterministic rules against an isolated repository snapshot."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from neurorulegen.ai_agent_runtime.repo_source import RepoSource
from neurorulegen.ai_agent_runtime.sandbox.session import (
    ExecResult,
    SandboxSession,
)


@dataclass(frozen=True)
class RulePayload:
    id: int
    name: str
    code: str


@dataclass(frozen=True)
class RuleExecutionResult:
    rule_id: int
    rule_name: str
    exit_code: int
    findings: list[dict]
    error: str | None = None


class DeterministicScanRunner:
    def __init__(
        self,
        sandbox_factory: Callable[[], SandboxSession],
        sdk_source_dir: Path,
        command_timeout_seconds: int = 60,
    ) -> None:
        self._sandbox_factory = sandbox_factory
        self._sdk_source_dir = sdk_source_dir
        self._command_timeout_seconds = command_timeout_seconds

    async def run_scan(
        self, repo_source: RepoSource, rules: Sequence[RulePayload]
    ) -> list[RuleExecutionResult]:
        repo_files = await repo_source.fetch_files()
        sdk_files = {
            path.relative_to(self._sdk_source_dir).as_posix(): path.read_bytes()
            for path in self._sdk_source_dir.rglob("*.py")
        }
        results: list[RuleExecutionResult] = []
        async with self._sandbox_factory() as sandbox:
            await sandbox.write_files(repo_files, "/workspace/repo")
            await sandbox.write_files(sdk_files, "/workspace/rule_sdk")
            for rule in rules:
                await sandbox.write_files(
                    {"current_rule.py": rule.code}, "/workspace"
                )
                command = (
                    "python3 -B -m rule_sdk.cli "
                    "--repo-dir repo "
                    "--rule-file current_rule.py"
                )
                execution = await sandbox.execute(
                    command, "/workspace", self._command_timeout_seconds
                )
                results.append(self._parse_result(rule, execution))
        return results

    @staticmethod
    def _parse_result(
        rule: RulePayload, execution: ExecResult
    ) -> RuleExecutionResult:
        if execution.timed_out:
            return RuleExecutionResult(
                rule.id, rule.name, execution.exit_code, [], "Rule timed out."
            )
        if execution.exit_code != 0:
            return RuleExecutionResult(
                rule.id,
                rule.name,
                execution.exit_code,
                [],
                execution.stderr.strip() or "Rule execution failed.",
            )
        try:
            output = json.loads(execution.stdout)
            if not isinstance(output, list) or not all(
                isinstance(item, dict) for item in output
            ):
                raise ValueError("Rule output must be a JSON list of findings.")
        except (json.JSONDecodeError, ValueError) as error:
            return RuleExecutionResult(
                rule.id, rule.name, execution.exit_code, [], str(error)
            )
        return RuleExecutionResult(rule.id, rule.name, execution.exit_code, output)
