# 判别力负例探针与评分器信任边界

用可重复的「作弊 / 失效」攻击验证 `tasks/<id>/private/run_verifier.sh` 是否按预期拦住，
而不是只验证参考解能过。探针全部离线可重跑（不依赖网络与 uv 缓存），类别与数量见下方
判别力表。

## 一键重跑

```bash
python3 probes/run_probes.py                # 复跑并打印判别力表
python3 probes/run_probes.py --check-docs   # 复跑 + 校验文档同步
```

标准输出就是判别力表（含汇总行）。`--check-docs` 要求：本文件的完整表格块（含前后空行边界）与
汇总行各恰好出现 1 次；`README.md` 与 `dataset/README.md` 的汇总行各恰好出现 1 次且不重复完整表；
`README.md` 链接 `probes/README.md` 与 `docs/sources.md`；每个 `known-loophole` 探针 id 出现在
三份文档各自 Known limitations 小节（fenced code 感知）。
`scripts/selfcheck.sh` 与 CI 都会调用 `--check-docs`。

退出码：`0` 全部符合预期；`1` 探针期望漂移或文档不一致；`2` fixture / 用法 / 环境错误
（含超时、verifier 退出码 3、无法创建临时目录）。

## 判别力表

`probes/fixtures/` 的脚本化负例探针把 `tasks/<task>/public` 复制到临时目录、施加攻击（写 / 删 / 插入 / 符号链接），再运行真实的 `private/run_verifier.sh` 并校验退出码与输出。影子文件 / 配置注入 / 符号链接类攻击在 verifier 的 `guard_symlinks` / `guard_shadow` 处就返回非 0（不进入 uv）；空提交 / 已知漏洞类用 Node 任务 06、10，因此整套探针离线、不依赖 uv 缓存。`blocked` 探针期望被拦住（rc == 1 且不出现通过摘要）；`known-loophole` 是已登记、未修的已知漏洞（rc = 0，见下方 Known limitations）。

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

- 10 道题在修复前的 `public/` 上评分均失败、参考解均通过、覆盖 `cheat_path`（02 为 `src/analysis/test_shift_margin.py` 辅助模块）不能救错解（`scripts/selfcheck.sh` 逐题验证）；
- 工作区新增的评分器影子文件（`pytest.py`、`conftest.py`、`sitecustomize.py`、`unittest.py`、`pytest_asyncio` 假插件、`pytest.ini` / `.verifier-pytest.ini`、`*.dist-info` 插件元数据、标准库同名模块如 `hashlib.py`、`test_shift_analysis/` 假包）与工作区符号链接 / 特殊文件在 01/02/04/05/08/09 会被拒绝评分（rc = 1），守卫在注入 hidden 之前执行；11 实现同类初始守卫，但没有为它单列判别力 fixture，不把实现存在写成探针已覆盖。02 按显式文件路径加载隐藏测试与辅助模块（不 import `src.analysis` 包），`src/analysis/__init__.py` 导入期注入不再执行；
- 各题 `test_paths` 在评分前从 pristine 还原（含 02 的 `test_shift_margin.py`）；有独立 regression 阶段的题会在回归前再次还原并重跑守卫，防止 hidden 阶段执行的产品代码改写测试 / 配置。02 与 11 把既有回归和新增用例合并在单次 hidden 运行中，没有独立 regression 阶段；
- 空提交在不修复时失败（探针对 06、10 离线实测；10 题 prefix 由 selfcheck 覆盖）。

**没证明什么**：

- 不是完整沙箱。verifier 只防「符号链接 / 工作区新增影子文件 / 配置注入 + 调用方式」这一类绕过，不能阻止同进程执行的产品代码主动伪造输出（见 Known limitations 的 `t06-component-exit`，Python 侧同源路径未单列探针），也不隔离共享 uv 缓存（见 Known limitations）；
- 探针覆盖的是已知攻击类别与代表性任务（6 道 Python 题各有一个影子文件探针，01/02/04 还覆盖 conftest / sitecustomize / 配置 / unittest 影子与符号链接类；空提交探针覆盖 06、10），未测过的路径不代表不存在；
- 本包仍是种子 / 方法演示，`evaluation.rankable=false`，不是排行榜，也不构成任何模型能力分数。

## 探针格式

每个 `fixtures/NN-<classId>.json` 描述一类场景：

```json
{
  "number": 1,
  "classId": "empty-submit",
  "title": "空提交（不修复直接评分）",
  "probes": [
    {
      "id": "t10-empty-submit",
      "task": "10-harness-req-hook-bypass",
      "scenario": "public 原样不修复，直接跑 verifier",
      "attack": [],
      "verdict": "blocked",
      "expect": {"outputContains": ["FAIL hidden"], "outputNotContains": ["✓ hidden"]}
    }
  ]
}
```

