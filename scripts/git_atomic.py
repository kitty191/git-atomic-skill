#!/usr/bin/env python3
"""Zero-dependency hunk-level Git engine for atomic commits.

Supports both Micro-Commit Mode (`commit`) and Slice Mode
(`inspect` -> `validate-plan` -> `verify` -> `apply` / `rollback`).
Requires only Python 3.10+ standard library and Git.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable

BACKUP_REF_PREFIX = "refs/git-atomic-backup/"
SNAPSHOT_REL_PATH = os.path.join("git-atomic", "snapshot.json")

HUNK_HEADER_RE = re.compile(
    rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: ?(.*))?$"
)
CONVENTIONAL_COMMIT_RE = re.compile(
    r"^(feat|fix|refactor|docs|test|chore|style|perf|build|ci|revert)"
    r"(\([a-zA-Z0-9._/-]+\))?!?: .+"
)

GIT_DIFF_CONFIG_ARGS = [
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "diff.renames=true",
    "-c",
    "core.quotepath=false",
    "-c",
    "color.ui=false",
]


class AtomicError(Exception):
    """Structured error surfaced cleanly in text or JSON output."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.exit_code = exit_code


@dataclasses.dataclass
class FileChange:
    file_key: str
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    status: str
    old_path: str | None
    path: str
    sources: list[str]


@dataclasses.dataclass
class HunkUnit:
    id: str
    file_key: str
    path: str
    old_path: str | None
    change_type: str  # modify | add | delete | rename | binary | mode
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    old_range: dict[str, int] | None
    new_range: dict[str, int] | None
    header: str
    context: str
    additions: int
    deletions: int
    is_binary: bool
    sources: list[str]
    preview: str
    hunk_index: int | None = None
    line_delta: int = 0
    raw_body_bytes: bytes = b""
    is_typechange: bool = False
    is_gitlink: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "old_path": self.old_path,
            "change_type": self.change_type,
            "old_mode": self.old_mode,
            "new_mode": self.new_mode,
            "old_range": self.old_range,
            "new_range": self.new_range,
            "header": self.header,
            "context": self.context,
            "additions": self.additions,
            "deletions": self.deletions,
            "is_binary": self.is_binary,
            "sources": self.sources,
            "preview": self.preview,
        }


@dataclasses.dataclass
class WorkspaceSnapshot:
    repo_root: str
    git_dir: str
    head_commit: str
    head_branch: str | None
    head_tree_hash: str
    working_tree_hash: str
    staged_tree_hash: str
    file_changes: list[FileChange]
    hunks: list[HunkUnit]

    @property
    def clean(self) -> bool:
        return len(self.hunks) == 0


def split_lf_lines(data: bytes) -> list[bytes]:
    """Split bytes strictly on LF (0x0A), keeping line endings intact."""
    if not data:
        return []
    parts = data.split(b"\n")
    lines: list[bytes] = []
    for idx, part in enumerate(parts):
        if idx < len(parts) - 1:
            lines.append(part + b"\n")
        elif part:
            lines.append(part)
    return lines


def decode_text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def decode_path(data: bytes) -> str:
    return data.decode("utf-8", errors="surrogateescape")


def git_quote_path(prefix: str, rel_path: str) -> bytes:
    """Format a Git C-quoted diff path header token such as b'\"a/my file.py\"'."""
    raw = (prefix + rel_path).encode("utf-8", errors="surrogateescape")
    out = bytearray(b'"')
    for byte in raw:
        if byte == ord("\\"):
            out.extend(b"\\\\")
        elif byte == ord('"'):
            out.extend(b'\\"')
        elif byte == ord("\t"):
            out.extend(b"\\t")
        elif byte == ord("\n"):
            out.extend(b"\\n")
        elif byte == ord("\r"):
            out.extend(b"\\r")
        elif byte < 0x20 or byte == 0x7F:
            out.extend(f"\\{byte:03o}".encode("ascii"))
        else:
            out.append(byte)
    out.append(ord('"'))
    return bytes(out)


def is_zero_oid(oid: str) -> bool:
    return bool(oid) and set(oid) == {"0"}


def format_range(start: int, count: int) -> str:
    return f"{start},{count}"


def to_posix_path(rel_path: str) -> str:
    """Normalize any relative path string to POSIX forward-slash style."""
    return PurePosixPath(rel_path.replace("\\", "/")).as_posix()


def join_native(base_dir: str, posix_rel: str) -> str:
    """Join a native OS base path with a Git POSIX relative path safely."""
    parts = [p for p in PurePosixPath(to_posix_path(posix_rel)).parts if p not in ("", ".")]
    return os.path.join(base_dir, *parts) if parts else base_dir


def quote_cli_arg(arg: str) -> str:
    """Quote a CLI argument safely for the host platform shell."""
    if os.name == "nt":
        if not arg or any(ch in arg for ch in ' \t"&|<>^()'):
            escaped = arg.replace('"', '\\"')
            return f'"{escaped}"'
        return arg
    return shlex.quote(arg)


def _clear_readonly_and_retry(
    func: Callable[..., Any], path: str, _exc: Any
) -> None:
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        func(path)
    except OSError:
        pass


def rmtree_force(path: str | os.PathLike[str]) -> None:
    """Remove a directory tree, clearing Windows read-only .git bits on Python 3.10+."""
    if not os.path.lexists(path):
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)


