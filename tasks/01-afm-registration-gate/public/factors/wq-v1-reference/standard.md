# 标准样本 · WQ V1 认可因子档案

> **2026-09-05 用户修订**：系统每日自主挖掘、验证和维护档案，交付 WQ 待确认清单；用户到平台查看并明确确认后才计成果。本次放行对象是实现前的验收标准，不代表日常执行器已经可用。用户在对话中的明确纠正作为定标输入，无须亲改文件。

> 2026-09-04。**这一步只定“怎样才算”，不产出因子。**
> V1 固定 `USA / TOP3000 / Delay-1`，以经完整 WQ 真实验证、Check、审计与人工确认的
> `ready_to_submit` 为主成功指标；`ACTIVE` 只作人工 Submit 后的下游指标。
> 「我亲手改的那一处」**AI 不许代填**。

## 一、正——先立一个样本

### 第一眼层：先看哪一层

用户第一眼必须看到档案顶端的**判定卡**，不用翻指标表就能回答五件事：

1. 这是哪个稳定记录（`record_id`）；
2. 是否严格属于 `USA / TOP3000 / Delay-1`；
3. 四类结果中是哪一类；
4. 是否计入 `ready_to_submit` 主成功指标；
5. 证据链是否完整、下一轮决策因此发生了什么变化。

四类结果使用一个互斥字段 `outcome_class`：

尚待用户确认的合格候选用 `outcome_class: pending` 表示临时状态，不是第五类最终结果。它的 `counts_as_success`、`ready_to_submit`、`active` 均为 false，`human_confirmation: not_confirmed`，`decision_effect: await_platform_confirmation`；真实 simulation、Check、相关性与审计仍须通过。研究分母保留该次验证，同时单列待确认数量，不能把等待时间当作无价值失败。

认可记录额外必填 `confirmation_ref`、`confirmed_alpha_id` 和 `confirmed_evidence_ref`，后两者必须与本条 Alpha ID 和原始观测引用一致。确认引用在真实实现中必须能还原确认人、时间与明确反馈；字面检查不验证其真实性。ACTIVE 是下游历史状态，不构成新的认可次数；旧认可失效后保留历史事件，当前可提交清单须重新审计。

| 值 | 判定 | 是否计成功 | 是否进入研究分母 |
|---|---|---:|---:|
| `recognized_factor` | WQ 真实 simulation、完整 Check、相关性门、审计和人工确认全部通过，成为 `ready_to_submit` | 是 | 是 |
| `effective_negative` | 结果可信且没有成为认可因子，但明确证伪假设、封死重复路径或改变下一轮选择/预算 | 否 | 是 |
| `no_value` | 结果可追溯，但既没有成为认可因子，也没有形成可执行的决策变化 | 否 | 是 |
| `operational_error` | 请求、恢复、认证、限流、解析、持久化等运行问题；不能解释为市场证据 | 否 | 否 |

只有 `recognized_factor` 可以通过 `check.sh --release` 进入 `factors/`。另外三类可以通过普通结构检查，
但必须留在运行台账或研究记录，不能伪装成认可因子档案。

### 参照物：照着什么做

| 给什么 | 具体是哪一份 | 只照哪一层 |
|---|---|---|
| 本系统已确认边界 | `.42cog/intent.md`、`vault/truth/wq-v1-boundary.md` | scope、主成功口径、三层验证、人手边界 |
| 自有历史正反例 | `../alpha-mining/runs/standard.md` | 人工确认、WQ 来源与状态证据；不继承其 ACTIVE 主口径 |
| 台账审计 | `docs/experiments/exp001-alpha-mining-ledger-audit/readme.md` | 四类结果和决策影响必须强类型化 |
| 机制取舍卡 | `docs/research/001_alpha-mining-mechanism-reuse/decision.md` | 控制面不变量；不继承旧预算、gate、黑名单和排序权重 |
| 同一对象的上一版 | **尚无；首份真实档案产出后由维护者补入** | 只比较同一 schema、同一 scope 下的档案 |

### 硬约束：六条可判定标准

1. **scope 唯一**：`region: USA`、`universe: TOP3000`、`delay: 1` 必须同时出现且各出现一次；任何变更都产生新计划与新授权。
2. **成功边界唯一**：`primary_metric: ready_to_submit`；只有 `outcome_class: recognized_factor` 才允许 `counts_as_success: true` 与 `ready_to_submit: true`。`active` 必须单列，不能反向替代主指标。`candidate_source: replay` 的记录是管道验证证据，`counts_as_success` 恒为 false，发布门恒拒——回放不计为新挖出的因子（2026-09-05 维护者口头拍板）。
3. **四类互斥**：每个已落账结果恰好属于 `recognized_factor / effective_negative / no_value / operational_error` 之一；不得继续用 `candidate / rejected / submitted` 代替研究价值分类。
4. **认可证据闭合**：认可因子必须同时具备 WQ 来源、稳定 Alpha ID、不可变 plan/grant/attempt、原始观测引用、完成的 simulation、通过的 Check/相关性/审计和人工确认；本地估计或 proxy 不得冒充其中任何一项。
5. **预算与学习可核对**：每个 attempt 只对应一个结果；`effective_negative` 必须写出可执行的 `decision_effect`，`no_value` 必须明确为 `none`，`operational_error` 必须从研究分母排除并给出运行证据。
6. **可复现且不泄密**：档案使用 `wq-factor-dossier/v1`，记录稳定 ID、证据时间和状态历史；表达式、凭据、私有 WQ 返回是否可入仓必须按仓库可见性逐项确认，绝不写入口令、Cookie 或访问令牌。

### 档案骨架 v1.a

