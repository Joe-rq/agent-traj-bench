"""平台在池核对命令（issue #135 下半场）：pool。

**为什么要有这条命令**：`submissions` 只收认可因子（触发器强制），而自相关池
是账号级的——实证本仓 41 个已落账 alpha 里 4 个在池、账本只记了 1 个，其中最
扎眼的一条是 `operational_error`（结构上进不了 submissions，不是漏记账）。
没有核对层时，**设计空间的「同字段禁区格」判据对 3/4 的池成员是瞎的**。

**为什么不挂在 design next 上自动跑**：`design next` 的立身之本是**纯函数性**
（不写库不触网，见 cmd_design 注释）——把 N 次网络 GET 塞进它的关键路径，会让
一个本地推理命令变成网络依赖命令。代价用**陈旧提示**补：设计命令照旧不触网，
但会打印上次核对距今多久，盲窗自己会现形（这次是 10 天没人发现）。
"""

import argparse
import sys

import httpx

from ..storage import POOL_ACTIVE_STATUS, now_rfc3339
from ..wq_client import RateLimited, WQError
from ._shared import _make_wq_client, _open_store

# 核对层的记账来源标记——将来查「这些观测是哪条路写的」靠它
_SOURCE = "afm pool"


def cmd_pool(args: argparse.Namespace) -> int:
    """pool：拉全部已落账 alpha 的平台状态，落核对层并报差集（只读探针，零仿真预算）。"""
    with _open_store() as store:
        alphas = store.list_alpha_ids()
        if not alphas:
            print("台账里没有已落账的 wq_alpha_id——无可核对")
            return 0
        print(f"核对 {len(alphas)} 个已落账 alpha 的平台状态（只读 GET，零仿真预算）…")
        observations: list[dict] = []
        failures: list[str] = []
        rate_limited: str | None = None
        # 网络全部在写事务之外（storage 纪律）：先把整批观测拉回来，再一次性落库
        with _make_wq_client() as client:
            for i, alpha in enumerate(alphas, 1):
                try:
                    status = client.fetch_alpha_status(alpha)
                except RateLimited as exc:
                    # 429 是**账号级**信号，不是「这条 alpha 拉不到」：Retry-After
                    # 是平台给的等待时长，当单条失败吞掉就等于把限流当噪声，
                    # 剩下的 N 条背靠背继续打（仓内正例：datafields 按 Retry-After
                    # 退避 + 上限 loud 停；wq_client 也写着「调用方应停下等待」）。
                    # **提前停下**，已拉到的观测照常落库——核对可重入，重跑即续上。
                    rate_limited = f"{alpha}（Retry-After={exc.retry_after}）"
                    break
                except (WQError, httpx.HTTPError) as exc:
                    # 只吞**已知交互类**失败：平台报错与网络故障是「这条拉不到」，
                    # 单条不该拖垮整批核对。宽捕会把本仓自己的 bug（TypeError 之类）
                    # 也伪装成「拉取失败」，诊断方向直接跑偏——那类必须响亮上抛。
                    failures.append(f"{alpha}（{type(exc).__name__}: {exc}）")
                    print(f"  [{i}/{len(alphas)}] {alpha}  ✗ 拉取失败", file=sys.stderr)
                    continue
                observations.append(
                    {
                        "wq_alpha_id": alpha,
                        "platform_status": status["status"],
                        "date_submitted": status.get("dateSubmitted"),
                        "platform_evidence": status,
                    }
                )
                print(f"  [{i}/{len(alphas)}] {alpha}  {status['status']}")

        counts = store.observe_pool_members(
            observations, source=_SOURCE, verified_at=now_rfc3339()
        )
        # 差集要在**写完之后**读——判据是同一张表，两处各算一遍就是两份真相
        _report(store)
    if observations:
        # 领头那句按**实际写成几行**选，不看「拿到了几条观测」：拿到 41 条但全被判
        # 回退/形态不符时，库里一行没动——那就是「未动」，不是「已更新」（同一族的
        # 病换个位置：把没发生的事说成发生了。三路自审 + 双谱系轮 3 各点到一次）
        wrote = counts["new"] + counts["refreshed"]
        print(
            f"\n{'核对层已更新' if wrote else '核对层未动（观测全部未写）'}"
            f"：新增 {counts['new']} · 刷新 {counts['refreshed']}"
            f" · 未写（状态回退）{len(counts['regressed'])}"
            f" · 未写（形态不符）{len(counts['rejected'])}"
        )
    else:
        # 一条观测都没拿到（首条就 429 / 全条拉取失败）：写库无事发生。
        print("\n本轮无观测可落——核对层未动")
    for line in counts["regressed"]:
        # 池子「只增不减」是假设，平台若证伪它——那是要给人看的事实，不是噪声
        print(f"  ⚠️ 平台报回退，**未写库**：{line}")
    for line in counts["rejected"]:
        # 单条坏形态不该拖垮整批，但必须**点名**——静默少记一条正是本 PR 要治的病
        print(f"  ⚠️ 观测形态不符，**未写库**：{line}")
    if rate_limited is not None:
        print(
            f"\n⛔ 平台限流，**提前停下**：{rate_limited}\n"
            "   继续打只会加深限流（正例：datafields 按 Retry-After 退避 + 上限停）。"
            "本轮已拉到的观测照常落库，稍后重跑 afm pool 续上。"
        )
    if failures:
        print(f"\n⚠️ {len(failures)} 条拉取失败（未落库，下次核对会重试）：")
        for line in failures:
            print(f"  {line}")
    if failures or counts["rejected"] or rate_limited is not None:
        return 1
    return 0


def _report(store) -> None:
    """差集报告：平台在池但 submissions 无记账的（回填候选）。"""
    recorded = store.list_submission_alphas()
    pool = {r["wq_alpha_id"]: r for r in store.list_pool_members()}
    # 「在池」判据单源在 storage.POOL_ACTIVE_STATUS（设计空间与单调判断引用同一句）
    active = {a for a, r in pool.items() if r["platform_status"] == POOL_ACTIVE_STATUS}
    # 差集只报「在池但没记账」这一向：反向差（记账了但平台不在池）由 submit 的
    # --verify 在写入口就拦掉了，此处若出现说明有人绕过 CLI 写库，属异常不属本报告
    gap = sorted(active - recorded)
    print(f"\n平台 ACTIVE {len(active)} 个 · submissions 记账 {len(recorded)} 个")
    if not gap:
        print("差集为空：在池的都在账上")
        return
    print(
        f"\n⚠️ 差集 {len(gap)} 条（平台在池、账本无记账）——设计空间只看得见池子的一部分："
    )
    for alpha in gap:
        row = pool[alpha]
        print(
            f"  {alpha}  dateSubmitted={row['date_submitted']}  {row['platform_status']}"
        )
    print(
        "\n回填（认可因子走这条；非认可因子的回填另案——submissions 绑认可因子的"
        "约束是结构性的）：\n"
        "  afm submit <alpha> --state active --by <记账人>"
        " --evidence <平台所见> --evidenced-at <dateSubmitted 的 UTC Z 形态> --verify"
    )
