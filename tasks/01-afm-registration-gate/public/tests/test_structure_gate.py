"""结构闸的执行点与阳性对照（scripts/check-structure.sh）。

为什么存在：guard.sh 做了四期「体检生成 → 躺着没人调」的周期副本——一道没有
执行点的护栏不是护栏（2026-09-24 拍板提升为仓内唯一活本）。本文件把它接进
pytest 闸，并带上阳性对照：合成坏仓必须退非零，空过不算过——同型先例：
hypo / triage / firecheck / ci-cost 各带 selftest，这是第五个。
"""

import pathlib
import re
import subprocess

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "check-structure.sh"


def _gate(target: pathlib.Path) -> int:
    return subprocess.run(
        ["bash", str(SCRIPT), str(target)], capture_output=True, check=False
    ).returncode


def _file_exempt_lines() -> list[str]:
    """FILE_EXEMPT 块原文（路径<TAB>理由｜期限｜责任人）。"""
    text = SCRIPT.read_text(encoding="utf-8")
    _, _, rest = text.partition("FILE_EXEMPT=$(cat <<'EOF'\n")
    block, _, _ = rest.partition("\nEOF")
    return [ln for ln in block.splitlines() if ln.strip()]


def _mk_repo(
    root: pathlib.Path,
    *,
    rogue: str | None = None,
    wide: bool = False,
    long_src: int = 0,
    long_test: int = 0,
) -> pathlib.Path:
    """合成仓：git init + add 即可——闸读 git 索引，不需要提交。"""
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("print(1)\n")
    (root / "tests").mkdir()
    (root / "tests" / "t.py").write_text("def test_a():\n    assert 1\n")
    if rogue:
        (root / rogue).mkdir()
        (root / rogue / "f.py").write_text("x\n")
    if wide:
        # 放在 src/ 之内：顶层名称合法，单独烤「宽度」这条律
        for i in range(9):
            d = root / "src" / "wide" / f"d{i}"
            d.mkdir(parents=True)
            (d / "f.py").write_text("x\n")
    if long_src:
        (root / "src" / "big.py").write_text("y\n" * long_src)
    if long_test:
        (root / "tests" / "big_test.py").write_text("z\n" * long_test)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


def test_repo_green():
    """本仓过闸。文件级豁免见 FILE_EXEMPT，每条带期限与责任人。"""
    assert _gate(REPO) == 0


def test_fires_on_unregistered_top(tmp_path):
    """协议外顶层目录必须退非零。"""
    assert _gate(_mk_repo(tmp_path / "r", rogue="rogue")) == 1


def test_fires_on_wide_dir(tmp_path):
    """子目录数超上限（且顶层名称合法）必须退非零。"""
    assert _gate(_mk_repo(tmp_path / "r", wide=True)) == 1


def test_fires_on_long_src(tmp_path):
    """源码超 600 行必须退非零。"""
    assert _gate(_mk_repo(tmp_path / "r", long_src=700)) == 1


def test_tests_tier_allows_700_but_fires_on_3500(tmp_path):
    """tests 单列一档：700 行放行（源码档会拦），3500 行退非零。"""
    assert _gate(_mk_repo(tmp_path / "ok", long_test=700)) == 0
    assert _gate(_mk_repo(tmp_path / "bad", long_test=3500)) == 1


def test_file_exempt_entries_are_tracked():
    """僵尸豁免反向断言：FILE_EXEMPT 里的路径必须还在 git 索引。

    文件拆掉 / 改名后那行豁免必须删——留着它，闸就悄悄变宽
    （同 test_no_raw_tmp_write 白名单反向断言的教训）。
    """
    tracked = set(
        subprocess.run(
            ["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout.splitlines()
    )
    for line in _file_exempt_lines():
        path = line.split("\t")[0]
        assert path in tracked, f"僵尸豁免：{path} 不在 git 索引——删掉这行"


def test_file_exempt_entries_carry_deadline_and_owner():
    """没有期限的例外就是后门：每条豁免必须带「期限 YYYY-MM-DD」与责任人。"""
    for line in _file_exempt_lines():
        assert re.search(r"期限 20\d{2}-\d{2}-\d{2}", line), f"缺期限：{line}"
        assert "｜维护者" in line, f"缺责任人：{line}"
