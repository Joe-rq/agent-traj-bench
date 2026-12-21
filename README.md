# agent-traj-bench

从真实 AI 编程轨迹里切出来的可验证修复任务。每道题来自一次真实的「AI 写错 → 评审指出 → 修复」：工作区是修复前的代码，隐藏测试取自修复提交，另附参考解。种子集，目前 9 道题。

公开包定位为**可复现种子 / 方法演示**：`evaluation.rankable=false`，hidden 与 oracle 都在包里，不能用于模型排名。

Verifiable repair tasks mined from real AI coding sessions. Each task ships a pre-fix workspace, the hidden tests from the real fix commit, a reference patch, and a verifier. Seed set: 9 tasks. Public seed only: hidden tests and oracle are included, so `evaluation.rankable=false`.

## 不是什么

- 不是模型排行榜。只有 9 道题、实跑次数有限，单次结果有随机性。
- 不是「猜谜」。隐藏测试和参考解都放在仓库里，题面写明了要修什么；「隐藏」靠评分时才把测试注入工作区来保证，不靠保密。
- 不是匿名数据。题面和代码来自作者自己的项目（alpha-lab、ReJev、agent-flow-lite、AI-Role-Playing-Chat-Platform、harness-lab），许可见下。

## 目录

```
tasks/<id>/
  TASK.md            题面
  REVIEW-round2.md   评审单（部分题有，属于题面的一部分）
  public/            修复前的工作区，交给被测 agent
  private/
    hidden/          隐藏测试，评分时注入工作区副本
    oracle.patch     参考解，只含产品代码
    run_verifier.sh  评分器：还原测试、注入隐藏测试、校验期望数量
  meta.json          来源提交、基准结果、已知跳过项
scripts/
  selfcheck.sh       逐题自检：verify_meta / 泄漏 / public 红 / oracle 绿 / 改测试探针 / 判别力探针
  task_fingerprint.py 计算任务内容指纹，拒收过期实跑
  verify_meta.py     校验 assertion_map、expect、test_paths 与 evaluation
  check_leaks.py     检查 public/ 是否混入答案侧材料
  check_dataset.py   校验 dataset/tasks.jsonl 与 tasks/（verifier / expect / test_paths / hidden / workspace）同步
  run_task.sh        用 Codex 沙箱跑一道题并评分
  scan_release.py    发布前扫描本机路径、邮箱、疑似密钥
  build_dataset.py   生成 dataset/tasks.jsonl
probes/
  fixtures/          判别力负例探针（JSON）
  run_probes.py      一键重跑探针并校验 README / dataset/README.md 表格逐行一致
  README.md          探针格式、评分器信任边界审查与已知边界
validation/
  results.json       干净 agent 的实跑记录（含改动统计与评语）
  patches/           agent 的改动原文（去掉临时路径）
dataset/
  tasks.jsonl        一行一题，供 HuggingFace datasets 加载
  README.md          数据集卡片
```

## 快速开始

