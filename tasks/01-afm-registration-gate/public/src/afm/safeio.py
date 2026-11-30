"""安全落地 IO：**唯一**的「tmp 完整写入 + link 原子 no-clobber 发布 + 发布后核对」回答处。

**为什么收成单源**（issue #100）：这套判据原本在 `executor._write_incident` 里被
#57 PR1 的第 5–7 轮打磨了三遍，而**同款装置在别处一直用旧手法**——
`controls.write_trace` / `render._atomic_write_or_compare` / `cli/cmd_triage_finalize._triage_init_rubric`
三处仍是「可预测 pid 临时名 + `write_text/bytes` 跟随 symlink + 无发布后核对」。
**配方有几份拷贝，就会有几处漏改**；判据收成一份，以后改一次就够。

⚠️ 边界（不声称解决的）：能在目标目录里**任意增删改的写者**能击败任何基于路径的核对
——那在 V1「单机单人单写者」模型**之外**。本条防线覆盖边界**之内**的部分：
预置 symlink / 同秒并发 / pid 可预测（这些**不需要对手**就能发生）。
"""

import contextlib
import errno
import os
import pathlib
import stat
from collections.abc import Iterator


@contextlib.contextmanager
def staged_write(
    target: pathlib.Path, data: bytes
) -> Iterator[tuple[pathlib.Path, os.stat_result]]:
    """把 `data` 安全地写进 `target` 的临时文件，yield `(tmp, written)`。

    ⭐ **这是本模块的共用部件**——`publish_no_clobber`（no-clobber 发布）与
    `replace_atomic`（覆盖式发布）都建立在它上面。**写入侧的洞只有一处**：
    `tmp.write_text/bytes` 会跟随 symlink，而 tmp 名若只带可预测的 pid，预置一个
    同名 symlink 就能把内容写到**目录外**。issue #100 的立论正是「配方有几份拷贝，
    就有几处漏改」——而**把切面画在「发布」上时，写入侧整族会被漏在外面**
    （发布侧的各家语义确实不同，写入侧却逐字同款）。

    两道防线：`O_CREAT|O_EXCL|O_NOFOLLOW`（预置 symlink 也算「已存在」⇒ `EEXIST`
    loud fail）+ 临时名带随机段（同 pid 重跑撞不上崩溃残留）。
    `written` = `os.fstat(fd)`，即**本次写入的 inode 快照**——no-clobber 发布后要用它核对。

    `tmp` 在退出时**无条件**清掉；`fstat`/`fdopen`/写入任一步抛错也不留 `.tmp-*` 垃圾
    （写入路径的失败清理与发布路径共用同一段 `finally`）。
    """
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        written = os.fstat(fd)
        fh = os.fdopen(
            fd, "wb"
        )  # 单独接：fdopen 自己抛错时 fd 会漏（with 只在拿到对象后才管）
    except BaseException:
        # fstat 也在这层里：此刻 fd 尚归我方（fdopen 未接手），失败同样要 close + 清临时名
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    try:  # 覆盖范围从 open 起：写入失败（磁盘满等）也不该留下 .tmp-* 垃圾
        with fh:
            fh.write(data)
        yield tmp, written
    finally:
        tmp.unlink(missing_ok=True)


def publish_no_clobber(target: pathlib.Path, data: bytes) -> bool:
    """把 `data` 安全地发布到 `target`。

    返回 **True** = `target` 现在**确实**是本函数写入的那个 inode。
    返回 **False** = `target` 已存在（no-clobber 未覆盖；调用方按各自语义处理：
    读回比对 / 退后缀 / exit 2）。
    判据不过 ⇒ 撤掉我方那条链接（`unlink` 只去我方的目录项，**不动外部文件**）
    再 loud fail（`ValueError`）。`tmp` 无论成败都被清掉；`target` 父目录会被创建。

    三条防线，各有真身：

    1. **tmp 写入不跟随 symlink**（`O_CREAT|O_EXCL|O_NOFOLLOW`）：预置一个同名
       symlink，`write_bytes` 那种写法会顺着它把内容写到**目录外**去；`O_EXCL`
       让 symlink 也算「已存在」⇒ `EEXIST` loud fail。临时名带随机段，故「同 pid
       重跑撞上崩溃残留」也不会把自己锁死。⚠️ `os.open` 失败时**不清 tmp**——
       那多半是别人的东西（第 6 轮 CI 那次就是无对手的真实事故）。

    2. **发布物必须是常规文件**（`S_ISREG`，与平台无关）：`os.link(源,)` 对 symlink
       源的行为**依平台而不同**——macOS 跟随（发布物是外部文件的硬链接），
       **Linux 不跟随**（发布物是那个 symlink 自己的硬链接，读它跟随到底、拿到的是
       外部内容）。后者下 `lstat` 给的是 symlink 的 inode，而刚 unlink 的临时名释放
       的 inode 常被新 symlink **复用** ⇒ 与 `fstat(fd)` 相等 ⇒ 只看 inode 会**放行**
       （第 17 轮 CI 在 Linux 上实测：written=223450 / symlink=223450 / outside=223449，
       落点读出来是外部内容）。

    3. **inode 必须是本次写入的那个**（覆盖 macOS 那条路：发布物是外部文件的**常规**
       硬链接，类型放行，只有 inode 拦得住）。

    后两条**都要**，删任何一条都有平台会漏（各有判据守着）。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    with staged_write(target, data) as (tmp, written):
        try:
            os.link(tmp, target)
        except FileExistsError:
            return False  # no-clobber：目标已存在，交给调用方定夺
        published = os.lstat(target)
        if not stat.S_ISREG(published.st_mode):
            target.unlink(missing_ok=True)
            raise ValueError(f"发布物不是常规文件（临时名被掉包？）：{target}")
        if (published.st_dev, published.st_ino) != (written.st_dev, written.st_ino):
            target.unlink(missing_ok=True)
            raise ValueError(f"发布物不是本次写入的 inode（临时名被掉包？）：{target}")
        return True


def replace_atomic(target: pathlib.Path, data: bytes) -> None:
    """覆盖式原子替换：`staged_write` + `os.replace`。

    与 `publish_no_clobber` 的**唯一**差别是发布语义——这里**覆盖是意图**
    （缓存、可重建产物、文档明示的无条件重写）。

    ⚠️ **它不需要**发布后那两条判据：`os.replace` 换的是**目录项本身**，不跟随目标
    symlink（此前的豁免理由在这一半上是成立的）。但**写入侧共用同一部件**——
    issue #100 的教训正是：把切面画在「发布」上，写入侧整族就会漏在外面。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    with staged_write(target, data) as (tmp, _written):
        os.replace(tmp, target)


