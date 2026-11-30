"""运行数据根目录。

state/run/ 是本地唯一真相源（gitignored）：台账、原始观测、候选与授权文件都住这里。
含私有表达式与 WQ 私有结果——永不入库、无远端副本。
测试用 AFM_RUN_DIR 指到临时目录隔离。
"""

import os
import pathlib
import sqlite3
import tomllib

ENV_RUN_DIR = "AFM_RUN_DIR"

# 「外部世界不对」的确定类型——读不到 / 读不对 ⇒ 环境不对 ⇒ **入口承诺 exit 2**。
# ⚠️ 这份白名单不是打地鼠的产物：前几轮逐个补 RuntimeError → sqlite3.Error →
# ValueError，补的是**同一维度上的漏**；这里换的是分类维度——**环境错误 vs 代码 bug**。
# 链路上所有已知形态都落在这四类里（坏 JSON 与编码错继承 ValueError，
# 权限位与文件不存在落在 OSError，行级校验与契约漂移是 RuntimeError）。
# **其余异常一律不捕**：AttributeError / TypeError 之类是本脚本自己的 bug，
# 让它带着 traceback 冒出去，别伪装成「环境不对」（评审 P2-2）。
#
# ⚠️ **2026-09-17 上提到这里（issue #73 评审 P1）**：它原本只活在
# `skills/afm-hypo/check_cards.py`（skill 脚本，不可 import），于是 `afm triage`
# 的每个调用点**各自现推一份更窄的捕获** ⇒ **同一故障按入口不同得 2 / 1 / traceback**，
# 而 SKILL.md 把「2 = 环境不对」写成了对外承诺。判据只有一份，入口可以有多个。
ENV_ERRORS = (RuntimeError, OSError, ValueError, sqlite3.Error, ImportError)


def _find_repo_root_quiet() -> pathlib.Path | None:
    """repo_root 的静默版（run_root 的私有边界校验用——不 SystemExit）。"""
    cwd = pathlib.Path.cwd()
    for parent in (cwd, *cwd.parents):
        pyproject = parent / "pyproject.toml"
        if not (parent / ".git").exists() or not pyproject.exists():
            continue
        try:
            name = tomllib.loads(pyproject.read_text()).get("project", {}).get("name")
        except (tomllib.TOMLDecodeError, OSError):
            continue
        if name == "afm":
            return parent
    return None


def repo_root() -> pathlib.Path:
    """本仓根（pyproject.toml 且 project.name == "afm" 且有 .git 的最近祖先）。

    与 run_root 解耦：不受 AFM_RUN_DIR 覆盖影响——凭据定位（.env.local）必须
    永远指向真仓根，不能被运行目录覆盖带偏。
    """
    cwd = pathlib.Path.cwd()
    for parent in (cwd, *cwd.parents):
        # 仓根 = .git 与 afm 身份的 pyproject 同时在场，取最近匹配祖先（与 git
        # 同语义）——带 .git 的嵌套 afm 副本会在副本内开账；单机单人场景按可接受
        pyproject = parent / "pyproject.toml"
        if not (parent / ".git").exists() or not pyproject.exists():
            continue
        try:
            name = tomllib.loads(pyproject.read_text()).get("project", {}).get("name")
        except (tomllib.TOMLDecodeError, OSError):
            continue
        if name == "afm":
            return parent
    raise SystemExit(
        f"找不到本仓根（pyproject.toml 且 project.name 为 afm）。"
        f"请在 alpha-lab 仓库内运行，或用 {ENV_RUN_DIR} 显式指定运行目录。"
    )


