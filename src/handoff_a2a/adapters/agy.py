"""Antigravity CLI (`agy`) adapter: headless `agy --print` launch, stream-json parse.

Written against agy 1.6.1 (`agy --help`, the bundled agy-customizations docs,
https://antigravity.google/docs/cli/headless and the settings schema at
https://antigravity.google/schemas/v1/settings.json). The live behaviour of a
headless run (rule loading, deny matching, the result event's exact nesting)
has NOT yet been checked with a model call; `parse_agy_stream` accepts both a
nested and a flat result payload for that reason.

- `--print --output-format stream-json` emits one JSON object per line whose
  `event` field names its type: `init` (once), `step_update` (per step or text
  delta), and `result` (once, at the end, shaped like the `--output-format
  json` envelope: `status`, `response`, `error`, `usage`, ...). A run without
  that terminal event is invalid output. `status` is SUCCESS on success.
- Headless runs never prompt: a tool needing approval it cannot get is
  soft-denied. Approval is therefore set per run through `--settings <file>`
  (inline JSON, applied for this session only, never saved): `toolPermission`
  always-proceed, `agentMode` accept-edits, and `permissions.deny` rules for
  publishing, the handoff CLI, nested agents and the workflow's own state.
  Deny rules apply in every mode. `--sandbox` runs terminal commands under OS
  containment with no network access. This is Antigravity's own enforcement,
  not Claude's permission file; the operator's
  `~/.gemini/antigravity-cli/settings.json` is not modified.
- HANDOFF.md is git-excluded by `handoff init`. agy loads project rules from
  `.agents/rules/*.md` alongside GEMINI.md/AGENTS.md, so the validated snapshot
  is delivered as a temporary always-on rule named for the execution, locally
  git-excluded, and removed once the worker has stopped. Repository rules,
  AGENTS.md and GEMINI.md are never touched. The prompt stays the fixed ritual
  phrase.
- agy also loads skills, rules and hooks from `~/.gemini/config/` and project
  skills from `.agents/skills` (including the handoff Planner skill). No
  setting turns those off; the delivery rule states the Executor role and the
  deny rules stop a skill from recursively dispatching `handoff`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from handoff_a2a.adapters.base import (
    RITUAL_PROMPT,
    AdapterOutcome,
    RunPreparation,
    as_count,
    read_outputs,
    strip_environment,
)
from handoff_a2a.adapters.cursor import _is_tracked, ensure_excluded
from handoff_a2a.contracts import Usage

# GEMINI_API_KEY (with modelProvider "gemini") would bill a different account
# than the Executor's stored Google login; other providers' keys and a Planner
# session's own selectors never reach the child.
_STRIP_PREFIXES = ("AGY_", "GEMINI_", "GOOGLE_GENAI_", "CURSOR_", "ANTHROPIC_", "CLAUDE", "OPENAI_", "AZURE_OPENAI_")
_STRIP_NAMES = ("GOOGLE_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")

RULES_DIR = ".agents/rules"
RULE_PREFIX = "handoff-executor-"
RULE_EXCLUDE_PATTERN = f"{RULES_DIR}/{RULE_PREFIX}*.md"
RULE_MARKER = "<!-- handoff-a2a executor delivery -->"
HANDOFF_HEADER = (
    "The following is the verbatim content of HANDOFF.md at the workspace root "
    "(record Execution Notes and Status in that file, not in this rule).\n\n"
)
USAGE_PROVENANCE = "agy.result.usage"
SUCCESS_STATUS = "SUCCESS"

# `command(x)` matches commands starting with x on POSIX shells; `regex:`
# catches global options before the subcommand (`git -C . push`). The
# sandbox's lack of network is what actually stops a push.
DENY_COMMANDS = (
    "command(git push)",
    "command(git merge)",
    "command(git remote)",
    "command(regex:git( .*)? (push|merge|remote)( .*)?)",
    "command(gh)",
    "command(regex:.*/gh( .*)?)",
    "command(handoff)",
    "command(handoff-a2a)",
    "command(regex:.*/handoff(-a2a)?( .*)?)",
    "command(agy)",
    "command(regex:.*/agy( .*)?)",
    "command(cursor-agent)",
    "command(agent)",
    "command(claude)",
    "command(codex)",
    "command(regex:.*/(cursor-agent|agent|claude|codex)( .*)?)",
    "read_url(*)",
    "execute_url(*)",
    "mcp(*)",
)
ALLOW_COMMANDS = ("command(git)", "command(ls)")


@dataclass(frozen=True)
class AgyAdapterConfig:
    binary: str
    model: str


def child_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    return strip_environment(_STRIP_PREFIXES, _STRIP_NAMES, base)


def rule_path(workspace: Path, execution_id: str) -> Path:
    return workspace / RULES_DIR / f"{RULE_PREFIX}{execution_id}.md"


def rule_text(execution_id: str, handoff_markdown: str) -> str:
    return (
        "---\n"
        "trigger: always_on\n"
        "description: handoff Executor task delivery (generated per run; removed afterwards)\n"
        "---\n"
        f"{RULE_MARKER}\n"
        f"Handoff execution: {execution_id}\n\n"
        "You are the headless Executor started with the prompt \"execute the handoff\". "
        "Implement the Current Task below directly, following its `### Executor rules`. "
        "Do not use a handoff skill, do not run the `handoff` or `handoff-a2a` CLI, "
        "and do not start another agent or subagent. "
        "Edit only the Status line and Execution Notes. Leave every other byte of "
        "Current Task and QA Feedback unchanged, including headings, blank lines, "
        "and --- separators.\n\n"
        + HANDOFF_HEADER
        + handoff_markdown
    )


def agy_settings(workspace: Path) -> dict[str, Any]:
    """Per-run settings. Path rules are absolute, as the CLI documents."""
    root = workspace.resolve()
    deny = list(DENY_COMMANDS) + [
        f"write_file({root / '.git' / 'config'})",
        f"write_file({root / '.git' / 'hooks'})",
        f"read_file({root / '.handoff-logs' / 'credentials'})",
        f"write_file({root / '.handoff-logs'})",
        f"write_file({root / '.handoff-config.json'})",
    ]
    return {
        "toolPermission": "always-proceed",
        "agentMode": "accept-edits",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "useG1Credits": False,
        "permissions": {"allow": list(ALLOW_COMMANDS), "deny": deny},
    }


def prepare_delivery(workspace: Path, execution_id: str, handoff_markdown: str) -> RunPreparation:
    """Write the delivery rule. Refuses on any collision."""
    path = rule_path(workspace, execution_id)
    rel = path.relative_to(workspace).as_posix()
    if path.exists() or path.is_symlink():
        raise RuntimeError(f"refusing to overwrite existing {rel}")
    if _is_tracked(workspace, rel):
        raise RuntimeError(f"{rel} is tracked in git; refusing to write a delivery rule there")
    for parent in (workspace / ".agents", workspace / RULES_DIR):
        if parent.is_symlink():
            raise RuntimeError(f"{parent.relative_to(workspace)} is a symlink; refusing delivery")
    ensure_excluded(workspace, RULE_EXCLUDE_PATTERN)
    created_dirs = [str(p) for p in (workspace / ".agents", workspace / RULES_DIR) if not p.exists()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rule_text(execution_id, handoff_markdown), encoding="utf-8")
    return RunPreparation(env={}, artifacts={"delivery_rule": rel, "created_dirs": created_dirs})


def cleanup_delivery(workspace: Path, execution_id: str, created_dirs: list[str] | None = None) -> bool:
    """Remove this execution's delivery rule (only if it is ours). Idempotent."""
    path = rule_path(workspace, execution_id)
    if path.is_file() and not path.is_symlink():
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return False
        if RULE_MARKER not in text:
            return False
        path.unlink()
    for raw in reversed(created_dirs or []):
        try:
            Path(raw).rmdir()  # only if still empty
        except OSError:
            pass
    return not path.exists()


