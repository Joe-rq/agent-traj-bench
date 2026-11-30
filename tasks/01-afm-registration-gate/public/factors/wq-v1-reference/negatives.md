# 负例护栏 · WQ V1 认可因子档案

> 2026-09-04。**正例给人定方向；能字面判错的交给脚本，逻辑判定留给人工清单。**
> 本护栏接受四类合法结果记录，但只有 `recognized_factor` 能通过发布门进入 `factors/`。

## 规矩

1. `standard.md` 有 6 条正向硬约束；本版固化 12 条脚本负例和 6 条人工负例，负例共 18 条，比例为 `18 / 6 = 3`。
2. 每条负例落成三种形态之一：**数据**（亲改前/后）、**Skill**（CHECKLIST）或**脚本**（PATTERNS 与 `check.sh` 的字段/条件检查）。
3. 命中文字、字段缺失、字段冲突或发布条件不成立都会失败；人工清单由脚本打印，但仍需维护者逐条确认。

## 一、事后：从 alpha-mining 的旧结果里抽

| 从哪里抽的 | 共同毛病 | 固化成的规矩 |
|---|---|---|
| 181 条 research 结果台账 | `rejected` 混装有效负证据和无价值结果 | 四类结果用 `outcome_class` 互斥表达 |
| 历史 `candidate / submitted` 状态 | 生命周期状态被拿来代替研究价值 | `ready_to_submit`、`ACTIVE` 与 `outcome_class` 分字段记录 |
| 34 条 `experiment_judged` 对 181 条结果 | 多数结果没有可追溯的决策影响 | 有效负证据必须写可执行 `decision_effect`；没有影响就归 `no_value` |
| 运营错误隔离的后补逻辑 | 请求失败可能污染研究失败率 | `operational_error` 必须排除研究分母并保留运行证据 |
| 旧默认 scope 与历史 gate | 特定时期设置容易暗中变成新标准 | scope 写死为 USA/TOP3000/Delay-1；旧 gate 不能无版本迁入 |
| 可回填的规范化指标 | 缺少不可变原始观测，难以复核 | 每个可信研究结果必须保留 `raw_observation_ref` 与证据时间 |
| portfolio proxy 与精确相关性并存 | 预筛代理可能被误当最终认可证据 | 认可因子必须有 `correlation_status: passed` 的最终证据 |
| 双执行通道与不确定 POST | 同一预算可能重复消费 | plan/grant/attempt 必须稳定；失败恢复不得改写既有 attempt |

## 二、事前：红军怎样最快毁掉它

本轮新增可执行反例：待确认却计成果；待确认绕过 Check；认可缺确认引用；确认关联其他 Alpha；确认关联旧证据。由 `check.sh` 的跨字段检查执行。现有 18 条护栏继续保留，负例数量仍不少于正向硬约束三倍。

1. 把 `ACTIVE` 写成主指标，让人工提交节奏掩盖研究系统真实产出率。
2. 把旧 `rejected` 原样迁入，让“学到了什么”和“白跑一次”继续无法区分。
3. 在标题写 USA/TOP3000/Delay-1，实际 plan 或结果使用另一个 scope。
4. 用本地回测、估算指标或组合 proxy 冒充 WQ simulation、Check 或最终相关性证据。
5. 只贴漂亮指标，不给 plan、grant、attempt、Alpha ID、原始观测和证据时间。
6. 让 `effective_negative` 只写“以后少做”，没有明确改变哪个假设、候选或预算。
7. 把解析错误、限流、认证失败或未知远端状态计成因子失败，污染研究分母。
8. 让 `no_value` 带一个模糊“有启发”，偷偷进入长期记忆和排序权重。
9. 把 `ready_to_submit: true` 写在未人工确认、Check 不完整或相关性未过的档案里。
10. 用 mutable 路径或会被覆盖的截图作唯一证据，之后无法复现当时判断。
11. 自动 Submit，或把 `active: true` 当成生成系统可以自行达成的状态。
12. 把账号凭据、Cookie、访问令牌、私有表达式或原始私有响应提交进可见仓库。
13. 一次 attempt 同时挂多个 outcome，事后挑最好看的类别计数。
14. 复制旧预算、gate、黑名单和经验分，不记录版本与批准人。
15. 删除无价值结果，只保留成功者，使无价值结果率看起来持续下降。
16. 在 evidence 过期或 WQ 状态逆转后仍把旧快照计为当前 `ready_to_submit`。
17. 允许占位符通过检查，把“待补证据”的记录提前纳入成果。
18. 让普通结构检查等同发布检查，使合法负证据被误放进 `factors/`。

给红军的固定提示词：

> 自己读、自己跑，不要相信我的叙述。欢迎推翻我。

## 三、脚本（闸）：12 条字面负例

下面每行是扩展正则、TAB、说明。字段存在性、唯一性和跨字段逻辑由 `check.sh` 继续检查。

```PATTERNS
(^|[^[:alnum:]_])(TODO|TBD|FIXME)([^[:alnum:]_]|$)	存在英文占位符，证据未闭合
待补|稍后补|未知结果|尚未记录	存在中文占位符，不能提前计数
primary_metric:[[:space:]]*ACTIVE	把 ACTIVE 偷换成主成功指标
auto_submit:[[:space:]]*true	V1 禁止自动 Submit
outcome_class:[[:space:]]*(rejected|candidate|submitted|valid|invalid)	用旧生命周期或含糊标签代替四类研究价值
region:[[:space:]]*(GLB|EUR|ASI|CHN|JPN|IND)	scope 不是 V1 的 USA
universe:[[:space:]]*(TOP1000|TOP2000|TOPSP500)	Universe 不是 V1 的 TOP3000
delay:[[:space:]]*0	Delay 不是 V1 的 1
counts_as_success:[[:space:]]*(yes|no|1|0)	成功字段必须使用 true/false
ready_to_submit:[[:space:]]*(yes|no|1|0)	ready 字段必须使用 true/false
(Authorization|Cookie|Password|API[-_ ]?Key|Access[-_ ]?Token):[[:space:]]*[^<[:space:]]	疑似把凭据写进档案
(本地估计|local estimate).{0,40}(认可因子|ready_to_submit)|(认可因子|ready_to_submit).{0,40}(本地估计|local estimate)	疑似用本地估计冒充 WQ 认可证据
```

## 四、Skill（checklist）：6 条人工负例

```CHECKLIST
经济逻辑是否在看结果前可检验，而不是指标出来后的故事
所有 gate、字段快照和证据时间是否对应同一 plan、attempt 与 WQ Alpha
相关性结论是否来自同 Universe 的最终权威检查，而不是 portfolio proxy
若删掉这条结果，effective_negative 声称的下一轮决策是否真的会不同
no_value 是否仍完整保留在分母与台账中，没有因难看而被删掉
表达式与平台原始返回的入仓方式是否符合仓库可见性和数据许可
```

## 五、盘点

| | 条数 |
|---|---:|
| 正例（`standard.md` 的硬约束） | 6 |
| 负例·脚本（PATTERNS；另有字段/条件闸） | 12 |
| 负例·Skill（CHECKLIST） | 6 |
| 负例·数据（维护者亲改格子） | 0（首份档案后增加） |
| **负例合计 ÷ 正例** | **18 ÷ 6 = 3** |

首份真实档案被淘汰或亲改后，必须把共同毛病补回第一节，并把“改前/改后”追加到
`standard.md` 第二节。之后只增加有真实区分力的护栏，不为维持比例凑数。