def run_root() -> pathlib.Path:
    """「这是哪本账」由项目身份决定，不是由敲命令时 shell 站在哪决定。

    AFM_RUN_DIR 显式覆盖优先（测试隔离用，相对路径也 resolve 到绝对）；
    否则从 cwd 向上找**本仓**根（repo_root()），找不到就报错——
    不静默在任意 Python 项目里凭空造出第二本账。
    """
    override = os.environ.get(ENV_RUN_DIR)
    if override:
        resolved = pathlib.Path(override).resolve()
        # 私有边界校验：覆盖目录若未被 Git 忽略，replay-select 的私有表达式
        # 会被 git add 收进仓——阻断并提示（真仓根的 state/run/ 已在 .gitignore）
        repo = _find_repo_root_quiet()
        if repo is not None and resolved.is_relative_to(repo):
            import subprocess

            ignored = subprocess.run(
                ["git", "check-ignore", "-q", str(resolved)],
                capture_output=True,
                cwd=repo,
                check=False,
            )
            if ignored.returncode != 0:
                raise SystemExit(
                    f"{ENV_RUN_DIR}={resolved} 未被 Git 忽略——私有表达式会进仓。"
                    f"把该目录加进 .gitignore 或删掉覆盖。"
                )
        return resolved
    return repo_root() / "state" / "run"


def ledger_path(root: pathlib.Path | None = None) -> pathlib.Path:
    return (root or run_root()) / "ledger.db"


def observations_dir(root: pathlib.Path | None = None) -> pathlib.Path:
    return (root or run_root()) / "observations"


def candidates_dir(root: pathlib.Path | None = None) -> pathlib.Path:
    return (root or run_root()) / "candidates"


def grants_dir(root: pathlib.Path | None = None) -> pathlib.Path:
    return (root or run_root()) / "grants"


def controls_dir(root: pathlib.Path | None = None) -> pathlib.Path:
    """判定装置阳性对照的留痕（issue #74）：每轮开跑一份，钉住代码指纹。"""
    return (root or run_root()) / "controls"


def incidents_dir(root: pathlib.Path | None = None) -> pathlib.Path:
    """运行故障与人决议的原始留痕（gitignored）：可能夹带私有表达式，故不进台账。
    写入（executor._write_incident）与读取（去重闸）两侧共用这一个来源。"""
    return (root or run_root()) / "incidents"


def datafields_cache_path(root: pathlib.Path | None = None) -> pathlib.Path:
    """datafields 本地缓存（issue #32 PR1）：平台字段集低频变动，无 TTL、
    手动刷新（design fields --refresh）；gitignored 可重建，非真相源。"""
    return (root or run_root()) / "datafields-cache.json"


def ensure_dirs(root: pathlib.Path | None = None) -> pathlib.Path:
    root = root or run_root()
    for sub in (
        root,
        observations_dir(root),
        candidates_dir(root),
        grants_dir(root),
        controls_dir(root),
    ):
        sub.mkdir(parents=True, exist_ok=True)
    return root


def connect_ro(db_path: pathlib.Path, *, immutable: bool = False):
    """sqlite 只读连接（路径语义的家在此：文件路径 → 安全 URI）。

    路径 quote：含 ?/# 的路径会被 URI 语义截断参数（ro&immutable 静默丢失）。
    immutable=True 用于仓外参考原快照（不产生 -wal/-shm，issue #1 起纪律）：
    immutable 假设文件永不变——若库正在被写（残留 -wal/-shm/-journal 伴文件），
    无锁读会撕裂或漏读且不报错，连接前探测到伴文件即拒。
    """
    import sqlite3
    from urllib.parse import quote

    if immutable:
        # 伴文件判定要区分「有未落盘数据」与「残留」：非空 -wal（WAL 提交未
        # checkpoint）或非空 -journal（rollback journal 写事务进行中/崩溃残留）
        # = immutable 无锁读会撕裂或漏读，拒；空文件或只剩 -shm 索引 = 无数据
        # 风险的垃圾，放行。
        for suffix, desc in (
            ("-wal", "WAL 未落盘"),
            ("-journal", "rollback journal 进行中"),
        ):
            sidecar = pathlib.Path(f"{db_path}{suffix}")
            if sidecar.exists() and sidecar.stat().st_size > 0:
                raise ValueError(
                    f"参考原库有非空 {sidecar.name}（{desc}，含未落盘数据）——"
                    "immutable 快照读不安全，等写完或清理后再读"
                )
    suffix = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    return sqlite3.connect(f"file:{quote(str(db_path))}{suffix}", uri=True)
