"""CLI 共享辅助：台账门面、WQ 客户端、契约闸、原子写与 triage 写入守卫（issue #114 拆自 cli.py）。"""

import pathlib
import sys

from .. import paths, render, safeio
from ..cards import card_key
from ..storage import Store, now_rfc3339

# 台账缺失提示（四处共用：ledger / run / design ledger / design next——文案漂移即行为漂移）
MSG_LEDGER_MISSING = "台账不存在，先跑：uv run python -m afm init"


def _make_wq_client():
    """凭据缺失即阻断（.env.local → 环境变量），绝不静默降级。"""
    from ..wq_client import Credentials, WQClient

    return WQClient(Credentials.from_env())


def _open_store() -> Store:
    db = paths.ledger_path()
    if not db.exists():
        print(MSG_LEDGER_MISSING, file=sys.stderr)
        raise SystemExit(2)
    store = Store(db)
    store.init_schema()  # 写入口过版本闸（幂等；版本不符 loud fail）
    return store


def _client_or_none():
    """凭据缺失不阻断本地恢复（resume 的本地行/lost 决议）：返回 None。"""
    from ..wq_client import WQError

    try:
        return _make_wq_client()
    except WQError:
        return None


def _run_check_sh(path: pathlib.Path, *, release: bool) -> tuple[int, list[str]]:
    """跑契约闸，返回 (rc, 诊断行)。check.sh 定位与调用单源在
    render.run_check_sh（与发布闸同源，按代码位置定位、与 cwd 解耦）；
    这里只做 ✗ 诊断行提取——check.sh 在 ✗ 之后固定输出六条人工清单和
    汇总，截尾会把真正的错误吞掉。"""
    proc = render.run_check_sh([path], release=release)
    lines = ((proc.stdout or "") + (proc.stderr or "")).splitlines()
    diag = [ln for ln in lines if "✗" in ln] or lines[-5:]
    return proc.returncode, diag


def _render_and_gate(store: Store, alpha_id: str, confirmation_id: str) -> int:
    """渲染 staging → 过闸 → 按来源发布。replay：普通闸、留在 staging；
    generated：过闸才经 publish_archive（内部自行跑 --release，不接受
    调用方转述的 rc）发布进 factors/。确认已提交（晋升不可逆），渲染/闸
    失败不回滚——修复后 afm render 重渲染。"""
    path, _text, status = render.render_confirmed(store, alpha_id, confirmation_id)
    print(f"  {status}")
    outcome = store.get_outcome_by_alpha(alpha_id)
    source = store.get_plan(store.get_attempt(outcome["attempt_id"])["plan_id"])[
        "source"
    ]
    if source == "generated":
        rc, diag = _run_check_sh(path, release=True)
        if rc != 0:
            print(
                f"  ⚠ check.sh 发布闸未过（rc={rc}）——档案停在 staging，"
                "修复后 afm render 重渲染：",
                file=sys.stderr,
            )
            for line in diag:
                print(f"    {line}", file=sys.stderr)
            return 1
        _pub_path, pub_status = render.publish_archive(store, alpha_id, confirmation_id)
        print(f"  {pub_status}")
        print("  check.sh 发布闸（--release）：通过")
        return 0
    rc, diag = _run_check_sh(path, release=False)
    if rc != 0:
        print(
            f"  ⚠ check.sh 普通闸未过（rc={rc}）——档案停在 staging，人工核对：",
            file=sys.stderr,
        )
        for line in diag:
            print(f"    {line}", file=sys.stderr)
        return 1
    print("  check.sh 普通闸：通过（replay 不进 factors/，发布门恒拒）")
    return 0


def _atomic_write(out_path: pathlib.Path, text: str) -> None:
    """原子写 + 钉 encoding（design 两命令与 afm triage 共用）：中途崩溃不留撕裂文件；
    非 UTF-8 locale 下 CJK/符号不炸（candidates.save_candidate 同款纪律）。

    ⚠️ **失败路径也要清 tmp**（评审 P2 实测：写失败会留下 `*.tmp-<pid>` 垃圾——
    `--out` 指到已存在目录时留下 68 KB，而默认产物目录是**入库**的 `state/triage/`，
    垃圾会被 `git add` 扫进去）。

    ⚠️ 本函数的语义是**无条件覆盖**（与 `render._atomic_write_or_compare` 的
    「内容不同即拒覆盖」故意不同）——需要幂等保护的调用方请用后者口径，别指望这里。

    注：全仓落点的**写入侧**已收敛进 `safeio`（共用部件 `staged_write`：写 tmp 时
    `O_EXCL|O_NOFOLLOW` + 随机段，不再跟随 symlink）。各家的**发布语义**仍按场景不同、
    仍留在调用方：本函数 = 无条件覆盖（`replace_atomic`）· `publish_no_clobber` =
    内容寻址幂等 · `controls.write_trace` 撞名退 `-2`/`-3` · `cli._triage_init_rubric`
    已存在即拒。这正是 issue #100 的切面：**写入侧一处，发布侧各随其语义**。
    """
    safeio.replace_atomic(out_path, text.encode("utf-8"))


