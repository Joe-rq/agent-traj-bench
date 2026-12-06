# 修复工作流条件兼容性：contains 表达式与历史条件边

仓库就是当前目录。agent-flow-lite 是一个前后端分离的 AI 智能体编排平台，工作流里的条件节点用表达式决定走 true 还是 false 分支。

## 现象

- 老工作流的条件表达式写成 `{{start.output}} contains "风险"`（即 `A contains B`）。升级后运行到条件节点就报错/中断，条件不生效；改写成 `"风险" in {{start.output}}` 才正常。
- 历史条件节点的出边没有 `sourceHandle`（早期版本保存或手工导入的数据）。这类工作流即使条件为 true，下游节点也不会执行；带显式 `true` / `false` handle 的边正常。

## 验收标准

1. `A contains B` 按「A 包含 B」求值：包含时走 true 分支，不包含时走 false 分支，求值过程不得抛异常中断工作流。
2. `contains` 关键字大小写不敏感；字符串字面量里的 `contains` 不得被误当成操作符（例如 `{{start.output}} contains "contains"` 仍应正确比较）。
3. 条件节点的出边缺少 `sourceHandle` 时，仍按表达式结果流向目标节点；显式 `true` / `false` 边仍然只执行对应分支。
4. 既有的 `in` 表达式、带连字符的 UUID 节点 ID 与显式分支行为不回归。
5. 不修改测试文件；不联网、不新增依赖。

## 交付

直接修改仓库代码，不要修改测试文件。改完说明你改了哪一处、为什么这样改，以及你用什么命令验证。
