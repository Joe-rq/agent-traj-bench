# 判别力负例探针

用可重复的「作弊 / 失效」攻击验证 `tasks/<id>/private/run_verifier.sh` 是否按预期拦住，
而不是只验证参考解能过。探针全部离线可重跑（不依赖网络与 uv 缓存），类别与数量以
`probes/fixtures/` 与 README 判别力表为准。

## 一键重跑

```bash
python3 probes/run_probes.py                # 复跑并打印 README 里的判别力表
python3 probes/run_probes.py --check-docs   # 复跑 + 校验 README / dataset/README.md 表格逐行一致
```

标准输出就是 `README.md` 与 `dataset/README.md` 的判别力表（含汇总行）。
`--check-docs` 还要求每个 `known-loophole` 探针 id 出现在两份文档的 Known limitations 小节，
且表格块在每份文档中恰好出现 1 次。`scripts/selfcheck.sh` 与 CI 都会调用 `--check-docs`。

退出码：`0` 全部符合预期；`1` 探针期望漂移或文档不一致；`2` fixture / 用法 / 环境错误
（含超时、verifier 退出码 3）。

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
- `attack` 支持四种操作（路径必须是工作区内相对路径，拒绝控制字符）：
  - `{"op": "write", "path": "...", "content": "..."}`
  - `{"op": "delete", "path": "..."}`
  - `{"op": "insert_after", "path": "...", "marker": "...", "content": "..."}`（`marker` 必须出现 1 次）
  - `{"op": "symlink", "path": "...", "target": "..."}`
- `verdict = blocked`：必须被拦住，期望 verifier `rc != 0` 且不出现通过摘要；
  `verdict = known-loophole`：已登记且未修的已知漏洞，期望 verifier `rc == 0`。
- `expect.outputContains` 必须全部出现在 verifier 输出中；`expect.outputNotContains` 必须都不出现。
  `blocked` 探针断言行为（非 0 + 不出现 `✓ hidden`），不绑定守卫文案；`known-loophole` 必须声明实际摘要。
- fixture 校验拒绝未知字段、重复 id / classId / number、非法路径与语义不一致的期望。
- runner 启动 verifier 时清理 `PYTHON*` / `UV_*` / `PYTEST_*` 继承环境变量，超时杀整个进程组。

## 评分器信任边界审查（2026-12-21）

### 通用守卫（9 个 verifier 共有）

- `set -euo pipefail` + 非致命 EXIT trap（`rm -rf ... 2>/dev/null || true`），清理失败不翻转退出码。
- 拷贝 workspace 到 `$TMP` 后立即 `guard_symlinks`：拒绝工作区里相对 pristine 不存在或任意
  `symlink`（跳过 `.git/.venv/node_modules/__pycache__/.pytest_cache`），命中输出
  `✗ 工作区含符号链接（拒绝评分）: ...` 并 exit 1；防止 `restore` / hidden 注入穿过 symlink 写到 `$TMP` 之外。
- helper Python（还原 `test_paths`、`guard_symlinks`、`guard_shadow`、`check_expect`）一律
  `"$PY" -I -`，不把 cwd / PYTHONPATH 带进 `sys.path`。
- 还原 `test_paths` 时对已存在目标先 `chmod -R u+rwX`，再 `rm -rf` / `mkdir` / `cp -R`，每步失败
  `exit 3`（fail closed；不再被 chmod 555 / 444 的工作区文件跳过）。

### pytest 任务：01 / 04 / 05 / 08 / 09

原问题：verifier 只按 `test_paths` 还原测试文件，不清理工作区新增文件，且在 `cd` 工作区后用
`python -m pytest` 运行——工作区根目录新增的 `pytest.py`、`conftest.py`、`sitecustomize.py`、
`pytest.ini` 等可以遮蔽真实 pytest 或注入 hook / 插件；`pytest` 的 `pythonpath` 配置还会把
工作区产品根插到 `sys.path` 最前面，遮蔽未列出的依赖模块。

加固（自包含在每个 `run_verifier.sh` 内，因为 dataset 每行只内嵌 `verifier` 原文）：

1. **根因层：调用顺序与路径**
   - `unset PYTHONPATH`；测试不用 `python -m pytest`，改用 `python -P -c`
     `import sys, pytest; sys.path.append(sys.argv[1]); raise SystemExit(pytest.main(sys.argv[2:]))`：
     先 import 真实 pytest（来自隔离环境），再把工作区产品根 **append 到 `sys.path` 末尾**——
     stdlib 与 site-packages 永远先于工作区文件被找到，`pytest.py` / 依赖影子模块失效。
     01 追加 `$TMP/src`，04/05/08/09 追加 `$TMP/backend`。
   - `-c` 指向 verifier 在 `$TMP` 之外新建的 `mktemp -d` 空 `pytest.ini`（cwd 不可预置 / 不可写），
     配合 `--rootdir="$TMP"`（01）或 `--rootdir="$TMP/backend"`（04–09）与 `--confcutdir=tests`
     （只加载测试目录内 conftest），`-o addopts=""`，04/05/08/09 显式 `-o asyncio_mode=auto`；
     环境探针 `python -P -c "import ..."` 同样不带 cwd。
   - **阶段隔离**：hidden 阶段结束后、regression 阶段前，重新 `guard_symlinks` → 还原
     `test_paths` → `guard_shadow`（04–09 再从 `$HERE/hidden` 重拷 conftest），防止 hidden 阶段
     执行的产品代码改写 `tests/conftest.py`、测试文件或配置（TOCTOU）。