class GitRepo:
    """Thin subprocess wrapper around Git anchored at repository root."""

    def __init__(self, start_dir: str | None = None) -> None:
        self.start_dir = os.path.realpath(start_dir or os.getcwd())
        root_proc = self._exec(
            ["rev-parse", "--show-toplevel"],
            cwd=self.start_dir,
            check=False,
        )
        if root_proc.returncode != 0:
            raise AtomicError(
                "not_a_git_repo",
                f"Not inside a Git repository: {self.start_dir}",
                {"stderr": decode_text(root_proc.stderr).strip()},
            )
        self.root = os.path.realpath(decode_text(root_proc.stdout).strip())
        self.git_dir = self._resolve_git_path(
            self._text(["rev-parse", "--git-dir"]).strip()
        )
        self.common_dir = self._resolve_git_path(
            self._text(["rev-parse", "--git-common-dir"]).strip()
        )
        self._ignore_case: bool | None = None

    def _resolve_git_path(self, raw_path: str) -> str:
        if os.path.isabs(raw_path):
            return os.path.realpath(raw_path)
        return os.path.realpath(os.path.join(self.root, raw_path))

    def _exec(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = ["git", *args]
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.root,
            env=env,
            input=input_bytes,
            capture_output=True,
        )
        if check and proc.returncode != 0:
            raise AtomicError(
                "git_command_failed",
                f"Git command failed: {' '.join(cmd)}",
                {
                    "command": cmd,
                    "returncode": proc.returncode,
                    "stdout": decode_text(proc.stdout),
                    "stderr": decode_text(proc.stderr),
                },
            )
        return proc

    def _text(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        check: bool = True,
    ) -> str:
        proc = self._exec(
            args,
            cwd=cwd,
            env=env,
            input_bytes=input_bytes,
            check=check,
        )
        return decode_text(proc.stdout)

    def _bytes(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        check: bool = True,
    ) -> bytes:
        return self._exec(
            args,
            cwd=cwd,
            env=env,
            input_bytes=input_bytes,
            check=check,
        ).stdout

    def git_path(self, rel: str) -> str:
        raw = self._text(["rev-parse", "--git-path", rel]).strip()
        return self._resolve_git_path(raw)

    def head_commit(self) -> str:
        proc = self._exec(["rev-parse", "--verify", "HEAD"], check=False)
        if proc.returncode != 0:
            raise AtomicError(
                "unborn_head",
                "Repository has no commits yet (unborn HEAD). Create an initial commit before using git-atomic.",
                {"stderr": decode_text(proc.stderr).strip()},
            )
        return decode_text(proc.stdout).strip()

    def head_branch(self) -> str | None:
        proc = self._exec(["symbolic-ref", "--short", "-q", "HEAD"], check=False)
        if proc.returncode != 0:
            return None
        name = decode_text(proc.stdout).strip()
        return name or None

    def tree_of(self, rev: str) -> str:
        return self._text(["rev-parse", f"{rev}^{{tree}}"]).strip()

    def cat_blob(self, oid: str) -> bytes:
        return self._bytes(["cat-file", "blob", oid])

    def is_ignore_case(self) -> bool:
        if self._ignore_case is None:
            proc = self._exec(
                ["config", "--bool", "--get", "core.ignorecase"], check=False
            )
            if proc.returncode == 0:
                self._ignore_case = (
                    decode_text(proc.stdout).strip().lower() == "true"
                )
            else:
                self._ignore_case = os.name == "nt"
        return self._ignore_case

    def has_user_identity(self) -> bool:
        name = self._exec(["config", "--get", "user.name"], check=False)
        email = self._exec(["config", "--get", "user.email"], check=False)
        return (
            name.returncode == 0
            and bool(decode_text(name.stdout).strip())
            and email.returncode == 0
            and bool(decode_text(email.stdout).strip())
        )

    def check_no_unresolved_conflicts(self) -> None:
        unmerged = self._bytes(["ls-files", "-u", "-z"])
        if not unmerged:
            return
        files: set[str] = set()
        for entry in unmerged.split(b"\x00"):
            if not entry:
                continue
            tab_idx = entry.find(b"\t")
            if tab_idx != -1:
                files.add(decode_path(entry[tab_idx + 1 :]))
        sorted_files = sorted(files)
        raise AtomicError(
            "unresolved_conflicts",
            f"Repository has unresolved merge conflicts in {len(sorted_files)} file(s): "
            f"{', '.join(sorted_files)}. Resolve conflicts before running git-atomic.",
            {"conflicted_files": sorted_files},
        )

    def compute_working_and_staged_trees(self, head_commit: str) -> tuple[str, str]:
        """Compute canonical tree hashes of the real index and full working tree.

        Uses a temporary GIT_INDEX_FILE outside the repository so the user's
        real index and working tree are never modified or locked.
        """
        self.check_no_unresolved_conflicts()
        real_index = self.git_path("index")
        tmp_dir = tempfile.mkdtemp(prefix="git-atomic-idx-")
        try:
            tmp_index = os.path.join(tmp_dir, "index")
            env = dict(os.environ)
            env["GIT_INDEX_FILE"] = tmp_index

            if os.path.exists(real_index):
                shutil.copy2(real_index, tmp_index)
                os.chmod(tmp_index, stat.S_IWRITE | stat.S_IREAD)
            else:
                self._exec(["read-tree", head_commit], env=env)

            staged_tree = self._text(["write-tree"], env=env).strip()
            self._exec(["add", "-A"], env=env)
            working_tree = self._text(["write-tree"], env=env).strip()
            return working_tree, staged_tree
        finally:
            rmtree_force(tmp_dir)

    def parse_status_sources(self) -> dict[str, list[str]]:
        """Map repo-relative POSIX paths to staged/unstaged/untracked labels."""
        raw = self._bytes(["status", "--porcelain=v1", "-z", "-uall"])
        sources: dict[str, set[str]] = {}
        tokens = raw.split(b"\x00")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            if not entry:
                i += 1
                continue
            if len(entry) < 4:
                i += 1
                continue
            x = chr(entry[0])
            y = chr(entry[1])
            path = decode_path(entry[3:])
            if x in ("R", "C") and i + 1 < len(tokens):
                # In porcelain v1 -z: "R  new_path\0old_path\0"
                old_path = decode_path(tokens[i + 1])
                sources.setdefault(path, set()).add("staged")
                sources.setdefault(old_path, set()).add("staged")
                if y != " ":
                    sources[path].add("unstaged")
                i += 2
                continue
            if x == "?" and y == "?":
                sources.setdefault(path, set()).add("untracked")
            else:
                if x not in (" ", "?"):
                    sources.setdefault(path, set()).add("staged")
                if y not in (" ", "?"):
                    sources.setdefault(path, set()).add("unstaged")
            i += 1
        return {k: sorted(v) for k, v in sources.items()}

    def snapshot_file_path(self) -> str:
        return self.git_path(SNAPSHOT_REL_PATH)

    def save_snapshot_metadata(self, snap: WorkspaceSnapshot) -> str:
        path = self.snapshot_file_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "version": 1,
            "saved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "repo_root": snap.repo_root,
            "head_commit": snap.head_commit,
            "head_tree_hash": snap.head_tree_hash,
            "base_tree_hash": snap.working_tree_hash,
            "working_tree_hash": snap.working_tree_hash,
            "staged_tree_hash": snap.staged_tree_hash,
            "hunk_ids": [h.id for h in snap.hunks],
        }
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        return path

    def load_snapshot_metadata(self) -> dict[str, Any] | None:
        path = self.snapshot_file_path()
        if not os.path.exists(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def clear_snapshot_metadata(self) -> None:
        path = self.snapshot_file_path()
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass


def parse_raw_diff_tree(
    raw: bytes, status_sources: dict[str, list[str]]
) -> list[FileChange]:
    """Parse `git diff-tree -r -M -z --raw` byte stream into FileChange list."""
    changes: list[FileChange] = []
    pos = 0
    length = len(raw)
    while pos < length:
        if raw[pos : pos + 1] != b":":
            raise AtomicError(
                "diff_parse_error",
                f"Unexpected raw diff-tree byte at offset {pos}.",
            )
        nul1 = raw.index(b"\x00", pos)
        meta = raw[pos + 1 : nul1].decode("ascii")
        parts = meta.split(" ")
        if len(parts) != 5:
            raise AtomicError(
                "diff_parse_error",
                f"Unexpected diff-tree metadata format: {meta}",
            )
        old_mode, new_mode, old_oid, new_oid, status = parts
        pos = nul1 + 1

        nul2 = raw.index(b"\x00", pos)
        path1 = decode_path(raw[pos:nul2])
        pos = nul2 + 1

        if status.startswith(("R", "C")):
            nul3 = raw.index(b"\x00", pos)
            path2 = to_posix_path(decode_path(raw[pos:nul3]))
            pos = nul3 + 1
            old_path: str | None = to_posix_path(path1)
            path = path2
        else:
            old_path = None
            path = to_posix_path(path1)

        src = sorted(
            set(status_sources.get(path, []))
            | (set(status_sources.get(old_path, [])) if old_path else set())
        )
        file_key = f"{status}:{old_path or ''}->{path}"
        changes.append(
            FileChange(
                file_key=file_key,
                old_mode=old_mode,
                new_mode=new_mode,
                old_oid=old_oid,
                new_oid=new_oid,
                status=status,
                old_path=old_path,
                path=path,
                sources=src,
            )
        )

    changes.sort(key=lambda c: (c.path, c.old_path or "", c.status))
    return changes


@dataclasses.dataclass
class ParsedHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    context: str
    body_bytes: bytes
    additions: int
    deletions: int


def parse_blob_diff_hunks(diff_bytes: bytes) -> tuple[bool, list[ParsedHunk]]:
    """Parse `git diff -U3 <oid1> <oid2>` strictly by line-count accounting.

    Returns (is_binary, parsed_hunks).
    """
    lines = split_lf_lines(diff_bytes)
    is_binary = False
    hunks: list[ParsedHunk] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.rstrip(b"\r\n")
        if not hunks and (
            stripped.startswith(b"Binary files ")
            or stripped == b"GIT binary patch"
        ):
            return True, []
        match = HUNK_HEADER_RE.match(stripped)
        if not match:
            i += 1
            continue

        old_start = int(match.group(1))
        old_count = int(match.group(2)) if match.group(2) is not None else 1
        new_start = int(match.group(3))
        new_count = int(match.group(4)) if match.group(4) is not None else 1
        context = decode_text(match.group(5) or b"").strip()
        header = decode_text(stripped)

        old_rem = old_count
        new_rem = new_count
        additions = 0
        deletions = 0
        body_parts: list[bytes] = []
        i += 1

        while i < n and (old_rem > 0 or new_rem > 0):
            hline = lines[i]
            if hline.startswith(b" "):
                old_rem -= 1
                new_rem -= 1
                body_parts.append(hline)
            elif hline.startswith(b"-"):
                old_rem -= 1
                deletions += 1
                body_parts.append(hline)
            elif hline.startswith(b"+"):
                new_rem -= 1
                additions += 1
                body_parts.append(hline)
            elif hline.startswith(b"\\"):
                body_parts.append(hline)
            else:
                raise AtomicError(
                    "diff_parse_error",
                    f"Malformed hunk body line while parsing {header!r}",
                )
            i += 1

        # Capture trailing "\ No newline at end of file" immediately following hunk
        while i < n and lines[i].startswith(b"\\"):
            body_parts.append(lines[i])
            i += 1

        if old_rem != 0 or new_rem != 0:
            raise AtomicError(
                "diff_parse_error",
                f"Incomplete hunk counts for {header!r}: old_rem={old_rem}, new_rem={new_rem}",
            )

        hunks.append(
            ParsedHunk(
                old_start=old_start,
                old_count=old_count,
                new_start=new_start,
                new_count=new_count,
                header=header,
                context=context,
                body_bytes=b"".join(body_parts),
                additions=additions,
                deletions=deletions,
            )
        )

    return is_binary, hunks


def verify_hunks_reconstruct_target(
    old_bytes: bytes, new_bytes: bytes, hunks: list[ParsedHunk]
) -> bool:
    """Prove mathematically that applying all parsed hunks reproduces new_bytes byte-for-byte."""
    old_lines = split_lf_lines(old_bytes)
    out: list[bytes] = []
    cursor = 0  # 0-based index into old_lines

    for hunk in hunks:
        expected_old: list[bytes] = []
        replacement_new: list[bytes] = []
        last_kind: bytes | None = None

        for hline in split_lf_lines(hunk.body_bytes):
            prefix = hline[:1]
            payload = hline[1:]
            if prefix == b" ":
                expected_old.append(payload)
                replacement_new.append(payload)
                last_kind = b" "
            elif prefix == b"-":
                expected_old.append(payload)
                last_kind = b"-"
            elif prefix == b"+":
                replacement_new.append(payload)
                last_kind = b"+"
            elif prefix == b"\\":
                if last_kind in (b" ", b"-") and expected_old:
                    if expected_old[-1].endswith(b"\n"):
                        expected_old[-1] = expected_old[-1][:-1]
                if last_kind in (b" ", b"+") and replacement_new:
                    if replacement_new[-1].endswith(b"\n"):
                        replacement_new[-1] = replacement_new[-1][:-1]

        if hunk.old_count == 0:
            start_idx = hunk.old_start
        else:
            start_idx = hunk.old_start - 1

        if start_idx < cursor or start_idx + len(expected_old) > len(old_lines):
            return False
        if old_lines[start_idx : start_idx + len(expected_old)] != expected_old:
            return False

        out.extend(old_lines[cursor:start_idx])
        out.extend(replacement_new)
        cursor = start_idx + len(expected_old)

    out.extend(old_lines[cursor:])
    return b"".join(out) == new_bytes


def build_preview(
    raw_lines: list[str], max_lines: int | None, prefix: str = ""
) -> str:
    if max_lines is not None and max_lines > 0 and len(raw_lines) > max_lines:
        shown = raw_lines[:max_lines]
        omitted = len(raw_lines) - max_lines
        body = "\n".join(f"{prefix}{line}" for line in shown)
        return f"{body}\n... ({omitted} more lines omitted)"
    return "\n".join(f"{prefix}{line}" for line in raw_lines)


def inspect_workspace(
    repo: GitRepo,
    *,
    max_preview_lines: int | None = 24,
) -> WorkspaceSnapshot:
    """Inspect full repository changes (staged + unstaged + untracked) into HunkUnits."""
    head_commit = repo.head_commit()
    head_branch = repo.head_branch()
    head_tree_hash = repo.tree_of(head_commit)
    working_tree_hash, staged_tree_hash = repo.compute_working_and_staged_trees(
        head_commit
    )

    if working_tree_hash == head_tree_hash:
        return WorkspaceSnapshot(
            repo_root=repo.root,
            git_dir=repo.git_dir,
            head_commit=head_commit,
            head_branch=head_branch,
            head_tree_hash=head_tree_hash,
            working_tree_hash=working_tree_hash,
            staged_tree_hash=staged_tree_hash,
            file_changes=[],
            hunks=[],
        )

    status_sources = repo.parse_status_sources()
    raw_diff = repo._bytes(
        [
            *GIT_DIFF_CONFIG_ARGS,
            "diff-tree",
            "-r",
            "-M",
            "-z",
            "--raw",
            head_tree_hash,
            working_tree_hash,
        ]
    )
    file_changes = parse_raw_diff_tree(raw_diff, status_sources)

    units: list[HunkUnit] = []
    counter = 1

    def next_id() -> str:
        nonlocal counter
        hid = f"H{counter:03d}"
        counter += 1
        return hid

    for fc in file_changes:
        kind = fc.status[0]

        if kind == "A":
            if fc.new_mode == "160000":
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=None,
                        change_type="add",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range=None,
                        new_range=None,
                        header=f"new submodule/gitlink ({fc.new_oid[:12]})",
                        context="",
                        additions=1,
                        deletions=0,
                        is_binary=False,
                        sources=fc.sources,
                        preview=f"+Subproject commit {fc.new_oid}",
                        is_gitlink=True,
                    )
                )
                continue
            blob = repo.cat_blob(fc.new_oid)
            is_symlink = fc.new_mode == "120000"
            is_bin = (not is_symlink) and (b"\x00" in blob[:8000])
            if is_bin:
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=None,
                        change_type="binary",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range=None,
                        new_range=None,
                        header=f"new binary file ({len(blob)} bytes, mode {fc.new_mode})",
                        context="",
                        additions=0,
                        deletions=0,
                        is_binary=True,
                        sources=fc.sources,
                        preview=f"[new binary file: {fc.path}, {len(blob)} bytes]",
                    )
                )
            else:
                text_lines = [
                    decode_text(l).rstrip("\r\n") for l in split_lf_lines(blob)
                ]
                line_count = len(text_lines)
                new_range = (
                    {"start": 1, "count": line_count}
                    if line_count > 0
                    else {"start": 0, "count": 0}
                )
                preview = (
                    f"[new empty file: {fc.path}, mode {fc.new_mode}]"
                    if line_count == 0
                    else build_preview(text_lines, max_preview_lines, prefix="+")
                )
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=None,
                        change_type="add",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range={"start": 0, "count": 0},
                        new_range=new_range,
                        header=(
                            f"@@ -0,0 +1,{line_count} @@ new file ({fc.new_mode})"
                            if line_count > 0
                            else f"new empty file ({fc.new_mode})"
                        ),
                        context="",
                        additions=line_count,
                        deletions=0,
                        is_binary=False,
                        sources=fc.sources,
                        preview=preview,
                    )
                )
            continue

        if kind == "D":
            if fc.old_mode == "160000":
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=None,
                        change_type="delete",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range=None,
                        new_range=None,
                        header=f"deleted submodule/gitlink ({fc.old_oid[:12]})",
                        context="",
                        additions=0,
                        deletions=1,
                        is_binary=False,
                        sources=fc.sources,
                        preview=f"-Subproject commit {fc.old_oid}",
                        is_gitlink=True,
                    )
                )
                continue
            blob = repo.cat_blob(fc.old_oid)
            is_symlink = fc.old_mode == "120000"
            is_bin = (not is_symlink) and (b"\x00" in blob[:8000])
            if is_bin:
                line_count = 0
                old_range = None
                preview = f"[deleted binary file: {fc.path}, {len(blob)} bytes]"
                header = f"deleted binary file ({len(blob)} bytes)"
            else:
                text_lines = [
                    decode_text(l).rstrip("\r\n") for l in split_lf_lines(blob)
                ]
                line_count = len(text_lines)
                old_range = (
                    {"start": 1, "count": line_count}
                    if line_count > 0
                    else {"start": 0, "count": 0}
                )
                preview = (
                    f"[deleted empty file: {fc.path}]"
                    if line_count == 0
                    else build_preview(text_lines, max_preview_lines, prefix="-")
                )
                header = (
                    f"@@ -1,{line_count} +0,0 @@ deleted file"
                    if line_count > 0
                    else "deleted empty file"
                )
            units.append(
                HunkUnit(
                    id=next_id(),
                    file_key=fc.file_key,
                    path=fc.path,
                    old_path=None,
                    change_type="delete",
                    old_mode=fc.old_mode,
                    new_mode=fc.new_mode,
                    old_oid=fc.old_oid,
                    new_oid=fc.new_oid,
                    old_range=old_range,
                    new_range={"start": 0, "count": 0} if not is_bin else None,
                    header=header,
                    context="",
                    additions=0,
                    deletions=line_count,
                    is_binary=is_bin,
                    sources=fc.sources,
                    preview=preview,
                )
            )
            continue

        if kind == "T":
            units.append(
                HunkUnit(
                    id=next_id(),
                    file_key=fc.file_key,
                    path=fc.path,
                    old_path=None,
                    change_type="mode",
                    old_mode=fc.old_mode,
                    new_mode=fc.new_mode,
                    old_oid=fc.old_oid,
                    new_oid=fc.new_oid,
                    old_range=None,
                    new_range=None,
                    header=f"typechange {fc.old_mode} -> {fc.new_mode}",
                    context="",
                    additions=0,
                    deletions=0,
                    is_binary=False,
                    sources=fc.sources,
                    preview=f"[typechange: {fc.path} {fc.old_mode} -> {fc.new_mode}]",
                    is_typechange=True,
                    is_gitlink=(fc.old_mode == "160000" or fc.new_mode == "160000"),
                )
            )
            continue

        # Handle Rename ('R') and Modify ('M')
        if kind == "R":
            units.append(
                HunkUnit(
                    id=next_id(),
                    file_key=fc.file_key,
                    path=fc.path,
                    old_path=fc.old_path,
                    change_type="rename",
                    old_mode=fc.old_mode,
                    new_mode=fc.old_mode,
                    old_oid=fc.old_oid,
                    new_oid=fc.old_oid,
                    old_range=None,
                    new_range=None,
                    header=f"rename {fc.old_path} -> {fc.path} ({fc.status})",
                    context="",
                    additions=0,
                    deletions=0,
                    is_binary=False,
                    sources=fc.sources,
                    preview=f"rename from {fc.old_path}\nrename to {fc.path}",
                )
            )

        content_changed = fc.old_oid != fc.new_oid
        mode_changed = fc.old_mode != fc.new_mode
        mode_handled_by_binary = False

        if content_changed:
            if fc.old_mode == "160000" or fc.new_mode == "160000":
                mode_handled_by_binary = True
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=fc.old_path,
                        change_type="modify",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range=None,
                        new_range=None,
                        header=f"submodule update {fc.old_oid[:12]} -> {fc.new_oid[:12]}",
                        context="",
                        additions=1,
                        deletions=1,
                        is_binary=False,
                        sources=fc.sources,
                        preview=f"-Subproject commit {fc.old_oid}\n+Subproject commit {fc.new_oid}",
                        is_gitlink=True,
                    )
                )
                old_blob = b""
                new_blob = b""
            else:
                old_blob = repo.cat_blob(fc.old_oid)
                new_blob = repo.cat_blob(fc.new_oid)
            is_symlink = fc.old_mode == "120000" or fc.new_mode == "120000"
            if fc.old_mode == "160000" or fc.new_mode == "160000":
                pass
            elif is_symlink:
                is_bin = True
                parsed_hunks: list[ParsedHunk] = []
            else:
                diff_bytes = repo._bytes(
                    [
                        *GIT_DIFF_CONFIG_ARGS,
                        "diff",
                        "--no-ext-diff",
                        "--no-color",
                        "-U3",
                        fc.old_oid,
                        fc.new_oid,
                    ]
                )
                is_bin, parsed_hunks = parse_blob_diff_hunks(diff_bytes)
                if not is_bin and (
                    not parsed_hunks
                    or not verify_hunks_reconstruct_target(
                        old_blob, new_blob, parsed_hunks
                    )
                ):
                    # Guaranteed byte-exact fallback for exotic encodings/diffs
                    is_bin = True
                    parsed_hunks = []

            if fc.old_mode == "160000" or fc.new_mode == "160000":
                pass
            elif is_bin:
                mode_handled_by_binary = True
                units.append(
                    HunkUnit(
                        id=next_id(),
                        file_key=fc.file_key,
                        path=fc.path,
                        old_path=fc.old_path,
                        change_type="binary",
                        old_mode=fc.old_mode,
                        new_mode=fc.new_mode,
                        old_oid=fc.old_oid,
                        new_oid=fc.new_oid,
                        old_range=None,
                        new_range=None,
                        header=f"binary change ({len(old_blob)} -> {len(new_blob)} bytes)",
                        context="",
                        additions=0,
                        deletions=0,
                        is_binary=True,
                        sources=fc.sources,
                        preview=f"[binary change: {fc.path}, {len(old_blob)} -> {len(new_blob)} bytes]",
                    )
                )
            else:
                for h_idx, ph in enumerate(parsed_hunks):
                    preview_lines = [
                        decode_text(l).rstrip("\r\n")
                        for l in split_lf_lines(ph.body_bytes)
                    ]
                    units.append(
                        HunkUnit(
                            id=next_id(),
                            file_key=fc.file_key,
                            path=fc.path,
                            old_path=fc.old_path,
                            change_type="modify",
                            old_mode=fc.old_mode,
                            new_mode=fc.old_mode,
                            old_oid=fc.old_oid,
                            new_oid=fc.new_oid,
                            old_range={
                                "start": ph.old_start,
                                "count": ph.old_count,
                            },
                            new_range={
                                "start": ph.new_start,
                                "count": ph.new_count,
                            },
                            header=ph.header,
                            context=ph.context,
                            additions=ph.additions,
                            deletions=ph.deletions,
                            is_binary=False,
                            sources=fc.sources,
                            preview=build_preview(
                                preview_lines, max_preview_lines
                            ),
                            hunk_index=h_idx,
                            line_delta=ph.new_count - ph.old_count,
                            raw_body_bytes=ph.body_bytes,
                        )
                    )

        if mode_changed and not mode_handled_by_binary:
            units.append(
                HunkUnit(
                    id=next_id(),
                    file_key=fc.file_key,
                    path=fc.path,
                    old_path=fc.old_path,
                    change_type="mode",
                    old_mode=fc.old_mode,
                    new_mode=fc.new_mode,
                    old_oid=fc.old_oid,
                    new_oid=fc.new_oid,
                    old_range=None,
                    new_range=None,
                    header=f"mode change {fc.old_mode} -> {fc.new_mode}",
                    context="",
                    additions=0,
                    deletions=0,
                    is_binary=False,
                    sources=fc.sources,
                    preview=f"old mode {fc.old_mode}\nnew mode {fc.new_mode}",
                )
            )

    return WorkspaceSnapshot(
        repo_root=repo.root,
        git_dir=repo.git_dir,
        head_commit=head_commit,
        head_branch=head_branch,
        head_tree_hash=head_tree_hash,
        working_tree_hash=working_tree_hash,
        staged_tree_hash=staged_tree_hash,
        file_changes=file_changes,
        hunks=units,
    )


