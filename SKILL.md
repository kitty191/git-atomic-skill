---
name: git-atomic-skill
description: >-
  Turn messy, multi-concern AI coding edits into clean, verified, hunk-level
  atomic Git commits without losing a single byte. Use this skill when the user
  asks to commit incrementally as you code (Micro-Commit Mode), split tangled
  uncommitted changes (including multiple hunks inside the same file) into
  reviewable atomic commits (Slice Mode), clean up a dirty working tree before
  a PR, verify that every commit builds and passes tests, or safely roll back
  a previous atomic split.
---

# Git Atomic Skill

Deterministic hunk-level Git workflow powered by a zero-dependency Python 3.10+
engine ([scripts/git_atomic.py](./scripts/git_atomic.py)).

## Choosing a Mode

| Situation | Mode | Entry Command |
| :--- | :--- | :--- |
| Actively coding a multi-step task from a clean tree | **Micro-Commit Mode** | `commit` |
| Working tree already contains mixed/tangled changes | **Slice Mode** | `inspect` → `validate-plan` → `verify` → `apply` |
| Need to undo a previous atomic split | **Rollback** | `rollback` |

Always locate the script relative to this skill directory (`<skill_dir>/scripts/git_atomic.py`). Run all commands with `--json` for unambiguous parsing.

---

## Iron Laws

1. **Never manually slice with `git add -p` or rewrite `.git/` by hand.** Always use `scripts/git_atomic.py` so every hunk, mode bit, rename, binary, and untracked file is accounted for deterministically.
2. **100% hunk coverage is mandatory in Slice Mode.** Every hunk ID (`H001..HNNN`) from `inspect` must appear in `plan.json` exactly once—no omissions, no duplicates, no fabricated IDs.
3. **Always verify before applying.** Run `verify` (with `--check "<build-or-test-cmd>"` whenever the repository has tests, linters, or type-checks) in the isolated worktree sandbox before calling `apply`.
4. **Zero-loss tree-hash guarantee.** Never bypass or ignore a `tree_hash_mismatch` or `check_failed` error. Fix the plan order or grouping and re-verify until `verify` passes 100%.
5. **Preserve recovery visibility.** After every `apply` or `commit`, report the backup ref (`refs/git-atomic-backup/<timestamp>`) and recovery command to the user.

---

## Mode 1: Micro-Commit Mode (Commit As You Go)

Use during active development so messy diffs never accumulate in the first place.

1. Implement **one minimal, self-contained logical unit** (see [references/commit-rules.md](./references/commit-rules.md)).
2. Verify and commit atomically through the engine:
   ```bash
   python3 <skill_dir>/scripts/git_atomic.py commit \
     -m "feat(scope): concise imperative summary" \
     --check "<project test or build command>" \
     --json
   ```
   - If unrelated WIP files are already present in the workspace, pass `--paths <path1> <path2> ...` (accepts both individual file paths, including symlinks, and directory prefixes like `src/`). The engine verifies those paths in an isolated worktree without the WIP files, ensuring the commit stands on its own.
3. If multiple unrelated edits accidentally accumulate in the same file, immediately switch to **Slice Mode**.

---

## Mode 2: Slice Mode (Rescue a Messy Working Tree)

Use when staged, unstaged, and/or untracked changes are already tangled together—even across multiple hunks in the same file.

### Step 1: Inspect the Workspace

```bash
python3 <skill_dir>/scripts/git_atomic.py inspect --json
```

- Captures all staged, unstaged, and untracked changes across the entire repo (works from any subdirectory).
- Records `base_tree_hash` (full working tree snapshot) and emits addressable units `H001`, `H002`, ... with `path`, `change_type` (`modify`/`add`/`delete`/`rename`/`binary`/`mode`), line ranges, context headers, and previews.
- To inspect a truncated hunk in full, run `inspect --hunk H003 --full-preview --json`.

### Step 2: Design `plan.json`

Read [references/commit-rules.md](./references/commit-rules.md) when grouping non-trivial diffs, then write a temporary plan file outside tracked source paths (e.g., `/tmp/git-atomic-plan.json`):

```json
{
  "base_tree_hash": "<base_tree_hash from inspect>",
  "commits": [
    {
      "message": "refactor(parser): extract header regex constant",
      "hunks": ["H001"]
    },
    {
      "message": "feat(parser): support quoted diff paths",
      "body": "Handles filenames containing spaces and UTF-8 characters.",
      "hunks": ["H002", "H004"]
    },
    {
      "message": "test(parser): add space and unicode path coverage",
      "hunks": ["H003"]
    }
  ]
}
```

### Step 3: Pre-Validate the Plan

```bash
python3 <skill_dir>/scripts/git_atomic.py validate-plan \
  --plan /tmp/git-atomic-plan.json \
  --json
```

Confirm `"valid": true` with zero `missing_hunks`, `duplicate_hunks`, or `unknown_hunks`.

### Step 4: Sandbox-Verify Every Intermediate Commit

```bash
python3 <skill_dir>/scripts/git_atomic.py verify \
  --plan /tmp/git-atomic-plan.json \
  --check "<project test or build command>" \
  --json
```

- Replays every commit sequentially in a temporary `git worktree` without touching the user's working tree or branch.
- Runs `--check` after **each** commit and asserts `final_tree_hash == base_tree_hash` byte-for-byte.
- **If `check_failed`**: inspect `failed_commit_index`, `failed_commit_hunks`, and `stderr`. Typically a caller was committed before its callee, or two tightly coupled hunks were over-split. Reorder or merge those hunks in `plan.json` and re-run `verify`.

### Step 5: Safely Land the Commits

```bash
python3 <skill_dir>/scripts/git_atomic.py apply \
  --plan /tmp/git-atomic-plan.json \
  --check "<project test or build command>" \
  --json
```

- Re-runs full verification, saves a byte-exact snapshot under `refs/git-atomic-backup/<timestamp>`, and lands the verified commits onto the current branch.
- Remove temporary `/tmp/git-atomic-plan.json` after success.
- Present the resulting commit list (short SHA, subject, files changed) and the exact rollback command.

---

## Safety & Rollback

Every `apply` and `commit` stores the complete pre-operation working tree, index, branch, and HEAD commit under `refs/git-atomic-backup/<timestamp>`.

- **List available backups:**
  ```bash
  python3 <skill_dir>/scripts/git_atomic.py rollback --list --json
  ```
- **Restore the most recent backup (pass `--ref <ref>` for a specific point, or `--force` to discard post-backup uncommitted edits):**
  ```bash
  python3 <skill_dir>/scripts/git_atomic.py rollback --json
  ```

Rollback restores `HEAD`, the original branch, every modified/added/untracked/deleted file, executable bits, and the exact staged-vs-unstaged index state, then verifies the restored tree hash byte-for-byte.
