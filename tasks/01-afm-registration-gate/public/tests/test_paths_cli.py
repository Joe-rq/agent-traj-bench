"""run_root 锚定与 CLI 两命令的自动化测试（PR1 手动冒烟的固化）。"""

import errno
import os

import pytest
from conftest import run_cli

from afm import paths
from afm.cli._shared import _atomic_write


def test_atomic_write_never_writes_through_a_symlinked_temp_name(tmp_path, monkeypatch):
    """`afm design` 两命令共用的覆盖式落点：**写入侧**不跟随 symlink
    （与全仓共用 `safeio` 的写入部件；覆盖语义只在发布侧）。"""
    target = tmp_path / "design.md"
    outside = tmp_path / "outside.md"
    outside.write_text("外部文件原文", encoding="utf-8")
    monkeypatch.setattr(os, "urandom", lambda n: b"\x00" * n)
    tmp = tmp_path / f".{target.name}.tmp-{os.getpid()}-{'00' * 4}"
    tmp.symlink_to(outside)

    with pytest.raises(OSError) as excinfo:
        _atomic_write(target, "新内容")
    assert excinfo.value.errno == errno.EEXIST  # O_EXCL 开火，不是顺着 symlink 写
    assert outside.read_text(encoding="utf-8") == "外部文件原文"
    assert not target.exists()


def test_run_root_afm_marker(tmp_path, monkeypatch):
    """仓根判定：pyproject(name=afm) + .git 同时在场才算——只满足其一不算。"""
    nested = tmp_path / "proj" / "sub" / "dir"
    nested.mkdir(parents=True)
    (tmp_path / "proj" / "pyproject.toml").write_text('[project]\nname = "afm"\n')
    (tmp_path / "proj" / ".git").mkdir()

    monkeypatch.chdir(nested)
    monkeypatch.delenv(paths.ENV_RUN_DIR, raising=False)
    assert paths.run_root() == tmp_path / "proj" / "state" / "run"


def test_run_root_rejects_pyproject_without_git(tmp_path, monkeypatch):
    """有 afm pyproject 无 .git：不算仓根（嵌套副本造不出第二本账的一半）。"""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "afm"\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(paths.ENV_RUN_DIR, raising=False)
    with pytest.raises(SystemExit, match="仓根"):
        paths.run_root()


def test_run_root_rejects_other_project(tmp_path, monkeypatch):
    """别的 Python 项目（name != afm）：不算仓根。"""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "other"\n')
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(paths.ENV_RUN_DIR, raising=False)
    with pytest.raises(SystemExit, match="仓根"):
        paths.run_root()


def test_run_root_outside_repo_refuses(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(paths.ENV_RUN_DIR, raising=False)
    with pytest.raises(SystemExit, match="仓根"):
        paths.run_root()


def test_run_root_override_resolves_relative(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(paths.ENV_RUN_DIR, "relative/run")
    assert paths.run_root() == (tmp_path / "relative/run").resolve()


def test_cli_init_and_ledger(tmp_path, monkeypatch, capsys):
    """init → ledger 端到端（AFM_RUN_DIR 隔离）。"""
    run_dir = tmp_path / "run"
    monkeypatch.setenv(paths.ENV_RUN_DIR, str(run_dir))

    code, _ = run_cli("init")
    assert code == 0
    assert (run_dir / "ledger.db").exists()
    assert (run_dir / "observations").is_dir()
    assert (run_dir / "candidates").is_dir()
    assert (run_dir / "grants").is_dir()
    assert (run_dir / "controls").is_dir()  # issue #74：init 后运行目录要齐

    code, _ = run_cli("ledger")
    assert code == 0
    out = capsys.readouterr().out
    assert "结果落账：0 条" in out
    assert "无价值率：—" in out  # 分母 0 显示，不整行隐藏


def test_cli_ledger_missing_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "nope"))
    code, _ = run_cli("ledger")
    assert code == 2
    assert "台账不存在" in capsys.readouterr().err


def test_run_root_override_inside_repo_creates_and_ignored(tmp_path, monkeypatch):
    """覆盖目录在仓内且尚未创建：git check-ignore 的 cwd 用仓根（目录不存在
    时不 FileNotFoundError），init 正常完成。需要真 git 仓（check-ignore 才能判定）。"""
    import subprocess

    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "afm"\n')
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / ".gitignore").write_text("_tmp/\n")
    monkeypatch.chdir(project)
    monkeypatch.setenv(
        paths.ENV_RUN_DIR, str(project / "_tmp" / "20260907-fresh" / "run")
    )

    code, _ = run_cli("init")
    assert code == 0
    assert (project / "_tmp" / "20260907-fresh" / "run" / "ledger.db").exists()
