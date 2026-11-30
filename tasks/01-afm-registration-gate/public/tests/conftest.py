"""测试共享件。

run_cli 收敛（issue #14 PR2 挂账 → PR3 兑现）：此前 test_paths_cli /
test_pr2_cli / test_design_space / test_suggest 各持一份同定义（PR1 时代起
复制四份）——单源于此，新测试直接用，不再复制。
run_dir 同理（issue #74 起多个使用者）。

⚠️ **`tests/test_pr3_executor.py` 另有一支同名 `run_dir`**——语义**不同**
（`ensure_dirs()` + `Store(official_only=False)`，要放行回环 Location）。
同文件内它会**遮蔽**本支，那是 pytest 的正常行为；要的是本支就别在那个文件里用。
两支合并需先拉平语义，不在本 PR 范围。"""

import pytest

from afm import paths
from afm.cli import build_parser


def run_cli(*argv):
    """CLI 入口（argparse 函数直调；main 会 sys.exit，不走它）。"""
    args = build_parser().parse_args(list(argv))
    return args.func(args), args


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    """隔离运行目录（AFM_RUN_DIR 指向 tmp）并建账。"""
    monkeypatch.setenv(paths.ENV_RUN_DIR, str(tmp_path / "run"))
    run_cli("init")
    return tmp_path / "run"
