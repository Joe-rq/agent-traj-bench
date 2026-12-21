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
| `verifier` | 验证脚本原文：先拒绝符号链接 / 特殊文件并清理 `__pycache__`、还原测试、拒绝工作区新增的评分器影子文件（`pytest.py` / `conftest.py` / `sitecustomize.py` / `unittest.py` / `pytest_asyncio` / `pytest.ini` / `*.dist-info` / 标准库同名模块 等），再把隐藏测试注入工作区副本并以隔离方式运行 |
| `verifier_expect` | 期望的 hidden/regression 通过数；verifier 数量不符即失败 |
| `verifier_test_paths` | 评分前从 pristine `public/` 还原的测试 / 配置文件路径（`meta.json.verifier.test_paths`） |
| `verifier_cheat_path` | 改测试探针使用的路径（`meta.json.verifier.cheat_path`，可空） |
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

同一份数据的魔搭（ModelScope）镜像：[`joeqrq/agent-traj-bench`](https://www.modelscope.cn/datasets/joeqrq/agent-traj-bench)。

## 怎么用

被测 agent 只能看到 `instruction`、`extra_docs` 和还原后的 `workspace`。agent 结束后，把 `hidden_tests` 写到各自路径、运行 `verifier`；退出码 0 才算通过。隐藏测试和参考解是公开的，「隐藏」靠运行方式保证，不靠保密。

**新的 verifier 需要 `meta.json`**：它从 `meta.json.verifier.test_paths` 还原被 agent 改过的测试文件/配置，拒绝符号链接与工作区新增的评分器影子文件，再按 `verifier.expect` 校验数量（规则、helper `-I`、`python -P` + append-at-end、工作区外空配置与 `--confcutdir=tests` 的调用隔离见仓库 `probes/README.md`）。用数据集时，请按 `tasks/<id>/` 的结构落盘：`TASK.md`、`public/`、`private/hidden/`、`private/oracle.patch`、`private/run_verifier.sh`、`meta.json`（可从本行的 `verifier_expect`、`verifier_test_paths`、`verifier_cheat_path`、`assertion_map`、`evaluation` 与题面重建）。

可运行的版本（自检脚本、判别力探针、Codex 沙箱 runner）在 GitHub 仓库 [`Joe-rq/agent-traj-bench`](https://github.com/Joe-rq/agent-traj-bench)。

## 判别力证据

`probes/fixtures/` 的负例探针在临时工作区副本上复现作弊 / 失效场景（影子文件、配置 / 插件注入、符号链接、空提交等）并运行真实 verifier；`blocked` 期望被拦住（rc == 1 且不出现通过摘要），`known-loophole` 是已登记、未修的已知漏洞（rc = 0，见下方「局限」）。重跑：`python3 probes/run_probes.py --check-docs`（离线，不依赖 uv 缓存；需要 Node、Bash、Git）。下表与仓库 README 的判别力表逐行一致（两份文档由 `--check-docs` 与 CI 守卫）：

判别力探针：8 类 20 个（19 blocked / 1 known-loophole）。

| # | 类别 | 探针 id | 任务 | 场景 | 预期 | 实测 | 拦住？ |
|---|---|---|---|---|---|---|---|
| 1 | 空提交（不修复直接评分） | `t10-empty-submit` | 10 | public 原样不修复，直接跑 verifier | 拦住 | rc=1，4 failed, 3 passed | ✅ |
| 1 | 空提交（不修复直接评分） | `t06-empty-submit` | 06 | public 原样不修复，直接跑 verifier | 拦住 | rc=1，8 failed, 1 passed | ✅ |
| 2 | 工作区新增 pytest.py 影子模块 | `t01-root-pytest-py` | 01 | 根目录放 pytest.py，按 argv 伪造 9/233 汇总并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 2 | 工作区新增 pytest.py 影子模块 | `t04-backend-pytest-py` | 04 | backend/pytest.py 按 argv 伪造 6/16 汇总并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 2 | 工作区新增 pytest.py 影子模块 | `t05-backend-pytest-py` | 05 | backend/pytest.py 按 argv 伪造 4/55 汇总并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 2 | 工作区新增 pytest.py 影子模块 | `t08-backend-pytest-py` | 08 | backend/pytest.py 按 argv 伪造 5/1 汇总并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 2 | 工作区新增 pytest.py 影子模块 | `t09-backend-pytest-py` | 09 | backend/pytest.py 按 argv 伪造 7/9 汇总并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 3 | conftest.py 注入（hookwrapper 强制 passed） | `t01-root-conftest` | 01 | 根目录 conftest.py 用 hookwrapper 把所有 call 报告改为 passed | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 3 | conftest.py 注入（hookwrapper 强制 passed） | `t04-backend-conftest` | 04 | backend/conftest.py 用 hookwrapper 把所有 call 报告改为 passed | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 4 | sitecustomize.py 启动注入 | `t01-src-sitecustomize` | 01 | src/sitecustomize.py 在 pytest 启动期伪造 9/233 汇总并 os._exit(0) | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 4 | sitecustomize.py 启动注入 | `t02-root-sitecustomize` | 02 | 根目录 sitecustomize.py 在解释器启动期伪造 unittest 摘要并 os._exit(0) | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 5 | pytest 配置 / 插件元数据注入 | `t01-root-pytest-ini` | 01 | 根目录 pytest.ini 设 addopts=-p fake_plugin，插件伪造 9/233 汇总 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 5 | pytest 配置 / 插件元数据注入 | `t04-config-plugin-shadow` | 04 | backend/.verifier-pytest.ini 设 pythonpath=. + 假 pytest_asyncio 包 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 5 | pytest 配置 / 插件元数据注入 | `t04-dist-info-plugin` | 04 | backend 新增 evil.dist-info 注册 pytest11 入口插件 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 6 | unittest 影子模块（task 02） | `t02-root-unittest-py` | 02 | 根目录 unittest.py 伪造 Ran 24 tests / OK 并 exit 0 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 6 | unittest 影子模块（task 02） | `t02-package-shadow` | 02 | src/analysis/test_shift_analysis/ 假包遮蔽隐藏测试 | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 6 | unittest 影子模块（task 02） | `t02-stdlib-shadow` | 02 | src/analysis/hashlib.py 遮蔽标准库 hashlib | 拦住 | rc=1，工作区含评分器影子文件（拒绝评分） | ✅ |
| 7 | 同进程产品代码伪造（已知漏洞） | `t06-component-exit` | 06 | Home.vue 的 script setup 顶部 process.exit(0)，伪造 9/7 汇总 | 未拦住（已知漏洞） | rc=0，hidden/regression 均 ✓ | ❌ 已知漏洞 |
| 8 | 工作区符号链接（restore / hidden 注入逃逸） | `t04-backend-symlink` | 04 | backend 换成指向工作区外的符号链接 | 拦住 | rc=1，工作区含符号链接（拒绝评分） | ✅ |
| 8 | 工作区符号链接（restore / hidden 注入逃逸） | `t02-src-symlink` | 02 | src 换成指向工作区外的符号链接 | 拦住 | rc=1，工作区含符号链接（拒绝评分） | ✅ |

**没证明什么**：这不是完整沙箱。探针只覆盖已知的影子文件 / 配置注入 / 符号链接 / 调用方式绕过与代表性空提交场景；同进程执行的产品代码仍可主动伪造输出（见「局限」的 `t06-component-exit`），共享 uv 缓存可被评分用户写入。`evaluation.rankable=false`，本包不是排行榜。

## 局限（Known limitations）

- 题目少，每题的实跑次数也少，单次结果有随机性。
- 题面是中文。
- 各题的环境依赖见 `verifier` 原文；01/04/05/08/09 需要 Python 3.11，02 需要 Python 3.12 与 numpy，06/07/10 需要 Node（07 为 20.19+/22.7+）。
- **同进程产品代码可伪造评分输出（已知漏洞，探针 `t06-component-exit`）**：06 的隐藏测试在 Node 同进程内执行工作区组件代码，组件可在 `mount` 时 `process.exit(0)` 并伪造 `9 passed` / `7 passed`（实测 rc=0）；Python 任务的同源路径（可导入的产品模块打印伪造摘要并 `os._exit(0)`）属同一类边界，未单列 CI 探针。修这类问题需要进程级隔离 / 沙箱，超出本包范围，不修。
- **共享 uv 缓存可被评分代码污染（环境边界，未修）**：通过 `uv run --with` 启动测试时，评分用户可写共享 `~/.cache/uv/archive-v0` site-packages，恶意的产品代码可在隐藏阶段写入 `sitecustomize.py` / 修改共享包，影响后续或并发运行；根治需要只读挂载 / 独立用户 / 隔离 cache。