# 卡键单源在 `cards.card_key`（本模块只用，不再自己定义一份）
_card_key = card_key


# `afm triage` 的产物**绝不该**落进去的地方——**声明式清单**。
#
# ⛔ 加一条 = 加一行（**不是**再加一段检查）——这正是从「加分支」换成「换机制」的同一手法。
# 上一版只列了五个目录（首次选出的子集），评审指出：`notes/`、`resources/`、`vault/`、
# `specs/`、`.42cog/`、`docs/`，以及 `state/board.md` / `state/changelog.md` 都不在
# ⇒ 往那些地方写产物照样放行。清单按 CLAUDE.md §三 的六组目录整理，一次收齐。
#
# ⚠️ **不含 `state/triage/`**——那是产物自己的家。
_TRIAGE_PROTECTED_RELATIVE: tuple[str, ...] = (
    # 作品区（经三层验证 + 人工确认的认可因子档案，CLAUDE.md §三.4）
    "factors",
    # 代码与脚本
    "src",
    "skills",
    "scripts",
    # 规约与身份
    "specs",
    ".42cog",
    "CLAUDE.md",
    "README.md",
    # 别人的材料：只读参考（动了是冒犯，抄了是侵权）
    "vault",
    "notes",
    "resources",
    # 研究产物与决策记录
    "docs",
    # 状态文档（board/changelog 是「我的账」，不是产物落点）
    "state/board.md",
    "state/changelog.md",
    # 常驻档案与本地唯一真相源
    "state/hypotheses",
    "state/memory",
    "state/run",
    # 仓根治理/构建文件（评审 A：`--out .cnb.yml` 会把 CI 配置 `os.replace` 成 JSON）
    ".cnb.yml",
    "pyproject.toml",
    "uv.lock",
    ".gitignore",
    "plugin.json",
    "42plugin.json",
)


def _triage_sensitive_paths() -> list[pathlib.Path]:
    """受保护路径（**所有**写入点共用一份）。

    ⚠️ 抽成单源是因为确认轮 P1 实测：`sort-usability` **一处守卫都没有**，
    而 `evidence` 只保护了「卡文件 + 账本 + 缓存」——`--out src/afm/triage.py`
    会直接 `os.replace` 掉源码。**守卫漏一处等于没有。**
    """
    repo = paths.repo_root()
    return [repo / rel for rel in _TRIAGE_PROTECTED_RELATIVE]


def _claim_output(path: pathlib.Path) -> str | None:
    """**原子占名**（`O_CREAT|O_EXCL`）：目标已存在 ⇒ 返回一句理由（调用方 exit 2）。

    ⚠️ `evidence` / `sort-usability` 此前走的是**无条件覆盖**的 `_atomic_write`
    （评审 A）：重跑会把上一轮的产物静默换掉，而 manifest 里记的 evidence 哈希
    也会与当前文件失配。产物「写过就该冻着」这条纪律，三个写入点要一致。

    ⚠️ 调用方须在**校验之后**才占名——否则校验不过会留下一个 0 字节文件。
    """
    import os

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
    except FileExistsError:
        return f"目标已存在：{path}——写过就该冻着（换路径或先删）"
    return None


def _guard_out_path(out: pathlib.Path, protected) -> str | None:
    """破坏性路径守卫：产物路径命中输入 ⇒ 返回一句拒写理由（调用方 exit 2）。

    照 `cmd_design_next` 的先例（其注释自记 codex 轮 6 P0）：`--out` 指到输入
    会**原子覆盖数据源**。判定用 `resolve()` 后的相等或包含关系——同一个文件的
    不同写法（相对 / 绝对 / 软链）都要拦住。
    """
    try:
        target = out.resolve()
    except OSError:
        return None
    for p in protected:
        try:
            q = pathlib.Path(p).resolve()
        except OSError:
            continue
        if target == q or q in target.parents:
            return f"产物路径命中输入（{p}）——会覆盖数据源，拒写：{out}"
    return None


def _default_triage_dir() -> pathlib.Path:
    """默认产物目录 `state/triage/<时间戳>-<pid>/`。

    ⚠️ **带 PID**（评审 P2 实测）：秒级名会撞——同秒两次 `afm triage` 落进同一目录、
    **静默互相覆盖**，两次都报成功。调用方是 AI，并行发两个 tool call 是常态。
    ⚠️ 时间戳是 **UTC**：跨日界时目录名会比本地日期差一天 ⇒ 它只当**排序键**用，
    别拿它当「今天是几号」；人类可读的命名请显式走 `--out` / `--out-dir`。
    """
    import os

    stamp = now_rfc3339().replace("-", "").replace(":", "").replace("T", "-")[:15]
    return paths.repo_root() / "state" / "triage" / f"{stamp}-{os.getpid()}"