def read_no_follow(path: pathlib.Path) -> bytes | None:
    """读一个落点：**一律不跟随 symlink**；返回 None = 该路径不存在。

    这是 `publish_no_clobber` 的**读取侧一半**——同一个洞的两端。只防写入侧时，
    读取侧的 `path.exists()` / `path.read_bytes()` 仍会跟随 symlink：**内容恰好相等**
    的 symlink 会让「已存在即幂等」的快路径**直接 return**，发布根本不执行，而落点
    留在目录之外（`executor` 的前几轮就是这么漏的——见下）。

    来历（照抄 `executor` 的历史注记）：前几轮是「哪个访问点被点出来就给哪个加
    `O_NOFOLLOW`」——**那是补例子**：临时文件加过之后，最终落点的 `exists()` /
    `read_bytes()` 立刻成了同一个洞（内容恰好相等的 symlink 会让写入路径直接 return，
    `os.link` 根本不执行，审计文件就此留在目录之外）。收成一个出口后，symlink 在这里
    一次拒掉：`O_NOFOLLOW` 报 `ELOOP` ⇒ `ValueError`；**dangling symlink 也走这条路**，
    不再漏成 `FileNotFoundError`。**新加的访问点只要走这个函数就自动带上防线。**
    """
    try:
        # ⚠️ `O_NONBLOCK` **不是可有可无的**（第 3 轮 concurrency 视角实测）：`os.open` 一个
        # **FIFO** 的读端会一直等到有写者 ⇒ `afm` **永久挂死**、没有任何超时能救。
        # 加它之后 FIFO 立即返回，再由下面的 `S_ISREG` 判据拒掉——**与写侧对称**
        # （那边也有 `S_ISREG`，读侧原先没有）。对常规文件 `O_NONBLOCK` 无影响。
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"落点不是常规文件（拒绝跟随 symlink）：{path}") from exc
        # 其余 errno（EACCES/EISDIR/EMFILE…）照实报，别一律甩给 symlink 误导运维
        raise ValueError(f"落点打不开：{path}（{exc}）") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"落点不是常规文件（拒绝读取）：{path}")
        fh = os.fdopen(
            fd, "rb"
        )  # 单独接：fdopen 自己抛错时 fd 会漏（with 只在拿到对象后才管）
    except BaseException:
        # 与 `staged_write` 同款：此刻 fd 尚归我方（fdopen 未接手）
        os.close(fd)
        raise
    try:
        with fh:
            return fh.read()
    except OSError as exc:  # 读阶段的 IO 错误（S_ISREG 已过，与「不是常规文件」无关）
        raise ValueError(f"落点读不了：{path}（{exc}）") from exc


def open_no_follow(path: pathlib.Path, flags: int, mode: int = 0o600) -> int:
    """就地打开一个**可重复打开**的落点，但不跟随 symlink（返回 fd，调用方管关闭）。

    与 `publish_no_clobber` 的分工：那个是「发布一份**新**内容，目标已存在即拒」；
    这个是「**反复**打开同一个既有落点」（如文件锁）——所以**不能**用 `O_EXCL`
    （第二次打开会 `EEXIST`），判据只有 `O_NOFOLLOW` 一条：常规文件放行、symlink
    报 `ELOOP`（loud fail，而不是静默顺着它把别处的文件**截断**）。

    ⚠️ 它**不**做发布后核对——因为它不发布，「被掉包」在这里没有对应的时点。
    ⚠️ `ELOOP` 在这里就翻成 `ValueError`（与 `read_no_follow` 同款）：**契约收在函数内**，
    调用方不必各写一份翻译（第 3 轮 altitude 视角 P2：同模块三个函数对同一个 errno
    曾有两种约定）。
    """
    try:
        return os.open(path, flags | os.O_NOFOLLOW, mode)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"落点不是常规文件（拒绝跟随 symlink）：{path}") from exc
        raise
