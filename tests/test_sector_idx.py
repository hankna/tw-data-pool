"""D1：類股與排除型指數（sector_idx）以 2026-11-20 的真實回應驗證。"""
import tempfile
from pool import calendar as cal, run as runmod
from pool.store import Store
from tests.fixture_http import FixtureHttp

NOW = cal.parse_now("2026-11-21T07:15:00")
EXP = {  # 收盤, 漲跌幅%
    "fin": (3215.57, -5.82), "elec": (2202.44, -6.26), "xfe": (14207.67, -6.36),
    "xf": (31572.47, -6.27), "xe": (22637.70, -6.12),
}


def _run():
    d = tempfile.mkdtemp()
    st = Store(d)
    return runmod.run(FixtureHttp(), st, NOW, trigger="test"), st


def test_sector_idx_values():
    out, st = _run()
    e = out["items"]["sector_idx"]
    assert e["status"] == "ok" and e["asof"] == "2026-11-20"
    for k, (close, pct) in EXP.items():
        assert abs(e["v"][k]["close"] - close) < 0.005, k
        assert abs(e["v"][k]["chg_pct"] - pct) < 0.005, k


def test_sector_series_written():
    _, st = _run()
    rows = st.rows("sector_daily")
    assert len(rows) == 1 and rows[0]["date"] == "2026-11-20"
    assert float(rows[0]["fin_close"]) == 3215.57 and float(rows[0]["xe_pct"]) == -6.12


def test_tsmc_optional_and_parsed():
    from pool.sources import twse

    class Ctx:
        def __init__(self, data):
            self.http = type("H", (), {"json": lambda s, u, p=None: {"stat": "OK", "data": data}})()

    import datetime as dt
    D = dt.date(2026, 12, 3)
    row = ["115/12/03", "1", "1", "2,300.00", "2,330.00", "2,280.00", "2,315.00", "+5.00", "1", ""]
    t = twse._tsmc(Ctx([row]), D)
    assert t == {"close": 2315.0, "chg": 5.0, "chg_pct": 0.22}
    row[7] = "-30.00"
    assert twse._tsmc(Ctx([row]), D)["chg_pct"] == -1.28
    assert twse._tsmc(Ctx([]), D) is None                       # 查無當日：略過，不丟錯
    assert twse._tsmc(Ctx(None), D) is None                     # data: null：略過，不丟 TypeError
    assert twse._tsmc(Ctx(["bad", None, 5]), D) is None         # 列格式異常：略過
    assert "tsmc" not in _run()[0]["items"]["sector_idx"]["v"]  # 樣本沒有 STOCK_DAY：五個指數照常、少台積電


def test_backfill_errors_do_not_abort_run(monkeypatch):
    # 補抓程序（taiex_long 回補、權重更新）任何例外都不得中止整次 run，既有項目與衍生值照常輸出
    from pool import history, idx_weights

    def boom(*a, **k):
        raise OSError("磁碟寫入失敗")

    monkeypatch.setattr(history, "ensure_taiex_long", boom)
    monkeypatch.setattr(idx_weights, "ensure", lambda *a, **k: (_ for _ in ()).throw(ValueError("日期解析錯誤")))
    out, st = _run()
    assert out["items"]["taiex"]["status"] == "ok" and out["items"]["sector_idx"]["status"] == "ok"
    assert "fi_cost" in out["derived"]


def test_series_write_failure_does_not_abort_run(monkeypatch):
    # 新增序列（taiex_long、sector_daily）的每日寫入失敗，其他序列與項目照常更新
    orig = Store.upsert

    def flaky(self, name, rows):
        if name in ("taiex_long", "sector_daily"):
            raise OSError("寫入失敗")
        return orig(self, name, rows)

    monkeypatch.setattr(Store, "upsert", flaky)
    out, st = _run()
    assert out["items"]["taiex"]["status"] == "ok"
    assert len(st.rows("taiex_daily")) >= 1


def test_abnormal_tsmc_is_dropped_but_five_indexes_kept():
    from pool import validate
    base = {k: {"close": 100.0, "chg_pct": 1.0} for k in ("fin", "elec", "xfe", "xf", "xe")}
    v = dict(base, tsmc={"close": 2000.0, "chg": 300.0, "chg_pct": 15.0})
    validate.check("sector_idx", v, {})
    assert "tsmc" not in v and set(v) == set(base)                 # 台積電異常只略過該欄
    ok = dict(base, tsmc={"close": 2000.0, "chg": 10.0, "chg_pct": 0.5})
    validate.check("sector_idx", ok, {})
    assert "tsmc" in ok
    bad = dict(base, fin={"close": 100.0, "chg_pct": 20.0})
    import pytest
    from pool.util import SourceError
    with pytest.raises(SourceError):                               # 必填指數異常仍拒絕
        validate.check("sector_idx", bad, {})


def test_tsmc_bad_types_do_not_break_five_indexes():
    from pool import validate
    base = {k: {"close": 100.0, "chg_pct": 1.0} for k in ("fin", "elec", "xfe", "xf", "xe")}
    for bad in (None, "x", [], {"close": None, "chg_pct": 1.0}, {"close": "2000", "chg_pct": 1.0},
                {"close": 2000.0, "chg_pct": None}, {"close": float("nan"), "chg_pct": 1.0},
                {"close": 2000.0, "chg_pct": float("inf")}, {"close": True, "chg_pct": 1.0}, {"close": 2000.0}):
        v = dict(base, tsmc=bad)
        validate.check("sector_idx", v, {})
        assert "tsmc" not in v and set(v) == set(base)


def test_tsmc_requires_all_three_fields_and_huge_int_is_safe():
    from pool import validate
    base = {k: {"close": 100.0, "chg_pct": 1.0} for k in ("fin", "elec", "xfe", "xf", "xe")}
    good = {"close": 2000.0, "chg": 10.0, "chg_pct": 0.5}
    bads = [{"close": 2000.0, "chg_pct": 0.5}, dict(good, chg=float("nan")), dict(good, chg=float("inf")),
            dict(good, chg=None), dict(good, chg="1"), dict(good, chg=True),
            dict(good, close=10 ** 400), dict(good, chg_pct=10 ** 400)]
    for bad in bads:
        v = dict(base, tsmc=bad)
        validate.check("sector_idx", v, {})                         # 不丟 OverflowError，也不連累五個指數
        assert "tsmc" not in v and set(v) == set(base)
    v = dict(base, tsmc=dict(good))
    validate.check("sector_idx", v, {})
    assert v["tsmc"] == good
