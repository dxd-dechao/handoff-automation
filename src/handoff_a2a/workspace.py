"""Registered git workspace, execute lock, and HANDOFF.md snapshot checks."""

from __future__ import annotations

import difflib
import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from handoff_a2a.contracts import ELIGIBLE_HANDOFF_STATUSES, READY_FOR_QA, snapshot_sha256

HANDOFF_NAME = "HANDOFF.md"
ARCHIVE_NAME = "HANDOFF-ARCHIVE.md"
CONFIG_NAME = ".handoff-config.json"
LOCK_DIRNAME = "execute.lock"
SUBMIT_LOCK_DIRNAME = "submit.lock"
LOG_DIRNAME = ".handoff-logs"
LOCAL_SETTINGS = ".claude/settings.local.json"
WORKFLOW_ROOT_FILES = frozenset({HANDOFF_NAME, ARCHIVE_NAME, CONFIG_NAME})

_STATUS_RE = re.compile(r"^\*\*Status:\*\*\s*(.*?)\s*$", re.MULTILINE)
_BRANCH_RE = re.compile(r"^\*\*Branch:\*\*\s*(.*?)\s*$", re.MULTILINE)
_HEADING_RE = re.compile(r"^## .+$", re.MULTILINE)
_STRUCTURE_HEADINGS = ("## Current Task", "## Execution Notes", "## QA Feedback")


