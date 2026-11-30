"""登记闸的字段核验要认关键字参数（021 批 formulate，2026-11-27）。

实证：`bucket(rank(x), range="0,1,0.2")` 被判「字段池里查无 `range`」而拒登记
（dry-run rc=1），桶内再排名的控制腿因此登记不了。判据改正本在
`registration._IDENT_CALL_RE`；这里钉三件事：关键字参数名不算字段 ·
比较运算两侧仍是字段 · 真的幻觉字段照样拒。另有一条走 CLI 的端到端用例。
"""

import pytest
from conftest import run_cli

from afm import datafields, registration

BUCKET = (
    "group_rank(group_rank(returns / close, industry), "
    'bucket(rank(close), range="0,1,0.2"))'
)
ORIGIN = "合成卡 smoke#1｜设计摘要 _tmp/smoke/design.md"


@pytest.fixture
def field_pool(run_dir):
    """合成字段池：2 个 MATRIX + 1 个 GROUP（写法同 `test_candidate_cli.py`）。"""

    def field(fid, ftype, desc):
        return datafields.DataField(
            id=fid,
            type=ftype,
            dataset="pv1",
            description=desc,
            dataset_name="Price Volume",
            subcategory_name="price",
            coverage=0.9,
            user_count=1,
            alpha_count=2,
            date_created="2020-01-01",
        )

    cache = datafields.DatafieldsCache(
        fetched_at="2026-01-01T00:00:00Z",
        fields=[
            field("returns", "MATRIX", "日收益"),
            field("close", "MATRIX", "收盘价"),
            field("industry", "GROUP", "行业分组"),
        ],
    )
    datafields.save_cache(cache)
    return {f.id: f for f in cache.fields}


def test_keyword_argument_is_not_a_field():
    fields, non_fields = registration.split_identifiers(BUCKET)
    assert sorted(fields) == ["close", "close", "industry", "returns"]
    # 函数名必须在非字段位；关键字参数名可以并列保留，也可以由实现直接丢弃
    # （仓库内唯一调用方 `check_fields` 只用第一个返回值）。
    assert {"group_rank", "bucket", "rank"} <= set(non_fields)
    assert set(non_fields) <= {"group_rank", "bucket", "rank", "range"}


def test_bucket_expression_passes_field_check(field_pool):
    unknown, known, groups, n_field_tokens = registration.check_fields(
        BUCKET, field_pool
    )
    assert unknown == []
    assert known == ["close", "industry", "returns"]
    assert groups == ["industry"]
    assert n_field_tokens == 4


@pytest.mark.parametrize("op", ["==", ">=", "<=", "!=", ">", "<"])
def test_comparison_sides_are_still_fields(op):
    """`==` 不是关键字参数：比较符两侧仍按字段核（写错字段名照样要拒）。"""
    fields, non_fields = registration.split_identifiers(
        f"trade_when(returns {op} close, rank(returns), -1)"
    )
    assert fields == ["returns", "close", "returns"]
    assert non_fields == ["trade_when", "rank"]


def test_unknown_field_still_rejected(field_pool):
    unknown, *_ = registration.check_fields(
        'bucket(rank(nonexistent_field), range="0,1,0.2")', field_pool
    )
    assert unknown == ["nonexistent_field"]


def test_dry_run_accepts_bucket_expression(field_pool, tmp_path, capsys):
    """端到端：`--dry-run` 过字段核验；解析器不认 `bucket` 只报「未覆盖」，不拒。"""
    expr = tmp_path / "expr.txt"
    expr.write_text(BUCKET + "\n", encoding="utf-8")
    settings = tmp_path / "settings.json"
    settings.write_text("{}\n", encoding="utf-8")
    code, _ = run_cli(
        "candidate",
        "register",
        "--expr-file",
        str(expr),
        "--origin-ref",
        ORIGIN,
        "--source",
        "skill_designed",
        "--settings-file",
        str(settings),
        "--dry-run",
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "字段核验 = 3 个全部在池" in out
    assert "本地形态 = " in out and "未覆盖" in out
    assert "candidate_id = CAND-v1-" in out
