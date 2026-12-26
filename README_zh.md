# git-atomic-skill

[English](./README.md) | **简体中文**

[![CI](https://github.com/kitty191/git-atomic-skill/actions/workflows/ci.yml/badge.svg)](https://github.com/kitty191/git-atomic-skill/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-informational.svg)](https://github.com/kitty191/git-atomic-skill/actions/workflows/ci.yml)
[![Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](./scripts/git_atomic.py)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](./LICENSE)
[![Agent Skills](https://img.shields.io/badge/Agent%20Skills-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex%20%7C%20Cursor-purple.svg)](./SKILL.md)

**跨平台 Agent Skill + 零外部依赖的 Hunk 级 Git 原子提交引擎：把 AI 编码产生的混杂改动拆解为逐提交验绿、可独立回滚的原子提交，确保零代码丢失。**

<p align="center">
  <img src="assets/demo.gif" alt="git-atomic-skill 终端演示：将 4 个文件中的 7 个混杂 Hunk 拆分为 4 个通过单测验证的原子提交" width="100%">
  <br>
  <em>4 个文件 7 处混杂 Hunk → 独立 Worktree 逐提交跑单测验绿 → 字节级 Tree Hash 一致性校验 → 4 条工整的 Conventional Commits</em>
</p>

> 告别动辄修改几十个文件的 `"wip: implement everything"` 巨型提交。每一个中间提交都能独立编译、通过测试，且最终提交树与原工作区快照逐字节一致——已通过 **Linux、macOS、Windows** 三平台持续集成验证。

---

## 为什么需要 `git-atomic-skill`？

AI 编程助手生成代码极快，一次对话往往在**同一个文件**甚至同一批未提交改动中同时混入 Bug 修复、代码重构、新功能开发、未跟踪文档与文件权限变更。传统的按文件暂存（`git add <file>`）无法拆开同文件内的多处改动，而交互式 `git add -p` 又极易让自动化 Agent 卡死或出错。

`git-atomic-skill` 通过**双模式协同**彻底解决这一痛点：

1. **实时微提交模式（Micro-Commit Mode，`commit`）**：在编码过程中遵循“最小逻辑闭环即提交”，每完成一个独立子目标，先在隔离的临时 `git worktree` 中验证测试通过，再安全写入当前分支。支持 `--paths` 指定部分文件或目录，保留工作区其余未完成的 WIP 改动。
2. **残局切片模式（Slice Mode，`inspect` → `validate-plan` → `verify` → `apply`）**：当工作区已经堆积了混杂改动时，按 `@@ -a,b +c,d @@` 粒度将所有变更拆解为可寻址单元（`H001`, `H002`, ...），在临时 `git worktree` 沙箱中按序重放并逐提交运行测试命令，最后强制执行**字节级 `HEAD^{tree}` 一致性校验**，100% 无误后才真正落盘。

---

## 架构与沙箱验绿流程

```text
  混杂工作区（已暂存 staged + 未暂存 unstaged + 未跟踪 untracked + 重命名 + 权限 + 二进制）
                                         │
                                         ▼
                ┌────────────────────────────────────────────────┐
                │  1. git_atomic.py inspect --json               │
                │  • 外部临时 GIT_INDEX_FILE（零工作区副作用）   │
                │  • 计算全量工作区基准快照 base_tree_hash       │
                │  • 生成稳定 Hunk 单元 ID（H001..HNNN）         │
                └────────────────────────┬───────────────────────┘
                                         │
                                         ▼
                             Agent 编排 plan.json
                       （将 H001..HNNN 按逻辑分组排序）
                                         │
                                         ▼
                ┌────────────────────────────────────────────────┐
                │  2. git_atomic.py validate-plan                │
                │  • 100% 覆盖率检查（无遗漏 / 无重复 / 无非法） │
                │  • 快照新鲜度与 JSON 结构预检                  │
                └────────────────────────┬───────────────────────┘
                                         │
                                         ▼
          ┌────────────────────────────────────────────────────────────┐
          │  3. git_atomic.py verify --check "<测试或构建命令>"        │
          │  ┌──────────────────────────────────────────────────────┐  │
          │  │ 独立临时 git worktree 沙箱（detached HEAD）          │  │
          │  │                                                      │  │
          │  │ Commit #1 ─► 动态偏移重算补丁 ─► 运行 --check 验绿   │  │
          │  │ Commit #2 ─► 动态偏移重算补丁 ─► 运行 --check 验绿   │  │
          │  │ Commit #N ─► 动态偏移重算补丁 ─► 运行 --check 验绿   │  │
          │  │                                                      │  │
          │  │ 核心断言：HEAD^{tree} == base_tree_hash（逐字节一致）│  │
          │  └──────────────────────────────────────────────────────┘  │
          │  try...finally：无论成败始终彻底清理临时 worktree          │
          └──────────────────────────────┬─────────────────────────────┘
                                         │（100% 验证通过）
                                         ▼
                ┌────────────────────────────────────────────────┐
                │  4. git_atomic.py apply                        │
                │  • 自动写入隐藏备份 refs/git-atomic-backup/*   │
                │  • 原子快进当前分支并输出一键回滚命令          │
                └────────────────────────┬───────────────────────┘
                                         │（随时可无损撤销）
                                         ▼
                ┌────────────────────────────────────────────────┐
                │  5. git_atomic.py rollback                     │
                │  • 完整复原 HEAD、分支、工作区文件与暂存区状态 │
                └────────────────────────────────────────────────┘
```

---

## 使用前后对比（Before vs After）

### 拆分前（典型的 AI 混杂改动现场）

```text
$ git status -s
 M auth.py       # 同一个文件内同时混杂了 Token 校验 Bug 修复与用户名格式化新功能
?? docs.md       # 未跟踪的新增说明文档

# 粗暴合并成单次提交：
a1b2c3d wip: fix auth and add username normalization and docs
 auth.py | 4 ++--
 docs.md | 3 +++
```

一旦线上需要回滚“用户名格式化”功能，就会连带把 Token 安全修复一起回滚；Code Review 时也必须在同一份文件 Diff 里人肉剥离两件事。

### 拆分后（`git-atomic-skill` 残局切片模式）

```text
53d6992 docs(auth): document username normalization
6bdec36 feat(auth): normalize formatted usernames to lowercase
c4be86a fix(auth): reject whitespace-only tokens
aa574e8 chore: initial auth module
```

每个 Commit 职责单一、可独立 `git revert`、便于 `git bisect` 定位问题，且全部在隔离沙箱中通过单元测试验证。

---

## 真实终端演练输出

以下输出采集自真实仓库运行结果（`auth.py` 同文件内包含两处互不相关的修改，外加未跟踪文件 `docs.md`）：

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

将 `H001`、`H002`、`H003` 编排为 `/tmp/plan.json` 后执行沙箱验证与落地：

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

## 安装指南

无需安装任何 `pip` 第三方包——仅依赖 **Python 3.10+** 与 **Git**，完整支持 **Linux、macOS 与 Windows**。直接克隆到对应 Agent 客户端的 `skills/` 目录即可开箱使用（也可使用 `npx skills add kitty191/git-atomic-skill` 一键安装）：

> **项目级安装提示**：如果将本仓库克隆到业务项目目录内（如 `.agents/skills/`、`.claude/skills/` 或 `.cursor/skills/`）且不希望将其提交进业务仓库，请将该路径加入 `.git/info/exclude` 或 `.gitignore`（或推荐直接全局安装到用户主目录 `~/` 下）。

### Antigravity

```bash
# 项目级安装（当前工作区生效）
git clone https://github.com/kitty191/git-atomic-skill.git .agents/skills/git-atomic-skill

# 全局安装（本机所有项目生效）
git clone https://github.com/kitty191/git-atomic-skill.git ~/.gemini/config/skills/git-atomic-skill
```

### Claude Code

```bash
# 全局安装
git clone https://github.com/kitty191/git-atomic-skill.git ~/.claude/skills/git-atomic-skill

# 项目级安装
git clone https://github.com/kitty191/git-atomic-skill.git .claude/skills/git-atomic-skill
```

### OpenAI Codex

```bash
# 全局安装
git clone https://github.com/kitty191/git-atomic-skill.git ~/.agents/skills/git-atomic-skill

# 项目级安装
git clone https://github.com/kitty191/git-atomic-skill.git .agents/skills/git-atomic-skill
```

### Cursor

```bash
# 项目级安装
git clone https://github.com/kitty191/git-atomic-skill.git .cursor/skills/git-atomic-skill

# 全局安装
git clone https://github.com/kitty191/git-atomic-skill.git ~/.cursor/skills/git-atomic-skill
```

### 独立命令行使用（Standalone CLI）

```bash
git clone https://github.com/kitty191/git-atomic-skill.git
python3 git-atomic-skill/scripts/git_atomic.py --help   # Windows 下可使用 python
```

---

## CLI 子命令速查

所有子命令均支持 `--json`（输出无歧义的结构化 JSON，便于 Agent 解析）以及 `--repo <path>`（指定目标仓库路径；默认支持在仓库任意深层子目录直接调用并自动定位根目录）。

| 子命令 | 功能说明 |
| :--- | :--- |
| `inspect [--json] [--hunk H001] [--full-preview]` | 全量解析已暂存、未暂存与未跟踪改动，分配稳定 Hunk ID（`H001..HNNN`），计算并保存基准 `base_tree_hash`。 |
| `validate-plan --plan <file\|-> [--json]` | 校验 `plan.json` 格式、快照新鲜度及 Hunk ID 100% 不重不漏覆盖。 |
| `verify --plan <file\|-> [--check "<cmd>"] [--json]` | 在隔离的临时 `git worktree` 中逐提交应用补丁并执行 `--check` 命令，校验最终 `HEAD^{tree}` 逐字节一致，绝不修改当前工作区。 |
| `apply --plan <file\|-> [--check "<cmd>"] [--no-gpg-sign] [--json]` | 内部先完整跑通 `verify`，在 `refs/git-atomic-backup/<timestamp>` 下保存完整恢复点后，将原子提交安全落地到当前分支。 |
| `rollback [--list] [--ref <ref>] [--force] [--drop] [--json]` | 查看历史备份点列表，或一键无损恢复到拆分前的 `HEAD`、分支、工作区文件（含删除与未跟踪文件）及暂存区状态。 |
| `commit -m "<msg>" [--paths ...] [--check "<cmd>"] [--no-gpg-sign] [--json]` | **实时微提交模式**：在隔离 worktree 验绿后创建单次原子提交并自动备份；配合 `--paths`（支持文件、软链接或目录前缀）可仅提交指定路径，保留其余 WIP 文件不动。 |

---

## 核心安全与跨平台保障

- **字节级零丢代码铁律**：通过外部临时 `GIT_INDEX_FILE` 计算包含已暂存、未暂存和未跟踪文件的规范 Git Tree Hash；仅当沙箱最终提交的 `HEAD^{tree}` 与原工作区 `base_tree_hash` 100% 逐字节一致时才允许落盘。
- **精确行号偏移重算**：根据前置已应用 Hunk 的累计行数增减动态重算 `@@ -a,b +c,d @@` 坐标，同文件多 Hunk 无论按正序、倒序还是跨任意 Commit 组合拆分，均不会触发 `git apply` 模糊偏移失败。
- **全平台与复杂 Git 边界覆盖**：通过 **Linux、macOS、Windows**（Python 3.10 / 3.11 / 3.12）三平台 9 矩阵 CI 验证；完整兼容 `core.autocrlf=true`、CRLF 换行符、PowerShell UTF-8 BOM 计划文件、文件末尾无换行符、空文件、二进制文件、重命名叠加多 Hunk 修改、`chmod +x` / `git update-index --chmod=+x` 权限变更、Windows 盘符/反斜杠与大小写不敏感路径、带空格文件名、中文/Unicode 路径、Submodule Gitlink 以及 Windows 只读 `.git` 目录清理。
- **自动隐藏备份与一键回滚**：每次 `apply` 与 `commit` 均在 `refs/git-atomic-backup/<timestamp>` 创建永久引用备份，随时可通过 `rollback` 无损回到操作前状态，并内置防误删保护（落地后若产生新未提交改动，需显式 `--force` 才会覆盖）。
- **沙箱零残留保证**：临时 `git worktree` 全程受 `try...finally` 保护，即便中间某步单测失败退出也能干净清理。

---

## 仓库目录结构

```text
git-atomic-skill/
├── SKILL.md                     # 跨平台 Agent Skill 规范定义与双模式工作流指令
├── scripts/
│   └── git_atomic.py            # 零外部依赖的 Python 3.10+ Hunk 级 Git 核心引擎
├── references/
│   └── commit-rules.md          # 按需加载的原子提交划分原则、Conventional Commits 与反模式指南
├── tests/
│   └── test_git_atomic.py       # 基于临时真实 Git 仓库的自动化集成测试套（unittest）
├── assets/
│   └── demo.gif                 # 使用 VHS 录制的 17 秒高清终端实操演示 GIF
├── demo/
│   └── demo.tape                # 可复现的 VHS 终端录制脚本
├── .github/
│   └── workflows/ci.yml         # Linux / macOS / Windows × Python 3.10–3.12 持续集成配置
├── .gitignore
├── LICENSE                      # MIT 开源协议
├── README.md                    # 英文主文档
└── README_zh.md                 # 简体中文完整文档
```

---

## 本地运行测试

```bash
# Linux / macOS
python3 -m unittest discover -s tests -v

# Windows
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 [Weisong Zheng](https://github.com/kitty191)