class WorkspaceError(Exception):
    """Pre-worker workspace/request refusal."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class HandoffStructureError(WorkspaceError):
    """The file does not have exactly one of each required heading, in order."""

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class WorkspaceBusy(WorkspaceError):
    pass


@dataclass(frozen=True)
class GitState:
    branch: str
    head: str
    status: str
    diff: str


@dataclass(frozen=True)
class HandoffDocument:
    text: str
    status: str
    branch: str
    execution_notes: str
    planner_fingerprint: str


def read_status(text: str) -> str:
    match = _STATUS_RE.search(text)
    return match.group(1).strip() if match else ""


def read_declared_branch(text: str) -> str:
    """Branch field value; Markdown code decoration (`name`) is not part of the name."""
    match = _BRANCH_RE.search(text)
    if not match:
        return ""
    value = match.group(1).strip()
    if len(value) > 2 and value.startswith("`") and value.endswith("`") and "`" not in value[1:-1]:
        value = value[1:-1].strip()
    return value


def _heading_counts(text: str) -> dict[str, list[int]]:
    """Line indexes of the three required headings. A heading counts only as a whole line."""
    found: dict[str, list[int]] = {heading: [] for heading in _STRUCTURE_HEADINGS}
    for index, line in enumerate(text.splitlines()):
        if line in found:
            found[line].append(index)
    return found


def handoff_structure(text: str) -> list[str]:
    """Problems with the three required headings. An empty list means well-formed.

    Each heading is a whole line, so a CRLF file matches its LF form and a
    heading quoted mid-line does not count. Other ``## `` headings inside
    Current Task are rejected; ``###`` and deeper are not headings.
    """
    found = _heading_counts(text)
    problems: list[str] = []
    for heading in _STRUCTURE_HEADINGS:
        count = len(found[heading])
        if count == 0:
            problems.append(f"`{heading}` is missing")
        elif count != 1:
            problems.append(f"`{heading}` appears {count} times")
    if problems:
        return problems
    positions = [found[heading][0] for heading in _STRUCTURE_HEADINGS]
    if positions != sorted(positions):
        for later in range(1, len(_STRUCTURE_HEADINGS)):
            for earlier in range(later):
                if positions[later] < positions[earlier]:
                    problems.append(
                        f"`{_STRUCTURE_HEADINGS[later]}` appears before `{_STRUCTURE_HEADINGS[earlier]}`"
                    )
        return problems
    lines = text.splitlines()
    start = positions[0] + 1
    end = positions[1]
    for line in lines[start:end]:
        if line.startswith("## ") and not line.startswith("###"):
            problems.append(f"`{line}` is inside Current Task; use ### or deeper")
    return problems


def _require_unambiguous(text: str) -> None:
    """Raise when a hash would have to pick the first or last of several headings."""
    found = _heading_counts(text)
    problems: list[str] = []
    for heading in ("## Current Task", "## QA Feedback"):
        count = len(found[heading])
        if count > 1:
            problems.append(f"`{heading}` appears {count} times")
    if problems:
        raise HandoffStructureError(problems)


def _section(text: str, heading: str) -> str:
    matches = list(_HEADING_RE.finditer(text))
    for index, match in enumerate(matches):
        if match.group(0).strip() == heading:
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            return text[match.end() : end]
    return ""


def execution_notes(text: str) -> str:
    return _section(text, "## Execution Notes").strip()


def _current_task_without_status(text: str) -> str:
    _require_unambiguous(text)
    matches = list(_HEADING_RE.finditer(text))
    for index, match in enumerate(matches):
        heading = match.group(0).strip()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        if heading == "## Current Task":
            return _STATUS_RE.sub("**Status:**", text[match.start() : end])
    return ""


def planner_fingerprint(text: str) -> str:
    """Planner-owned plan + QA text, excluding Status and Execution Notes."""
    _require_unambiguous(text)
    matches = list(_HEADING_RE.finditer(text))
    qa = ""
    for index, match in enumerate(matches):
        heading = match.group(0).strip()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        if heading == "## QA Feedback":
            qa = text[match.start() : end]
    return f"{_current_task_without_status(text)}\n---\n{qa}"


def approved_plan_hash(text: str) -> str:
    """Hash the Current Task plan excluding Status; notes and QA are outside it."""
    return snapshot_sha256(_current_task_without_status(text))


def replace_status(text: str, status: str) -> str:
    """Replace the Status value and leave the rest of that line, including its ending."""
    pattern = re.compile(r"^(\*\*Status:\*\*[ \t]*)([^\r\n]*)", re.MULTILINE)
    if pattern.search(text):
        return pattern.sub(lambda _match: f"**Status:** {status}", text, count=1)
    return text


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\r"):
        return "\r"
    return "\n"


def _apply_ending(body: str, ending: str) -> str:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    if ending == "\n":
        return normalized
    return normalized.replace("\n", ending)


def render_qa(text: str, qa_body: str, *, status: str | None, append: bool) -> str:
    """Replace or append the QA Feedback body. ``status`` None leaves Status unchanged.

    Bytes before the QA body stay as they are. New QA text uses the line
    ending of the ``## QA Feedback`` heading line.
    """
    lines = text.splitlines(keepends=True)
    indexes = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == "## QA Feedback"]
    if len(indexes) != 1:
        raise HandoffStructureError(handoff_structure(text) or ["`## QA Feedback` is missing"])
    ending = _line_ending(lines[indexes[0]])
    head = "".join(lines[: indexes[0] + 1])
    body = "".join(lines[indexes[0] + 1 :])
    payload = _apply_ending(qa_body, ending)
    if append:
        if not body:
            new_body = ending + payload
        elif body.endswith("\n\n") or body.endswith("\r\n\r\n") or body.endswith("\r\r"):
            new_body = body + payload
        elif body.endswith("\n") or body.endswith("\r"):
            new_body = body + ending + payload
        else:
            new_body = body + ending + ending + payload
    else:
        new_body = payload
    updated = head + new_body
    if status is not None:
        updated = replace_status(updated, status)
    return updated


def plan_changed_since_approval(markdown: str, approved: str | None) -> bool:
    """Same comparison ``status`` prints. Unreadable structure is not a hash mismatch."""
    if not approved:
        return False
    try:
        return approved_plan_hash(markdown) != approved
    except HandoffStructureError:
        return False


# Generated by `handoff skill install` / `handoff init --planner <host>` and by
# the Cursor and Antigravity Executors' per-run delivery. Only these exact locations; other
# .cursor/.agents/.claude content is code.
PLANNER_SKILL_DIR = ".cursor/skills/handoff-cli"
PLANNER_SKILL_DIRS = (PLANNER_SKILL_DIR, ".agents/skills/handoff-cli", ".claude/skills/handoff-cli")
_DELIVERY_RULE_RE = re.compile(
    r"^(\.cursor/rules/handoff-executor-[^/]+\.mdc|\.agents/rules/handoff-executor-[^/]+\.md)$"
)


def is_bytecode_path(rel: str) -> bool:
    """Python bytecode is not source. Untracked copies are ignored by fingerprints."""
    normalized = rel.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    parts = [part for part in normalized.split("/") if part]
    if not parts:
        return False
    if "__pycache__" in parts:
        return True
    return parts[-1].endswith(".pyc") or parts[-1].endswith(".pyo")


def is_workflow_path(rel: str) -> bool:
    normalized = rel.replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized in WORKFLOW_ROOT_FILES:
        return True
    if normalized == LOCAL_SETTINGS:
        return True
    if any(normalized == d or normalized.startswith(f"{d}/") for d in PLANNER_SKILL_DIRS):
        return True
    if _DELIVERY_RULE_RE.match(normalized):
        return True
    return normalized == LOG_DIRNAME or normalized.startswith(f"{LOG_DIRNAME}/")


def _normalize_owned(text: str) -> str:
    """Drop trailing whitespace, blank lines, and `---` separator lines."""
    kept = []
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped == "" or stripped == "---":
            continue
        kept.append(stripped)
    return "\n".join(kept)


def _boundary_note(before: str, after: str) -> str | None:
    if before == after:
        return None
    if _normalize_owned(before) == _normalize_owned(after):
        return "ignored trailing whitespace, blank lines, or --- separators at section boundaries"
    return None


def section_diff(before: str, after: str, limit: int = 20) -> str:
    """Short unified diff of Planner-owned text. Section headings are kept."""
    diff = list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="approved",
            tofile="delivery",
            lineterm="",
        )
    )
    if len(diff) <= limit:
        return "\n".join(diff)
    kept: list[str] = []
    for line in diff:
        body = line[1:] if line[:1] in "+-" else line
        heading = line.startswith(("---", "+++", "@@")) or body.startswith("## ")
        if heading or len(kept) < limit:
            kept.append(line)
    if len(kept) < len(diff):
        kept.append(f"... {len(diff) - len(kept)} more diff lines")
    return "\n".join(kept)


def parse_handoff(text: str) -> HandoffDocument:
    try:
        fingerprint = planner_fingerprint(text)
    except HandoffStructureError:
        fingerprint = ""
    return HandoffDocument(
        text=text,
        status=read_status(text),
        branch=read_declared_branch(text),
        execution_notes=execution_notes(text),
        planner_fingerprint=fingerprint,
    )


class ExecuteLock:
    """Atomic `.handoff-logs/execute.lock` directory lock. Never deletes a foreign lock."""

    def __init__(self, workspace: Path):
        self.path = workspace / LOG_DIRNAME / LOCK_DIRNAME
        self._held = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.mkdir()
        except FileExistsError as exc:
            raise WorkspaceBusy(
                f"workspace busy (or crashed): remove {self.path} to clear"
            ) from exc
        self._held = True

    def write_owner(self, payload: dict[str, Any]) -> None:
        if not self._held:
            raise WorkspaceError("execute lock is not held")
        (self.path / "owner.json").write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )

    def owner(self) -> dict[str, Any] | None:
        path = self.path / "owner.json"
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None

    def release(self) -> None:
        if not self._held:
            return
        owner = self.path / "owner.json"
        if owner.exists():
            owner.unlink()
        self.path.rmdir()
        self._held = False

    def held(self) -> bool:
        return self._held


class DirLock:
    """Atomic directory lock. Never deletes a foreign lock."""

    def __init__(self, path: Path):
        self.path = path
        self._held = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.mkdir()
        except FileExistsError as exc:
            raise WorkspaceBusy(f"busy (or crashed): remove {self.path} to clear") from exc
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        try:
            self.path.rmdir()
        except OSError:
            return
        self._held = False

    def held(self) -> bool:
        return self._held

    def __enter__(self) -> "DirLock":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def submit_lock(workspace: Path) -> DirLock:
    return DirLock(workspace / LOG_DIRNAME / SUBMIT_LOCK_DIRNAME)


def release_lock_if_owner(workspace: Path, execution_id: str) -> bool:
    """Remove this execution's leftover lock directory after verified stop. Never a foreign lock."""
    lock = workspace / LOG_DIRNAME / LOCK_DIRNAME
    owner_path = lock / "owner.json"
    if not lock.is_dir() or not owner_path.is_file():
        return False
    try:
        data = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or data.get("execution_id") != execution_id:
        return False
    owner_path.unlink()
    try:
        lock.rmdir()
    except OSError:
        return False
    return True


