# agent-traj-bench

从真实 AI 编程轨迹里切出来的可验证修复任务。每道题来自一次真实的「AI 写错 → 评审指出 → 修复」：工作区是修复前的代码，隐藏测试取自修复提交，另附参考解。种子集，目前 10 道题。

公开包定位为**可复现种子 / 方法演示**：`evaluation.rankable=false`，hidden 与 oracle 都在包里，不能用于模型排名。

Verifiable repair tasks mined from real AI coding sessions. Each task ships a pre-fix workspace, the hidden tests from the real fix commit, a reference patch, and a verifier. Seed set: 10 tasks. Public seed only: hidden tests and oracle are included, so `evaluation.rankable=false`.

## 不是什么

- 不是模型排行榜。只有 10 道题、实跑次数有限，单次结果有随机性。
- 不是「猜谜」。隐藏测试和参考解都放在仓库里，题面写明了要修什么；「隐藏」靠评分时才把测试注入工作区来保证，不靠保密。
- 不是匿名数据。题面和代码来自作者自己的项目（alpha-lab、ReJev、agent-flow-lite、AI-Role-Playing-Chat-Platform、harness-lab、engweaver），许可见下。

## 快速开始

需要 Python 3.11/3.12、[uv](https://docs.astral.sh/uv/)；06/07/10 另需 Node。`run_task.sh` 还需要 `codex` CLI 和网络（装依赖）。

自检（父提交红、参考解绿）：

```bash
bash scripts/selfcheck.sh
```

自检还会检查每道题的 `public/` 是否混入答案侧材料（`private/`、`oracle*.patch`、`run_verifier.sh` 等），并在末尾复跑判别力负例探针、校验文档同步。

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
| `11-engweaver-ledger-workdir` | ledger 探针应使用 instruction 指定的任务工作目录 | agent harness/路径解析 | 低—中 | 51 | — | 1 failed, 2 errors |

每题的环境依赖见 `private/run_verifier.sh` 原文；`run_task.sh` 会给 agent 预装同样的依赖。

## 评分器与判别力证据

评分器先拷贝工作区、拒绝符号链接 / 特殊文件并清理 `__pycache__`，从 pristine `public/` 还原 `test_paths`、拒绝工作区新增的评分器影子文件，再注入 hidden 测试并以隔离方式运行，最后按 `meta.json.verifier.expect` 校验通过数。完整机制（`guard_symlinks` / `guard_shadow`、`python -P`、工作区外配置、回归前重新还原与守卫、Node 进程组超时）与逐探针表见 [`probes/README.md`](probes/README.md)。

判别力探针：8 类 20 个（19 blocked / 1 known-loophole）。

**证明了什么**：

- 10 道题在修复前 `public/` 上评分均失败、参考解均通过、覆盖 `cheat_path`（02 为 `src/analysis/test_shift_margin.py` 辅助模块）不能救错解（`scripts/selfcheck.sh` 逐题验证）；
- 工作区新增的评分器影子文件 / 配置 / 插件元数据 / 标准库同名模块与符号链接 / 特殊文件会被拒绝评分（rc = 1），守卫在注入 hidden 之前执行；hidden 后、regression 前重新还原 `test_paths` 并重跑守卫；空提交与改测试救不了错解。

**没证明什么**：

- 不是完整沙箱：同进程产品代码仍可伪造评分输出（见 Known limitations 的 `t06-component-exit`，Python 侧同源路径未单列探针），共享 uv 缓存未隔离；
- 探针只覆盖已知攻击类别与代表性任务，未测过的路径不代表不存在；本包是种子 / 方法演示，`evaluation.rankable=false`，不是排行榜。

## 实跑与复测

`validation/results.json` 记录 25 次干净 agent 实跑（未发布完整快照 / 本仓库发布包、结果、改动文件、token 用量与人工评语），含每题 `metrics`（attempts / passes / pass@1 / pass^k）与 `held`（0 pass 的新题不直接发布）。`validation/patches/` 是改动原文，不依赖实跑环境；2026-12-21 评分器加固后，24 份旧补丁在干净副本上全部复跑通过，2026-12-23 新增的 11 run-04 归档补丁也独立复跑通过，且与 agent 实际修改后的文件一致。这些补丁也说明评分器不只认参考解：01 的 agent 解与参考解差 31 行，02 差 104 行，都通过了。11 的 run-04 是发布包首次有效实跑；run-01/02/03 均在 agent 工作前因 Codex routing 失败，rc=3 未评分，不计入上述 25 次记录。

## 数据集

`dataset/tasks.jsonl` 一行一题，包含题面、工作区文件、隐藏测试、参考解、评分器、基线、验证记录与许可。字段说明见 [`dataset/README.md`](dataset/README.md)。重建：

```bash
uv run --no-project python scripts/build_dataset.py
```

HuggingFace：[`joe-q/agent-traj-bench`](https://huggingface.co/datasets/joe-q/agent-traj-bench) · 魔搭（ModelScope）镜像：[`joeqrq/agent-traj-bench`](https://www.modelscope.cn/datasets/joeqrq/agent-traj-bench)（同一份数据）。

## 仓库结构

```
tasks/<id>/
  TASK.md            题面
  REVIEW-round2.md   评审单（部分题有，属于题面的一部分）
  public/            修复前的工作区，交给被测 agent
  private/
    hidden/          隐藏测试，评分时注入工作区副本
    oracle.patch     参考解，只含产品代码
    run_verifier.sh  评分器：guard_symlinks / guard_shadow、还原测试、隔离调用并校验期望数量
  meta.json          来源提交、基准结果、已知跳过项
scripts/
  selfcheck.sh       逐题自检：verify_meta / 泄漏 / public 红 / oracle 绿 / 改测试探针 / 判别力探针
  task_fingerprint.py 计算任务内容指纹，拒收过期实跑
  verify_meta.py     校验 assertion_map、expect、test_paths 与 evaluation
  check_leaks.py     检查 public/ 是否混入答案侧材料
  check_dataset.py   校验 dataset/tasks.jsonl 与 tasks/ 全字段同步 + fingerprint
  run_task.sh        用 Codex 沙箱跑一道题并评分
  scan_release.py    发布前扫描本机路径、邮箱、疑似密钥
  build_dataset.py   生成 dataset/tasks.jsonl
probes/
  fixtures/          判别力负例探针（JSON）
  run_probes.py      一键重跑探针并校验 probes/README.md 表与 README/dataset 摘要同步
  README.md          探针格式、完整判别力表、评分器信任边界审查与 Known limitations
validation/
  results.json       干净 agent 的实跑记录（含改动统计与评语）
  patches/           agent 的改动原文（去掉临时路径）
dataset/
  tasks.jsonl        一行一题，供 HuggingFace datasets / 魔搭镜像加载
  README.md          数据集卡片
docs/
  sources.md         逐题来源项目、切点与修复提交
```

## 来源与许可

代码（`scripts/`、`probes/`、`tasks/*/public`、`tasks/*/private`）默认采用 MIT；`11-engweaver-ledger-workdir` 的源码与测试采用 Apache-2.0，许可原文随 `public/src/pi-opus/LICENSE` 携带。题面、`meta.json`、`validation/`、`dataset/` 采用 CC BY 4.0。逐题来源项目、切点与修复提交见 [`docs/sources.md`](docs/sources.md)；详见 [`LICENSE`](LICENSE) 与 [`LICENSE-DATA`](LICENSE-DATA)。所有来源项目均为作者本人的项目；06 已由作者确认可按 MIT 发布。

## 局限与已知问题（Known limitations）

- **不是排行榜，答案公开**：10 道题、实跑次数有限，单次结果有随机性；隐藏测试和参考解都在仓库里，`evaluation.rankable=false`。
- **同进程产品代码可伪造评分输出（已知漏洞，探针 `t06-component-exit`）**：06 的隐藏测试在 Node 同进程内执行工作区组件代码，组件可在 `mount` 时 `process.exit(0)` 并伪造 `9 passed` / `7 passed`（实测 rc=0）；07/10 的产品代码在子进程执行、父进程打印汇总，未发现同类影子文件绕过。Python 任务的同源路径（可导入的产品模块打印伪造摘要并 `os._exit(0)`）属同一类边界，因需要 uv 依赖未单列 CI 探针。修这类问题需要进程级隔离 / 沙箱，超出本包范围，不修；详见 [`probes/README.md`](probes/README.md)。
- **共享 uv 缓存可被评分代码污染（环境边界，未修）**：01/02/04/05/08/09/11 通过 `uv run --with` 启动测试，评分用户可写共享的 `~/.cache/uv/archive-v0` site-packages；恶意的产品代码在隐藏阶段可以写入 `sitecustomize.py` / 修改共享包，从而影响本机后续或并发的评分运行。根治需要只读挂载 / 独立用户 / 隔离 cache；本包不自动改用户缓存权限，按环境边界记录。
- **题面是中文**；完整 Known limitations（01 旧工作区、02 大小写不敏感用例、04 uv 缓存预热、06/07/10 Node 版本、单次实跑随机性、孤儿进程等）见 [`probes/README.md`](probes/README.md)。

## 未发布的一道题

`03-engweaver-forwarder`（转发层并发/HTTP 协议，84 条隐藏测试）已打包并验证，但来源项目涉及比赛规则，作者确认前不发布。
