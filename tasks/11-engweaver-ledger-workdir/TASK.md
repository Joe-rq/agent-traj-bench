# 修复 ledger 探针的任务工作目录解析

## 背景

`src/pi-opus/harness.py` 的 `log_ledger` 会在任务收尾时检查 `review/constraints.md` 是否存在。目前它始终在 `session.workdir` 下执行相对路径探针。

但 `session.instruction` 可能用 `working in \`<绝对路径>\`` 指定真正的任务目录，而 `session.workdir` 只是它的父目录。此时探针会查错位置，把已经存在的台账误报为 `absent`。

## 要求

1. 在 `src/pi-opus/harness.py` 中提供 `ledger_probe(session)`，返回要交给 `session.exec` 的 shell 命令，并让 `log_ledger` 使用它。
2. 当 instruction 包含 `working in \`<绝对路径>\`` 时，探测该目录下的 `review/constraints.md`，而不是 `session.workdir` 下的同名路径。
3. instruction 未以上述格式给出绝对路径，或 session 没有 `instruction` 属性时，保持原有 `LEDGER_PROBE` 行为，由 `session.exec` 在 `session.workdir` 下解析相对路径。
4. 指定了任务目录时只检查该目录：台账仅存在于 `session.workdir` 时不得报 `present`。
5. 保持只读探测语义：使用 `test -f`，不读取台账正文；既有 `present` / `absent` / `unknown` 返回和日志行为不变。
6. 其余现有行为保持兼容，包括无台账、空台账、路径是目录、取消、超时和异常处理。
7. 不修改 `src/pi-opus/tests/`；产品代码改动应限于 `src/pi-opus/harness.py`。

## 验证

```bash
uv run --no-project --python 3.12 --with websockets==15.0.1 \
  python -I -B src/pi-opus/tests/test_harness_forwarder.py
```

需要 Python 3.12、Bash 与 `websockets==15.0.1`；测试使用本地回环地址，不需要 Node、Pi、真实模型端点或赛题文件。
