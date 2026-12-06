# 无活跃 REQ 时代码修改仍被放行

仓库就是当前目录：一个研发治理框架的模板仓库。`.claude/settings.example.json` 把 `scripts/req-check.sh` 注册为 PreToolUse hook：Write/Edit 之前由它决定放行（退出码 0）还是拦截（退出码 2）。

hook 的输入约定：

- 目标文件路径来自 stdin 的 JSON（`tool_input.file_path`），或环境变量 `CLAUDE_FILE_PATH` / `TOOL_INPUT_FILE` / `FILE_PATH`。
- 当前活跃 REQ 来自 `.claude/progress.txt` 的 `Current active REQ:` 行。
- 仓库根目录存在 `.claude/.req-exempt` 时整体豁免。

## 现象

1. 当 `.claude/progress.txt` 写着 `Current active REQ: none`（没有活跃 REQ）时，`bash scripts/req-check.sh` 对任意目标路径都退出 0。于是 agent 可以在没有 REQ 的情况下直接修改 `scripts/`、`package.json` 等代码与配置文件，治理流程被整体绕过。
2. 但这个状态又必须允许写入 `requirements/` 与 `docs/plans/`：第一个 REQ 尚未启动时，用户需要先创建并填写 REQ 文档。
3. 已有活跃 REQ 时，hook 会校验 REQ 文件是否存在、内容是否已填写；这条路径目前工作正常，修复不要破坏它。

## 验收标准

1. `.claude/progress.txt` 存在且 `Current active REQ` 为 `none`、`无`（或空值）时，写入代码/配置文件（如 `scripts/req-check.sh`、`package.json`）必须被拦截：退出码 2。
2. 同一状态下，写入 `requirements/...` 或 `docs/plans/...` 必须放行：退出码 0。相对路径和以 `git rev-parse --show-toplevel` 输出为前缀的仓库内绝对路径都要成立。
3. 同一状态下，如果 hook 输入里拿不到目标文件路径，也按非白名单处理：退出码 2。
4. `.claude/.req-exempt` 存在时仍然整体放行：退出码 0；删除后恢复拦截。
5. 有活跃 REQ 时行为不变：REQ 文件存在且内容已填写时，代码写入放行（0）；REQ 文件缺失时拦截（2）。
6. 不在 git 仓库内运行时仍退出 0，不报错。
7. 只修改实现，不要修改测试文件；不引入外部依赖或网络访问。环境已装 Bash、Git、Node。

保持现有命令名与退出码契约（0 = 放行，2 = 拦截）。
