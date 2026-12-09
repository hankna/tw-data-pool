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


def test_sector_sign_ignores_css_hyphen_and_keeps_unsigned_values(monkeypatch):
    """方向欄的 HTML 樣式名有連字號不算跌；沒有方向符號（空白、X）時數值照來源原樣（Codex 稽核 2026-12-09）。"""
    import datetime as dt
    import pytest
    from pool.sources import twse
    from pool.util import SourceError
    names = list(twse.SECTOR_ROWS)

    def table(mark_of):
        return {"tables": [{"data": [[n, "1,000.00", mark_of(i), "12.00", "1.20"] for i, n in enumerate(names)]}]}

    class Ctx:
        def d(self, _):
            return dt.date(2026, 12, 8)
    monkeypatch.setattr(twse, "_tsmc", lambda ctx, D: None)
    monkeypatch.setattr(twse, "_day", lambda ctx, path, q, D: table(lambda i: "<p class='text-red'>+</p>"))
    v, _ = twse.sector_idx(Ctx())
    assert all(x["chg"] == 12.0 and x["chg_pct"] == 1.2 for x in v.values() if isinstance(x, dict) and "chg" in x)
    monkeypatch.setattr(twse, "_day", lambda ctx, path, q, D: table(lambda i: "<p style='color:green'>-</p>"))
    v, _ = twse.sector_idx(Ctx())
    assert all(x["chg"] == -12.0 for x in v.values() if isinstance(x, dict) and "chg" in x)
    monkeypatch.setattr(twse, "_day", lambda ctx, path, q, D: {"tables": [{"data": [[n, "1,000.00", " ", "-12.00", "-1.20"] for n in names]}]})
    v, _ = twse.sector_idx(Ctx())
    assert all(x["chg"] == -12.0 for x in v.values() if isinstance(x, dict) and "chg" in x)
    monkeypatch.setattr(twse, "_day", lambda ctx, path, q, D: table(lambda i: "?"))
    with pytest.raises(SourceError):
        twse.sector_idx(Ctx())
