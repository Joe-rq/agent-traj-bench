---
license: cc-by-4.0
task_categories:
  - text-generation
tags:
  - code
  - agents
  - benchmark
language:
  - zh
  - en
size_categories:
  - n<1K
pretty_name: agent-traj-bench (seed set)
---

# agent-traj-bench（种子集）

从真实 agent 轨迹里切出来的可验证修复任务。每道题都来自一次真实的「AI 写错 → 评审指出 → 修复」：工作区是修复前的代码，隐藏测试取自修复提交，另附一份参考解。

Verifiable repair tasks mined from real agent sessions. Each row carries a pre-fix workspace, the hidden tests from the real fix commit, and a reference patch.

**这是种子集：目前 9 道题；01/02/04 各 2 次干净 agent 实跑，05–10 各 3 次（2 次完整快照 + 1 次发布包）。** 它足以说明题的格式和验证方式，不足以给模型排名。数据集带 `evaluation.rankable=false`；hidden 与 oracle 都在行里，公开答案与可排名不可兼得。

**Seed set: 9 tasks; 2 clean-agent runs each for 01/02/04, and 3 each for 05–10 (2 full-snapshot + 1 release).** Enough to show the format; not enough to rank models. `evaluation.rankable=false`: hidden tests and oracle are in each row, so this public set is not a leaderboard.

## 一行一题

| 字段 | 内容 |
|---|---|
| `id`、`title` | 题号与标题 |
| `category`、`difficulty` | 类别与难度 |
| `instruction` | 题面全文 |
| `extra_docs` | 题面附带的文档（如评审单），`{文件名: 内容}` |
| `workspace` | 修复前的工作区：`[{path, encoding, content}]` |
| `hidden_tests` | 隐藏测试，取自修复提交，路径带 `hidden/` 前缀 |
| `oracle_patch` | 参考解，只含产品代码（在工作区上 `git apply -p1`） |
| `verifier` | 验证脚本原文：先还原测试，再把隐藏测试注入工作区副本并运行 |
| `verifier_expect` | 期望的 hidden/regression 通过数；verifier 数量不符即失败 |
| `assertion_map` | 每个 hidden 用例 → TASK.md 行/句的映射 |
| `assertion_default` | 未显式映射的既有测试所用的默认题面依据（可空） |
| `evaluation` | `rankable` 与原因；当前为 `false` |
| `pass_criteria` | 通过判据（人读） |
| `baseline` | 修复前与参考解在隐藏测试上的结果 |
| `validation` | 干净 agent 的实跑记录；`agent_patch` 是改动原文 |
| `metrics` | 该题的 attempts / passes / pass@1 / pass^k；样本不足时为 null |
| `source` | 来源项目、切点与修复提交 |
| `license` | 代码 MIT，数据 CC BY 4.0 |

## 加载

```python
from datasets import load_dataset

rows = load_dataset("joe-q/agent-traj-bench", split="train")

# 还原第一题的工作区
import base64, pathlib
root = pathlib.Path("workspace")
for f in rows[0]["workspace"]:
    data = f["content"].encode() if f["encoding"] == "utf-8" else base64.b64decode(f["content"])
    (root / f["path"]).parent.mkdir(parents=True, exist_ok=True)
    (root / f["path"]).write_bytes(data)
```

## 怎么用

被测 agent 只能看到 `instruction`、`extra_docs` 和还原后的 `workspace`。agent 结束后，把 `hidden_tests` 写到各自路径、运行 `verifier`；退出码 0 才算通过。隐藏测试和参考解是公开的，「隐藏」靠运行方式保证，不靠保密。

**新的 verifier 需要 `meta.json`**：它从 `meta.json.verifier.test_paths` 还原被 agent 改过的测试文件/配置，再按 `verifier.expect` 校验数量。用数据集时，请按 `tasks/<id>/` 的结构落盘：`TASK.md`、`public/`、`private/hidden/`、`private/oracle.patch`、`private/run_verifier.sh`、`meta.json`（可从本行的 `verifier_expect`、`assertion_map`、`evaluation` 与题面重建）。

可运行的版本（自检脚本、Codex 沙箱 runner）在 GitHub 仓库 [`Joe-rq/agent-traj-bench`](https://github.com/Joe-rq/agent-traj-bench)。

## 局限

- 题目少，每题的实跑次数也少，单次结果有随机性。
- 题面是中文。
- 各题的环境依赖见 `verifier` 原文；01/04/05/08/09 需要 Python 3.11，02 需要 Python 3.12 与 numpy，06/07/10 需要 Node（07 为 20.19+/22.7+）。