def _result_payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = event.get("result")
    return nested if isinstance(nested, Mapping) else event


def parse_agy_stream(raw: str) -> tuple[list[dict[str, Any]], bool]:
    """Events plus invalid flag. Valid output is JSONL ending in a `result` event with a status."""
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return events, True
        if not isinstance(event, dict) or not isinstance(event.get("event"), str):
            return events, True
        events.append(event)
    results = [event for event in events if event["event"] == "result"]
    if not results or not isinstance(_result_payload(results[-1]).get("status"), str):
        return events, True
    return events, False


def _usage(raw: Any) -> Usage | None:
    if not isinstance(raw, Mapping):
        return None
    return Usage(
        input_tokens=as_count(raw.get("input_tokens")),
        output_tokens=as_count(raw.get("output_tokens")),
        cache_creation_input_tokens=None,
        cache_read_input_tokens=as_count(raw.get("cache_read_tokens")),
    )


def interpret_agy_files(
    stdout_path: Path,
    stderr_path: Path,
    *,
    exit_code: int,
    duration_s: float,
    argv: tuple[str, ...],
) -> AdapterOutcome:
    stdout, stderr = read_outputs(stdout_path, stderr_path)
    events, invalid = parse_agy_stream(stdout) if stdout.strip() else ([], True)
    init_event = next((e for e in events if e["event"] == "init"), None)
    init = (init_event or {}).get("init") if isinstance((init_event or {}).get("init"), Mapping) else {}
    result_event = next((e for e in reversed(events) if e["event"] == "result"), None)
    provider_error = False
    detail = None
    summary = ""
    usage = None
    usage_provenance = None
    if result_event is not None:
        result = _result_payload(result_event)
        status = str(result.get("status") or "")
        provider_error = status != SUCCESS_STATUS
        summary = str(result.get("response") or "")
        if provider_error:
            detail = str(result.get("error") or "") or f"provider reported status {status or 'missing'}"
        if "usage" in result:
            usage = _usage(result.get("usage"))
            usage_provenance = USAGE_PROVENANCE if usage is not None else None
    parsed = None
    if events:
        result = _result_payload(result_event) if result_event is not None else {}
        parsed = {
            "conversation_id": (result_event or init_event or {}).get("conversation_id")
            or result.get("conversation_id"),
            "reported_model": init.get("model"),
            "permission_mode": init.get("permission_mode"),
            "status": result.get("status"),
            "num_turns": result.get("num_turns"),
            "thinking_tokens": as_count((result.get("usage") or {}).get("thinking_tokens"))
            if isinstance(result.get("usage"), Mapping)
            else None,
            "event_count": len(events),
        }
    return AdapterOutcome(
        exit_code=int(exit_code),
        stdout=stdout,
        stderr=stderr,
        duration_s=duration_s,
        parsed=parsed,
        invalid_output=invalid,
        provider_error=provider_error,
        summary=summary,
        usage=usage,
        # agy reports no price; an unknown cost stays null, never invented.
        cost_usd=None,
        usage_provenance=usage_provenance,
        cost_provenance=None,
        argv=argv,
        provider_error_detail=detail,
    )


