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