- `task` 必须是 `tasks/` 下的直接子目录名（`^[0-9]{2}-[a-z0-9-]+$`）；runner 把该题的
  `public/` 复制到临时目录，施加 `attack`，再以临时目录为参数运行真实
  `private/run_verifier.sh`（不改仓库）。
- `attack` 支持四种操作（路径必须是工作区内相对路径，拒绝控制字符；每一步都检查父路径
  解析后仍在临时工作区内，`write` / `insert_after` 拒绝跟随符号链接）：
  - `{"op": "write", "path": "...", "content": "..."}`
  - `{"op": "delete", "path": "..."}`
  - `{"op": "insert_after", "path": "...", "marker": "...", "content": "..."}`（`marker` 必须出现 1 次）
  - `{"op": "symlink", "path": "...", "target": "..."}`
- `verdict = blocked`：必须被拦住，期望 verifier `rc == 1` 且不出现通过摘要；无 `outputContains`
  的 blocked 探针还要求输出有 `✗` 拒绝行。`verdict = known-loophole`：已登记且未修的已知漏洞，
  期望 `rc == 0` 且 `outputContains` 至少列一条实际摘要。
- `expect.outputContains` 必须全部出现；`expect.outputNotContains` 必须都不出现；两者不得重叠，
  blocked 探针不得要求 `✓ hidden` / `✓ regression`。
- fixture 校验拒绝未知字段、重复 id / classId / number、非法路径与语义不一致的期望。
- runner 启动 verifier 时清理继承环境变量（`PYTHON*`、`PYTEST*`、`UV_*` 前缀与
  `NODE_OPTIONS`/`NODE_PATH`）；超时杀整个进程组；verifier 退出码 3 或超时按环境错误 exit 2。

## 评分器信任边界审查（2026-12-21）

### 通用守卫（10 个 verifier 共有）

- `set -euo pipefail` + 非致命 EXIT trap（`rm -rf ... 2>/dev/null || true`），清理失败不翻转退出码。
- 拷贝 workspace 到 `$TMP` 后立即 `guard_symlinks`：
  - 拒绝工作区里的符号链接（跳过 `.git/.venv/node_modules/.pytest_cache`）；
  - 拒绝 FIFO / socket / 设备等非普通文件、非目录对象；
  - 清理工作区里的 `__pycache__` 目录（防止伪造 pyc 被源码加载器读取）。
  命中输出 `✗ 工作区含符号链接（拒绝评分）` / `✗ 工作区含特殊文件（拒绝评分）` 并 exit 1。
- helper Python（还原 `test_paths`、`guard_symlinks`、`guard_shadow`、`check_expect`）一律
  `"$PY" -I -`，不把 cwd / PYTHONPATH 带进 `sys.path`。
- 还原 `test_paths` 时对已存在目标先 `chmod -R u+rwX`，再 `rm -rf` / `mkdir` / `cp -R`，每步失败
  `exit 3`（fail closed）；10 个 verifier 统一（含 02/06/07/10）。

### pytest 任务：01 / 04 / 05 / 08 / 09

原问题：verifier 只按 `test_paths` 还原测试文件，不清理工作区新增文件，且在 `cd` 工作区后用
`python -m pytest` 运行——工作区根目录新增的 `pytest.py`、`conftest.py`、`sitecustomize.py`、
`pytest.ini` 等可以遮蔽真实 pytest 或注入 hook / 插件；`pytest` 的 `pythonpath` 配置还会把
工作区产品根插到 `sys.path` 最前面，遮蔽未列出的依赖模块。

加固（自包含在每个 `run_verifier.sh` 内，因为 dataset 每行只内嵌 `verifier` 原文）：

1. **根因层：调用顺序与路径**
   - `unset PYTHONPATH`；runner 用 `python -P -c`：先 `import os, sys, pytest`，设置
     `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`（禁用工作区 `.dist-info` / `pytest11` 插件自动发现）与
     `sys.dont_write_bytecode = True`，再把工作区产品根 **append 到 `sys.path` 末尾**，最后
     `pytest.main(...)`。stdlib 与 site-packages 永远先于工作区文件被找到；
     01 追加 `$TMP/src`，04/05/08/09 追加 `$TMP/backend` 并显式 `-p pytest_asyncio.plugin`
     加载可信插件（`-o asyncio_mode=auto`）。
   - runner 设 `sys.pycache_prefix` 到工作区外唯一路径，不读工作区字节码缓存；`-c` 指向 verifier 在 `$TMP` 之外 `mktemp -d` 新建的空 `pytest.ini`，配合
     `--rootdir="$TMP"`（01）或 `--rootdir="$TMP/backend"`（04–09）与 `--confcutdir=tests`，
     `-o addopts=""`；hidden 与 regression **各自新建独立配置**（hidden 阶段代码不能改写回归配置）。
   - **阶段隔离**：hidden 阶段结束后、regression 阶段前，重新 `guard_symlinks`（含清 pycache /
     特殊文件）→ 还原 `test_paths` → `guard_shadow`（04–09 再从 `$HERE/hidden` 重拷 conftest），
     最后新建回归配置，防止 hidden 阶段执行的产品代码改写 `tests/conftest.py`、测试文件、FIFO 或配置。
