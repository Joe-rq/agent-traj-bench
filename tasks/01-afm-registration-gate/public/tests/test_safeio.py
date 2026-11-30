"""`safeio.publish_no_clobber` 的守护测试——写入侧一条腿 + 发布后两条判据各一条腿。

issue #100：这套配方原本在四处各有一份拷贝，#57 PR1 的第 5–7 轮只加固了
`executor._write_incident` 那一处。收成单源后判据的守护随之单源，但**四个调用点
各自「真的接了」要另行证明**（见 `test_firecheck` / `test_pr3_executor` /
`test_paths_cli` 里的守卫）——否则回退某处调用点不会让本文件的测试变红
（memory `vacuous-guard-tests`：一个输入常被多道闸拦住，红的未必是你要的那道）。

⚠️ 平台相关的实况**显式模拟**、不赌本机行为（memory `platform-dependent-syscall`）：
`os.link` 对 symlink 源是否跟随是 POSIX **任选**行为，macOS 与 Linux 相反。
"""

import errno
import os
import pathlib
import signal

import pytest

from afm import safeio


def test_publishes_data_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "out.json"
    assert safeio.publish_no_clobber(target, b'{"a":1}') is True
    assert target.read_bytes() == b'{"a":1}'
    assert list(tmp_path.glob(".*tmp*")) == []


def test_returns_false_instead_of_overwriting(tmp_path):
    """no-clobber：目标已存在 ⇒ 返回 False（交调用方定夺），**一个字节都不动**。"""
    target = tmp_path / "out.json"
    target.write_bytes("原内容".encode())
    assert safeio.publish_no_clobber(target, "新内容".encode()) is False
    assert target.read_bytes() == "原内容".encode()
    assert list(tmp_path.glob(".*tmp*")) == []


def test_creates_parent_directories(tmp_path):
    """父目录不存在时自建——四个调用点原先各自 mkdir，现在同源。"""
    target = tmp_path / "deep" / "er" / "out.json"
    assert safeio.publish_no_clobber(target, b"x") is True
    assert target.read_bytes() == b"x"


def test_never_writes_through_a_symlinked_temp_name(tmp_path, monkeypatch):
    """写入侧不跟随 symlink：预置同名 tmp symlink ⇒ EEXIST，外部文件**零改动**。

    临时名带随机段（预置本不可行），这里固定随机源把它变成**可复现的攻击面**。
    照妖镜是最后的**字节断言**：退回 `tmp.write_bytes(data)` 会顺着 symlink 把
    payload 写进外部文件，而那时落点核对根本没有机会出手（内容已经出去了）。
    """
    target = tmp_path / "out.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes("外部文件原文".encode())
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = tmp_path / f".{target.name}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        safeio.publish_no_clobber(target, b"payload")
    # 实测是 O_EXCL 开火（symlink 也算「已存在」⇒ EEXIST），O_NOFOLLOW 在这个场景
    # 轮不到出手——按事实断言，并把本测试真正拦得住的回归写在上面。
    assert excinfo.value.errno == errno.EEXIST
    assert outside.read_bytes() == "外部文件原文".encode()  # 没被写穿
    assert not target.exists()
    assert tmp.is_symlink()  # 别人的东西不动它


def test_refuses_a_published_symlink(tmp_path, monkeypatch):
    """判据一：发布物必须是**常规文件**（与平台无关）——CI 在 Linux 上抓到的那条。

    `os.link(源为 symlink, dst)` 的行为**依平台而不同**：Linux **不跟随**源 ⇒
    发布物是「那个 symlink 的硬链接」，读它跟随到底、拿到的是**外部文件的内容**。
    此时 `lstat` 给的是 symlink 的 inode，而刚 unlink 的临时名释放的 inode 常被
    新 symlink **复用** ⇒ 与 `fstat(fd)` 相等 ⇒ 只比 inode 会**放行**。
    ⇒ 显式模拟 Linux 行径，且断言**拒绝理由**而不只是「拒绝了」——旧写法在 inode
    不复用的平台上也会拒，只断「拒」就抓不住它。
    """
    target = tmp_path / "out.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes("外部内容".encode())

    def link_as_symlink(src, dst, **kw):
        os.symlink(outside, dst)  # Linux 上 os.link 对 symlink 源的实况

    monkeypatch.setattr(safeio.os, "link", link_as_symlink)
    with pytest.raises(ValueError, match="不是常规文件"):
        safeio.publish_no_clobber(target, b"payload")
    assert not target.exists(), "撤掉异常发布物 + 清掉临时名"
    assert outside.read_bytes() == "外部内容".encode()  # 外部文件一个字节没动
    assert list(tmp_path.glob(".*tmp*")) == []


def test_refuses_a_published_entry_that_is_not_the_inode_it_wrote(
    tmp_path, monkeypatch
):
    """判据二：发布物必须是**本次写入的那个 inode**——上一条的另一半。

    覆盖 macOS 那条路：`os.link` 跟随源 symlink ⇒ 发布物是**外部文件的常规硬链接**
    （类型检查放行，只有 inode 核对拦得住）。两条判据缺一不可，故两条腿都显式构造。
    """
    target = tmp_path / "out.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes("外部内容".encode())
    real_link = os.link

    def swap_then_link(src, dst, **kw):
        pathlib.Path(src).unlink()  # 攻击者赢下这个窗口：临时名 → symlink
        pathlib.Path(src).symlink_to(outside)
        return real_link(outside, dst, **kw)  # macOS 上 os.link 跟随源

    monkeypatch.setattr(safeio.os, "link", swap_then_link)
    with pytest.raises(ValueError, match="不是本次写入的 inode"):
        safeio.publish_no_clobber(target, b"payload")
    assert not target.exists(), "撤掉异常发布物 + 清掉临时名"
    assert outside.read_bytes() == "外部内容".encode()


