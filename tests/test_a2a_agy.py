"""Antigravity (`agy`) as Planner (launcher + skill) and Executor delivery units (no model calls)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from a2a_harness import git, handoff, make_repo, managed_repo
from handoff_a2a.adapters.agy import (
    DENY_COMMANDS,
    RULE_EXCLUDE_PATTERN,
    AgyAdapter,
    AgyAdapterConfig,
    agy_settings,
    child_environment,
    cleanup_delivery,
    interpret_agy_files,
    prepare_delivery,
    rule_path,
)
from handoff_a2a.adapters.base import RITUAL_PROMPT
from handoff_a2a.providers import parse_agy_models
from handoff_a2a.workspace import is_workflow_path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── discovery ───────────────────────────────────────────────────────────────


def test_agy_models_parse_tab_separated_ids() -> None:
    text = (
        "gemini-4-neon-high\tGemini Neon (High)\n"
        "claude-opus-5-5-low\tClaude Opus 5.5 (Low)\n"
        "\n"
        "some banner line without a tab\n"
    )
    assert [(m.id, m.name) for m in parse_agy_models(text)] == [
        ("gemini-4-neon-high", "Gemini Neon (High)"),
        ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ]


def test_models_and_auth_use_the_agy_cli(tmp_path: Path) -> None:
    repo, env = managed_repo(tmp_path, provider="agy")
    listed = handoff(env, "models", str(repo), "--provider", "agy", "--json")
    assert listed.returncode == 0, listed.stderr
    ids = [item["id"] for item in json.loads(listed.stdout)["models"]]
    assert "fake-model" in ids
    assert json.loads((repo / ".handoff-logs" / "server.json").read_text())["agy"]["model"] == "fake-model"
    signed_out = handoff({**env, "FAKE_PROVIDER_AUTH": "no"}, "model", str(repo), "--provider", "agy", "--model", "other-model")
    assert signed_out.returncode != 0 and "agy login" in signed_out.stdout + signed_out.stderr
    effort = handoff(env, "model", str(repo), "--provider", "agy", "--model", "other-model", "--reasoning-effort", "high")
    assert effort.returncode != 0 and "carry their own effort" in effort.stdout + effort.stderr


# ── Planner ─────────────────────────────────────────────────────────────────


def test_agy_planner_launch_is_interactive_and_leaves_executor_selection_alone(tmp_path: Path) -> None:
    repo, env = managed_repo(tmp_path, provider="codex", planner="agy")
    assert (repo / ".agents" / "skills" / "handoff-cli" / "SKILL.md").is_file()
    server = repo / ".handoff-logs" / "server.json"
    before = _digest(server)
    probe = tmp_path / "interactive.json"
    launched = handoff(
        {**env, "FAKE_INTERACTIVE_PROBE": str(probe)}, "planner", str(repo), "--provider", "agy", "--model", "fake-model"
    )
    assert launched.returncode == 0, launched.stderr
    seen = json.loads(probe.read_text())
    assert seen["argv"] == ["--model", "fake-model"]
    assert Path(seen["cwd"]).resolve() == repo
    assert "/handoff-cli" in launched.stdout and "exiting is not approval" in launched.stdout
    assert _digest(server) == before


def test_agy_planner_requires_its_skill(tmp_path: Path) -> None:
    repo, env = managed_repo(tmp_path)
    missing = handoff(env, "planner", str(repo), "--provider", "agy", "--model", "fake-model", "--print-command")
    assert missing.returncode == 1 and "--host agy" in missing.stderr
    assert handoff(env, "skill", "install", str(repo), "--host", "agy").returncode == 0
    ok = handoff(env, "planner", str(repo), "--provider", "agy", "--model", "fake-model", "--print-command")
    assert ok.returncode == 0, ok.stderr


# ── Executor units ──────────────────────────────────────────────────────────


def test_agy_argv_runs_headless_in_the_sandbox_with_the_ritual_prompt(tmp_path: Path) -> None:
    argv = AgyAdapter(AgyAdapterConfig(binary="/x/agy", model="gemini-4-neon-high")).argv(tmp_path, "# H\n")
    assert argv[0] == "/x/agy"
    assert argv[-1] == RITUAL_PROMPT and argv.count(RITUAL_PROMPT) == 1
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-high"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--print" in argv and "--sandbox" in argv
    assert argv[argv.index("--mode") + 1] == "accept-edits"
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == agy_settings(tmp_path)
    assert settings["enableTerminalSandbox"] is True and settings["allowNonWorkspaceAccess"] is False
    for forbidden in ("--dangerously-skip-permissions", "--continue", "-c", "--remote-agent", "--hub"):
        assert forbidden not in argv


def test_agy_settings_deny_publishing_recursion_and_workflow_state(tmp_path: Path) -> None:
    deny = agy_settings(tmp_path)["permissions"]["deny"]
    assert set(DENY_COMMANDS) <= set(deny)
    for rule in ("command(git push)", "command(gh)", "command(handoff)", "command(agy)", "execute_url(*)"):
        assert rule in deny
    root = tmp_path.resolve()
    assert f"read_file({root / '.handoff-logs' / 'credentials'})" in deny
    assert f"write_file({root / '.handoff-config.json'})" in deny
    assert f"write_file({root / '.git' / 'hooks'})" in deny


def test_agy_environment_strips_inherited_credentials() -> None:
    env = child_environment(
        {
            "PATH": "/bin",
            "HOME": "/h",
            "GEMINI_API_KEY": "x",
            "GOOGLE_API_KEY": "x",
            "AGY_CLI_GRAPHICS": "off",
            "CURSOR_API_KEY": "x",
            "ANTHROPIC_API_KEY": "x",
            "CLAUDECODE": "1",
            "OPENAI_API_KEY": "x",
            "CODEX_API_KEY": "x",
        }
    )
    assert env == {"PATH": "/bin", "HOME": "/h"}


def _interpret(tmp_path: Path, lines: list[str], exit_code: int = 0):
    out = tmp_path / "stdout.json"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return interpret_agy_files(out, tmp_path / "none", exit_code=exit_code, duration_s=1.0, argv=("agy",))


INIT = json.dumps({"event": "init", "conversation_id": "c1", "init": {"cwd": "/w", "permission_mode": "accept-edits", "model": "gemini-4-neon-high"}})
STEP = json.dumps({"event": "step_update", "conversation_id": "c1", "step_index": 0, "state": "DONE", "step_type": "text", "text_delta": "hi"})


def test_agy_stream_success_reports_identity_and_usage(tmp_path: Path) -> None:
    result = json.dumps(
        {
            "event": "result",
            "conversation_id": "c1",
            "result": {
                "status": "SUCCESS",
                "response": "done",
                "num_turns": 2,
                "usage": {"input_tokens": 3, "output_tokens": 7, "thinking_tokens": 5, "cache_read_tokens": 1},
            },
        }
    )
    outcome = _interpret(tmp_path, [INIT, STEP, result])
    assert outcome.invalid_output is False and outcome.provider_error is False
    assert outcome.summary == "done"
    assert outcome.parsed["reported_model"] == "gemini-4-neon-high"
    assert outcome.parsed["conversation_id"] == "c1" and outcome.parsed["thinking_tokens"] == 5
    assert outcome.usage.input_tokens == 3 and outcome.usage.output_tokens == 7
    assert outcome.usage.cache_read_input_tokens == 1
    assert outcome.cost_usd is None and outcome.cost_provenance is None
    flat = _interpret(tmp_path, [json.dumps({"event": "result", "status": "SUCCESS", "response": "x"})])
    assert flat.invalid_output is False and flat.provider_error is False
    assert flat.usage is None and flat.usage_provenance is None  # absent stays null


@pytest.mark.parametrize(
    ("lines", "invalid", "error"),
    [
        ([INIT, json.dumps({"event": "result", "result": {"status": "ERROR", "error": "quota exhausted"}})], False, True),
        ([INIT, json.dumps({"event": "result", "result": {"status": "CANCELED"}})], False, True),
        ([INIT, STEP], True, False),
        ([INIT, "not json"], True, False),
        ([json.dumps({"type": "result", "is_error": False})], True, False),
        ([INIT, json.dumps({"event": "result", "result": {"response": "no status"}})], True, True),
    ],
)
def test_agy_stream_failures_are_not_success(tmp_path: Path, lines: list[str], invalid: bool, error: bool) -> None:
    outcome = _interpret(tmp_path, lines)
    assert outcome.invalid_output is invalid
    assert outcome.provider_error is error
    if error:
        assert outcome.provider_error_detail


def test_agy_delivery_rule_is_collision_safe_excluded_and_removed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    rules = repo / ".agents" / "rules"
    rules.mkdir(parents=True)
    (rules / "team.md").write_text("team rule\n", encoding="utf-8")
    (repo / "GEMINI.md").write_text("repo guidance\n", encoding="utf-8")
    git(repo, "add", ".agents/rules/team.md", "GEMINI.md")
    git(repo, "commit", "-qm", "team guidance")
    handoff_text = (repo / "HANDOFF.md").read_text()
    prep = prepare_delivery(repo, "exec-1", handoff_text)
    path = rule_path(repo, "exec-1")
    body = path.read_text()
    assert body.startswith("---\n") and "trigger: always_on" in body
    assert body.endswith(handoff_text) and "Handoff execution: exec-1" in body
    assert "do not run the `handoff`" in body
    exclude = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").stdout.strip()
    assert RULE_EXCLUDE_PATTERN in Path(exclude).read_text().splitlines()
    assert git(repo, "status", "--porcelain").stdout.count("handoff-executor") == 0
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        prepare_delivery(repo, "exec-1", handoff_text)
    assert cleanup_delivery(repo, "exec-1", list(prep.artifacts["created_dirs"]))
    assert not path.exists()
    assert (rules / "team.md").read_text() == "team rule\n"
    assert (repo / "GEMINI.md").read_text() == "repo guidance\n"
    path.write_text("user file\n", encoding="utf-8")
    assert cleanup_delivery(repo, "exec-1") is False and path.read_text() == "user file\n"


def test_agy_delivery_refuses_symlinked_rules_and_removes_created_dirs(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    prep = prepare_delivery(repo, "e2", "# H\n")
    assert cleanup_delivery(repo, "e2", list(prep.artifacts["created_dirs"]))
    assert not (repo / ".agents").exists()
    (tmp_path / "elsewhere").mkdir()
    (repo / ".agents").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RuntimeError, match="symlink"):
        prepare_delivery(repo, "e3", "# H\n")
    assert not list((tmp_path / "elsewhere").iterdir())


def test_agy_delivery_rule_and_shared_skill_are_workflow_files() -> None:
    assert is_workflow_path(".agents/rules/handoff-executor-123.md")
    assert is_workflow_path(".agents/skills/handoff-cli/SKILL.md")
    assert not is_workflow_path(".agents/rules/team.md")
    assert not is_workflow_path(".agents/rules/handoff-executor-123.mdc")


@pytest.mark.server
def test_agy_executor_run_receives_rule_and_settings_and_cleans_up(tmp_path: Path) -> None:
    from a2a_harness import stop_managed, write_handoff

    repo, env = managed_repo(tmp_path, provider="agy")
    write_handoff(repo, status="DRAFT")
    try:
        assert handoff(env, "server", "start", str(repo)).returncode == 0
        assert handoff(env, "approve", str(repo)).returncode == 0
        run = handoff(env, "execute", str(repo))
        assert run.returncode == 0, run.stdout + run.stderr
    finally:
        stop_managed(repo)
    probe = json.loads((repo / "DELIVERY_PROBE").read_text())
    assert probe["rules"] and probe["rules"][0].startswith("handoff-executor-")
    assert probe["rule_has_handoff"] is True
    assert probe["config"]["permissions"]["deny"] == agy_settings(repo)["permissions"]["deny"]
    assert probe["model"] == "fake-model"
    assert (repo / "AUTH_PROBE").read_text() == ""
    rules_dir = repo / ".agents" / "rules"
    assert not rules_dir.exists() or not list(rules_dir.glob("handoff-executor-*"))