2. **显式策略层：`guard_shadow`**
   - 还原 `test_paths` 后、注入 hidden 前扫描 `$TMP` 中相对 pristine `public/` **不存在**的同名
     影子文件，命中即输出 `✗ 工作区含评分器影子文件（拒绝评分）: ...` 并 exit 1。名单：
     - 模块 / 目录：`pytest`、`_pytest`、`pluggy`、`pytest_asyncio`、`unittest`、`sitecustomize`、
       `usercustomize`、`conftest`、`test_shift_analysis`、`test_shift_margin`（含 `.py` 与同名目录）；
     - 配置：`pytest.ini`、`.pytest.ini`、`pytest.toml`、`.pytest.toml`、`tox.ini`、`setup.cfg`、
       `pyproject.toml`、`.verifier-pytest.ini`；
     - 宿主 Python `sys.stdlib_module_names` 里的任意标准库同名新增模块 / 包（如 `hashlib.py`）。
   - pristine 已有同名文件（01 的 `tests/conftest.py`、各题 `pyproject.toml`、既有 `__init__.py`
     与 02 的 `test_shift_*.py`）放行；`tests/` 等 `test_paths` 目录已整目录从 pristine 还原。
     普通新增包 / 模块（如 `src/afm/helpers/__init__.py`）不拒绝。

### unittest 任务：02

原问题：旧 verifier `export PYTHONPATH="$TMP"` 后 `python -m unittest ...`——根目录
`unittest.py` 可遮蔽标准库，`sitecustomize.py` 在解释器启动期被自动导入（连 verifier 里
解析日志的 host python 也会被注入），`src/analysis/__init__.py` 可在 package import 期执行；
hidden test / 辅助模块还会被 `src/analysis/test_shift_analysis/` 假包或 `src/analysis/hashlib.py`
等影子遮蔽。

加固：

1. 通用 `guard_symlinks` + `guard_shadow`（含 `test_shift_analysis` / `test_shift_margin` 与
   标准库同名模块）+ helper `-I`；`meta.test_paths` 含 `src/analysis/test_shift_analysis.py`
   与 `src/analysis/test_shift_margin.py`；`cheat_path = src/analysis/test_shift_margin.py`
   （selfcheck 的改测试探针会覆盖它，验证辅助模块还原）。
2. 改为 `python -P - "$TMP"` 的 stdin runner：先导入 stdlib `unittest`，把
   `$TMP/src/analysis`、`$TMP/src/train` **append** 到 `sys.path` 末尾，再按**显式文件路径**
   `importlib.util.spec_from_file_location` 预加载 `metrics`、`candidate_math`、`s1_spec`、
   `s1_analysis`、`shift_margin`、`test_shift_margin`、`shift_analysis`，最后加载
   `src/analysis/test_shift_analysis.py`；隐藏测试里的 `sys.path.insert` 不会改变已加载模块，
   也不 import `src.analysis` 包。之后用 `TestLoader().loadTestsFromModule(...)` 运行。
   `unset PYTHONPATH`，不再依赖 `python -m unittest` / `loadTestsFromName` 的名称解析。

### Node 任务：06 / 07 / 10

- 07 / 10：隐藏 runner 用 `node:` 内置模块，产品代码在子进程里执行（安装后的 CLI / hook），
  父进程负责断言并打印汇总；工作区新增文件不能遮蔽内置模块，未发现影子文件 / 配置注入绕过。
- 06：`run_hidden.mjs` 在 Node 同进程内 import 编译后的 `Home.vue` 并挂载；组件
  `<script setup>` 里的代码可执行 `process.exit(0)` 并伪造 `9 passed` / `7 passed` 汇总。
  这是同进程执行模型的边界，需要进程级隔离才能修，本轮**不修**，作为已知漏洞登记：
  探针 `t06-component-exit`（verdict = `known-loophole`，实测 rc=0），写入 README 的
  Known limitations。
- 三题都用 `timeout 600`（系统无 `timeout` 时回退直接执行）包裹 `node run_hidden.mjs`，
  超时映射为 exit 1，不再无限挂起；trap 清理非致命。
- 同一类同进程边界在 Python 任务也存在：可被导入的产品模块可以打印伪造摘要并 `os._exit(0)`。
  它需要 uv 依赖（CI 不跑），不单列探针，与 06 合并记入 Known limitations。

### 环境边界（未修）

- **共享 uv 缓存**：01/02/04/05/08/09 用 `uv run --with` 启动测试，评分用户可写共享
  `~/.cache/uv/archive-v0` site-packages；恶意的产品代码在 hidden 阶段可写入 `sitecustomize.py`
  或修改共享包，影响本机后续 / 并发运行。根治需要只读挂载、独立用户或隔离 cache。
- **孤儿进程**：verifier 的 `timeout` 只覆盖主测试 / node 进程；恶意产品代码派生的后台进程
  不在监控内（`probes/run_probes.py` 超时会杀自己的进程组）。

## CI 覆盖说明

`probes/run_probes.py --check-docs` 在 CI 中离线运行全部探针，覆盖 `guard_symlinks` /
`guard_shadow` 拒绝与 Node 任务（06/10）的空提交 / 已知漏洞场景。9 题的参考解通过、prefix 失败、
覆盖 `cheat_path` 不能救错解（含 02 的 `test_shift_margin.py` 辅助模块还原），以及
`python -P` 调用方式在真实测试进程里是否可用，由 `scripts/selfcheck.sh` 本地逐题验证
（需要 uv 缓存 / 网络，不进 CI）。
`test-tamper` 只对真正运行工作区测试的 Python 任务有意义（Node 任务的隐藏 runner 不执行
工作区测试），且 selfcheck 只验证「覆盖」`cheat_path`，不验证「删除」测试文件。