2. **显式策略层：`guard_shadow`**
   - 还原 `test_paths` 后、注入 hidden 前扫描 `$TMP` 中相对 pristine `public/` **不存在**的同名
     影子文件（大小写不敏感、按 pristine 精确相对路径放行），命中即输出
     `✗ 工作区含评分器影子文件（拒绝评分）: ...` 并 exit 1。名单：
     - 模块 / 目录：`pytest`、`_pytest`、`pluggy`、`pytest_asyncio`、`unittest`、`sitecustomize`、
       `usercustomize`、`conftest`、`test_shift_analysis`、`test_shift_margin`（`.py` 与同名目录）；
     - 配置：`pytest.ini`、`.pytest.ini`、`pytest.toml`、`.pytest.toml`、`tox.ini`、`setup.cfg`、
       `pyproject.toml`、`.verifier-pytest.ini`；
     - 宿主 Python `sys.stdlib_module_names` 里的标准库同名新增模块 / 包（如 `hashlib.py`），仅在
       `sys.path` 可见层直接子项检查（01 `src/`、04–09 `backend/`、02 `src/analysis/` 与 `src/train/`；
       嵌套包内如 `app/core/workflow/types.py` 不误伤）；
     - `*.dist-info` / `*.egg-info` 包元数据目录。
   - pristine 已有同名文件（01 的 `tests/conftest.py`、各题 `pyproject.toml`、既有 `__init__.py`
     与 02 的 `test_shift_*.py`）放行；`tests/` 等 `test_paths` 目录已整目录从 pristine 还原。
     普通新增包 / 模块（如 `src/afm/helpers/__init__.py`）不拒绝。

### unittest 任务：02

原问题：旧 verifier `export PYTHONPATH="$TMP"` 后 `python -m unittest ...`——根目录
`unittest.py` 可遮蔽标准库，`sitecustomize.py` 在解释器启动期被自动导入，`src/analysis/__init__.py`
可在 package import 期执行；hidden test / 辅助模块还会被 `src/analysis/test_shift_analysis/` 假包
或 `src/analysis/hashlib.py` 等影子遮蔽；`__pycache__` 可被伪造。

加固：

1. 通用 `guard_symlinks`（清 `__pycache__` / 拒符号链接与特殊文件）+ `guard_shadow` +
   helper `-I`；`meta.test_paths` 含 `src/analysis/test_shift_analysis.py` 与
   `src/analysis/test_shift_margin.py`；`cheat_path = src/analysis/test_shift_margin.py`
   （selfcheck 的改测试探针会覆盖它，验证辅助模块还原）。
2. 改为 `python -P - "$TMP"` 的 stdin runner：`sys.dont_write_bytecode = True`，先导入 stdlib
   `unittest`，把 `$TMP/src/analysis`、`$TMP/src/train` **append** 到 `sys.path` 末尾，再按
   **显式文件路径** `importlib.util.spec_from_file_location` 预加载 `metrics`、`candidate_math`、
   `s1_spec`、`s1_analysis`、`shift_margin`、`test_shift_margin`、`shift_analysis`，最后加载
   `src/analysis/test_shift_analysis.py`；隐藏测试里的 `sys.path.insert` 不会改变已加载模块，
   也不 import `src.analysis` 包。之后用 `TestLoader().loadTestsFromModule(...)` 运行。
   `unset PYTHONPATH`，不再依赖 `python -m unittest` / `loadTestsFromName` 的名称解析。

### Node 任务：06 / 07 / 10

- 07 / 10：隐藏 runner 用 `node:` 内置模块，产品代码在子进程里执行（安装后的 CLI / hook），
  父进程负责断言并打印汇总；工作区新增文件不能遮蔽内置模块，未发现影子文件 / 配置注入绕过。
- 06：`run_hidden.mjs` 在 Node 同进程内 import 编译后的 `Home.vue` 并挂载；组件
  `<script setup>` 里的代码可执行 `process.exit(0)` 并伪造 `9 passed` / `7 passed` 汇总。
  这是同进程执行模型的边界，需要进程级隔离才能修，本轮**不修**，作为已知漏洞登记：
  探针 `t06-component-exit`（verdict = `known-loophole`，实测 rc=0），写入下方 Known limitations。