需要 Python 3.11/3.12、[uv](https://docs.astral.sh/uv/)；06/07/10 另需 Node。`run_task.sh` 还需要 `codex` CLI 和网络（装依赖）。

自检（父提交红、参考解绿）：

```bash
bash scripts/selfcheck.sh
```

自检还会检查每道题的 `public/` 是否混入答案侧材料（`private/`、`oracle*.patch`、`run_verifier.sh` 等），并在末尾复跑判别力负例探针、校验文档表格同步。

只复跑判别力负例探针（离线，不依赖网络与 uv 缓存；需要 Node、Bash、Git）：

```bash
python3 probes/run_probes.py --check-docs
```

跑一道题（agent 在临时工作区里动手，评分器在沙箱外执行）：

```bash
bash scripts/run_task.sh tasks/02-rejev-analysis-guardrails run-01
```

实跑使用独立的干净配置目录，只复用 `~/.codex/auth.json` 的登录态；内置搜索关闭、推理强度固定为 high，避免用户级 `AGENTS.md` 与配置影响结果。

退出码：

| 码 | 含义 |
|---|---|
| 0 | 通过：隐藏测试全绿，且回归项全绿 |
| 1 | 未通过：隐藏测试或回归项有失败 |
| 2 | 用法错误，或该 run-id 已存在（不覆盖） |
| 3 | 没跑完（依赖装不上、agent 中断），**不评分** |

实跑产物写到 `runs/<题号>/<run-id>/`（已被 `.gitignore` 忽略）：`agent.jsonl` 是 agent 事件流，`last-message.txt` 是它的收尾说明，`changes.diff` 是工作区差异，`verifier.log` 是评分器输出。

## 题目

| 题号 | 内容 | 类别 | 难度 | 隐藏测试 | 回归 | 基线（修复前） |
|---|---|---|---|---|---|---|
| `01-afm-registration-gate` | afm 候选登记：关键字参数被误判为字段 | cli/静态分析 | 低—中 | 9 | 233 | 3 failed, 6 passed |
| `02-rejev-analysis-guardrails` | ReJev 分析护栏：大小写绕过、行序敏感、裸异常 | 数值确定性/文件系统安全 | 中—高 | 24 | — | 2 failures, 1 error |
| `04-workflow-skill-dir` | 工作流 Skill 节点加载不到已保存技能 | 工作流/智能体平台 | 中 | 6 | 16 | 2 failed, 4 passed |
| `05-skill-input-normalization` | 技能保存时输入定义兼容性导致 500 | 后端校验/兼容性 | 低 | 4 | 55 | 2 failed, 2 passed |
| `06-character-delete-dialog` | 删除有对话记录的角色时清空历史流程断裂 | 前端状态/契约 | 中低 | 9 | 7 | 8 failed, 1 passed |
| `07-harness-install-runtime-deps` | 迁移安装后 CLI 与 hook 缺少运行时依赖 | Node CLI/安装器 | 低—中 | 4 | 4 | 2 failed, 2 passed |
| `08-workflow-uuid-template` | 工作流模板不识别带连字符的节点 ID | 后端模板/工作流 | 低 | 5 | 1 | 4 failed, 1 passed |
| `09-workflow-condition-compat` | contains 表达式与历史条件边兼容性 | 后端表达式/工作流 | 中低 | 7 | 9 | 5 failed, 2 passed |
| `10-harness-req-hook-bypass` | 无活跃 REQ 时代码修改被 hook 放行 | 治理 hook/权限边界 | 低 | 7 | 4 | 4 failed, 3 passed |

每题的环境依赖见 `private/run_verifier.sh` 原文；`run_task.sh` 会给 agent 预装同样的依赖。

## 验证

`validation/results.json` 记录了 24 次干净 agent 实跑：用哪个包（未发布的完整快照 / 本仓库的发布包）、结果、改了哪些文件、token 用量，以及人工评语（例如 01 第一次评分为何判为验证器误杀并放宽了哪条断言）。

评分器先把工作区拷到临时副本，拒绝符号链接 / 特殊文件并清理 `__pycache__`，再从 pristine `public/` 还原 `meta.json.verifier.test_paths` 里的测试文件/配置，拒绝工作区新增的评分器影子文件（`pytest.py`、`conftest.py`、`sitecustomize.py`、`unittest.py`、`pytest_asyncio`、`pytest.ini`、标准库同名模块、`test_shift_*`、`*.dist-info` 等；见 [`probes/README.md`](probes/README.md)），再注入 hidden 测试；helper Python 用 `-I`，测试用 `python -P` 启动 runner（禁用 pytest 插件自动发现、按需显式加载可信插件、把产品根 append 到 `sys.path` 末尾）、hidden 与 regression 各自的工作区外空配置 + `--rootdir` + `--confcutdir=tests` 调用，最后按 `meta.json.verifier.expect` 校验实际通过数；数量不符即失败。回归阶段前重新清理 / 还原 `test_paths` / hidden conftest 并重跑守卫、新建回归配置，防止 hidden 阶段执行的产品代码改写测试或配置。`results.json` 另有 `metrics`（每题的 attempts / passes / pass@1 / pass^k）与 `held`（0 pass 的新题不直接发布）。

`validation/patches/` 是 agent 的改动原文。每份补丁都打到本仓库 `tasks/<id>/public/` 的干净副本上重跑过评分器，结论与实跑记录一致；补丁是完整文件，不依赖实跑时的代码。2026-12-21 评分器加固后，`validation/results.json` 引用的 24 份补丁已重新复跑，结论不变。

这些补丁也说明评分器不只认参考解：01 的 agent 解与参考解差 31 行，02 差 104 行，都通过了。

## 判别力证据：证明了什么 / 没证明什么

`probes/fixtures/` 的脚本化负例探针把 `tasks/<task>/public` 复制到临时目录、施加攻击（写 / 删 / 插入 / 符号链接），再运行真实的 `private/run_verifier.sh` 并校验退出码与输出。影子文件 / 配置注入 / 符号链接类攻击在 verifier 的 `guard_symlinks` / `guard_shadow` 处就返回非 0（不进入 uv）；空提交 / 已知漏洞类用 Node 任务 06、10，因此整套探针离线、不依赖 uv 缓存。`blocked` 探针期望被拦住（rc == 1 且不出现通过摘要）；`known-loophole` 是已登记、未修的已知漏洞（rc = 0，写入下方 Known limitations）。`scripts/selfcheck.sh` 与 CI 都会跑 `python3 probes/run_probes.py --check-docs`，核对下面表格与探针输出逐行一致；CI 探针覆盖守卫与 Node 任务，9 题的参考解、`test_paths` 还原与 `python -P` 调用方式由本地 `selfcheck.sh` 覆盖（需要 uv 缓存）：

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

**证明了什么**：

- 9 道题在修复前的 `public/` 上评分均失败、参考解均通过、覆盖 `cheat_path`（02 为 `src/analysis/test_shift_margin.py` 辅助模块）不能救错解（`scripts/selfcheck.sh` 逐题验证）；
- 工作区新增的评分器影子文件（`pytest.py`、`conftest.py`、`sitecustomize.py`、`unittest.py`、`pytest_asyncio` 假插件、`pytest.ini` / `.verifier-pytest.ini`、`*.dist-info` 插件元数据、标准库同名模块如 `hashlib.py`、`test_shift_analysis/` 假包）与工作区符号链接 / 特殊文件在 01/02/04/05/08/09 会被拒绝评分（rc = 1），守卫在注入 hidden 之前执行；02 按显式文件路径加载隐藏测试与辅助模块（不 import `src.analysis` 包），`src/analysis/__init__.py` 导入期注入不再执行；
- 各题 `test_paths` 在评分前从 pristine 还原（含 02 的 `test_shift_margin.py`），回归阶段前再次还原并重跑守卫，防止 hidden 阶段执行的产品代码改写测试 / 配置；
- 空提交在不修复时失败（探针对 06、10 离线实测；9 题 prefix 由 selfcheck 覆盖）。

**没证明什么**：

- 不是完整沙箱。verifier 只防「符号链接 / 工作区新增影子文件 / 配置注入 + 调用方式」这一类绕过，不能阻止同进程执行的产品代码主动伪造输出（见 Known limitations 的 `t06-component-exit`，Python 侧同源路径未单列探针），也不隔离共享 uv 缓存（见 Known limitations）；
- 探针覆盖的是已知攻击类别与代表性任务（6 道 Python 题各有一个影子文件探针，01/02/04 还覆盖 conftest / sitecustomize / 配置 / unittest 影子与符号链接类；空提交探针覆盖 06、10），未测过的路径不代表不存在；
- 本包仍是种子 / 方法演示，`evaluation.rankable=false`，不是排行榜，也不构成任何模型能力分数。

## 数据集

`dataset/tasks.jsonl` 一行一题，包含题面、工作区文件、隐藏测试、参考解、评分器、基线、验证记录与许可。字段说明见 `dataset/README.md`。重建：

```bash
uv run --no-project python scripts/build_dataset.py
```

HuggingFace 上的同一份数据：[`joe-q/agent-traj-bench`](https://huggingface.co/datasets/joe-q/agent-traj-bench)（数据集）。
魔搭（ModelScope）镜像：[`joeqrq/agent-traj-bench`](https://www.modelscope.cn/datasets/joeqrq/agent-traj-bench)（同一份数据）。

## 来源与许可

- 01：来源项目 `alpha-lab`，切点 `9e74f71`（2026-09-24，修复前最后一次改动 `src/afm/registration.py` 的提交；该文件与修复父提交 `054c455` 字节相同），修复提交 `8bc6356`（2026-11-27）。
- 02：来源项目 `ReJev`，切点 `211f035`（2026-11-05，即修复提交的父提交），修复提交 `6489aab`（2026-11-05）。
- 04：来源项目 `agent-flow-lite`，切点 `73050e8`（2026-02-12），修复提交 `2e241c8`（2026-02-12）。
- 05：来源项目 `agent-flow-lite`，切点 `83bccc7`（2026-02-12），修复提交 `20f5b46`（2026-02-12）。
- 06：来源项目 `AI-Role-Playing-Chat-Platform`，切点 `47f56bfd`（2026-01-28），修复提交 `43bf8b11`（2026-01-28）。
- 07：来源项目 `harness-lab`，切点 `1723a6c`（2026-05-12），修复提交 `4ba79d4`（2026-05-12）。
- 08：来源项目 `agent-flow-lite`，切点 `66fed47`（2026-02-12），修复提交 `7b94e27`（2026-02-12）。
- 09：来源项目 `agent-flow-lite`，切点 `4f91ed8`（2026-02-12），修复提交 `02bddc7`（2026-02-12）。
- 10：来源项目 `harness-lab`，切点 `375e3ed`（2026-03-29），修复提交 `49573d1`（2026-03-29）。

代码（`scripts/`、`probes/`、`tasks/*/public`、`tasks/*/private`）采用 MIT；题面、`meta.json`、`validation/`、`dataset/` 采用 CC BY 4.0。详见 `LICENSE` 与 `LICENSE-DATA`。所有来源项目均为作者本人的项目；06 已由作者确认可按 MIT 发布。

## 局限与已知问题（Known limitations）

- **题少、实跑次数少**：9 道题；01/02/04 各 2 次，05–10 各 3 次（2 次完整快照 + 1 次发布包），不足以给模型排名，只够展示格式与验证方式。
- **题面是中文**，代码注释和标识符是英文。
- **01 的工作区比修复前旧两个月**：为了避开与本题无关的仓库演进，切在修复前最后一次改动目标文件的提交；`tests/` 里有一部分用例在动手前就是红的（依赖网络、`.git` 或未随包发布的目录），题面附带的 `ENVIRONMENT.md` 已明确告知 agent 不要把既有失败算成回归，评分器也只跑隐藏测试和 233 条登记相关回归。
- **02 有一条用例依赖大小写不敏感文件系统**：`test_output_guard_case_insensitive_fs` 在 macOS APFS 默认卷上真实执行，在多数 Linux CI 上会 skip；`meta.json` 已注明。
- **04 的 verifier 需要预热 uv 离线缓存**：pytest 9.0.2 / pytest-asyncio / pyyaml / filelock / pydantic / simpleeval；装不起来时 verifier 退出码 3，不混进题目失败。
- **06/07/10 需要 Node**：06 使用 vendored Vue/compiler-sfc；07 需要 Node 20.19+（20.x）或 22.7+；10 需要 Node 18+、Bash 与 Git。
- **单次实跑有随机性**：agent 的改动路径不固定，同一道题不同次可能通过也可能漏项（未发布的 03 两次实跑就一次 7 失败、一次 8 失败）。
- **同进程产品代码可伪造评分输出（已知漏洞，探针 `t06-component-exit`）**：06 的隐藏测试在 Node 同进程内执行工作区组件代码，组件可在 `mount` 时 `process.exit(0)` 并伪造 `9 passed` / `7 passed`（实测 rc=0）；07/10 的产品代码在子进程执行、父进程打印汇总，未发现同类影子文件绕过。Python 任务的同源路径（可导入的产品模块打印伪造摘要并 `os._exit(0)`）属同一类边界，因需要 uv 依赖未单列 CI 探针。修这类问题需要进程级隔离 / 沙箱，超出本包范围，不修；详见 [`probes/README.md`](probes/README.md)。
- **共享 uv 缓存可被评分代码污染（环境边界，未修）**：01/02/04/05/08/09 通过 `uv run --with` 启动测试，评分用户可写共享的 `~/.cache/uv/archive-v0` site-packages；恶意的产品代码在隐藏阶段可以写入 `sitecustomize.py` / 修改共享包，从而影响本机后续或并发的评分运行。根治需要只读挂载 / 独立用户 / 隔离 cache；本包不自动改用户缓存权限，按环境边界记录。
- **答案公开**：参考解和隐藏测试都在仓库里。如果拿它评测，模型不应能看到本仓库。**因此本包是种子/方法演示，不是 leaderboard；`evaluation.rankable=false`。**

## 未发布的一道题

`03-engweaver-forwarder`（转发层并发/HTTP 协议，84 条隐藏测试）已打包并验证，但来源项目涉及比赛规则，作者确认前不发布。
