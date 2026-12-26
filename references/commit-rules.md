# Atomic Commit Rules & Slicing Reference

Consult this reference when grouping hunks into `plan.json` (Slice Mode) or deciding commit boundaries during active coding (Micro-Commit Mode).

---

## 1. Core Principles of an Atomic Commit

An atomic commit is the **smallest self-contained change** that satisfies all four invariants:

1. **Single Logical Responsibility**: Describes one coherent intent (one bug fix, one refactor, one feature slice, one test addition, or one documentation update). If your commit message needs the word `"and"` to connect unrelated ideas, split it.
2. **Green at Every Step**: The repository must compile, type-check, and pass its test suite at **every** intermediate commit—not just at the final commit. This keeps `git bisect` reliable.
3. **Cleanly Revertible**: Running `git revert <sha>` on any single commit should undo that exact concern without dragging unrelated features or fixes down with it.
4. **Bottom-Up Dependency Order**: Foundations land before consumers:
   - Schema / data structures / constants / types
   - Pure refactors (no behavior change)
   - Core implementation / bug fix
   - Callers / CLI / API wiring
   - Tests & documentation (or unit test bundled with its bug fix / feature when small)

---

## 2. Conventional Commits Standard

Format:

```text
<type>(<optional-scope>): <imperative lowercase subject>

[optional body explaining WHY, not WHAT]

[optional footer, e.g., BREAKING CHANGE: ...]
```

### Standard Types

| Type | When to Use |
| :--- | :--- |
| `feat` | New user-facing capability or API behavior |
| `fix` | Bug fix correcting broken behavior |
| `refactor` | Structural code change with **zero** observable behavior change |
| `perf` | Performance optimization without altering semantics |
| `test` | Adding, updating, or fixing automated tests |
| `docs` | Documentation, README, comments, or examples only |
| `chore` | Tooling, config, `.gitignore`, dependency bumps, repo hygiene |
| `ci` | CI/CD workflows (GitHub Actions, build pipelines) |
| `build` | Packaging, build system, compiler/bundler settings |
| `style` | Formatting, whitespace, linting fixes with no logic changes |
| `revert` | Reverting a previous commit |

### Subject Line Checklist
- Use imperative mood: `"add retry backoff"`, not `"added retry backoff"` or `"adds retry backoff"`.
- Keep the subject concise (**≤ 72 characters**).
- Do not end with a trailing period.
- Use a meaningful scope when changes target one module (`feat(engine): ...`, `fix(parser): ...`).

---

## 3. Same-File Hunk Splitting Guide

Because `scripts/git_atomic.py` slices at the `@@ -a,b +c,d @@` hunk level, two changes in the same file can—and should—go into different commits when they serve different goals.

### Split Hunks Into Separate Commits When:
- One hunk fixes a bug in `func_a()` and another hunk adds a new feature in `func_b()`.
- One hunk performs a pure rename/cleanup refactor and another hunk changes business logic.
- One hunk updates an import or helper strictly needed by a later feature, while an earlier hunk fixes an independent edge case.

### Keep Hunks Together In One Commit When:
- An import line hunk at the top of a file is **only** used by a new function hunk at the bottom of that file (splitting them breaks lint/unused-import checks or fails with `NameError`).
- A function signature change and its callsites must change together so the code compiles and passes tests.
- A file's `modify` hunk adds a `#!/usr/bin/env bash` script and its `mode` hunk (`100644 -> 100755`) makes that same script executable.

### Renames, Deletions, and Mode Changes
- **Pure refactor rename + behavioral edit**: Put the `rename` unit first (`refactor: rename old_mod.py to new_mod.py`), then the `modify` hunk(s) in a follow-up commit (`feat: ...`) so Git preserves clean rename history and reviewers can read the diff without noise.
- **Delete + recreate at the same path**: Place the `delete` (or `rename` moving the old file away) in an earlier commit or the same commit as the `add` at that path.

---

## 4. Common Anti-Patterns

### Anti-Pattern 1: The Kitchen Sink Commit
- **Bad**: `chore: implement auth, fix parser bug, update readme, chmod scripts`
- **Good**: Split into 4 commits: `fix(parser): ...`, `feat(auth): ...`, `chore(scripts): mark deploy script executable`, `docs: update README usage`.

### Anti-Pattern 2: Broken Intermediate Commit (Inverted Dependency)
- **Bad**:
  - Commit 1: `feat(cli): call parse_plan()` (fails `ImportError`!)
  - Commit 2: `feat(core): define parse_plan()`
- **Good**:
  - Commit 1: `feat(core): define parse_plan()`
  - Commit 2: `feat(cli): wire parse_plan() into CLI`
- *Detection*: `verify --check "<test cmd>"` catches this automatically on Commit 1.

### Anti-Pattern 3: Mixing Refactoring with a Bug Fix
- **Bad**: Moving 200 lines into a helper class AND silently changing a `<` to `<=` in the same commit—reviewers cannot spot the real fix.
- **Good**:
  - Commit 1: `refactor(scheduler): extract window calculation helper`
  - Commit 2: `fix(scheduler): include boundary timestamp in window check`

### Anti-Pattern 4: Over-Slicing Coupled Hunks
- **Bad**: Putting `from math import ceil` in Commit 1 (`chore: import ceil`) and using `ceil()` in Commit 2 (`feat: round up pages`). Commit 1 has dead code and fails linters like `ruff`/`flake8`.
- **Good**: Keep the import hunk and the function hunk together in Commit 1 (`feat(pagination): round page count up with ceil`).

### Anti-Pattern 5: Leaving Formatting Noise Inside Feature Commits
- **Bad**: Auto-formatting an entire untouched module while adding a 3-line bug fix.
- **Good**: Separate `style: format module` from `fix: ...`, or only include the targeted fix hunk.

---

## 5. Minimal `plan.json` Template

```json
{
  "base_tree_hash": "<exact base_tree_hash from git_atomic.py inspect --json>",
  "commits": [
    {
      "message": "refactor(core): isolate hunk line-offset calculation",
      "hunks": ["H001", "H002"]
    },
    {
      "message": "fix(core): handle missing trailing newline at EOF",
      "body": "Preserves exact file bytes when the last line has no LF.",
      "hunks": ["H003"]
    },
    {
      "message": "test(core): add EOF newline regression tests",
      "hunks": ["H004"]
    }
  ]
}
```