def load_plan_file(plan_path: str) -> dict[str, Any]:
    try:
        if plan_path == "-":
            if hasattr(sys.stdin, "buffer"):
                raw = sys.stdin.buffer.read().decode("utf-8-sig")
            else:
                raw = sys.stdin.read()
        else:
            with open(plan_path, "rb") as fh:
                raw = fh.read().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise AtomicError(
            "plan_read_error",
            f"Unable to read plan file {plan_path!r}: {exc}",
        ) from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AtomicError(
            "plan_json_error",
            f"Invalid JSON in plan file {plan_path!r}: {exc}",
        ) from exc

    if not isinstance(data, dict):
        raise AtomicError(
            "invalid_plan_schema",
            "Plan root must be a JSON object with a 'commits' array.",
        )
    return data


def format_commit_message(commit_spec: dict[str, Any]) -> str:
    msg = commit_spec["message"].strip()
    body = commit_spec.get("body")
    if isinstance(body, str) and body.strip():
        return f"{msg}\n\n{body.strip()}\n"
    return f"{msg}\n"


def validate_plan(
    repo: GitRepo,
    snapshot: WorkspaceSnapshot,
    plan: dict[str, Any],
    *,
    require_full_coverage: bool = True,
    check_saved_snapshot: bool = True,
) -> dict[str, Any]:
    """Validate plan schema, snapshot freshness, and complete disjoint hunk coverage."""
    errors: list[str] = []
    warnings: list[str] = []

    if snapshot.clean:
        errors.append("Working tree is clean; there are no changes to commit.")

    expected_plan_tree = plan.get("base_tree_hash") or plan.get(
        "working_tree_hash"
    )
    if expected_plan_tree is not None:
        if not isinstance(expected_plan_tree, str):
            errors.append("'base_tree_hash' must be a string when provided.")
        elif expected_plan_tree != snapshot.working_tree_hash:
            errors.append(
                f"Working tree changed since plan was created "
                f"(plan expects {expected_plan_tree}, current is {snapshot.working_tree_hash}). "
                f"Re-run inspect."
            )

    if check_saved_snapshot:
        saved = repo.load_snapshot_metadata()
        if (
            saved
            and saved.get("head_commit") == snapshot.head_commit
            and saved.get("working_tree_hash")
            and saved.get("working_tree_hash") != snapshot.working_tree_hash
        ):
            errors.append(
                f"Working tree changed since last inspect "
                f"(saved {saved['working_tree_hash']}, current {snapshot.working_tree_hash}). "
                f"Re-run inspect to refresh hunk IDs."
            )

    commits = plan.get("commits")
    if not isinstance(commits, list) or len(commits) == 0:
        errors.append("'commits' must be a non-empty list.")
        commits = []

    known_ids = {h.id for h in snapshot.hunks}
    seen_ids: set[str] = set()
    duplicate_hunks: list[str] = []
    unknown_hunks: list[str] = []

    for idx, item in enumerate(commits, start=1):
        if not isinstance(item, dict):
            errors.append(f"Commit #{idx} must be a JSON object.")
            continue

        message = item.get("message")
        if not isinstance(message, str) or not message.strip():
            errors.append(f"Commit #{idx} must have a non-empty 'message'.")
        else:
            subject = message.strip().splitlines()[0]
            if not CONVENTIONAL_COMMIT_RE.match(subject):
                warnings.append(
                    f"Commit #{idx} subject does not match Conventional Commits: {subject!r}"
                )
            if len(subject) > 72:
                warnings.append(
                    f"Commit #{idx} subject exceeds 72 characters ({len(subject)})."
                )

        body = item.get("body")
        if body is not None and not isinstance(body, str):
            errors.append(f"Commit #{idx} 'body' must be a string if provided.")

        hunks = item.get("hunks")
        if not isinstance(hunks, list) or len(hunks) == 0:
            errors.append(
                f"Commit #{idx} must specify a non-empty 'hunks' list."
            )
            continue

        for hid in hunks:
            if not isinstance(hid, str):
                errors.append(
                    f"Commit #{idx} contains a non-string hunk ID: {hid!r}"
                )
                continue
            if hid not in known_ids:
                if hid not in unknown_hunks:
                    unknown_hunks.append(hid)
            elif hid in seen_ids:
                if hid not in duplicate_hunks:
                    duplicate_hunks.append(hid)
            else:
                seen_ids.add(hid)

    missing_hunks = (
        [h.id for h in snapshot.hunks if h.id not in seen_ids]
        if require_full_coverage
        else []
    )

    if unknown_hunks:
        errors.append(f"Unknown hunk IDs: {', '.join(unknown_hunks)}")
    if duplicate_hunks:
        errors.append(
            f"Duplicate hunk IDs assigned multiple times: {', '.join(duplicate_hunks)}"
        )
    if missing_hunks:
        errors.append(
            f"Missing hunk IDs not covered by plan: {', '.join(missing_hunks)}"
        )

    return {
        "valid": len(errors) == 0,
        "base_tree_hash": snapshot.working_tree_hash,
        "head_commit": snapshot.head_commit,
        "commit_count": len(commits),
        "total_hunks": len(snapshot.hunks),
        "covered_hunks": len(seen_ids),
        "missing_hunks": missing_hunks,
        "duplicate_hunks": duplicate_hunks,
        "unknown_hunks": unknown_hunks,
        "errors": errors,
        "warnings": warnings,
    }


