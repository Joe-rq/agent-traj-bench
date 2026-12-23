# Implementation notes

## Deviations

| 目标是否变了 | 原假设哪条被推翻 | 证据是什么 | 偏差记录 | 还有什么未验证 |
|---|---|---|---|---|
| 没有。目标仍是完成一次有效的干净 agent 实跑；`run-04` 最终达成该目标。 | 原以为默认 Codex 配置在前次传输故障后按同配置重试即可进入执行；前三次没有恢复，第四次才进入实际工作。该现象说明不能把单次 routing 失败当成确定性配置错误，但具体根因仍未定位。 | 2026-12-22 的 `run-01/02/03` 均以 `turn.failed: workspace routing discovery failed` 和 runner rc=3 结束；2026-12-23 的 `run-04` 正常完成，agent rc=0、verifier rc=0、51 tests OK，归档补丁独立复跑也为 rc=0，并与 agent 实际修改后的文件一致。 | 四次均使用同模型、同 fingerprint 和同隔离配置，未换模型或降低隔离条件。前三次保留为未评分产物，不计入 attempts；只有 `run-04` 写入 `validation/results.json`，作为 11 的首次有效实跑。 | 多次实跑的方差和 pass^k 仍未验证。agent 自报公开测试有 7 项受沙箱限制报错，不能声称其自测全绿；最终通过依据是沙箱外 verifier 与归档补丁复跑。 |
| 没有；推送前质量门不改变新增题与有效实跑的目标。 | 原以为被现有扫描器接受的 assertion ID 与单一 CC-BY front matter 已足够；r1 证明局部类会生成不可定位 ID，混合代码许可也未被机器可读元数据表达。 | r1 复现完整类名 ID 不存在；Hugging Face dataset card 规格将 license 定义为单值，并支持 other 的 license_name/link。 | 第 2 轮只修 5 个文件：verify_meta 只让顶层类拥有测试 ID，11 的 6 个受影响 ID 恢复类名，meta 第四条同步；front matter 改 mixed other，probes 限定覆盖措辞。其余 9 题 ID 不变。 | Hugging Face 页面实际渲染和 license_link 在线展示尚未验证；额外路径边界测试仍不自行添加到真实 hidden。 |