def test_staged_write_yields_a_fresh_tmp_and_cleans_up(tmp_path):
    """部件本身：yield 的 tmp 是**新创建**的（`O_EXCL`），`written` 就是它的 inode，
    退出即清——发布侧两种语义都建立在它上面。"""
    target = tmp_path / "out.json"
    with safeio.staged_write(target, b"data") as (tmp, written):
        assert tmp != target
        assert tmp.read_bytes() == b"data"
        assert tmp.stat().st_ino == written.st_ino
    assert not tmp.exists()
    assert list(tmp_path.glob(".*tmp*")) == []


def test_replace_atomic_overwrites(tmp_path):
    """覆盖式发布：目标已存在就换掉（语义与 no-clobber **故意相反**），tmp 清理干净。"""
    target = tmp_path / "out.json"
    target.write_bytes("旧内容".encode())
    safeio.replace_atomic(target, "新内容".encode())
    assert target.read_bytes() == "新内容".encode()
    assert list(tmp_path.glob(".*tmp*")) == []


def test_replace_atomic_shares_the_write_side_with_no_clobber(tmp_path, monkeypatch):
    """`replace_atomic` 与 `publish_no_clobber` **共用写入侧部件**：预置临时名 symlink
    同样 `EEXIST` loud fail、不写穿。

    这正是第 3 轮评审的结论：把切面画在「**发布**」上时，**写入侧整族会被漏在外面**
    ——两个发布原语的写入侧逐字同款，漏的却是同一件事。故两条路径各压一条守卫。
    """
    target = tmp_path / "out.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes("外部文件原文".encode())
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = tmp_path / f".{target.name}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        safeio.replace_atomic(target, b"payload")
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_bytes() == "外部文件原文".encode()
    assert not target.exists()


def test_read_no_follow_refuses_a_fifo_without_hanging(tmp_path):
    """落点是 **FIFO** ⇒ **立即**拒绝，不阻塞（第 3 轮 concurrency 视角实测）。

    `os.open(fifo, O_RDONLY)` 会一直等到有写者 ⇒ `afm` **永久挂死**，没有任何超时能救。
    故读侧也要 `O_NONBLOCK` + `S_ISREG` 两条——**与写侧对称**（那边一直有 `S_ISREG`，
    读侧原先没有）。本测试自带 SIGALRM 兜底：实现若退回「裸 `O_RDONLY`」，
    这里**不会**把整个测试套件挂住，而是红在超时上。
    """
    target = tmp_path / "pipe"
    os.mkfifo(target)

    def _timeout(_signum, _frame):
        raise AssertionError("read_no_follow 在 FIFO 上阻塞了——应当立即拒绝")

    previous = signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(5)
    try:
        with pytest.raises(ValueError, match="不是常规文件"):
            safeio.read_no_follow(target)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_read_no_follow_closes_the_fd_when_fdopen_fails(tmp_path, monkeypatch):
    """`os.fdopen` 自己抛错时 fd 要关（第 3 轮 A 谱系 P2）。

    `with os.fdopen(fd, "rb") as fh:` 只在**拿到对象之后**才接管——fdopen 自己抛错时
    `with` 还没有上下文对象，fd 就此漏掉；反复触发最终耗尽 fd。
    （本处是从 `executor._read_incident_bytes` **移植**来的，那个洞也一并搬了过来。）
    """
    target = tmp_path / "out.json"
    target.write_bytes(b"x")
    opened: list[int] = []
    real_open, real_fstat = os.open, os.fstat

    def tracking_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def exploding_fdopen(*_args, **_kwargs):
        raise OSError("fdopen boom")

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fdopen", exploding_fdopen)
    with pytest.raises(OSError, match="fdopen boom"):
        safeio.read_no_follow(target)
    assert opened, "前置条件：真的开过 fd"
    with pytest.raises(OSError):  # 已关闭 ⇒ fstat 报 EBADF（没关就会静默成功）
        real_fstat(opened[-1])


def test_leaves_no_temp_file_when_the_write_fails(tmp_path, monkeypatch):
    """写入阶段失败（磁盘满等）也不留 `.tmp-*` 垃圾——最不该再添乱的时候。"""

    class _NoSpace:
        def __init__(self, fh):
            self._fh = fh

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()
            return False

        def write(self, _data):
            raise OSError(errno.ENOSPC, "No space left on device")

    real_fdopen = os.fdopen
    monkeypatch.setattr(
        safeio.os,
        "fdopen",
        lambda fd, *a, **kw: _NoSpace(real_fdopen(fd, *a, **kw)),
    )
    with pytest.raises(OSError, match="No space left"):
        safeio.publish_no_clobber(tmp_path / "out.json", b"payload")
    assert list(tmp_path.iterdir()) == [], "写入失败后不该留下临时文件"
