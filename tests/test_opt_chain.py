"""D1：opt_struct.chain（錨點月選、次月選、最近週選；±15% 結算價列＋完整未平倉 oi_full）。"""
import datetime as dt
import tempfile
from pool import calendar as cal, run as runmod, optstruct as O
from pool.store import Store
from tests.fixture_http import FixtureHttp


def _rows(contract, exp, F=20000, strikes=range(14000, 26001, 500), far_oi=None):
    out = []
    for k in strikes:
        for cp in ("call", "put"):
            intr = max(F - k, 0) if cp == "call" else max(k - F, 0)
            oi = (far_oi or {}).get((k, cp), 10)
            out.append({"contract": contract, "cp": cp, "strike": float(k), "settle": float(intr + 50), "oi": oi, "exp": exp})
    return out


def test_fixture_day_chain_shape():
    out = runmod.run(FixtureHttp(), Store(tempfile.mkdtemp()), cal.parse_now("2026-11-21T07:15:00"), trigger="t")
    c = out["items"]["opt_struct"]["v"]["chain"]
    assert c["anchor"]["contract"] == "202612" and c["anchor"]["exp"] == "2026-12-16"   # 11/18 的月選已到期
    assert c["next"]["contract"] == "202701"
    assert c["weekly"]["contract"].startswith("202611W")
    for k in ("anchor", "next", "weekly"):
        s = c[k]
        band = {r[0] for r in s["rows"]}
        assert band and all(abs(x - s["F"]) <= 0.15 * s["F"] for x in band)
        assert band <= {r[0] for r in s["oi_full"]} and len(s["oi_full"]) > len(s["rows"])
    # oi_full 合計＝逐履約價全部未平倉（不是截短後的合計）
    oi = out["items"]["opt_struct"]["v"]["oi"]
    assert sum(r[1] for r in c["anchor"]["oi_full"]) <= oi["call_oi"]


def test_day_before_settlement_still_has_anchor():
    d = dt.date(2026, 12, 15)                      # 結算日 12/16 前一天：month（≥5 交易日）早已換月，anchor 不能換
    rows = _rows("202612", dt.date(2026, 12, 16)) + _rows("202701", dt.date(2027, 1, 20))
    b = O.chain_block(rows, d)
    assert b["anchor"]["contract"] == "202612" and b["next"]["contract"] == "202701" and b["weekly"] is None
    assert O.chain_block(rows, dt.date(2026, 12, 16))["anchor"]["contract"] == "202701"   # 結算當天已到期


def test_out_of_band_oi_kept_in_oi_full():
    far = {(14000, "call"): 99999}                 # 遠期價 20000 的 −30%：不在 ±15% 內，但在帶內結算時買權也有給付
    s = O.chain_block(_rows("202612", dt.date(2026, 12, 16), far_oi=far), dt.date(2026, 12, 15))["anchor"]
    assert 14000 not in {r[0] for r in s["rows"]}
    assert [14000, 99999, 10] in s["oi_full"]


def test_dialog_profile_reads_new_items(tmp_path):
    import json
    from tests.test_more import pool_read
    d = tempfile.mkdtemp()
    runmod.run(FixtureHttp(), Store(d), cal.parse_now("2026-11-20T18:00:00"), trigger="t")
    f = str(tmp_path / "pool.json")
    code = pool_read.main(["--profile", "dialog", "--date", "2026-11-20", "--out", f, "--data-dir", d,
                           "--now", "2026-11-20T19:07:00"], http=FixtureHttp())
    r = json.loads(open(f, encoding="utf-8").read())
    assert code in (0, 1)
    assert r["items"]["sector_idx"]["status"] == "ok" and r["items"]["sector_idx"]["via"] in ("pool", "direct")
    assert r["items"]["opt_struct"]["v"]["chain"]["anchor"]["contract"] == "202612"
