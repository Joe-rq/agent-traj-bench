"""结构判据：落点的**裸**写入只许出现在一张短白名单里。

**为什么要有这条**（元反思的产出，issue #100 第 3 轮）：

第 1 轮评审报过「调用点守卫只压到**发布侧**、证明不了写入侧」的 P2——我按它逐个补了
3 处写入侧守卫；第 3 轮的评审又在**新增的 2 处**（observation / candidate）报了同一件事：
只写了读取侧、没写写入侧。**同一类 finding 连两轮出现，不分级**——按 CLAUDE.md §五
这就是「该换装置」的信号。

根因不是「我漏了两处」，而是**「写入侧不写穿」这条判据没有单一的证明点**：每个落点都要
自己写一条行为测试，漏一个就少一个。⇒ 换成**结构判据**：**能用规则判的，绝不留给人判**
（CLAUDE.md §六 三层验证的第一层）。新落点若忘了接 `safeio`，这里**直接红**。

⚠️ 白名单是**故意**的：加豁免必须显式写下来（可见、可评审），比静默漏掉好。
反向断言防「僵尸条目」——白名单里已不存在的项会让判据悄悄放宽。
"""

import ast
import pathlib

REPO = pathlib.Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "afm"

# (文件名, 所在函数, 调用名) → 为什么它可以绕过 `safeio`
# ⚠️ **粒度到调用名**（第 4 轮 A 谱系 P1）：只按「文件+函数」放行时，在**已豁免的函数里**
# 新增一行裸写入照样绿——那等于给整个函数开了后门。带上 `call` 之后，
# 「`_triage_finalize` 里新增 `write_text`」会被当场抓到。
ALLOWED = {
    (
        "safeio.py",
        "staged_write",
        "os.open",
    ): "写入侧的**唯一**出口（本判据要守的就是它）",
    ("safeio.py", "read_no_follow", "os.open"): "读取侧的**唯一**出口",
    (
        "safeio.py",
        "open_no_follow",
        "os.open",
    ): "就地打开可重复落点（锁文件：不能加 `O_EXCL`）",
    ("safeio.py", "publish_no_clobber", "os.link"): "发布原语之一：link",
    ("safeio.py", "replace_atomic", "os.replace"): "发布原语之一：replace",
    (
        "cli/cmd_triage_finalize.py",
        "_triage_finalize",
        "os.replace",
    ): "两份 tmp 都就绪才连续 rename——顺序是语义的一部分，"
    "故直接在 `staged_write` 的临时件上做 rename",
    ("cli/cmd_triage_finalize.py", "_triage_finalize", "os.open"): "finalize 的锁文件"
    "（占名，不写内容）",
    (
        "cli/_shared.py",
        "_claim_output",
        "os.open",
    ): "原子占名（`O_CREAT|O_EXCL`）：只占名、"
    "**不写内容**，symlink（含 dangling）命中即 `EEXIST`，写不到外部文件",
    ("controls.py", "run_selftest", "write_text"): "合成 fixture：写调用方给的 "
    "tmpdir/pytest tmp_path，不是发布通道",
}

# ⚠️ `os.open` 也算：裸用 `os.open(..., O_CREAT|O_WRONLY)` 写落点同样是绕过 `safeio`
# 的路径（本判据第一版漏了它——是**反向的僵尸断言**先把 `staged_write` 报出来，
# 才让人看见 watched 集合本身不全：memory `self-report-needs-machine-check`）。
WATCHED_CALLS = ("write_text", "write_bytes", "os.replace", "os.link", "os.open")

