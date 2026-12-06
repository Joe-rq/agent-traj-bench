# 迁移安装后 CLI 与 hook 不可用

仓库就是当前目录。这是一个零外部依赖的研发治理框架：安装器把治理模块复制到目标 git 仓库，并可选择启用会话启动与编辑前检查两个 hook。

## 现象

1. 在一个全新的 git 仓库里用默认选项执行安装，安装器显示成功；随后运行安装出的需求状态命令 `node scripts/req-cli.mjs status`，进程直接报 `ERR_MODULE_NOT_FOUND`，看不到任何需求状态。
2. 带 hook 安装后，目标项目的会话启动入口 `node scripts/session-start.js` 同样报 `ERR_MODULE_NOT_FOUND`，会话开始时看不到治理状态与进度。
3. 安装完成后把模板源目录移走，目标项目里的上述命令仍然报同样的模块找不到：安装成功不等于可用。
4. 编辑前检查 `node scripts/req-check.js` 在无活跃需求且无豁免时应拦截（退出码 2），目标仓库根目录存在 `.claude/.req-exempt` 时应放行（退出码 0）；修复不要破坏这个契约。

## 验收标准

1. 默认安装（不启用 hook）成功；安装出的 `node scripts/req-cli.mjs status` 退出码 0，输出当前无活跃需求的状态，且 stdout/stderr 不含 `ERR_MODULE_NOT_FOUND`。
2. 带 hook 安装成功；`node scripts/session-start.js` 退出码 0，输出启动信息与当前进度，且不含 `ERR_MODULE_NOT_FOUND`。
3. `node scripts/req-check.js` 在无活跃需求、无豁免时退出码 2；目标仓库根目录存在 `.claude/.req-exempt` 时退出码 0；删除豁免后恢复为 2。
4. 自包含：安装完成后模板源目录可被移动或删除，目标项目的上述命令仍按 1–3 工作。
5. 不回归：目标项目中已存在的同名安装文件不被覆盖（`.claude/progress.txt` 与安装报告按既有逻辑生成）；在非 git 目录安装仍被明确拒绝且不写治理文件；保持现有命令名与退出码契约（0 = 成功/放行，2 = 拦截）。
6. 只修改实现，不要修改测试文件；不引入外部依赖或网络访问；Node 20.19+（20.x）或 22.7+。
