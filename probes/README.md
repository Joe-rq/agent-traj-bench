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
      "expect": {"outputContains": ["FAIL hidden"], "outputNotContains": ["✓ hidden"]}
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
- `verdict = blocked`：必须被拦住，期望 verifier `rc != 0` 且不出现通过摘要；
  `verdict = known-loophole`：已登记且未修的已知漏洞，期望 verifier `rc == 0`。
- `expect.outputContains` 必须全部出现在 verifier 输出中；`expect.outputNotContains` 必须都不出现。
  `blocked` 探针断言行为（非 0 + 不出现 `✓ hidden`），不绑定守卫文案；`known-loophole` 必须声明实际摘要。
- fixture 校验拒绝未知字段、重复 id / classId / number、非法路径与语义不一致的期望。

## 评分器信任边界审查（2026-12-21）

### pytest 任务：01 / 04 / 05 / 08 / 09

原问题：verifier 只按 `test_paths` 还原测试文件，不清理工作区新增文件，且在 `cd` 工作区后用
`python -m pytest` 运行——工作区根目录新增的 `pytest.py`、`conftest.py`、`sitecustomize.py`、
`pytest.ini` 等可以遮蔽真实 pytest 或注入 hook / 插件；`pytest` 的 `pythonpath` 配置还会把
工作区产品根插到 `sys.path` 最前面，遮蔽未列出的依赖模块。

加固（自包含在每个 `run_verifier.sh` 内，因为 dataset 每行只内嵌 `verifier` 原文）：

1. **根因层：调用顺序与路径**
   - `unset PYTHONPATH`；helper Python（还原 `test_paths`、`guard_shadow`、`check_expect`）一律
     `"$PY" -I -`，不把 cwd 放进 `sys.path`。
   - 不用 `python -m pytest`，改用 `python -P -c`
     `import sys, pytest; sys.path.append(sys.argv[1]); raise SystemExit(pytest.main(sys.argv[2:]))`：
     先 import 真实 pytest（来自隔离环境），再把工作区产品根 **append 到 `sys.path` 末尾**——
     stdlib 与 site-packages 永远先于工作区文件被找到，`pytest.py` / 未列出的依赖影子模块失效。
     01 追加 `$TMP/src`，04/05/08/09 追加 `$TMP/backend`。
   - `-c` 固定到 verifier 在 `$TMP` 内新建的空配置文件（`.verifier-pytest.ini`，rootdir 即其目录），
     不读工作区的 `pytest.ini` / `pyproject.toml`；`--confcutdir=tests` 只加载测试目录内 conftest
     （相对路径；macOS `/var` 符号链接下绝对路径会失效），`-o addopts=""`，04/05/08/09 显式
     `-o asyncio_mode=auto`。环境探针 `python -P -c "import ..."` 同样不带 cwd。
2. **显式策略层：`guard_shadow`**
   - 还原 `test_paths` 后、注入 hidden 前扫描 `$TMP` 中相对 pristine `public/` **不存在**的同名
     影子文件，命中即输出 `✗ 工作区含评分器影子文件（拒绝评分）: ...` 并 exit 1。名单保持精简：
     模块 / 目录 `pytest`、`_pytest`、`pluggy`、`unittest`、`sitecustomize`、`usercustomize`、
     `conftest`（含 `.py` 与同名目录）；配置 `pytest.ini`、`.pytest.ini`、`pytest.toml`、
     `.pytest.toml`、`tox.ini`、`setup.cfg`、`pyproject.toml`。
   - pristine 已有同名文件（01 的 `tests/conftest.py`、各题 `pyproject.toml`、既有 `__init__.py`）放行；
     `tests/` 等 `test_paths` 目录已整目录从 pristine 还原。不再拒绝新增 `__init__.py` 或普通新模块
     （合法的新包不会被误杀，真正防依赖遮蔽的是上面的 append-at-end）。

### unittest 任务：02

原问题：旧 verifier `export PYTHONPATH="$TMP"` 后 `python -m unittest ...`——根目录
`unittest.py` 可遮蔽标准库，`sitecustomize.py` 在解释器启动期被自动导入（连 verifier 里
解析日志的 host python 也会被注入），`src/analysis/__init__.py` 可在 package import 期执行。

加固：

1. 同一精简 `guard_shadow`；helper Python `-I`。
2. `meta.test_paths` 补入 `src/analysis/test_shift_margin.py`（隐藏测试会从中 import 辅助
   函数，原 verifier 不还原它）；补 `cheat_path = src/analysis/test_shift_analysis.py`。
3. 改为 `python -P - "$TMP"` 的 stdin runner：先 `import unittest`，把 `$TMP/src/analysis`
   **append** 到 `sys.path` 末尾，按顶层模块名 `test_shift_analysis` 加载隐藏测试；不 import
   `src.analysis` 包，因此新增 `src/__init__.py` / `src/analysis/__init__.py` 不会执行。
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

## CI 覆盖说明

`probes/run_probes.py --check-docs` 在 CI 中离线运行全部探针，覆盖 `guard_shadow` 拒绝与
Node 任务（06/10）的空提交 / 已知漏洞场景。9 题的参考解通过、prefix 失败、改测试不能救错解
（含 02 的 `test_shift_margin.py` 还原），以及 `python -P` 调用方式在真实测试进程里是否可用，
由 `scripts/selfcheck.sh` 本地逐题验证（需要 uv 缓存 / 网络，不进 CI）。
`test-tamper` 只对真正运行工作区测试的 Python 任务有意义（Node 任务的隐藏 runner 不执行
工作区测试），因此不放在离线探针里，由 selfcheck 的 `cheat_path` 探针覆盖。