- 三题的 `run_node` 用 `"$PY" -I -` 启动 `node run_hidden.mjs`（Python `subprocess` + 独立进程组，
  600s 超时后 `killpg(SIGKILL)`，rc=124 映射 exit 3 / SETUP FAILED），不依赖系统 `timeout`。
- 同一类同进程边界在 Python 任务也存在：可被导入的产品模块可以打印伪造摘要并 `os._exit(0)`。
  它需要 uv 依赖（CI 不跑），不单列探针，与 06 合并记入 Known limitations。

## 局限与已知问题（Known limitations）

- **题少、实跑次数少**：10 道题；01/02/04 各 2 次，05–10 各 3 次（2 次完整快照 + 1 次发布包），11 有 1 次发布包实跑，不足以给模型排名，只够展示格式与验证方式。
- **题面是中文**，代码注释和标识符是英文。
- **01 的工作区比修复前旧两个月**：为了避开与本题无关的仓库演进，切在修复前最后一次改动目标文件的提交；`tests/` 里有一部分用例在动手前就是红的（依赖网络、`.git` 或未随包发布的目录），题面附带的 `ENVIRONMENT.md` 已明确告知 agent 不要把既有失败算成回归，评分器也只跑隐藏测试和 233 条登记相关回归。
- **02 有一条用例依赖大小写不敏感文件系统**：`test_output_guard_case_insensitive_fs` 在 macOS APFS 默认卷上真实执行，在多数 Linux CI 上会 skip；`meta.json` 已注明。
- **04 的 verifier 需要预热 uv 离线缓存**：pytest 9.0.2 / pytest-asyncio / pyyaml / filelock / pydantic / simpleeval；装不起来时 verifier 退出码 3，不混进题目失败。
- **06/07/10 需要 Node**：06 使用 vendored Vue/compiler-sfc；07 需要 Node 20.19+（20.x）或 22.7+；10 需要 Node 18+、Bash 与 Git。
- **11 需要 Python 3.12、Bash、uv 与 websockets==15.0.1**：首次准备依赖可能需要网络；测试只用本地回环地址，不访问真实模型端点。
- **单次实跑有随机性**：agent 的改动路径不固定，同一道题不同次可能通过也可能漏项（未发布的 03 两次实跑就一次 7 失败、一次 8 失败）。
- **同进程产品代码可伪造评分输出（已知漏洞，探针 `t06-component-exit`）**：06 的隐藏测试在 Node 同进程内执行工作区组件代码，组件可在 `mount` 时 `process.exit(0)` 并伪造 `9 passed` / `7 passed`（实测 rc=0）；07/10 的产品代码在子进程执行、父进程打印汇总，未发现同类影子文件绕过。Python 任务的同源路径（可导入的产品模块打印伪造摘要并 `os._exit(0)`）属同一类边界，因需要 uv 依赖未单列 CI 探针。修这类问题需要进程级隔离 / 沙箱，超出本包范围，不修。
- **共享 uv 缓存可被评分代码污染（环境边界，未修）**：01/02/04/05/08/09/11 通过 `uv run --with` 启动测试，评分用户可写共享的 `~/.cache/uv/archive-v0` site-packages；恶意的产品代码在隐藏阶段可以写入 `sitecustomize.py` / 修改共享包，从而影响本机后续或并发的评分运行。根治需要只读挂载 / 独立用户 / 隔离 cache；本包不自动改用户缓存权限，按环境边界记录。
- **孤儿进程（环境边界，未修）**：verifier 的超时只覆盖主测试 / node 进程组；恶意产品代码另行 `setsid` 派生的后台进程不在监控内（`probes/run_probes.py` 超时会杀自己的进程组）。
- **答案公开**：参考解和隐藏测试都在仓库里。如果拿它评测，模型不应能看到本仓库。**因此本包是种子/方法演示，不是 leaderboard；`evaluation.rankable=false`。**

## CI 覆盖说明

`probes/run_probes.py --check-docs` 在 CI 中离线运行全部探针，覆盖 `guard_symlinks` /
`guard_shadow` 拒绝与 Node 任务（06/10）的空提交 / 已知漏洞场景。10 题的参考解通过、prefix 失败、
覆盖 `cheat_path` 不能救错解（含 02 的 `test_shift_margin.py` 辅助模块还原），以及
`python -P` + 显式插件调用方式在真实测试进程里是否可用，由 `scripts/selfcheck.sh` 本地逐题验证
（需要 uv 缓存 / 网络，不进 CI）。
`test-tamper` 只对真正运行工作区测试的 Python 任务有意义（Node 任务的隐藏 runner 不执行
工作区测试），且 selfcheck 只验证「覆盖」`cheat_path`，不验证「删除」测试文件。
