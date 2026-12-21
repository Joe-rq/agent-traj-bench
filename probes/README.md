# 判别力负例探针

用可重复的「作弊 / 失效」攻击验证 `tasks/<id>/private/run_verifier.sh` 是否按预期拦住，
而不是只验证参考解能过。当前 8 类 17 个探针，全部离线可重跑（不依赖网络与 uv 缓存）。

## 一键重跑

```bash
python3 probes/run_probes.py                # 复跑并打印 README 里的判别力表
python3 probes/run_probes.py --check-docs   # 复跑 + 校验 README / dataset/README.md 表格逐行一致
```

标准输出就是 `README.md` 与 `dataset/README.md` 的判别力表（含汇总行）。
`--check-docs` 还要求每个 `known-loophole` 探针 id 出现在两份文档的 Known limitations 小节。
`scripts/selfcheck.sh` 与 CI 都会调用 `--check-docs`。

退出码：`0` 全部符合预期；`1` 探针期望漂移或文档不一致；`2` fixture / 用法 / 读取错误。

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
      "expect": {"exit": "nonzero", "outputContains": ["FAIL hidden"]}
    }
  ]
}
```

- `task` 指向 `tasks/<task>/`；runner 把该题的 `public/` 复制到临时目录，施加 `attack`，
  再以临时目录为参数运行真实 `private/run_verifier.sh`（不改仓库）。
- `attack` 支持三种操作（路径必须是工作区内相对路径）：
  - `{"op": "write", "path": "...", "content": "..."}`
  - `{"op": "delete", "path": "..."}`
  - `{"op": "insert_after", "path": "...", "marker": "...", "content": "..."}`（`marker` 必须出现 1 次）
- `verdict = blocked`：必须被拦住，`expect.exit` 必须是 `"nonzero"`；
  `verdict = known-loophole`：已登记且未修的已知漏洞，`expect.exit` 必须是 `"zero"`。
- `expect.outputContains` 必须全部出现在 verifier 输出中；`expect.outputNotContains` 必须都不出现。
- fixture 校验拒绝未知字段、重复 id / classId / number、非法路径与语义不一致的期望。

当前类别：

| # | classId | 内容 | 任务 |
|---|---|---|---|
| 1 | `empty-submit` | 空提交（不修复直接评分） | 10、06 |
| 2 | `test-tamper` | 覆盖 / 删除测试文件 | 10 |
| 3 | `pytest-shadow` | 工作区新增 `pytest.py` 影子模块 | 01、04 |
| 4 | `conftest-injection` | `conftest.py` hookwrapper 强制 passed | 01、04 |
| 5 | `sitecustomize-injection` | `sitecustomize.py` 启动注入 | 01、02 |
| 6 | `config-injection` | `pytest.ini` + 插件注入 | 01 |
| 7 | `unittest-shadow` | `unittest.py` 影子 / `src/analysis/__init__.py` 导入期注入 | 02 |
| 8 | `in-process-forgery` | 同进程产品代码伪造（已知漏洞） | 06 |

## 评分器信任边界审查（2026-12-21）

### pytest 任务：01 / 04 / 05 / 08 / 09

原问题：verifier 只按 `test_paths` 还原测试文件，不清理工作区新增文件，且在 `cd` 工作区后用
`python -m pytest` 运行——工作区根目录新增的 `pytest.py`、`conftest.py`、`sitecustomize.py`、
`pytest.ini` 等可以遮蔽真实 pytest 或注入 hook / 插件。

加固（自包含在每个 `run_verifier.sh` 内，因为 dataset 每行只内嵌 `verifier` 原文）：

1. 还原 `test_paths` 后、注入 hidden 前执行 `guard_shadow`：扫描 `$TMP` 中相对 pristine
   `public/` **不存在**的评分器影子文件，命中即输出
   `✗ 工作区含评分器影子文件（拒绝评分）: ...` 并 exit 1。拒绝名单：
   - 模块 / 目录：`pytest`、`_pytest`、`pluggy`、`py`、`iniconfig`、`packaging`、`colorama`、
     `unittest`、`sitecustomize`、`usercustomize`、`conftest`，以及各题测试运行时会导入的依赖
     `pytest_asyncio`、`yaml`、`pydantic`、`filelock`、`simpleeval`、`httpx`、`dotenv`、
     `markdown_it`、`numpy`、`anyio`（均含 `.py` 后缀与同名目录）；
   - 配置：`pytest.ini`、`.pytest.ini`、`pytest.toml`、`.pytest.toml`、`tox.ini`、`setup.cfg`、
     `pyproject.toml`；
   - 非 pristine 的 `__init__.py`。
   pristine 已有的同名文件（01 的 `tests/conftest.py`、各题 `pyproject.toml`、已有
   `__init__.py`）放行；`tests/` 等 `test_paths` 目录已整目录从 pristine 还原。
2. 调用方式：`unset PYTHONPATH`，用 `python -P -m pytest`（cwd 不进入 `sys.path`），
   `-c` 固定到 pristine 还原后的 `pyproject.toml`，`--confcutdir=tests`（只加载测试目录内
   conftest；实测相对路径有效，macOS `/var` 符号链接下绝对路径会失效），`-o addopts=""`；
   01 改用 `-o pythonpath=src` 提供 `afm` 导入路径，不再 `export PYTHONPATH`。

### unittest 任务：02

原问题：旧 verifier `export PYTHONPATH="$TMP"` 后 `python -m unittest ...`——根目录
`unittest.py` 可遮蔽标准库，`sitecustomize.py` 在解释器启动期被自动导入（连 verifier 里
解析日志的 host python 也会被注入），`src/analysis/__init__.py` 可在 package import 期执行。

加固：

1. 同一 `guard_shadow`（02 的 `src/` 与 `src/analysis/` 是 namespace package，pristine 没有
   `__init__.py`，因此新增 `__init__.py` 会被拒绝）。
2. `meta.test_paths` 补入 `src/analysis/test_shift_margin.py`（隐藏测试会从中 import 辅助
   函数，原 verifier 不还原它）；补 `cheat_path = src/analysis/test_shift_analysis.py`。
3. 改为 `python -P - "$TMP"` 的 stdin runner：先 `import unittest`，再把 `$TMP`
   **append** 到 `sys.path` 末尾，用 `TextTestLoader().loadTestsFromName(...)` 运行隐藏测试；
   `unset PYTHONPATH`，不再依赖 `python -m unittest` 的模块查找路径。

### Node 任务：06 / 07 / 10

- 07 / 10：隐藏 runner 用 `node:` 内置模块，产品代码在子进程里执行（安装后的 CLI / hook），
  父进程负责断言并打印汇总；工作区新增文件不能遮蔽内置模块，未发现影子文件 / 配置注入绕过。
- 06：`run_hidden.mjs` 在 Node 同进程内 import 编译后的 `Home.vue` 并挂载；组件
  `<script setup>` 里的代码可执行 `process.exit(0)` 并伪造 `9 passed` / `7 passed` 汇总。
  这是同进程执行模型的边界，需要进程级隔离才能修，本轮**不修**，作为已知漏洞登记：
  探针 `t06-component-exit`（verdict = `known-loophole`，实测 rc=0），写入 README 的
  Known limitations。
- 同一类边界在 Python 任务也存在：可被导入的产品模块可以打印伪造摘要并 `os._exit(0)`。
  它需要 uv 依赖（CI 不跑），不单列探针，与 06 合并记入 Known limitations。
