# 修复技能保存时输入定义兼容性导致的 500

仓库就是当前目录。agent-flow-lite 是一个前后端分离的 AI 智能体编排平台：技能以 `SKILL.md`（Markdown + YAML frontmatter）保存，前端技能编辑器把用户填写的输入变量写成 frontmatter 里的 `inputs` 列表，再通过 `POST /api/v1/skills` 提交完整内容。

## 现象

从技能页保存一个带输入变量的技能时，接口返回 500，技能没有创建成功。提交的 `SKILL.md` 内容类似：

```markdown
---
name: doc-review
description: 审阅文档并给出修改建议
inputs:
  - name: text
    required: true
  - name: focus
    description: 本次审阅的关注点
---

请审阅下面的内容：{{text}}

关注点：{{focus}}
```

这两个输入项在前端都是合法的：`label` 是可选展示字段，`type` 可能由旧版表单写成 `string`。如果给每个输入都补上 `label`，并且 `type` 只用 `text` 或 `textarea`，同样的技能就能保存成功。

## 验收标准

1. `inputs` 项缺少 `label` 时保存成功，保存后的输入定义以 `name` 作为 `label`。
2. `type` 不是 `text` / `textarea`（例如 `string`）时保存成功，保存后的输入定义使用 `text`。
3. 已显式给出合法 `label` 与 `type` 的输入定义保持不变。
4. 正文引用了未声明的输入变量时，仍按原有行为拒绝保存，不得静默成功。
5. 仓库现有测试不得回归。

## 交付

直接修改仓库代码，不要修改测试文件。改完说明你改了哪一处、为什么这样改，以及你用什么命令验证。