首份档案先使用**扁平、可检查的 YAML 判定卡 + Markdown 证据正文**。YAML 必须位于文件首部：

```yaml
---
schema_version: wq-factor-dossier/v1
record_id: wqv1-<stable-id>
outcome_class: recognized_factor
counts_as_success: true
primary_metric: ready_to_submit
region: USA
universe: TOP3000
delay: 1
ready_to_submit: true
active: false
human_confirmation: confirmed
evidence_origin: wq_brain
simulation_status: completed
check_status: passed
correlation_status: passed
audit_status: passed
research_denominator: included
decision_effect: promote_to_factors
plan_id: <immutable-plan-id>
grant_id: <versioned-grant-id>
attempt_id: <unique-attempt-id>
wq_alpha_id: <stable-wq-alpha-id>
raw_observation_ref: <immutable-local-ref-or-hash>
operational_evidence: none
evidence_captured_at: <RFC3339 timestamp>
candidate_source: generated
---
```

`candidate_source` 必填，取值 `generated | replay`：候选是新挖出的还是回放验证管道的。
replay 记录即使其余字段全过，`counts_as_success` 也必须为 false，且不得通过 `--release` 进入 `factors/`。

正文固定九个一级证据块：

1. `## 一句话结论`
2. `## 假设与经济逻辑`
3. `## 表达式与数据`
4. `## 不可变计划与授权`
5. `## WQ 原始观测与指标`
6. `## Check、稳健性与相关性`
7. `## 分类依据与决策影响`
8. `## 人工确认与状态历史`
9. `## 来源链`

### 还要比较的两个角度

| 版本号 | 角度 | 一句话说明 |
|---|---|---|
| `v1.a` | 判定卡优先 | 当前机器检查基线；第一眼先回答“算不算成果、为什么” |
| `v1.b` | 证据优先 | 原始观测与检查在前，适合审计；待首份档案后与 v1.a 对照 |
| `v1.c` | 决策影响优先 | 先展示它如何改变下一轮；适合负证据复盘，不当然适合认可档案 |

`v1.a` 只是待亲改的起点，不是标准原件。维护者应在首份真实档案上挑、改并编号；
未经亲改，不能宣称正反合已经完成。

---

## 二、我亲手改的那一处

### 用户口头修订原件 · 2026-09-05

改前：AI 要求用户修改档案样张，再据此放行。

用户原话：“其实对我来说，这些不重要，我想要的就是在 WQ 平台能够每天自主挖掘因子，同时要保证因子质量能够被认可。”随后明确“需要我去平台确认一下”，并对“系统每日自动挖掘，用户平台确认后计成果”回复“对”。

改后：用户只需查看 WQ 结果并反馈是否认可，档案和检查由系统维护。

提炼原则：用户第一眼应看见待确认候选和平台入口；成果计数必须等待明确确认，文档编辑不构成前置条件。以下空白格只保留旧模板，不再要求填写，也不冒称用户亲手修改过文件。

> 以下是旧版可选模板；本轮以用户口头修订为原件，未填写的格子不构成阻碍。上方早期 v1.a 的亲改要求同样已由用户取消。

**标准原件**：本文件夹里的 `____________`（写下亲改过的那份文件名 + 日期）。
之后每次亲改，按“亲改 1、亲改 2……”编号追加，旧格子永不删改。

### 改前

```
（维护者把首份真实档案中不满意的原文贴在这里）
```

### 改后

```
（维护者亲手改成什么样）
```

### 从这次修改里抽出来的那条原则

> （维护者从修改中抽一条以后能复用、最好能检查的原则。）

这一处“改前/改后”同时是负例三形态里的**数据**。第二版起，它必须与本文件及
`negatives.md` 一起喂回系统；任何生成结果不得盲覆盖亲改原件。

---

## 三、合——被攻击之后，还剩什么

> 本轮以用户口头修订为原件做离线验收；实际平台认可仍由用户在真实运行时完成。独立审查与冒烟结果见 `release.md`，未执行的检查不得标为通过。

### 被攻击后仍然成立的

1. 每日交付待确认候选，等待不算成果也不算无价值结果。
2. 四类最终结果保留，运行错误不污染市场研究结论。
3. 认可绑定具体 Alpha 和证据版本；检查器只验证记录契约，平台事实由真实证据和用户确认保证。

### 被攻击掉的

1. 删除“必须编辑样张才可开始实现”的前置条件；拒绝仅凭自报 confirmed 就计成果。

---

## 四、放行

先做结构检查：

```bash
bash factors/wq-v1-reference/check.sh <结果档案.md>
```

认可因子进入 `factors/` 前再跑发布门：

```bash
bash factors/wq-v1-reference/check.sh --release <认可因子档案.md>
```

- [ ] 普通检查通过，并正确区分四类结果
- [ ] `--release` 只放行 `recognized_factor`
- [ ] 系统自动提供待确认候选的 WQ 链接、关键检查结论和证据引用
- [ ] 维护者在平台查看后明确确认，系统记录具体 Alpha ID、证据版本与确认时间
- [ ] 待确认、已认可与 ACTIVE 分别展示；确认重复反馈不增加成果计数

以上是未来真实因子的验收条件，不要求现在生成真实因子才能开始实现。原型标准与离线验证的放行记录见 `release.md`；每日系统的上线与质量实效必须另以真实执行验证，后续再观察有效因子率、有效负证据率、无价值结果率与运行错误率。

## 人手为界

本文件第二节的“改后”及据此形成的首份真实档案是原件。所有真实 simulation、Check、
Submit 与预算消费仍需独立授权；本标准本身不授权任何 WQ 写操作。
