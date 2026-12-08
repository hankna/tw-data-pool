"""Codex 稽核 2026-12-09 的回歸測試。"""
from pool import idx_weights


def test_summary_drops_sector_weights_when_industry_missing():
    rows = [{"code": str(i), "weight_pct": 20.0, "industry": ""} for i in range(5)]
    s = idx_weights.summary(rows)
    assert s["fin_pct"] is None and s["elec_pct"] is None and s["no_industry"] == 5
    rows[0]["industry"] = "半導體業"
    for r in rows[1:]:
        r["industry"] = "金融保險業"
    s = idx_weights.summary(rows)
    assert s["fin_pct"] is not None