def build_shifted_unified_diff(
    rel_path: str,
    commit_hunks: list[HunkUnit],
    all_file_hunks: list[HunkUnit],
    applied_indices: set[int],
) -> bytes:
    """Build an exact Unified Diff patch for a subset of hunks on a single file.

    Recalculates @@ -old_start,old_count +new_start,new_count @@ headers
    using the exact cumulative line delta of already-applied earlier hunks,
    eliminating offset drift and fuzz errors regardless of commit order.
    """
    a_tok = git_quote_path("a/", rel_path)
    b_tok = git_quote_path("b/", rel_path)
    parts: list[bytes] = [
        b"diff --git " + a_tok + b" " + b_tok + b"\n",
        b"--- " + a_tok + b"\n",
        b"+++ " + b_tok + b"\n",
    ]

    sorted_commit_hunks = sorted(
        commit_hunks, key=lambda h: h.hunk_index if h.hunk_index is not None else 0
    )
    in_commit_delta = 0

    for h in sorted_commit_hunks:
        assert h.hunk_index is not None
        assert h.old_range is not None and h.new_range is not None

        prev_delta = sum(
            other.line_delta
            for other in all_file_hunks
            if other.hunk_index is not None
            and other.hunk_index < h.hunk_index
            and other.hunk_index in applied_indices
        )

        old_start = h.old_range["start"]
        old_count = h.old_range["count"]
        new_count = h.new_range["count"]

        adj_old_start = (old_start + prev_delta) if old_start > 0 else 0
        if old_count == 0 and new_count > 0:
            adj_new_start = adj_old_start + in_commit_delta + 1
        elif old_count > 0 and new_count == 0:
            adj_new_start = max(0, adj_old_start + in_commit_delta - 1)
        else:
            adj_new_start = adj_old_start + in_commit_delta

        ctx_suffix = f" {h.context}".encode("utf-8") if h.context else b""
        header = (
            f"@@ -{format_range(adj_old_start, old_count)} "
            f"+{format_range(adj_new_start, new_count)} @@"
        ).encode("ascii") + ctx_suffix + b"\n"

        parts.append(header)
        parts.append(h.raw_body_bytes)
        in_commit_delta += h.line_delta

    return b"".join(parts)


