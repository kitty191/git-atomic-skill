#!/usr/bin/env python3
"""Integration test suite for scripts/git_atomic.py using real temporary Git repositories."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "git_atomic.py"


class GitAtomicTestCase(unittest.TestCase):
    """Helper base class provisioning isolated real Git repositories."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="git-atomic-test-")
        self.repo = Path(self._tmp.name) / "repo"
        self.plan_dir = Path(self._tmp.name) / "plans"
        self.repo.mkdir()
        self.plan_dir.mkdir()
        self._git("init", "-b", "main")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "commit.gpgsign", "false")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo),
            capture_output=True,
            text=True,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"git {' '.join(args)} failed (rc={proc.returncode}):\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def _run_atomic(
        self,
        *args: str,
        cwd: Path | None = None,
        expect_ok: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args, "--json"],
            cwd=str(cwd or self.repo),
            capture_output=True,
            text=True,
        )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            self.fail(
                f"Expected valid JSON from git_atomic.py {' '.join(args)} "
                f"(rc={proc.returncode}): {exc}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        if expect_ok:
            self.assertEqual(
                proc.returncode,
                0,
                f"Expected success for {args}, got rc={proc.returncode}: {payload}",
            )
            self.assertTrue(payload.get("ok"), f"Expected ok=True: {payload}")
        else:
            self.assertNotEqual(
                proc.returncode,
                0,
                f"Expected failure for {args}, got rc=0: {payload}",
            )
            self.assertFalse(payload.get("ok"), f"Expected ok=False: {payload}")
        return proc.returncode, payload

    def _write(self, rel_path: str, content: str | bytes, executable: bool = False) -> Path:
        full = self.repo / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            full.write_bytes(content)
        else:
            full.write_text(content, encoding="utf-8")
        if executable:
            mode = full.stat().st_mode
            full.chmod(mode | 0o111)
        return full

    def _write_plan(self, name: str, plan: dict[str, Any]) -> Path:
        path = self.plan_dir / name
        path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        return path

    def _commit_all(self, message: str) -> str:
        self._git("add", "-A")
        self._git("commit", "-m", message)
        return self._git("rev-parse", "HEAD").stdout.strip()

    def _assert_single_worktree(self) -> None:
        wt_out = self._git("worktree", "list", "--porcelain").stdout
        wt_count = sum(
            1 for line in wt_out.splitlines() if line.startswith("worktree ")
        )
        self.assertEqual(wt_count, 1, f"Leaked temporary worktrees:\n{wt_out}")

    def _snapshot_disk_files(self) -> dict[str, tuple[bytes, bool]]:
        """Capture exact raw bytes and executable bit of every non-.git file."""
        out: dict[str, tuple[bytes, bool]] = {}
        for root, dirs, files in os.walk(self.repo):
            dirs[:] = [d for d in dirs if d != ".git"]
            for fname in files:
                full = Path(root) / fname
                rel = full.relative_to(self.repo).as_posix()
                is_exec = bool(stat.S_IMODE(full.stat().st_mode) & 0o111)
                out[rel] = (full.read_bytes(), is_exec)
        return out

    # ------------------------------------------------------------------
    # Test 1: Same-file multi-hunk split (forward AND reverse ordering)
    # ------------------------------------------------------------------
    def test_01_same_file_multi_hunk_split(self) -> None:
        base_source = (
            "def func_a(x: int) -> int:\n"
            "    return x + 1\n"
            "\n"
            "\n"
            "def spacer_1() -> int:\n"
            "    return 10\n"
            "\n"
            "\n"
            "def spacer_2() -> int:\n"
            "    return 20\n"
            "\n"
            "\n"
            "def func_b(y: int) -> int:\n"
            "    return y * 2\n"
        )
        self._write("module.py", base_source)
        self._commit_all("chore: initial module")

        # Modify both top (func_a, expanding line count!) and bottom (func_b)
        edited_source = (
            "def func_a(x: int) -> int:\n"
            "    if x < 0:\n"
            "        raise ValueError('x must be non-negative')\n"
            "    offset = 2\n"
            "    return x + offset\n"
            "\n"
            "\n"
            "def spacer_1() -> int:\n"
            "    return 10\n"
            "\n"
            "\n"
            "def spacer_2() -> int:\n"
            "    return 20\n"
            "\n"
            "\n"
            "def func_b(y: int) -> int:\n"
            "    return y * 3\n"
        )
        self._write("module.py", edited_source)

        _, inspected = self._run_atomic("inspect")
        hunks = inspected["hunks"]
        self.assertEqual(len(hunks), 2)
        h_top, h_bottom = hunks[0]["id"], hunks[1]["id"]
        self.assertEqual(hunks[0]["change_type"], "modify")
        self.assertEqual(hunks[1]["change_type"], "modify")
        base_tree = inspected["base_tree_hash"]

        # First verify REVERSE order (bottom hunk in Commit 1, top hunk in Commit 2)
        reverse_plan = self._write_plan(
            "reverse.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {"message": "feat(module): triple multiplier in func_b", "hunks": [h_bottom]},
                    {"message": "feat(module): validate input and adjust offset in func_a", "hunks": [h_top]},
                ],
            },
        )
        _, verified_rev = self._run_atomic("verify", "--plan", str(reverse_plan))
        self.assertTrue(verified_rev["tree_hash_match"])
        self._assert_single_worktree()

        # Now apply FORWARD order (top hunk adds 3 lines, bottom hunk shifts down accurately)
        forward_plan = self._write_plan(
            "forward.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {"message": "feat(module): validate input and adjust offset in func_a", "hunks": [h_top]},
                    {"message": "feat(module): triple multiplier in func_b", "hunks": [h_bottom]},
                ],
            },
        )
        _, applied = self._run_atomic("apply", "--plan", str(forward_plan))
        self.assertEqual(len(applied["commits"]), 2)
        self.assertEqual(applied["final_tree_hash"], base_tree)
        self._assert_single_worktree()

        # Inspect intermediate Commit 1 content: func_a changed, func_b still original!
        commit1_sha = applied["commits"][0]["sha"]
        commit2_sha = applied["commits"][1]["sha"]
        c1_src = self._git("show", f"{commit1_sha}:module.py").stdout
        self.assertIn("x must be non-negative", c1_src)
        self.assertIn("return y * 2", c1_src)
        self.assertNotIn("return y * 3", c1_src)

        # Inspect final Commit 2 content: both changed, exact byte match
        c2_src = self._git("show", f"{commit2_sha}:module.py").stdout
        self.assertEqual(c2_src, edited_source)
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

    # ------------------------------------------------------------------
    # Test 2: Mixed complex state (modify + untracked + delete + spaces + chmod +x)
    # ------------------------------------------------------------------
    def test_02_mixed_complex_workspace_state(self) -> None:
        self._write("src/app.py", "VERSION = '1.0'\n")
        self._write("obsolete.txt", "remove me\n")
        self._write("my scripts/run tool.sh", "#!/bin/sh\necho old\n", executable=False)
        self._write("bin/helper.sh", "#!/bin/sh\necho helper\n", executable=False)
        self._commit_all("chore: initial files")

        # 1. Modify tracked file (partially staged + further unstaged edit)
        self._write("src/app.py", "VERSION = '1.1'\n")
        self._git("add", "src/app.py")
        self._write("src/app.py", "VERSION = '2.0'\n")

        # 2. Add new untracked file in nested directory
        self._write("docs/new guide.md", "# Guide\n\nWelcome.\n")

        # 3. Delete tracked file
        (self.repo / "obsolete.txt").unlink()

        # 4. Modify + chmod +x on filename with spaces
        space_script = self._write(
            "my scripts/run tool.sh",
            "#!/bin/sh\necho new\n",
            executable=True,
        )
        self.assertTrue(bool(stat.S_IMODE(space_script.stat().st_mode) & 0o111))

        # 5. Pure chmod +x on tracked file
        helper = self.repo / "bin/helper.sh"
        helper.chmod(helper.stat().st_mode | 0o111)

        before_disk = self._snapshot_disk_files()
        _, inspected = self._run_atomic("inspect")
        base_tree = inspected["base_tree_hash"]

        by_path_type: dict[tuple[str, str], str] = {
            (h["path"], h["change_type"]): h["id"] for h in inspected["hunks"]
        }
        self.assertIn(("src/app.py", "modify"), by_path_type)
        self.assertIn(("docs/new guide.md", "add"), by_path_type)
        self.assertIn(("obsolete.txt", "delete"), by_path_type)
        self.assertIn(("my scripts/run tool.sh", "modify"), by_path_type)
        self.assertIn(("my scripts/run tool.sh", "mode"), by_path_type)
        self.assertIn(("bin/helper.sh", "mode"), by_path_type)

        plan_path = self._write_plan(
            "mixed.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {
                        "message": "chore: remove obsolete file",
                        "hunks": [by_path_type[("obsolete.txt", "delete")]],
                    },
                    {
                        "message": "feat(app): bump version to 2.0",
                        "hunks": [by_path_type[("src/app.py", "modify")]],
                    },
                    {
                        "message": "chore(scripts): update run tool and mark scripts executable",
                        "hunks": [
                            by_path_type[("my scripts/run tool.sh", "modify")],
                            by_path_type[("my scripts/run tool.sh", "mode")],
                            by_path_type[("bin/helper.sh", "mode")],
                        ],
                    },
                    {
                        "message": "docs: add usage guide",
                        "hunks": [by_path_type[("docs/new guide.md", "add")]],
                    },
                ],
            },
        )

        _, applied = self._run_atomic("apply", "--plan", str(plan_path))
        self.assertEqual(len(applied["commits"]), 4)
        self.assertEqual(applied["final_tree_hash"], base_tree)
        self.assertEqual(self._git("rev-parse", "HEAD^{tree}").stdout.strip(), base_tree)
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

        # Verify modes in git tree and on disk
        ls_tree = self._git("ls-tree", "-r", "HEAD").stdout
        self.assertIn("100755 blob", ls_tree)
        self.assertEqual(self._snapshot_disk_files(), before_disk)
        self._assert_single_worktree()

    # ------------------------------------------------------------------
    # Test 3: Dependency order interception via verify --check
    # ------------------------------------------------------------------
    def test_03_dependency_order_interception_preserves_workspace(self) -> None:
        self._write("lib.py", "def existing() -> int:\n    return 1\n")
        self._write(
            "main.py",
            "from lib import existing\n\n"
            "def run() -> int:\n"
            "    return existing()\n",
        )
        self._write(
            "test_app.py",
            "import unittest\n"
            "from main import run\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_run(self):\n"
            "        self.assertIsInstance(run(), int)\n",
        )
        orig_head = self._commit_all("chore: initial app")

        # Add helper in lib.py and call it in main.py
        self._write(
            "lib.py",
            "def existing() -> int:\n"
            "    return 1\n\n"
            "def compute_bonus() -> int:\n"
            "    return 41\n",
        )
        self._write(
            "main.py",
            "from lib import existing, compute_bonus\n\n"
            "def run() -> int:\n"
            "    return existing() + compute_bonus()\n",
        )

        _, inspected = self._run_atomic("inspect")
        base_tree = inspected["base_tree_hash"]
        status_before = self._git("status", "--porcelain").stdout
        h_lib = next(h["id"] for h in inspected["hunks"] if h["path"] == "lib.py")
        h_main = next(h["id"] for h in inspected["hunks"] if h["path"] == "main.py")

        # Inverted order: Commit 1 imports compute_bonus BEFORE lib.py defines it!
        bad_plan = self._write_plan(
            "bad_order.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {"message": "feat(main): use compute_bonus", "hunks": [h_main]},
                    {"message": "feat(lib): define compute_bonus", "hunks": [h_lib]},
                ],
            },
        )

        check_cmd = f"{sys.executable} -m unittest test_app.py"
        _, err = self._run_atomic(
            "verify", "--plan", str(bad_plan), "--check", check_cmd, expect_ok=False
        )
        self.assertEqual(err["error_code"], "check_failed")
        self.assertEqual(err["failed_commit_index"], 1)
        self.assertEqual(err["failed_commit_hunks"], [h_main])
        self.assertIn("ImportError", err["stderr"])

        # Workspace must be 100% untouched and no temporary worktrees left behind
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), orig_head)
        self.assertEqual(self._git("status", "--porcelain").stdout, status_before)
        self._assert_single_worktree()

        # Also confirm `apply` refuses to touch the repo when check fails
        _, apply_err = self._run_atomic(
            "apply", "--plan", str(bad_plan), "--check", check_cmd, expect_ok=False
        )
        self.assertEqual(apply_err["error_code"], "check_failed")
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), orig_head)
        self.assertEqual(self._git("status", "--porcelain").stdout, status_before)
        self._assert_single_worktree()

        # Fix the order -> verify --check succeeds!
        good_plan = self._write_plan(
            "good_order.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {"message": "feat(lib): define compute_bonus", "hunks": [h_lib]},
                    {"message": "feat(main): use compute_bonus", "hunks": [h_main]},
                ],
            },
        )
        _, ok_res = self._run_atomic(
            "verify", "--plan", str(good_plan), "--check", check_cmd
        )
        self.assertTrue(ok_res["tree_hash_match"])
        self.assertTrue(all(c["check"]["passed"] for c in ok_res["commits"]))
        self._assert_single_worktree()

    # ------------------------------------------------------------------
    # Test 4: Missing / duplicate / unknown hunk IDs rejected cleanly
    # ------------------------------------------------------------------
    def test_04_plan_validation_rejects_missing_duplicate_unknown_hunks(self) -> None:
        self._write("a.txt", "a1\n")
        self._write("b.txt", "b1\n")
        self._commit_all("chore: seed")

        self._write("a.txt", "a2\n")
        self._write("b.txt", "b2\n")

        _, inspected = self._run_atomic("inspect")
        ids = [h["id"] for h in inspected["hunks"]]
        self.assertEqual(len(ids), 2)

        # Missing hunk
        missing_plan = self._write_plan(
            "missing.json",
            {"commits": [{"message": "chore: only first", "hunks": [ids[0]]}]},
        )
        _, err_missing = self._run_atomic(
            "validate-plan", "--plan", str(missing_plan), expect_ok=False
        )
        self.assertEqual(err_missing["missing_hunks"], [ids[1]])

        # Duplicate hunk across commits
        dup_plan = self._write_plan(
            "dup.json",
            {
                "commits": [
                    {"message": "chore: first", "hunks": [ids[0]]},
                    {"message": "chore: second", "hunks": [ids[0], ids[1]]},
                ]
            },
        )
        _, err_dup = self._run_atomic(
            "validate-plan", "--plan", str(dup_plan), expect_ok=False
        )
        self.assertEqual(err_dup["duplicate_hunks"], [ids[0]])

        # Unknown hunk ID
        unknown_plan = self._write_plan(
            "unknown.json",
            {
                "commits": [
                    {"message": "chore: bad id", "hunks": [ids[0], ids[1], "H999"]}
                ]
            },
        )
        _, err_unk = self._run_atomic(
            "validate-plan", "--plan", str(unknown_plan), expect_ok=False
        )
        self.assertEqual(err_unk["unknown_hunks"], ["H999"])

        # Stale workspace modification after inspect must also be rejected
        valid_plan = self._write_plan(
            "valid.json",
            {
                "base_tree_hash": inspected["base_tree_hash"],
                "commits": [
                    {"message": "chore: update a", "hunks": [ids[0]]},
                    {"message": "chore: update b", "hunks": [ids[1]]},
                ],
            },
        )
        self._write("c.txt", "uninspected extra file\n")
        _, err_stale = self._run_atomic(
            "validate-plan", "--plan", str(valid_plan), expect_ok=False
        )
        self.assertEqual(err_stale["error_code"], "invalid_plan")

    # ------------------------------------------------------------------
    # Test 5: Byte-exact tree hash zero-loss (CRLF, no-EOF-newline, binary, empty, rename)
    # ------------------------------------------------------------------
    def test_05_tree_hash_zero_loss_byte_exact(self) -> None:
        self._write("crlf.txt", b"line1\r\nline2\r\nline3\r\nline4\r\nline5\r\nline6\r\nline7\r\nline8\r\nline9\r\n")
        self._write("no_newline.txt", b"alpha\nbeta")  # intentionally no trailing \n
        self._write("asset.bin", b"\x89PNG\r\n\x1a\n\x00\x01\x02\x03")
        self._write(
            "old_name.py",
            "def f(value: int) -> int:\n"
            "    total = value + 1\n"
            "    return total\n"
            "\n"
            "def keep_one(x: int) -> int:\n"
            "    return x * 10\n"
            "\n"
            "def keep_two(x: int) -> int:\n"
            "    return x * 20\n"
            "\n"
            "def keep_three(x: int) -> int:\n"
            "    return x * 30\n"
            "\n"
            "def g(value: int) -> int:\n"
            "    total = value + 2\n"
            "    return total\n",
        )
        self._commit_all("chore: seed edge-case files")

        # Edit CRLF file in two hunks preserving \r\n
        self._write(
            "crlf.txt",
            b"line1_mod\r\nline2\r\nline3\r\nline4\r\nline5\r\nline6\r\nline7\r\nline8\r\nline9_mod\r\n",
        )
        # Edit file with no trailing newline (still no trailing newline!)
        self._write("no_newline.txt", b"alpha\ngamma")
        # Modify binary file
        self._write("asset.bin", b"\x89PNG\r\n\x1a\n\x00\xff\xfe\xfd\x00")
        # Add empty file
        self._write("empty.txt", b"")
        # Add new binary file
        self._write("new.bin", b"\x00\x01\x02\x03\x04\x00")
        # Rename old_name.py -> renamed/new_name.py AND modify both hunks
        (self.repo / "renamed").mkdir(parents=True, exist_ok=True)
        self._git("mv", "old_name.py", "renamed/new_name.py")
        self._write(
            "renamed/new_name.py",
            "def f(value: int) -> int:\n"
            "    total = value + 100\n"
            "    return total\n"
            "\n"
            "def keep_one(x: int) -> int:\n"
            "    return x * 10\n"
            "\n"
            "def keep_two(x: int) -> int:\n"
            "    return x * 20\n"
            "\n"
            "def keep_three(x: int) -> int:\n"
            "    return x * 30\n"
            "\n"
            "def g(value: int) -> int:\n"
            "    total = value + 200\n"
            "    return total\n",
        )

        before_disk = self._snapshot_disk_files()
        _, inspected = self._run_atomic("inspect")
        base_tree = inspected["base_tree_hash"]

        # Place EVERY hunk into its OWN separate commit to stress-test maximal slicing!
        # Put modify hunks of renamed file BOTH before and after rename to verify lineage!
        hunks = inspected["hunks"]
        rename_unit = next(h for h in hunks if h["change_type"] == "rename")
        self.assertEqual(rename_unit["old_path"], "old_name.py")
        self.assertEqual(rename_unit["path"], "renamed/new_name.py")
        rename_mods = [
            h
            for h in hunks
            if h["path"] == "renamed/new_name.py" and h["change_type"] == "modify"
        ]
        other_hunks = [
            h for h in hunks if h["id"] not in {rename_unit["id"], *(m["id"] for m in rename_mods)}
        ]
        self.assertEqual(len(rename_mods), 2)

        ordered = [rename_mods[0], rename_unit, rename_mods[1], *other_hunks]
        plan_path = self._write_plan(
            "maximal.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {
                        "message": f"chore: apply {u['id']} ({u['change_type']} {u['path']})",
                        "hunks": [u["id"]],
                    }
                    for u in ordered
                ],
            },
        )

        _, applied = self._run_atomic("apply", "--plan", str(plan_path))
        self.assertTrue(applied["tree_hash_match"])
        self.assertEqual(applied["final_tree_hash"], base_tree)
        self.assertEqual(self._git("rev-parse", "HEAD^{tree}").stdout.strip(), base_tree)
        self.assertEqual(self._git("status", "--porcelain").stdout, "")
        self.assertEqual(self._snapshot_disk_files(), before_disk)
        self._assert_single_worktree()

    # ------------------------------------------------------------------
    # Test 6: Backup ref creation and one-click rollback fidelity
    # ------------------------------------------------------------------
    def test_06_backup_and_one_click_rollback(self) -> None:
        self._write("staged_file.txt", "v1\n")
        self._write("unstaged_file.txt", "u1\n")
        self._write("to_delete.txt", "bye\n")
        orig_head = self._commit_all("chore: base state")

        # Create mixed staged + unstaged + untracked + deleted state
        self._write("staged_file.txt", "v2\n")
        self._git("add", "staged_file.txt")
        self._write("unstaged_file.txt", "u2\n")
        self._write("brand_new.txt", "untracked content\n")
        (self.repo / "to_delete.txt").unlink()

        before_disk = self._snapshot_disk_files()
        before_status = self._git("status", "--porcelain").stdout
        _, inspected = self._run_atomic("inspect")
        base_tree = inspected["base_tree_hash"]
        orig_staged_tree = inspected["staged_tree_hash"]

        plan_path = self._write_plan(
            "rollback_plan.json",
            {
                "base_tree_hash": base_tree,
                "commits": [
                    {
                        "message": f"chore: commit {h['path']}",
                        "hunks": [h["id"]],
                    }
                    for h in inspected["hunks"]
                ],
            },
        )

        _, applied = self._run_atomic("apply", "--plan", str(plan_path))
        backup_ref = applied["backup_ref"]
        self.assertTrue(backup_ref.startswith("refs/git-atomic-backup/"))
        self.assertNotEqual(self._git("rev-parse", "HEAD").stdout.strip(), orig_head)
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

        # Verify rollback --list shows the backup
        _, listed = self._run_atomic("rollback", "--list")
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["backups"][0]["ref"], backup_ref)

        # Perform one-click rollback (defaults to latest backup)
        _, rolled = self._run_atomic("rollback")
        self.assertEqual(rolled["restored_ref"], backup_ref)
        self.assertEqual(rolled["orig_head"], orig_head)
        self.assertEqual(rolled["working_tree_hash"], base_tree)
        self.assertEqual(rolled["staged_tree_hash"], orig_staged_tree)

        # Verify exact state restoration: HEAD, staged/unstaged/untracked split, disk bytes!
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), orig_head)
        self.assertEqual(self._git("status", "--porcelain").stdout, before_status)
        self.assertEqual(self._snapshot_disk_files(), before_disk)

    # ------------------------------------------------------------------
    # Test 7: Execution from a deep subdirectory
    # ------------------------------------------------------------------
    def test_07_deep_subdirectory_execution(self) -> None:
        self._write("root_file.py", "ROOT = 1\n")
        self._write("pkg/sub/deep/leaf.py", "LEAF = 1\n")
        self._write("other/sibling.py", "SIBLING = 1\n")
        orig_head = self._commit_all("chore: deep tree")

        self._write("root_file.py", "ROOT = 2\n")
        self._write("pkg/sub/deep/leaf.py", "LEAF = 2\n")
        self._write("other/sibling.py", "SIBLING = 2\n")
        self._write("pkg/sub/deep/new_leaf.py", "NEW = True\n")

        deep_cwd = self.repo / "pkg" / "sub" / "deep"
        _, inspected = self._run_atomic("inspect", cwd=deep_cwd)
        self.assertEqual(Path(inspected["repo_root"]).resolve(), self.repo.resolve())
        paths = sorted(h["path"] for h in inspected["hunks"])
        self.assertEqual(
            paths,
            [
                "other/sibling.py",
                "pkg/sub/deep/leaf.py",
                "pkg/sub/deep/new_leaf.py",
                "root_file.py",
            ],
        )

        plan_path = self._write_plan(
            "deep.json",
            {
                "base_tree_hash": inspected["base_tree_hash"],
                "commits": [
                    {"message": f"chore: update {h['path']}", "hunks": [h["id"]]}
                    for h in inspected["hunks"]
                ],
            },
        )
        self._run_atomic("validate-plan", "--plan", str(plan_path), cwd=deep_cwd)
        self._run_atomic(
            "verify",
            "--plan",
            str(plan_path),
            "--check",
            f"{sys.executable} -c \"import root_file\"",
            cwd=deep_cwd,
        )
        _, applied = self._run_atomic("apply", "--plan", str(plan_path), cwd=deep_cwd)
        self.assertEqual(applied["final_tree_hash"], inspected["base_tree_hash"])
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

        # Rollback from deep subdirectory also works cleanly
        self._run_atomic("rollback", cwd=deep_cwd)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), orig_head)

    # ------------------------------------------------------------------
    # Test 8: Micro-Commit Mode (`commit` subcommand, full + scoped --paths)
    # ------------------------------------------------------------------
    def test_08_micro_commit_mode_full_and_scoped(self) -> None:
        self._write("calc.py", "def add(a, b):\n    return a + b\n")
        self._write("notes.md", "# Notes\n")
        self._commit_all("chore: init")

        self._write("calc.py", "def add(a, b):\n    return a + b\n\ndef mul(a, b):\n    return a * b\n")
        self._write("notes.md", "# Notes\n\nWIP thoughts\n")
        self._write("wip_untracked.txt", "keep me untracked\n")

        # Scoped micro-commit: only commit calc.py, verify in clean worktree, leave WIP untouched!
        check_cmd = f"{sys.executable} -c \"import calc; assert calc.mul(3, 4) == 12\""
        _, scoped = self._run_atomic(
            "commit",
            "-m",
            "feat(calc): add mul function",
            "--paths",
            "calc.py",
            "--check",
            check_cmd,
        )
        self.assertTrue(scoped["partial"])
        self.assertTrue(scoped["applied"])
        self.assertEqual(len(scoped["commits"]), 1)

        # calc.py is now clean; notes.md and wip_untracked.txt remain uncommitted!
        status = self._git("status", "--porcelain").stdout
        self.assertNotIn("calc.py", status)
        self.assertIn("notes.md", status)
        self.assertIn("wip_untracked.txt", status)

        # Full micro-commit for the remaining changes
        _, full = self._run_atomic("commit", "-m", "docs: save notes and wip file")
        self.assertFalse(full["partial"])
        self.assertTrue(full["tree_hash_match"])
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

    # ------------------------------------------------------------------
    # Test 9: Adversarial content (diff headers inside code + Unicode path)
    # ------------------------------------------------------------------
    def test_09_diff_like_source_content_and_unicode_paths(self) -> None:
        self._write(
            "示例/parser_fixture.py",
            "SAMPLE = '''\n"
            "diff --git a/foo b/foo\n"
            "@@ -1,2 +1,2 @@\n"
            "-old\n"
            "+new\n"
            "'''\n"
            "\n\n\n\n\n\n"
            "FOOTER = 1\n",
        )
        self._commit_all("chore: unicode fixture")

        self._write(
            "示例/parser_fixture.py",
            "SAMPLE = '''\n"
            "diff --git a/foo b/foo\n"
            "@@ -1,2 +1,2 @@\n"
            "-old\n"
            "+updated\n"
            "'''\n"
            "\n\n\n\n\n\n"
            "FOOTER = 2\n",
        )

        before_disk = self._snapshot_disk_files()
        _, inspected = self._run_atomic("inspect")
        self.assertEqual(len(inspected["hunks"]), 2)
        plan_path = self._write_plan(
            "unicode.json",
            {
                "base_tree_hash": inspected["base_tree_hash"],
                "commits": [
                    {"message": "test: update diff fixture sample", "hunks": [inspected["hunks"][0]["id"]]},
                    {"message": "test: bump footer constant", "hunks": [inspected["hunks"][1]["id"]]},
                ],
            },
        )
        _, applied = self._run_atomic("apply", "--plan", str(plan_path))
        self.assertTrue(applied["tree_hash_match"])
        self.assertEqual(self._snapshot_disk_files(), before_disk)

    # ------------------------------------------------------------------
    # Test 10: Human-readable CLI output, --repo flag, and stdin plan
    # ------------------------------------------------------------------
    def test_10_human_output_repo_flag_and_stdin_plan(self) -> None:
        self._write("hello.txt", "hello\n")
        self._commit_all("chore: init")
        self._write("hello.txt", "hello world\n")

        # Run without --json from outside the repo using --repo
        proc_inspect = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--repo", str(self.repo), "inspect"],
            cwd=str(self.plan_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_inspect.returncode, 0, proc_inspect.stderr)
        self.assertIn("[H001]", proc_inspect.stdout)
        self.assertIn("hello.txt", proc_inspect.stdout)

        # Feed plan via stdin ('--plan -')
        plan_json = json.dumps(
            {
                "commits": [
                    {"message": "feat: greet world", "hunks": ["H001"]},
                ]
            }
        )
        proc_apply = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "apply", "--plan", "-", "--repo", str(self.repo)],
            cwd=str(self.plan_dir),
            input=plan_json,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_apply.returncode, 0, proc_apply.stderr)
        self.assertIn("Applied 1 atomic commit(s) cleanly.", proc_apply.stdout)
        self.assertIn("refs/git-atomic-backup/", proc_apply.stdout)

        # Human-readable rollback --list and rollback
        proc_list = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "rollback", "--list", "--repo", str(self.repo)],
            cwd=str(self.plan_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_list.returncode, 0, proc_list.stderr)
        self.assertIn("Found 1 backup(s):", proc_list.stdout)

        proc_rb = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "rollback", "--repo", str(self.repo)],
            cwd=str(self.plan_dir),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_rb.returncode, 0, proc_rb.stderr)
        self.assertIn("Restored backup:", proc_rb.stdout)

    # ------------------------------------------------------------------
    # Test 11: Symlink & directory-prefix --paths in Micro-Commit Mode
    # ------------------------------------------------------------------
    def test_11_symlink_and_directory_scoped_micro_commit(self) -> None:
        self._write("target.txt", "v1\n")
        self._write("keep_wip.txt", "base\n")
        self._commit_all("chore: init")

        os.symlink("target.txt", self.repo / "my_link.txt")
        self._write("pkg/mod_a.py", "A = 1\n")
        self._write("pkg/sub/mod_b.py", "B = 2\n")
        self._write("keep_wip.txt", "wip edit\n")

        # Typo alongside valid path must fail cleanly without partial commit
        _, err_typo = self._run_atomic(
            "commit",
            "-m",
            "feat: bad path list",
            "--paths",
            "my_link.txt",
            "does_not_exist.py",
            expect_ok=False,
        )
        self.assertEqual(err_typo["error_code"], "no_matching_changes")
        self.assertEqual(err_typo["unmatched_paths"], ["does_not_exist.py"])

        # Commit ONLY the symlink (must not dereference my_link.txt -> target.txt!)
        _, sym_res = self._run_atomic(
            "commit",
            "-m",
            "feat: add my_link symlink",
            "--paths",
            "my_link.txt",
        )
        self.assertTrue(sym_res["applied"])
        self.assertEqual(sym_res["commits"][0]["files"], ["my_link.txt"])
        self.assertTrue((self.repo / "my_link.txt").is_symlink())

        # Commit directory prefix 'pkg/' while leaving keep_wip.txt uncommitted
        _, dir_res = self._run_atomic(
            "commit",
            "-m",
            "feat(pkg): add mod_a and mod_b",
            "--paths",
            "pkg/",
        )
        self.assertTrue(dir_res["applied"])
        self.assertEqual(
            dir_res["commits"][0]["files"], ["pkg/mod_a.py", "pkg/sub/mod_b.py"]
        )
        status = self._git("status", "--porcelain").stdout
        self.assertIn("keep_wip.txt", status)
        self.assertNotIn("pkg/", status)

    # ------------------------------------------------------------------
    # Test 12: Embedded Git repository / submodule gitlink (160000) support
    # ------------------------------------------------------------------
    def test_12_submodule_gitlink_support(self) -> None:
        self._write("app.py", "X = 1\n")
        self._commit_all("chore: init parent")

        # Create an embedded git repo (e.g. cloned workspace skill or submodule)
        sub = self.repo / "vendor" / "subskill"
        sub.mkdir(parents=True)
        self._git("init", "-b", "main", cwd=sub)
        self._git("config", "user.name", "Test User", cwd=sub)
        self._git("config", "user.email", "test@example.com", cwd=sub)
        (sub / "SKILL.md").write_text("# Subskill\n", encoding="utf-8")
        self._git("add", "-A", cwd=sub)
        self._git("commit", "-m", "chore: subskill v1", cwd=sub)

        self._write("app.py", "X = 2\n")

        _, inspected = self._run_atomic("inspect")
        self.assertEqual(len(inspected["hunks"]), 2)
        h_app = next(h for h in inspected["hunks"] if h["path"] == "app.py")
        h_sub = next(h for h in inspected["hunks"] if h["path"] == "vendor/subskill")
        self.assertEqual(h_sub["new_mode"], "160000")

        plan_path = self._write_plan(
            "gitlink_add.json",
            {
                "base_tree_hash": inspected["base_tree_hash"],
                "commits": [
                    {"message": "chore(vendor): add subskill gitlink", "hunks": [h_sub["id"]]},
                    {"message": "feat(app): update X to 2", "hunks": [h_app["id"]]},
                ],
            },
        )
        _, applied = self._run_atomic("apply", "--plan", str(plan_path))
        self.assertTrue(applied["tree_hash_match"])
        self.assertTrue((sub / "SKILL.md").exists())

        # Now advance the subrepo to a new commit and verify gitlink modify works!
        (sub / "SKILL.md").write_text("# Subskill v2\n", encoding="utf-8")
        self._git("commit", "-am", "feat: subskill v2", cwd=sub)
        _, inspected2 = self._run_atomic("inspect")
        self.assertEqual(len(inspected2["hunks"]), 1)
        self.assertEqual(inspected2["hunks"][0]["change_type"], "modify")
        self._run_atomic("commit", "-m", "chore(vendor): bump subskill commit")
        self.assertEqual(self._git("status", "--porcelain").stdout, "")

    # ------------------------------------------------------------------
    # Test 13: Unresolved merge conflict detection
    # ------------------------------------------------------------------
    def test_13_unresolved_merge_conflict_detection(self) -> None:
        self._write("conflict.txt", "base\n")
        self._commit_all("chore: base")

        self._git("checkout", "-b", "feature")
        self._write("conflict.txt", "feature side\n")
        self._commit_all("feat: feature change")

        self._git("checkout", "main")
        self._write("conflict.txt", "main side\n")
        self._commit_all("feat: main change")

        merge_proc = self._git("merge", "feature", check=False)
        self.assertNotEqual(merge_proc.returncode, 0)

        _, err = self._run_atomic("inspect", expect_ok=False)
        self.assertEqual(err["error_code"], "unresolved_conflicts")
        self.assertEqual(err["conflicted_files"], ["conflict.txt"])

    # ------------------------------------------------------------------
    # Test 14: Rollback post-apply dirty guard, --force, and external script path
    # ------------------------------------------------------------------
    def test_14_rollback_dirty_guard_force_and_recovery_path(self) -> None:
        self._write(".gitignore", ".venv/\n")
        self._write("a.txt", "v1\n")
        orig_head = self._commit_all("chore: init")

        self._write(".venv/marker.txt", "keep ignored env\n")
        self._write("a.txt", "v2\n")
        _, committed = self._run_atomic("commit", "-m", "feat: update a.txt")
        # Because SCRIPT_PATH is outside self.repo, recovery_command must quote full SCRIPT_PATH!
        self.assertIn(str(SCRIPT_PATH.resolve()), committed["recovery_command"])

        # Create a brand-new post-commit untracked file -> rollback without --force must refuse!
        self._write("post_commit_wip.txt", "do not clobber silently\n")
        _, err_dirty = self._run_atomic("rollback", expect_ok=False)
        self.assertEqual(err_dirty["error_code"], "dirty_working_tree")
        self.assertTrue((self.repo / "post_commit_wip.txt").exists())

        # With --force: discards post-backup untracked file, preserves .gitignore'd .venv, restores v2!
        _, forced = self._run_atomic("rollback", "--force")
        self.assertEqual(forced["orig_head"], orig_head)
        self.assertFalse((self.repo / "post_commit_wip.txt").exists())
        self.assertTrue((self.repo / ".venv/marker.txt").exists())
        self.assertEqual((self.repo / "a.txt").read_text(encoding="utf-8"), "v2\n")

        # Idempotent re-run of rollback without --force must succeed cleanly
        _, idempotent = self._run_atomic("rollback")
        self.assertEqual(idempotent["orig_head"], orig_head)


if __name__ == "__main__":
    unittest.main(verbosity=2)
