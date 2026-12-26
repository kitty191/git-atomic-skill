# git-atomic-skill

[![CI](https://github.com/kitty191/git-atomic-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/kitty191/git-atomic-skill/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](./scripts/git_atomic.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex%20%7C%20Cursor-purple.svg)](./SKILL.md)

**A cross-platform Agent Skill with a zero-dependency, hunk-level Git engine that turns messy AI edits into verified, bisectable atomic commits—without losing a single byte.**

<p align="center">
  <img src="assets/demo.gif" alt="git-atomic-skill terminal demo: splitting 7 tangled hunks across 4 files into 4 verified atomic commits" width="100%">
  <br>
  <em>7 tangled hunks across 4 files → isolated worktree unit tests per commit → byte-exact tree hash check → 4 clean Conventional Commits</em>
</p>

> Stop shipping giant 40-file `"wip: implement everything"` commits. Every intermediate commit compiles, passes tests, and matches your original working tree hash byte-for-byte.

<details>
<summary>🇨🇳 中文简介 (Chinese Summary)</summary>

`git-atomic-skill` 是一个兼容 **Antigravity、Claude Code、Codex、Cursor** 的跨平台 Agent Skill，内置零外部依赖（纯 Python 3.10+ 标准库）的 Hunk 级 Git 原子提交引擎，彻底解决 AI 编程中“一次性改动大量文件导致提交混乱、难以 Code Review 和精确回滚”的痛点。

- **双模式协同**：
  1. **实时微提交模式（Micro-Commit Mode）**：边写边测边提交，每完成一个最小逻辑闭环自动在隔离 worktree 验绿后原子提交（支持 `--paths` 仅提交目标文件，保留其他 WIP 改动）。
  2. **残局切片模式（Slice Mode）**：对已堆积的混杂工作区（包括 staged / unstaged / untracked、同文件多 Hunk、重命名、权限变更与二进制文件）按 `@@ -a,b +c,d @@` 精细拆解，在临时 `git worktree` 中逐提交跑测试验绿。
- **零丢代码铁律**：落地前强制比对沙箱最终 `HEAD^{tree}` 与原工作区全量快照的 Tree Hash，逐字节一致才允许写入；落地前自动保存隐藏恢复点 `refs/git-atomic-backup/<timestamp>`，随时一键 `rollback` 无损复原。

</details>

---

## Why `git-atomic-skill`?

AI coding agents are fast, which means a single session often mixes a bug fix, a refactor, a new feature, untracked docs, and `chmod +x` edits—sometimes inside the **same file**. Standard file-level staging cannot separate them, and interactive `git add -p` is brittle for autonomous agents.

`git-atomic-skill` solves this with **two complementary modes**:

1. **Micro-Commit Mode** (`commit`): Commit each minimal logical unit as you code, verified in an isolated worktree before touching your branch. Supports `--paths` so unrelated WIP files stay safely uncommitted.
2. **Slice Mode** (`inspect` → `validate-plan` → `verify` → `apply`): Dissect an already-tangled workspace into addressable hunks (`H001`, `H002`, ...), replay your commit plan inside a temporary `git worktree`, run your test/build command on **every** intermediate commit, and assert **byte-exact `HEAD^{tree}` equivalence** before landing.

---

## Architecture & Verification Flow

```text
  Messy Workspace (staged + unstaged + untracked + renames + chmod + binary)
                                     │
                                     ▼
                ┌────────────────────────────────────────┐
                │  1. git_atomic.py inspect --json       │
                │  • Temp GIT_INDEX_FILE (zero mutation) │
                │  • Captures canonical base_tree_hash   │
                │  • Emits stable H001..HNNN hunk units  │
                └────────────────────┬───────────────────┘
                                     │
                                     ▼
                     Agent builds plan.json
                 (groups H001..HNNN into commits)
                                     │
                                     ▼
                ┌────────────────────────────────────────┐
                │  2. git_atomic.py validate-plan        │
                │  • 100% coverage (no missing/dupes)    │
                │  • Snapshot freshness & schema check   │
                └────────────────────┬───────────────────┘
                                     │
                                     ▼
          ┌────────────────────────────────────────────────────┐
          │  3. git_atomic.py verify --check "<test cmd>"      │
          │  ┌──────────────────────────────────────────────┐  │
          │  │ Isolated temp git worktree (detached HEAD)   │  │
          │  │                                              │  │
          │  │ Commit #1 ─► shifted unified diff ─► --check │  │
          │  │ Commit #2 ─► shifted unified diff ─► --check │  │
          │  │ Commit #N ─► shifted unified diff ─► --check │  │
          │  │                                              │  │
          │  │ Assert: HEAD^{tree} == base_tree_hash (100%) │  │
          │  └──────────────────────────────────────────────┘  │
          │  try...finally: always removes temp worktree       │
          └──────────────────────────┬─────────────────────────┘
                                     │ (passes 100%)
                                     ▼
                ┌────────────────────────────────────────┐
                │  4. git_atomic.py apply                │
                │  • Saves refs/git-atomic-backup/<ts>   │
                │  • Atomically lands verified commits   │
                │  • Prints one-line rollback command    │
                └────────────────────┬───────────────────┘
                                     │ (optional undo anytime)
                                     ▼
                ┌────────────────────────────────────────┐
                │  5. git_atomic.py rollback             │
                │  • Restores HEAD, branch, WT & index   │
                └────────────────────────────────────────┘
```

---

## Before vs After

### Before (Typical AI Session)

```text
$ git status -s
 M auth.py       # contains BOTH a token validation bug fix AND a username feature
?? docs.md       # untracked documentation

# Naive single commit:
a1b2c3d wip: fix auth and add username normalization and docs
 auth.py | 4 ++--
 docs.md | 3 +++
```

Reverting the username feature also reverts the security bug fix. Code reviewers have to untangle unrelated diffs inside the same file.

### After (`git-atomic-skill` Slice Mode)

```text
53d6992 docs(auth): document username normalization
6bdec36 feat(auth): normalize formatted usernames to lowercase
c4be86a fix(auth): reject whitespace-only tokens
aa574e8 chore: initial auth module
```

Every commit is single-purpose, independently revertible, and verified green by `unittest` inside an isolated worktree.

---

## Real Walkthrough Output

Below is actual output captured from running `scripts/git_atomic.py` on a repo where `auth.py` has two unrelated edits in the same file plus an untracked `docs.md`:

```text
$ python3 scripts/git_atomic.py inspect
Repository:  /tmp/demo
HEAD:        aa574e866008 (main)
Base Tree:   ad7f05d15ccfa92ef491908171335dd00ed13cc3
Summary:     3 hunk(s) across 2 file(s)

[H001] (modify; unstaged) auth.py
  @@ -1,5 +1,5 @@
     def verify_token(token: str) -> bool:
    -    return bool(token)
    +    return bool(token and token.strip())


     def is_admin(role: str) -> bool:
[H002] (modify; unstaged) auth.py
  @@ -11,4 +11,4 @@ def is_guest(role: str) -> bool:


     def format_user(name: str) -> str:
    -    return name.strip()
    +    return name.strip().lower()
[H003] (add; untracked) docs.md
  @@ -0,0 +1,3 @@ new file (100644)
    +# Auth Notes
    +
    +Usernames are normalized to lowercase.
```

After grouping `H001`, `H002`, and `H003` into `/tmp/plan.json`:

```text
$ python3 scripts/git_atomic.py verify --plan /tmp/plan.json --check "python3 -m unittest test_auth.py"
Verified 3 atomic commit(s) cleanly.
Tree hash verified (byte-exact): ad7f05d15ccfa92ef491908171335dd00ed13cc3

  #1 c4be86a  fix(auth): reject whitespace-only tokens  (1 file(s), 1 hunk(s)) [check: PASS]
  #2 6bdec36  feat(auth): normalize formatted usernames to lowercase  (1 file(s), 1 hunk(s)) [check: PASS]
  #3 53d6992  docs(auth): document username normalization  (1 file(s), 1 hunk(s)) [check: PASS]
```

```text
$ python3 scripts/git_atomic.py apply --plan /tmp/plan.json --check "python3 -m unittest test_auth.py"
Applied 3 atomic commit(s) cleanly.
Tree hash verified (byte-exact): ad7f05d15ccfa92ef491908171335dd00ed13cc3
Backup ref:       refs/git-atomic-backup/20261226-040108-599757
Recover with:     python3 scripts/git_atomic.py rollback --ref refs/git-atomic-backup/20261226-040108-599757

  #1 c4be86a  fix(auth): reject whitespace-only tokens  (1 file(s), 1 hunk(s)) [check: PASS]
  #2 6bdec36  feat(auth): normalize formatted usernames to lowercase  (1 file(s), 1 hunk(s)) [check: PASS]
  #3 53d6992  docs(auth): document username normalization  (1 file(s), 1 hunk(s)) [check: PASS]
```

---

## Installation

Zero pip packages required—only **Python 3.10+** and **Git**. Clone directly into your Agent's `skills/` directory (or install via `npx skills add kitty191/git-atomic-skill`):

> **Tip for workspace-scoped installs:** If you clone the skill into a project workspace directory (`.agents/skills/`, `.claude/skills/`, or `.cursor/skills/`) and do not wish to commit the skill directory into your project repository, add that path to `.git/info/exclude` or `.gitignore` (or install globally in `~/`).

### Antigravity

```bash
# Workspace-scoped (project)
git clone https://github.com/kitty191/git-atomic-skill.git .agents/skills/git-atomic-skill

# Or global (all projects)
git clone https://github.com/kitty191/git-atomic-skill.git ~/.gemini/config/skills/git-atomic-skill
```

### Claude Code

```bash
# Global
git clone https://github.com/kitty191/git-atomic-skill.git ~/.claude/skills/git-atomic-skill

# Or workspace-scoped
git clone https://github.com/kitty191/git-atomic-skill.git .claude/skills/git-atomic-skill
```

### OpenAI Codex

```bash
# Global
git clone https://github.com/kitty191/git-atomic-skill.git ~/.agents/skills/git-atomic-skill

# Or workspace-scoped
git clone https://github.com/kitty191/git-atomic-skill.git .agents/skills/git-atomic-skill
```

### Cursor

```bash
# Workspace-scoped
git clone https://github.com/kitty191/git-atomic-skill.git .cursor/skills/git-atomic-skill

# Or global
git clone https://github.com/kitty191/git-atomic-skill.git ~/.cursor/skills/git-atomic-skill
```

### Standalone CLI

```bash
git clone https://github.com/kitty191/git-atomic-skill.git
python3 git-atomic-skill/scripts/git_atomic.py --help
```

---

## CLI Reference

Every subcommand supports `--json` (structured machine-readable output) and `--repo <path>` (optional repository override; auto-detects repo root from any subdirectory by default).

| Command | Purpose |
| :--- | :--- |
| `inspect [--json] [--hunk H001] [--full-preview]` | Dissects all staged, unstaged, and untracked changes into stable hunk IDs (`H001..HNNN`) and saves the baseline `base_tree_hash`. |
| `validate-plan --plan <file\|-> [--json]` | Checks `plan.json` schema, snapshot freshness, and ensures 100% disjoint hunk coverage (no missing, duplicate, or unknown IDs). |
| `verify --plan <file\|-> [--check "<cmd>"] [--json]` | Replays every commit in an isolated temporary `git worktree`, runs `--check` after each commit, and verifies byte-exact `HEAD^{tree}` match without touching your workspace. |
| `apply --plan <file\|-> [--check "<cmd>"] [--no-gpg-sign] [--json]` | Runs full `verify`, writes a hidden recovery snapshot to `refs/git-atomic-backup/<timestamp>`, and lands the verified commits onto your branch. |
| `rollback [--list] [--ref <ref>] [--force] [--drop] [--json]` | Lists available backups or restores exact pre-apply `HEAD`, branch, working tree (including deletions & untracked files), and staged index state. |
| `commit -m "<msg>" [--paths ...] [--check "<cmd>"] [--no-gpg-sign] [--json]` | **Micro-Commit Mode**: verifies and creates a single atomic commit in an isolated worktree (with backup ref). With `--paths` (files or directories), leaves other WIP files safely untouched. |

---

## Safety Guarantees

- **Zero-Loss Byte Verification**: Uses a temporary `GIT_INDEX_FILE` to compute the exact canonical Git tree hash of your entire workspace (staged + unstaged + untracked). Before `apply` touches your branch, the engine asserts `sandbox_HEAD^{tree} == base_tree_hash`.
- **Exact Line-Offset Reconstruction**: Recomputes `@@ -a,b +c,d @@` coordinates using cumulative line deltas of previously applied hunks—splitting multiple hunks from the same file works cleanly in **any** order without `git apply` fuzz drift.
- **Full Git Edge-Case Coverage**: Handles CRLF line endings, files missing a trailing newline at EOF, empty files, binary files, renames with multi-hunk edits, `chmod +x` mode changes, filenames with spaces, Unicode paths, and files containing literal `diff --git` strings.
- **Instant One-Click Recovery**: Every `apply` and `commit` stores a permanent Git ref at `refs/git-atomic-backup/<timestamp>` so `rollback` can restore your exact pre-split state anytime.
- **Guaranteed Worktree Cleanup**: Temporary worktrees are always removed inside `try...finally` blocks, even when `--check` fails.

---

## Repository Layout

```text
git-atomic-skill/
├── SKILL.md                     # Cross-platform Agent Skill specification & workflow rules
├── scripts/
│   └── git_atomic.py            # Zero-dependency Python 3.10+ hunk-level Git engine
├── references/
│   └── commit-rules.md          # Atomic commit heuristics, Conventional Commits & anti-patterns
├── tests/
│   └── test_git_atomic.py       # Real-repo integration test suite (unittest)
├── assets/
│   └── demo.gif                 # 17s HD terminal walkthrough recorded with VHS
├── demo/
│   └── demo.tape                # Reproducible VHS recording script
├── .github/
│   └── workflows/ci.yml         # Linux & macOS CI across Python 3.10 / 3.11 / 3.12
├── .gitignore
├── LICENSE                      # MIT License
└── README.md
```

---

## Running Tests Locally

```bash
python3 -m unittest discover -s tests -v
```

---

## License

[MIT](./LICENSE) © 2026 [Weisong Zheng](https://github.com/kitty191)