# ⚠️ **已知缺口**（第 4 轮 B 谱系 P3）：这些写法功能等价于落点写入，但**不被本判据覆盖**：
#   - `os.write(fd, data)`（拿到 fd 后绕开 safeio 写字节）
#   - `shutil.copyfile/copy/move` · `os.rename`（POSIX 覆盖语义与 `os.replace` 不同）
#   - 内置 `open(path, "w")` 的写入 · 任意 `fh.write(...)` 方法调用
#   - **读取侧完全不覆盖**：把 `safeio.read_no_follow()` 回退成 `path.read_bytes()`
#     这种回归本判据抓不到（而第 1 轮的 P1、第 3 轮的 P2 **都是读取侧洞**）——
#     读取侧靠各落点的行为守卫 + PR review 守，**别以为「单源」就自动成立**。
#   - 别名调用（`wt = path.write_text`）与「同一函数里的**第二处**同类调用」不覆盖
#     （粒度是 `(文件, 函数, 调用名)`：抓调用**类型**，不抓次数——抓次数会被 trivial
#     重排打红）。
# ⇒ 缺口不靠嘴说：下面 `test_known_gaps_stay_empty` 把「当前 0 命中」**钉成断言**，
#   缺口一旦被用到就先红，逼人回来决定这个装置要不要扩。
KNOWN_GAPS = (
    "shutil.",
    "os.rename(",
    "os.write(",
    "aiofiles",
    "tempfile.NamedTemporary",
)


def _calls(path: pathlib.Path) -> list[tuple[str, str]]:
    """产出 (所在函数名, 调用名)，只收 `WATCHED_CALLS` 里的那几个。"""
    out: list[tuple[str, str]] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.fn = "<module>"

        def _visit_fn(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            previous, self.fn = self.fn, node.name
            self.generic_visit(node)
            self.fn = previous

        visit_FunctionDef = _visit_fn
        visit_AsyncFunctionDef = _visit_fn

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in ("write_text", "write_bytes"):
                    out.append((self.fn, func.attr))
                elif (
                    func.attr in ("replace", "link", "open")
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "os"
                ):
                    out.append((self.fn, f"os.{func.attr}"))
            self.generic_visit(node)

    _Visitor().visit(ast.parse(path.read_text(encoding="utf-8")))
    return out


def test_raw_writes_are_confined_to_the_allowlist():
    """`src/afm`（含子目录）里所有落点写入/发布原语都必须在白名单内——忘接 `safeio` 直接红。"""
    offenders = [
        f"{path.relative_to(SRC).as_posix()}:{fn} 调了 {call}"
        for path in sorted(SRC.rglob("*.py"))
        for fn, call in _calls(path)
        if call in WATCHED_CALLS
        and (path.relative_to(SRC).as_posix(), fn, call) not in ALLOWED
    ]
    assert not offenders, (
        "落点的裸写入/发布原语出现在白名单之外——多半是新落点忘了接 `safeio`：\n  "
        + "\n  ".join(offenders)
        + "\n（确实要豁免就往本文件 ALLOWED 里显式加一条并写明理由）"
    )


def test_allowlist_has_no_ghosts():
    """白名单里的每一项都必须**真的存在**——僵尸条目会让判据悄悄放宽。

    同 memory `scope-by-consumer` 的教训：不核对消费链，白名单会攒下一批
    「已不存在但仍在放行」的条目，而判据看起来还是绿的。
    """
    live = {
        (path.relative_to(SRC).as_posix(), fn, call)
        for path in SRC.rglob("*.py")
        for fn, call in _calls(path)
    }
    ghosts = sorted(set(ALLOWED) - live)
    assert not ghosts, f"白名单里的僵尸条目（对应调用点已不存在）：{ghosts}"


def test_known_gaps_stay_empty():
    """上一条判据的**已知缺口**（`KNOWN_GAPS`）当前必须 0 命中。

    缺口不靠注释里的一句「本判据不覆盖 X」撑着——那样它随时被静默用上而没人发现。
    把「现在没用」钉成断言：一旦有人用了其中一种写法，**这里先红**，逼人回来决定
    是扩 `WATCHED_CALLS` 还是显式豁免（第 4 轮 B 谱系 P3）。
    """
    hits = [
        f"{path.relative_to(SRC).as_posix()}: {needle}"
        for path in sorted(SRC.rglob("*.py"))
        for needle in KNOWN_GAPS
        if needle in path.read_text(encoding="utf-8")
    ]
    assert not hits, (
        "本判据**不覆盖**的写法出现在了 src/afm——请把它们补进 WATCHED_CALLS 后重估：\n  "
        + "\n  ".join(hits)
    )
