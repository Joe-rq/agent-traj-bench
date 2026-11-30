#!/usr/bin/env python3
"""离线合成回归；不连接 WQ，临时文件不构成成果。"""
import pathlib
import subprocess
import tempfile
ROOT = pathlib.Path(__file__).resolve().parent
base = (ROOT / "fixtures/pending.md").read_text()
recognized = base.replace("outcome_class: pending", "outcome_class: recognized_factor").replace("counts_as_success: false", "counts_as_success: true").replace("ready_to_submit: false", "ready_to_submit: true").replace("human_confirmation: not_confirmed", "human_confirmation: confirmed").replace("decision_effect: await_platform_confirmation", "decision_effect: promote_to_factors").replace("schema_version:", "confirmation_ref: fixture-confirmation\nconfirmed_alpha_id: fixture-alpha\nconfirmed_evidence_ref: fixture-observation\nschema_version:")
replay_recognized = recognized.replace("candidate_source: generated", "candidate_source: replay")
# replay 走到人工确认是合法管道验证：counts=false 的 recognized 普通闸放行（发布门另拒）
replay_confirmed = replay_recognized.replace("counts_as_success: true", "counts_as_success: false")
cases = [
("pending", base, False, 0),
("pending-release", base, True, 1),
("recognized", recognized, True, 0),
("wrong-scope", base.replace("region: USA", "region: EUR"), False, 1),
("premature-success", base.replace("counts_as_success: false", "counts_as_success: true"), False, 1),
("failed-check", base.replace("check_status: passed", "check_status: failed"), False, 1),
("missing-confirmation", recognized.replace("confirmation_ref: fixture-confirmation\n", ""), True, 1),
("wrong-alpha", recognized.replace("confirmed_alpha_id: fixture-alpha", "confirmed_alpha_id: different"), True, 1),
("wrong-evidence", recognized.replace("confirmed_evidence_ref: fixture-observation", "confirmed_evidence_ref: old"), True, 1),
("duplicate-field", base.replace("region: USA", "region: USA\nregion: USA"), False, 1),
("wrong-metric", base.replace("primary_metric: ready_to_submit", "primary_metric: ACTIVE"), False, 1),
("replay-claimed-success", replay_recognized, False, 1),
("replay-release", replay_recognized, True, 1),
("replay-confirmed-valid", replay_confirmed, False, 0),
# issue #96 写/落：active 是下游指标——true 只属于 recognized（且过发布闸）
("recognized-active", recognized.replace("active: false", "active: true"), True, 0),
("active-on-pending", base.replace("active: false", "active: true"), False, 1),
]
with tempfile.TemporaryDirectory(prefix="wq-proto-") as temp:
    target = pathlib.Path(temp) / "fixture.md"
    for name, content, release, expected in cases:
        target.write_text(content)
        cmd = ["bash", str(ROOT / "check.sh")] + (["--release"] if release else []) + [str(target)]
        result = subprocess.run(cmd, capture_output=True, text=True)
        assert result.returncode == expected, (name, result.stdout, result.stderr)
        print("PASS", name)
    target.write_text(recognized)
    result = subprocess.run(["bash", str(ROOT / "check.sh"), "--release", str(target), str(target)], capture_output=True)
    assert result.returncode == 1
    print("PASS duplicate-record")
print("17 cases passed; synthetic evidence only.")