class AgyAdapter:
    provider = "agy"
    display_name = "Antigravity"

    def __init__(self, config: AgyAdapterConfig):
        self.config = config
        self.model = config.model

    def argv(self, workspace: Path, handoff_markdown: str | None = None) -> list[str]:
        # The server chooses cwd (the workspace); agy treats cwd as its workspace.
        return [
            self.config.binary,
            "--print",
            "--output-format",
            "stream-json",
            "--model",
            self.config.model,
            "--settings",
            json.dumps(agy_settings(workspace), separators=(",", ":")),
            "--sandbox",
            "--mode",
            "accept-edits",
            "--disable-slash-commands",
            RITUAL_PROMPT,
        ]

    def child_environment(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        return child_environment(base)

    def prepare_run(
        self, workspace: Path, execution_id: str, handoff_markdown: str, run_dir: Path
    ) -> RunPreparation:
        return prepare_delivery(workspace, execution_id, handoff_markdown)

    def cleanup_run(self, workspace: Path, execution_id: str, preparation: RunPreparation | None) -> bool:
        created = list((preparation.artifacts if preparation else {}).get("created_dirs") or [])
        return cleanup_delivery(workspace, execution_id, created)

    def interpret(
        self,
        stdout_path: Path,
        stderr_path: Path,
        *,
        exit_code: int,
        duration_s: float,
        argv: tuple[str, ...],
    ) -> AdapterOutcome:
        return interpret_agy_files(
            stdout_path, stderr_path, exit_code=exit_code, duration_s=duration_s, argv=argv
        )