def apply_chmod_on_disk(wt_dir: str, rel_path: str, mode_str: str) -> None:
    if os.name == "nt":
        return
    full_path = join_native(wt_dir, rel_path)
    if os.path.islink(full_path) or not os.path.exists(full_path):
        return
    st = os.stat(full_path)
    current = stat.S_IMODE(st.st_mode)
    if mode_str == "100755":
        os.chmod(full_path, current | 0o111)
    elif mode_str == "100644":
        os.chmod(full_path, current & ~0o111)


def run_verify(
    repo: GitRepo,
    snapshot: WorkspaceSnapshot,
    plan: dict[str, Any],
    *,
    check_cmd: str | None = None,
    require_full_coverage: bool = True,
    assert_final_tree: bool = True,
    for_apply: bool = False,
    no_gpg_sign: bool = False,
    check_saved_snapshot: bool = True,
    on_verified: Callable[[str, list[dict[str, Any]]], dict[str, Any]]
    | None = None,
) -> dict[str, Any]:
    """Replay plan commits sequentially inside an isolated temporary git worktree.

    Never mutates the user's workspace unless `on_verified` is supplied and all
    checks + byte-level tree hash assertions pass 100%.
    """
    validation = validate_plan(
        repo,
        snapshot,
        plan,
        require_full_coverage=require_full_coverage,
        check_saved_snapshot=check_saved_snapshot,
    )
    if not validation["valid"]:
        raise AtomicError(
            "invalid_plan",
            "; ".join(validation["errors"]),
            {"validation": validation},
        )

    hunk_by_id = {h.id: h for h in snapshot.hunks}
    all_modify_by_file: dict[str, list[HunkUnit]] = {}
    for h in snapshot.hunks:
        if h.change_type == "modify" and not h.is_gitlink:
            all_modify_by_file.setdefault(h.file_key, []).append(h)

    current_path: dict[str, str] = {
        fc.file_key: (fc.old_path or fc.path) for fc in snapshot.file_changes
    }
    applied_hunks: dict[str, set[int]] = {
        fc.file_key: set() for fc in snapshot.file_changes
    }

    has_identity = repo.has_user_identity()
    commit_prefix_args: list[str] = []
    if not for_apply or no_gpg_sign:
        commit_prefix_args.extend(["-c", "commit.gpgsign=false"])
    if not has_identity:
        commit_prefix_args.extend(
            [
                "-c",
                "user.name=git-atomic",
                "-c",
                "user.email=git-atomic@local",
            ]
        )

    tmp_root = tempfile.mkdtemp(prefix="git-atomic-wt-")
    wt_dir = os.path.join(tmp_root, "worktree")
    worktree_created = False

    try:
        repo._exec(
            ["worktree", "add", "--detach", "--quiet", wt_dir, snapshot.head_commit]
        )
        worktree_created = True

        created_commits: list[dict[str, Any]] = []
        commits_spec: list[dict[str, Any]] = plan["commits"]

        for idx, cspec in enumerate(commits_spec, start=1):
            commit_hunk_ids: list[str] = cspec["hunks"]
            commit_units = [hunk_by_id[hid] for hid in commit_hunk_ids]
            commit_msg = format_commit_message(cspec)
            subject = commit_msg.splitlines()[0]

            deletes = [u for u in commit_units if u.change_type == "delete"]
            renames = [u for u in commit_units if u.change_type == "rename"]
            adds = [
                u
                for u in commit_units
                if u.change_type == "add"
                or (u.change_type == "binary" and is_zero_oid(u.old_oid))
            ]
            binary_mods = [
                u
                for u in commit_units
                if u.change_type == "binary" and not is_zero_oid(u.old_oid)
            ]
            typechanges = [
                u for u in commit_units if u.change_type == "mode" and u.is_typechange
            ]
            gitlink_mods = [
                u for u in commit_units if u.change_type == "modify" and u.is_gitlink
            ]
            text_mods = [
                u
                for u in commit_units
                if u.change_type == "modify" and not u.is_gitlink
            ]
            mode_mods = [
                u
                for u in commit_units
                if u.change_type == "mode" and not u.is_typechange
            ]

            try:
                # 1. Deletions
                for u in deletes:
                    cur = current_path[u.file_key]
                    if u.is_gitlink:
                        repo._exec(
                            ["update-index", "--force-remove", "--", cur],
                            cwd=wt_dir,
                        )
                        rmtree_force(join_native(wt_dir, cur))
                    else:
                        repo._exec(["rm", "-f", "--quiet", "--", cur], cwd=wt_dir)

                # 2. Renames
                for u in renames:
                    assert u.old_path is not None
                    cur = current_path[u.file_key]
                    dest_full = join_native(wt_dir, u.path)
                    parent = os.path.dirname(dest_full)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    repo._exec(["mv", "--", cur, u.path], cwd=wt_dir)
                    current_path[u.file_key] = u.path

                # 3. Additions (text, empty, symlink, binary, submodule gitlink)
                for u in adds:
                    dest_full = join_native(wt_dir, u.path)
                    if os.path.lexists(dest_full):
                        raise AtomicError(
                            "path_collision",
                            f"Cannot add {u.path!r} in commit #{idx}: path already exists. "
                            f"Order any delete/rename of {u.path!r} before or in the same commit.",
                            {
                                "failed_commit_index": idx,
                                "failed_commit_message": subject,
                                "path": u.path,
                            },
                        )
                    if u.is_gitlink:
                        os.makedirs(dest_full, exist_ok=True)
                        repo._exec(
                            [
                                "update-index",
                                "--add",
                                "--cacheinfo",
                                f"{u.new_mode},{u.new_oid},{u.path}",
                            ],
                            cwd=wt_dir,
                        )
                    else:
                        repo._exec(
                            [
                                "update-index",
                                "--add",
                                "--cacheinfo",
                                f"{u.new_mode},{u.new_oid},{u.path}",
                            ],
                            cwd=wt_dir,
                        )
                        repo._exec(
                            ["checkout-index", "-f", "--", u.path], cwd=wt_dir
                        )

                # 4. Typechanges (regular file <-> symlink / gitlink)
                for u in typechanges:
                    cur = current_path[u.file_key]
                    cur_full = join_native(wt_dir, cur)
                    if u.old_mode == "160000":
                        repo._exec(
                            ["update-index", "--force-remove", "--", cur],
                            cwd=wt_dir,
                        )
                        rmtree_force(cur_full)
                    else:
                        repo._exec(["rm", "-f", "--quiet", "--", cur], cwd=wt_dir)
                    if u.new_mode == "160000":
                        os.makedirs(cur_full, exist_ok=True)
                        repo._exec(
                            [
                                "update-index",
                                "--add",
                                "--cacheinfo",
                                f"{u.new_mode},{u.new_oid},{cur}",
                            ],
                            cwd=wt_dir,
                        )
                    else:
                        repo._exec(
                            [
                                "update-index",
                                "--add",
                                "--cacheinfo",
                                f"{u.new_mode},{u.new_oid},{cur}",
                            ],
                            cwd=wt_dir,
                        )
                        repo._exec(["checkout-index", "-f", "--", cur], cwd=wt_dir)

                # 5. Binary and gitlink modifications
                for u in gitlink_mods:
                    cur = current_path[u.file_key]
                    os.makedirs(join_native(wt_dir, cur), exist_ok=True)
                    repo._exec(
                        [
                            "update-index",
                            "--cacheinfo",
                            f"{u.new_mode},{u.new_oid},{cur}",
                        ],
                        cwd=wt_dir,
                    )
                for u in binary_mods:
                    cur = current_path[u.file_key]
                    repo._exec(
                        [
                            "update-index",
                            "--cacheinfo",
                            f"{u.new_mode},{u.new_oid},{cur}",
                        ],
                        cwd=wt_dir,
                    )
                    repo._exec(["checkout-index", "-f", "--", cur], cwd=wt_dir)

                # 6. Text hunk modifications (reconstructed Unified Diff per file)
                mods_by_file: dict[str, list[HunkUnit]] = {}
                for u in text_mods:
                    mods_by_file.setdefault(u.file_key, []).append(u)

                for fkey, fhunks in mods_by_file.items():
                    cur = current_path[fkey]
                    patch_bytes = build_shifted_unified_diff(
                        cur,
                        fhunks,
                        all_modify_by_file[fkey],
                        applied_hunks[fkey],
                    )
                    ap = repo._exec(
                        ["apply", "-p1", "--index", "--whitespace=nowarn"],
                        cwd=wt_dir,
                        input_bytes=patch_bytes,
                        check=False,
                    )
                    if ap.returncode != 0:
                        raise AtomicError(
                            "patch_apply_failed",
                            f"Failed to apply unified diff for {cur!r} in commit #{idx}.",
                            {
                                "failed_commit_index": idx,
                                "failed_commit_message": subject,
                                "failed_commit_hunks": commit_hunk_ids,
                                "path": cur,
                                "stderr": decode_text(ap.stderr),
                            },
                        )
                    for h in fhunks:
                        assert h.hunk_index is not None
                        applied_hunks[fkey].add(h.hunk_index)

                # 7. Pure mode changes
                for u in mode_mods:
                    cur = current_path[u.file_key]
                    chmod_arg = "+x" if u.new_mode == "100755" else "-x"
                    repo._exec(
                        ["update-index", f"--chmod={chmod_arg}", "--", cur],
                        cwd=wt_dir,
                    )
                    apply_chmod_on_disk(wt_dir, cur, u.new_mode)

            except AtomicError:
                raise

            # Commit staged changes inside the isolated worktree
            commit_cmd = [*commit_prefix_args, "commit", "-F", "-"]
            if not for_apply:
                commit_cmd.append("--no-verify")
            c_proc = repo._exec(
                commit_cmd,
                cwd=wt_dir,
                input_bytes=commit_msg.encode("utf-8"),
                check=False,
            )
            if c_proc.returncode != 0:
                raise AtomicError(
                    "commit_failed",
                    f"git commit failed for commit #{idx} ({subject!r}).",
                    {
                        "failed_commit_index": idx,
                        "failed_commit_message": subject,
                        "failed_commit_hunks": commit_hunk_ids,
                        "stdout": decode_text(c_proc.stdout),
                        "stderr": decode_text(c_proc.stderr),
                    },
                )

            commit_sha = repo._text(["rev-parse", "HEAD"], cwd=wt_dir).strip()
            short_sha = repo._text(
                ["rev-parse", "--short", "HEAD"], cwd=wt_dir
            ).strip()
            changed_files = sorted({current_path[u.file_key] for u in commit_units})

            check_info: dict[str, Any] | None = None
            if check_cmd:
                chk = subprocess.run(
                    check_cmd,
                    shell=True,
                    cwd=wt_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                check_info = {
                    "command": check_cmd,
                    "exit_code": chk.returncode,
                    "passed": chk.returncode == 0,
                }
                if chk.returncode != 0:
                    raise AtomicError(
                        "check_failed",
                        f"Check command failed on commit #{idx} ({subject!r}) with exit code {chk.returncode}.",
                        {
                            "failed_commit_index": idx,
                            "failed_commit_message": subject,
                            "failed_commit_hunks": commit_hunk_ids,
                            "commit_sha": commit_sha,
                            "check_command": check_cmd,
                            "exit_code": chk.returncode,
                            "stdout": chk.stdout,
                            "stderr": chk.stderr,
                        },
                    )

            created_commits.append(
                {
                    "index": idx,
                    "sha": commit_sha,
                    "short_sha": short_sha,
                    "subject": subject,
                    "files": changed_files,
                    "files_changed": len(changed_files),
                    "hunks": commit_hunk_ids,
                    "check": check_info,
                }
            )

        final_commit_sha = repo._text(["rev-parse", "HEAD"], cwd=wt_dir).strip()
        final_tree_hash = repo._text(
            ["rev-parse", "HEAD^{tree}"], cwd=wt_dir
        ).strip()

        if assert_final_tree and final_tree_hash != snapshot.working_tree_hash:
            diff_stat = repo._text(
                [
                    *GIT_DIFF_CONFIG_ARGS,
                    "diff",
                    "--stat",
                    snapshot.working_tree_hash,
                    final_tree_hash,
                ],
                check=False,
            )
            raise AtomicError(
                "tree_hash_mismatch",
                "Byte-level verification failed: final sandbox tree hash does not match original working tree snapshot.",
                {
                    "expected_tree_hash": snapshot.working_tree_hash,
                    "actual_tree_hash": final_tree_hash,
                    "diff_stat": diff_stat,
                },
            )

        extra_result: dict[str, Any] = {}
        if on_verified is not None:
            extra_result = on_verified(final_commit_sha, created_commits)

        result: dict[str, Any] = {
            "ok": True,
            "verified": True,
            "head_commit": snapshot.head_commit,
            "final_commit": final_commit_sha,
            "base_tree_hash": snapshot.working_tree_hash,
            "final_tree_hash": final_tree_hash,
            "tree_hash_match": final_tree_hash == snapshot.working_tree_hash,
            "check_command": check_cmd,
            "warnings": validation["warnings"],
            "commits": created_commits,
        }
        result.update(extra_result)
        return result
    finally:
        if worktree_created:
            repo._exec(
                ["worktree", "remove", "--force", wt_dir], check=False
            )
        rmtree_force(tmp_root)
        repo._exec(["worktree", "prune"], check=False)


def create_backup_ref(repo: GitRepo, snapshot: WorkspaceSnapshot) -> tuple[str, str]:
    """Create a hidden backup commit under refs/git-atomic-backup/<timestamp>."""
    now = datetime.datetime.now(datetime.timezone.utc)
    base_ts = now.strftime("%Y%m%d-%H%M%S-%f")
    ref_name = f"{BACKUP_REF_PREFIX}{base_ts}"
    suffix = 1
    while (
        repo._exec(["show-ref", "--verify", "--quiet", ref_name], check=False).returncode
        == 0
    ):
        ref_name = f"{BACKUP_REF_PREFIX}{base_ts}-{suffix}"
        suffix += 1

    branch_val = snapshot.head_branch if snapshot.head_branch else "DETACHED"
    commit_msg = (
        f"git-atomic backup {base_ts}\n\n"
        f"orig-head: {snapshot.head_commit}\n"
        f"orig-branch: {branch_val}\n"
        f"working-tree: {snapshot.working_tree_hash}\n"
        f"staged-tree: {snapshot.staged_tree_hash}\n"
    )
    prefix_args: list[str] = []
    if not repo.has_user_identity():
        prefix_args = [
            "-c",
            "user.name=git-atomic",
            "-c",
            "user.email=git-atomic@local",
        ]
    backup_sha = repo._text(
        [
            *prefix_args,
            "commit-tree",
            snapshot.working_tree_hash,
            "-p",
            snapshot.head_commit,
        ],
        input_bytes=commit_msg.encode("utf-8"),
    ).strip()
    repo._exec(["update-ref", ref_name, backup_sha])
    return ref_name, backup_sha


def parse_backup_ref(repo: GitRepo, ref_name: str) -> dict[str, Any]:
    sha = repo._text(["rev-parse", "--verify", ref_name]).strip()
    raw_msg = repo._text(["cat-file", "commit", sha])
    # Extract commit body after first blank line
    parts = raw_msg.split("\n\n", 1)
    body = parts[1] if len(parts) == 2 else ""

    meta: dict[str, str] = {}
    for line in body.splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            meta[k.strip()] = v.strip()

    orig_head = meta.get("orig-head")
    if not orig_head:
        orig_head = repo._text(["rev-parse", f"{sha}^"]).strip()

    working_tree = meta.get("working-tree") or repo.tree_of(sha)
    staged_tree = meta.get("staged-tree") or repo.tree_of(orig_head)
    orig_branch_raw = meta.get("orig-branch", "DETACHED")
    orig_branch = None if orig_branch_raw == "DETACHED" else orig_branch_raw

    ts = ref_name.removeprefix(BACKUP_REF_PREFIX)
    return {
        "ref": ref_name,
        "timestamp": ts,
        "backup_commit": sha,
        "orig_head": orig_head,
        "orig_branch": orig_branch,
        "working_tree_hash": working_tree,
        "staged_tree_hash": staged_tree,
    }


def list_backup_refs(repo: GitRepo) -> list[dict[str, Any]]:
    raw = repo._text(
        [
            "for-each-ref",
            "--sort=-refname",
            "--format=%(refname)",
            BACKUP_REF_PREFIX,
        ]
    )
    refs = [line.strip() for line in raw.splitlines() if line.strip()]
    return [parse_backup_ref(repo, ref) for ref in refs]


def build_recovery_commands(
    repo: GitRepo, backup_ref: str, snapshot: WorkspaceSnapshot
) -> tuple[str, str]:
    script_file = os.path.realpath(__file__)
    repo_root_real = os.path.realpath(repo.root)
    script_expr: str | None = None
    try:
        rel = os.path.relpath(script_file, repo_root_real)
        if not rel.startswith("..") and rel != ".":
            script_expr = quote_cli_arg(to_posix_path(rel))
    except ValueError:
        script_expr = None
    if script_expr is None:
        script_expr = quote_cli_arg(script_file)
    py_cmd = "python" if os.name == "nt" else "python3"
    script_recovery = f"{py_cmd} {script_expr} rollback --ref {backup_ref}"
    git_recovery = (
        f"git reset --hard {snapshot.head_commit} && "
        f"git read-tree --reset -u {backup_ref} && "
        f"git read-tree --reset {snapshot.staged_tree_hash}"
    )
    return script_recovery, git_recovery


def cmd_inspect(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    max_lines = None if args.full_preview else args.max_preview_lines
    snap = inspect_workspace(repo, max_preview_lines=max_lines)
    snapshot_path = repo.save_snapshot_metadata(snap)

    hunks_public = [h.to_public_dict() for h in snap.hunks]
    if args.hunk:
        hunks_public = [h for h in hunks_public if h["id"] == args.hunk]
        if not hunks_public:
            raise AtomicError(
                "unknown_hunk",
                f"Hunk ID {args.hunk!r} not found in current workspace.",
            )

    by_type: dict[str, int] = {}
    for h in snap.hunks:
        by_type[h.change_type] = by_type.get(h.change_type, 0) + 1

    return {
        "ok": True,
        "command": "inspect",
        "repo_root": snap.repo_root,
        "head_commit": snap.head_commit,
        "head_branch": snap.head_branch,
        "head_tree_hash": snap.head_tree_hash,
        "base_tree_hash": snap.working_tree_hash,
        "working_tree_hash": snap.working_tree_hash,
        "staged_tree_hash": snap.staged_tree_hash,
        "clean": snap.clean,
        "snapshot_path": snapshot_path,
        "summary": {
            "total_files": len(snap.file_changes),
            "total_hunks": len(snap.hunks),
            "by_type": by_type,
        },
        "hunks": hunks_public,
    }


def cmd_validate_plan(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    snap = inspect_workspace(repo)
    plan = load_plan_file(args.plan)
    result = validate_plan(repo, snap, plan)
    payload = {
        "ok": result["valid"],
        "command": "validate-plan",
        **result,
    }
    if not result["valid"]:
        raise AtomicError(
            "invalid_plan",
            "; ".join(result["errors"]),
            payload,
        )
    return payload


def cmd_verify(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    snap = inspect_workspace(repo)
    plan = load_plan_file(args.plan)
    result = run_verify(
        repo,
        snap,
        plan,
        check_cmd=args.check,
        for_apply=False,
    )
    result["command"] = "verify"
    return result


def cmd_apply(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    snap = inspect_workspace(repo)
    plan = load_plan_file(args.plan)

    def land_commits(
        final_commit_sha: str, created_commits: list[dict[str, Any]]
    ) -> dict[str, Any]:
        backup_ref, backup_sha = create_backup_ref(repo, snap)
        repo._exec(["reset", "--hard", "--quiet", final_commit_sha])
        repo.clear_snapshot_metadata()
        script_recovery, git_recovery = build_recovery_commands(
            repo, backup_ref, snap
        )
        return {
            "applied": True,
            "backup_ref": backup_ref,
            "backup_commit": backup_sha,
            "recovery_command": script_recovery,
            "git_recovery_command": git_recovery,
        }

    result = run_verify(
        repo,
        snap,
        plan,
        check_cmd=args.check,
        for_apply=True,
        no_gpg_sign=bool(getattr(args, "no_gpg_sign", False)),
        on_verified=land_commits,
    )
    result["command"] = "apply"
    return result


def cmd_rollback(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    backups = list_backup_refs(repo)
    if args.list:
        return {
            "ok": True,
            "command": "rollback",
            "mode": "list",
            "count": len(backups),
            "backups": backups,
        }

    if args.ref:
        ref = args.ref
        if not ref.startswith("refs/"):
            ref = f"{BACKUP_REF_PREFIX}{ref}"
        if (
            repo._exec(["show-ref", "--verify", "--quiet", ref], check=False).returncode
            != 0
        ):
            raise AtomicError(
                "backup_not_found",
                f"Backup ref not found: {ref}",
                {"available_backups": [b["ref"] for b in backups]},
            )
        target = parse_backup_ref(repo, ref)
    else:
        if not backups:
            raise AtomicError(
                "no_backups",
                "No git-atomic backup refs found under refs/git-atomic-backup/.",
            )
        target = backups[0]

    orig_branch = target["orig_branch"]
    orig_head = target["orig_head"]
    working_tree = target["working_tree_hash"]
    staged_tree = target["staged_tree_hash"]

    # Guard against accidentally destroying new uncommitted edits made AFTER apply.
    cur_head = repo.head_commit()
    cur_head_tree = repo.tree_of(cur_head)
    cur_wt_tree, cur_staged_tree = repo.compute_working_and_staged_trees(cur_head)
    is_clean_now = (cur_wt_tree == cur_head_tree) and (cur_staged_tree == cur_head_tree)
    is_already_at_backup = (cur_wt_tree == working_tree) and (cur_staged_tree == staged_tree)
    if not is_clean_now and not is_already_at_backup and not getattr(args, "force", False):
        raise AtomicError(
            "dirty_working_tree",
            "Working tree contains uncommitted changes made after the backup snapshot. "
            "Commit or stash them first, or pass --force to discard post-backup changes.",
            {
                "current_working_tree_hash": cur_wt_tree,
                "backup_working_tree_hash": working_tree,
            },
        )

    current_branch = repo.head_branch()
    if orig_branch and current_branch != orig_branch:
        branch_exists = (
            repo._exec(
                ["show-ref", "--verify", "--quiet", f"refs/heads/{orig_branch}"],
                check=False,
            ).returncode
            == 0
        )
        if branch_exists:
            repo._exec(["checkout", "--quiet", "--force", orig_branch])
        else:
            repo._exec(["checkout", "--quiet", "--force", "-B", orig_branch, orig_head])
    elif orig_branch is None and current_branch is not None:
        repo._exec(["checkout", "--quiet", "--force", "--detach", orig_head])

    # Reset branch/HEAD to original commit, clean post-backup untracked files if --force,
    # restore full WT (including deletions and untracked files), then restore staged index.
    repo._exec(["reset", "--hard", "--quiet", orig_head])
    if getattr(args, "force", False):
        repo._exec(["clean", "-fd", "--quiet"])
    repo._exec(["read-tree", "--reset", "-u", working_tree])
    repo._exec(["read-tree", "--reset", staged_tree])
    repo.clear_snapshot_metadata()

    restored_working_tree, restored_staged_tree = (
        repo.compute_working_and_staged_trees(orig_head)
    )
    if restored_working_tree != working_tree:
        raise AtomicError(
            "rollback_verification_failed",
            "Rollback completed but restored working tree hash did not match backup.",
            {
                "expected_working_tree": working_tree,
                "actual_working_tree": restored_working_tree,
            },
        )

    dropped = False
    if args.drop:
        repo._exec(["update-ref", "-d", target["ref"]])
        dropped = True

    return {
        "ok": True,
        "command": "rollback",
        "mode": "restore",
        "restored_ref": target["ref"],
        "orig_head": orig_head,
        "orig_branch": orig_branch,
        "working_tree_hash": restored_working_tree,
        "staged_tree_hash": restored_staged_tree,
        "dropped": dropped,
    }


def normalize_user_path(repo: GitRepo, user_path: str) -> str:
    """Resolve a user-supplied file or directory path to a repo-relative POSIX path.

    Handles POSIX and Windows drive/backslash paths while preserving leaf symlinks
    without dereferencing them.
    """
    cleaned = user_path.rstrip("/\\")
    if not cleaned:
        cleaned = user_path
    if os.name != "nt" and "\\" in cleaned:
        candidate = (
            cleaned
            if os.path.isabs(cleaned)
            else os.path.join(repo.start_dir, cleaned)
        )
        if not os.path.lexists(candidate):
            cleaned = cleaned.replace("\\", "/")
    # Handle Windows drive root like 'C:' after stripping trailing slash
    if os.name == "nt" and len(cleaned) == 2 and cleaned[1] == ":":
        cleaned = cleaned + "\\"
    raw_joined = (
        cleaned
        if os.path.isabs(cleaned)
        else os.path.join(repo.start_dir, cleaned)
    )
    norm_joined = os.path.normpath(raw_joined)
    parent_dir, leaf_name = os.path.split(norm_joined)
    if leaf_name and leaf_name not in (".", ".."):
        abs_p = os.path.join(os.path.realpath(parent_dir), leaf_name)
    else:
        abs_p = os.path.realpath(norm_joined)

    try:
        rel = os.path.relpath(abs_p, repo.root)
    except ValueError as exc:
        raise AtomicError(
            "invalid_path",
            f"Path {user_path!r} is outside repository root {repo.root!r}.",
        ) from exc
    posix_rel = to_posix_path(rel)
    if posix_rel == "." or posix_rel == ".." or posix_rel.startswith("../"):
        raise AtomicError(
            "invalid_path",
            f"Path {user_path!r} is outside repository root {repo.root!r}.",
        )
    return posix_rel


def path_matches_spec(
    hunk_path: str | None, spec: str, *, ignore_case: bool = False
) -> bool:
    if hunk_path is None:
        return False
    hp = to_posix_path(hunk_path)
    sp = to_posix_path(spec)
    if ignore_case or os.name == "nt":
        hp = hp.lower()
        sp = sp.lower()
    return hp == sp or hp.startswith(sp + "/")


def cmd_commit(repo: GitRepo, args: argparse.Namespace) -> dict[str, Any]:
    """Micro-Commit Mode helper: verify and land a single atomic commit."""
    snap = inspect_workspace(repo)
    if snap.clean:
        raise AtomicError(
            "working_tree_clean",
            "Working tree is clean; nothing to commit.",
        )

    no_gpg = bool(getattr(args, "no_gpg_sign", False))
    commit_spec: dict[str, Any] = {"message": args.message}
    if args.body:
        commit_spec["body"] = args.body

    if not args.paths:
        selected_ids = [h.id for h in snap.hunks]
        plan = {
            "base_tree_hash": snap.working_tree_hash,
            "commits": [{**commit_spec, "hunks": selected_ids}],
        }

        def land_full(
            final_commit_sha: str, created_commits: list[dict[str, Any]]
        ) -> dict[str, Any]:
            backup_ref, backup_sha = create_backup_ref(repo, snap)
            repo._exec(["reset", "--hard", "--quiet", final_commit_sha])
            repo.clear_snapshot_metadata()
            script_recovery, git_recovery = build_recovery_commands(
                repo, backup_ref, snap
            )
            return {
                "applied": True,
                "partial": False,
                "backup_ref": backup_ref,
                "backup_commit": backup_sha,
                "recovery_command": script_recovery,
                "git_recovery_command": git_recovery,
            }

        result = run_verify(
            repo,
            snap,
            plan,
            check_cmd=args.check,
            for_apply=True,
            no_gpg_sign=no_gpg,
            check_saved_snapshot=False,
            on_verified=land_full,
        )
        result["command"] = "commit"
        return result

    # Scoped Micro-Commit Mode (--paths): verify selected files/directories in an
    # isolated worktree so the commit is proven self-contained without unstaged WIP files.
    ignore_case = repo.is_ignore_case()
    target_specs = [normalize_user_path(repo, p) for p in args.paths]
    unmatched = [
        spec
        for spec in target_specs
        if not any(
            path_matches_spec(h.path, spec, ignore_case=ignore_case)
            or path_matches_spec(h.old_path, spec, ignore_case=ignore_case)
            for h in snap.hunks
        )
    ]
    if unmatched:
        raise AtomicError(
            "no_matching_changes",
            f"Requested path(s) have no uncommitted changes: {', '.join(sorted(set(unmatched)))}",
            {"unmatched_paths": sorted(set(unmatched))},
        )

    selected_hunks = [
        h
        for h in snap.hunks
        if any(
            path_matches_spec(h.path, spec, ignore_case=ignore_case)
            or path_matches_spec(h.old_path, spec, ignore_case=ignore_case)
            for spec in target_specs
        )
    ]

    is_full = len(selected_hunks) == len(snap.hunks)
    plan = {
        "commits": [
            {**commit_spec, "hunks": [h.id for h in selected_hunks]}
        ]
    }

    def land_partial(
        final_commit_sha: str, created_commits: list[dict[str, Any]]
    ) -> dict[str, Any]:
        backup_ref, backup_sha = create_backup_ref(repo, snap)
        if is_full:
            repo._exec(["reset", "--hard", "--quiet", final_commit_sha])
        else:
            # Advance HEAD/branch and index to the verified commit without
            # disturbing remaining uncommitted WIP files in the working tree.
            repo._exec(["reset", "--soft", "--quiet", final_commit_sha])
            repo._exec(["read-tree", "--reset", f"{final_commit_sha}^{{tree}}"])
        repo.clear_snapshot_metadata()
        script_recovery, git_recovery = build_recovery_commands(
            repo, backup_ref, snap
        )
        return {
            "applied": True,
            "partial": not is_full,
            "backup_ref": backup_ref,
            "backup_commit": backup_sha,
            "recovery_command": script_recovery,
            "git_recovery_command": git_recovery,
        }

    result = run_verify(
        repo,
        snap,
        plan,
        check_cmd=args.check,
        require_full_coverage=is_full,
        assert_final_tree=is_full,
        for_apply=True,
        no_gpg_sign=no_gpg,
        check_saved_snapshot=False,
        on_verified=land_partial,
    )
    result["command"] = "commit"
    return result


def render_human_output(result: dict[str, Any]) -> str:
    cmd = result.get("command")
    lines: list[str] = []

    if cmd == "inspect":
        lines.append(f"Repository:  {result['repo_root']}")
        branch = result["head_branch"] or "DETACHED"
        lines.append(f"HEAD:        {result['head_commit'][:12]} ({branch})")
        lines.append(f"Base Tree:   {result['base_tree_hash']}")
        if result["clean"]:
            lines.append("Status:      Working tree is clean (0 hunks).")
            return "\n".join(lines)
        summary = result["summary"]
        lines.append(
            f"Summary:     {summary['total_hunks']} hunk(s) across {summary['total_files']} file(s)"
        )
        lines.append("")
        for h in result["hunks"]:
            path_label = (
                f"{h['old_path']} -> {h['path']}" if h["old_path"] else h["path"]
            )
            src = ",".join(h["sources"]) if h["sources"] else "diff"
            lines.append(
                f"[{h['id']}] ({h['change_type']}; {src}) {path_label}"
            )
            lines.append(f"  {h['header']}")
            if h["preview"]:
                for pl in h["preview"].splitlines():
                    lines.append(f"    {pl}")
        return "\n".join(lines)

    if cmd == "validate-plan":
        lines.append(
            f"Plan valid: {result['commit_count']} commit(s) covering "
            f"{result['covered_hunks']}/{result['total_hunks']} hunk(s)."
        )
        for w in result.get("warnings", []):
            lines.append(f"Warning: {w}")
        return "\n".join(lines)

    if cmd in ("verify", "apply", "commit"):
        verb = "Verified" if cmd == "verify" else "Applied"
        lines.append(
            f"{verb} {len(result['commits'])} atomic commit(s) cleanly."
        )
        if result.get("tree_hash_match"):
            lines.append(
                f"Tree hash verified (byte-exact): {result['final_tree_hash']}"
            )
        if result.get("backup_ref"):
            lines.append(f"Backup ref:       {result['backup_ref']}")
            lines.append(f"Recover with:     {result['recovery_command']}")
        lines.append("")
        for c in result["commits"]:
            chk = ""
            if c.get("check"):
                chk = " [check: PASS]" if c["check"]["passed"] else " [check: FAIL]"
            lines.append(
                f"  #{c['index']} {c['short_sha']}  {c['subject']}  "
                f"({c['files_changed']} file(s), {len(c['hunks'])} hunk(s)){chk}"
            )
        for w in result.get("warnings", []):
            lines.append(f"Warning: {w}")
        return "\n".join(lines)

    if cmd == "rollback":
        if result.get("mode") == "list":
            backups = result["backups"]
            if not backups:
                return "No git-atomic backups found."
            lines.append(f"Found {len(backups)} backup(s):")
            for b in backups:
                br = b["orig_branch"] or "DETACHED"
                lines.append(
                    f"  {b['ref']}  head={b['orig_head'][:12]} ({br})  tree={b['working_tree_hash'][:12]}"
                )
            return "\n".join(lines)
        lines.append(f"Restored backup: {result['restored_ref']}")
        br = result["orig_branch"] or "DETACHED"
        lines.append(f"HEAD:            {result['orig_head'][:12]} ({br})")
        lines.append(f"Working tree:    {result['working_tree_hash']}")
        return "\n".join(lines)

    return json.dumps(result, indent=2, ensure_ascii=False)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit structured JSON output.",
    )
    common.add_argument(
        "--repo",
        default=argparse.SUPPRESS,
        help="Path inside target Git repository (defaults to current directory).",
    )

    parser = argparse.ArgumentParser(
        prog="git_atomic.py",
        description="Deterministic hunk-level Git engine for verified atomic commits.",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        default=False,
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Path inside target Git repository (defaults to current directory).",
    )

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_inspect = sub.add_parser(
        "inspect",
        parents=[common],
        help="Inspect working tree (staged + unstaged + untracked) into addressable hunks.",
    )
    p_inspect.add_argument(
        "--max-preview-lines",
        type=int,
        default=24,
        help="Maximum preview lines per hunk (default: 24).",
    )
    p_inspect.add_argument(
        "--full-preview",
        action="store_true",
        help="Include full diff preview for every hunk without truncation.",
    )
    p_inspect.add_argument(
        "--hunk",
        default=None,
        help="Show only a specific hunk ID (e.g. H001).",
    )

    p_validate = sub.add_parser(
        "validate-plan",
        parents=[common],
        help="Validate a commit plan JSON against the current workspace hunks.",
    )
    p_validate.add_argument(
        "--plan",
        required=True,
        help="Path to plan.json (or '-' to read from stdin).",
    )

    p_verify = sub.add_parser(
        "verify",
        parents=[common],
        help="Replay and verify a plan inside a temporary git worktree without modifying the workspace.",
    )
    p_verify.add_argument(
        "--plan",
        required=True,
        help="Path to plan.json (or '-' to read from stdin).",
    )
    p_verify.add_argument(
        "--check",
        default=None,
        help="Optional shell command run after each intermediate commit (e.g. 'pytest').",
    )

    p_apply = sub.add_parser(
        "apply",
        parents=[common],
        help="Verify, back up, and safely land atomic commits onto the current branch.",
    )
    p_apply.add_argument(
        "--plan",
        required=True,
        help="Path to plan.json (or '-' to read from stdin).",
    )
    p_apply.add_argument(
        "--check",
        default=None,
        help="Optional shell command run after each intermediate commit before landing.",
    )
    p_apply.add_argument(
        "--no-gpg-sign",
        action="store_true",
        help="Disable GPG commit signing when creating the verified commits.",
    )

    p_rollback = sub.add_parser(
        "rollback",
        parents=[common],
        help="List or restore refs/git-atomic-backup/* snapshots.",
    )
    p_rollback.add_argument(
        "--list",
        action="store_true",
        help="List available backup refs without modifying the repository.",
    )
    p_rollback.add_argument(
        "--ref",
        default=None,
        help="Specific backup ref (or timestamp) to restore. Defaults to most recent.",
    )
    p_rollback.add_argument(
        "--drop",
        action="store_true",
        help="Delete the backup ref after restoring it.",
    )
    p_rollback.add_argument(
        "--force",
        action="store_true",
        help="Discard uncommitted edits or untracked files created after the backup.",
    )

    p_commit = sub.add_parser(
        "commit",
        parents=[common],
        help="Micro-Commit Mode: verify and create a single atomic commit with backup.",
    )
    p_commit.add_argument(
        "-m",
        "--message",
        required=True,
        help="Commit message subject (Conventional Commits recommended).",
    )
    p_commit.add_argument(
        "--body",
        default=None,
        help="Optional commit body.",
    )
    p_commit.add_argument(
        "--paths",
        nargs="+",
        default=None,
        help="Optional subset of file or directory paths to include in this micro-commit.",
    )
    p_commit.add_argument(
        "--check",
        default=None,
        help="Optional verification command executed in an isolated worktree before committing.",
    )
    p_commit.add_argument(
        "--no-gpg-sign",
        action="store_true",
        help="Disable GPG commit signing when creating the commit.",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    parser = build_parser()
    args = parser.parse_args(argv)
    json_out = bool(getattr(args, "json_out", False))
    repo_arg = getattr(args, "repo", None)

    dispatch = {
        "inspect": cmd_inspect,
        "validate-plan": cmd_validate_plan,
        "verify": cmd_verify,
        "apply": cmd_apply,
        "rollback": cmd_rollback,
        "commit": cmd_commit,
    }

    try:
        repo = GitRepo(repo_arg)
        result = dispatch[args.subcommand](repo, args)
        if json_out:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(render_human_output(result))
        return 0
    except AtomicError as err:
        if json_out:
            payload: dict[str, Any] = {
                "ok": False,
                "command": args.subcommand,
                "error_code": err.code,
                "message": err.message,
            }
            if err.details:
                for k, v in err.details.items():
                    if k not in payload:
                        payload[k] = v
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print(f"Error [{err.code}]: {err.message}", file=sys.stderr)
            if err.details.get("stderr"):
                print(err.details["stderr"], file=sys.stderr)
        return err.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