class GitWorkspace:
    def __init__(self, workspace_id: str, path: Path):
        self.workspace_id = workspace_id
        self.path = path.resolve()
        self.lock = ExecuteLock(self.path)
        self.handoff_path = self.path / HANDOFF_NAME

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise WorkspaceError(
                f"git {' '.join(args)} failed: {result.stderr.strip() or result.stdout.strip()}"
            )
        return result.stdout.strip("\n")

    def git_bytes(self, *args: str) -> bytes:
        result = subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=False,
            capture_output=True,
        )
        if result.returncode != 0:
            err = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
            raise WorkspaceError(f"git {' '.join(args)} failed: {err}")
        return result.stdout

    def require_git_checkout(self) -> None:
        if not (self.path / ".git").exists() and not (self.path / ".git").is_file():
            # git rev-parse is the authority for worktrees / linked checkouts
            try:
                self.git("rev-parse", "--is-inside-work-tree")
            except WorkspaceError as exc:
                raise WorkspaceError(f"workspace is not a git working tree: {self.path}") from exc
        if not self.handoff_path.is_file():
            raise WorkspaceError(f"no {HANDOFF_NAME} in {self.path}")

    def current_branch(self) -> str:
        return self.git("branch", "--show-current")

    def current_head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def snapshot(self) -> GitState:
        return GitState(
            branch=self.current_branch(),
            head=self.current_head(),
            status=self.git("status", "--porcelain"),
            diff=self.git("diff", "HEAD"),
        )

    def _untracked_files(self) -> list[str]:
        output = self.git("ls-files", "--others", "--exclude-standard")
        if not output.strip():
            return []
        return [line.replace("\\", "/") for line in output.splitlines() if line]

    def code_fingerprint(self) -> str:
        """Deterministic hash of branch/HEAD plus tracked diffs and nonignored untracked code."""
        untracked: list[list[str]] = []
        for rel in self._untracked_files():
            if is_workflow_path(rel) or is_bytecode_path(rel):
                continue
            path = self.path / rel
            data = path.read_bytes() if path.is_file() else b""
            untracked.append([rel, snapshot_sha256(data)])
        untracked.sort(key=lambda item: item[0])
        payload = {
            "branch": self.current_branch(),
            "head": self.current_head(),
            "index": snapshot_sha256(self.git_bytes("diff", "--cached", "--binary")),
            "worktree": snapshot_sha256(self.git_bytes("diff", "--binary")),
            "untracked": untracked,
        }
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        return snapshot_sha256(encoded)

    def dirty_code_paths(self) -> list[str]:
        """Non-workflow paths that keep the code baseline dirty."""
        porcelain = self.git("status", "--porcelain", "-uall")
        found: list[str] = []
        for line in porcelain.splitlines():
            if len(line) < 4:
                continue
            path = line[3:]
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            if path.startswith('"') and path.endswith('"'):
                path = path[1:-1]
            path = path.replace("\\", "/")
            # Only untracked bytecode is ignored. A committed .pyc still counts.
            if line.startswith("??") and is_bytecode_path(path):
                continue
            if not is_workflow_path(path):
                found.append(path)
        return found

    def code_is_clean(self) -> bool:
        return not self.dirty_code_paths()

    def local_branch_exists(self, name: str) -> bool:
        if not name or any(ch in name for ch in (" ", "\n", "\t")):
            return False
        result = subprocess.run(
            ["git", "-C", str(self.path), "show-ref", "--verify", "--quiet", f"refs/heads/{name}"],
            check=False,
            capture_output=True,
        )
        return result.returncode == 0

    def create_branch_from_head(self, name: str) -> None:
        """Create and check out `name` from the current HEAD. Never switches an existing branch."""
        if self.local_branch_exists(name):
            raise WorkspaceError(f"branch {name} already exists")
        if not self.code_is_clean():
            raise WorkspaceError("refusing to create a branch with uncommitted code changes")
        self.git("switch", "-c", name)

    def verify_code_fingerprint(self, expected: str) -> None:
        actual = self.code_fingerprint()
        if actual != expected:
            raise WorkspaceError(
                "expected_code_fingerprint does not match the current workspace code snapshot"
            )

    def write_handoff_text(self, text: str) -> None:
        self.handoff_path.write_text(text, encoding="utf-8")

    def commits_between(self, before: str, after: str) -> list[tuple[str, str]]:
        if not before or not after or before == after:
            return []
        output = self.git("log", "--format=%H\t%s", f"{before}..{after}")
        if not output.strip():
            return []
        commits = []
        for line in output.splitlines():
            sha, _, subject = line.partition("\t")
            commits.append((sha, subject))
        return commits

    def read_handoff_bytes(self) -> bytes:
        return self.handoff_path.read_bytes()

    def read_handoff_text(self) -> str:
        return self.handoff_path.read_text(encoding="utf-8")

    def validate_request(
        self,
        *,
        workspace_id: str,
        expected_branch: str,
        expected_head: str,
        handoff_markdown: str,
        request_sha256: str,
        expected_code_fingerprint: str | None = None,
    ) -> HandoffDocument:
        if workspace_id != self.workspace_id:
            raise WorkspaceError(
                f"workspace_id {workspace_id!r} is not this server's registered workspace"
            )
        self.require_git_checkout()
        local_bytes = self.read_handoff_bytes()
        incoming_bytes = handoff_markdown.encode("utf-8")
        local_digest = snapshot_sha256(local_bytes)
        if request_sha256 != snapshot_sha256(incoming_bytes) or incoming_bytes != local_bytes:
            raise WorkspaceError(
                "incoming HANDOFF snapshot does not match the local file (hash or bytes)"
            )
        if local_digest != request_sha256:
            raise WorkspaceError("request_sha256 does not match local HANDOFF.md bytes")
        document = parse_handoff(local_bytes.decode("utf-8"))
        if document.status not in ELIGIBLE_HANDOFF_STATUSES:
            raise WorkspaceError(
                f"HANDOFF status {document.status!r} is not eligible for execution"
            )
        checked_out = self.current_branch()
        head = self.current_head()
        if not document.branch:
            raise WorkspaceError("HANDOFF.md has no Branch field")
        if expected_branch != document.branch or expected_branch != checked_out:
            raise WorkspaceError(
                "expected_branch, HANDOFF Branch, and checked-out branch must agree"
            )
        if expected_head != head:
            raise WorkspaceError("stale expected_head: does not match current HEAD")
        if expected_code_fingerprint:
            self.verify_code_fingerprint(expected_code_fingerprint)
        return document

    def evaluate_transition(self, before: HandoffDocument) -> tuple[HandoffDocument, bool, str | None, str | None]:
        """Return (document, accepted, reason, note).

        The note is set when the only Planner-owned differences are trailing
        whitespace, blank lines, or `---` separators. `approved_plan_hash` is
        not involved.
        """
        text = self.read_handoff_text()
        problems = handoff_structure(text)
        if problems:
            broken = HandoffDocument(
                text=text,
                status=read_status(text),
                branch=read_declared_branch(text),
                execution_notes=execution_notes(text),
                planner_fingerprint="",
            )
            return broken, False, "; ".join(problems), None
        after = parse_handoff(text)
        note = _boundary_note(before.planner_fingerprint, after.planner_fingerprint)
        plan_intact = note is not None or after.planner_fingerprint == before.planner_fingerprint
        if after.status == "APPROVED":
            return after, False, "executor must not set Status to APPROVED", None
        if not plan_intact:
            diff = section_diff(before.planner_fingerprint, after.planner_fingerprint)
            reason = "executor changed Planner-owned plan or QA sections"
            if diff:
                reason = f"{reason}\n{diff}"
            return after, False, reason, None
        if after.status != READY_FOR_QA:
            return (
                after,
                False,
                f"expected Status {READY_FOR_QA}, found {after.status!r}",
                None,
            )
        return after, True, None, note
