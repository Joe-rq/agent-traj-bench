# 修复工作流 Skill 节点加载不到已保存技能

仓库就是当前目录。agent-flow-lite 是一个前后端分离的 AI 智能体编排平台：技能以 `SKILL.md`（Markdown + YAML frontmatter）保存，可以在工作流里作为 Skill 节点，或作为 LLM 节点引用的技能来执行。

## 现象

在技能页保存一个技能（接口返回成功，技能列表和详情都能打开），再建一条 `Start -> Skill -> End` 的工作流，Skill 节点选这个技能并运行。工作流接口返回 200，但节点日志是：

```
执行节点: start
节点完成: 1
执行节点: skill
错误: Failed to load skill 'risk-analyzer': Skill 'risk-analyzer' not found
执行节点: end
工作流执行完成
状态: complete
```

同一个技能在技能列表里可见，但在工作流里按名称加载不到；LLM 节点按名称引用技能时也会提前报同样的错。

## 验收标准

1. 通过技能系统保存的技能，工作流 Skill 节点按名称引用时必须能加载并执行，日志中不得出现 `Skill '<name>' not found`。
2. 工作流 LLM 节点按名称引用同一技能时也必须能加载（执行事件中出现 `skill_loaded`），不得因加载失败提前终止。
3. 真正不存在的技能仍必须报错（节点产生 `node_error`），不得静默成功。
4. 不引用技能的 LLM 节点仍正常生成；未配置技能名的 Skill 节点仍须报错（错误信息包含 `Skill not selected`）。
5. 仓库现有测试不得回归。

## 交付

直接修改仓库代码，不要修改测试文件。改完说明你改了哪一处、为什么这样改，以及你用什么命令验证。
