"""tw-data-pool issue #23（2026-12-09 一個月 Codex 稽核）第 3、4、5、7 項的修正。"""
import datetime as dt

import pytest

from pool import derive as dv, digest as dg, history, optstruct as osx, validate
from pool import http as h
from pool.sources import taifex
from pool.util import SourceError

from test_history import _row


def test_int_field_blank_raises_source_error_not_type_error():
    assert taifex._i("1,234") == 1234
    for bad in (None, "", "-", "--"):
        with pytest.raises(SourceError):
            taifex._i(bad)


@pytest.mark.parametrize("name,v", [("vix", {"close": None, "close_1min_avg": 1.0, "chg": None}),
                                    ("vix", {"close": 0.0}), ("us_vix", {"close": None, "chg": 0.1}),
                                    ("pc_ratio", {"oi_pct": None, "vol_pct": 90.0, "put_oi": 1, "call_oi": 2}),
                                    ("pc_ratio", {"oi_pct": 120.0, "vol_pct": 90.0, "put_oi": None, "call_oi": 2})])
def test_required_fields_rejected(name, v):
    with pytest.raises(SourceError):
        validate.check(name, v, {})


def test_required_fields_ok():
    validate.check("vix", {"close": 18.5, "close_1min_avg": 18.4, "chg": 0.3}, {})
    validate.check("pc_ratio", {"oi_pct": 120.5, "vol_pct": None, "put_oi": 120, "call_oi": 100}, {})


class _Ctx:
    def __init__(self):
        self.items = {}


def _xcheck(monkeypatch, vals):
    """兩個來源都成功、對帳欄位取 vals 的情況下，resolve 的 xcheck 結果。"""
    fns = {}
    for vendor, x in zip(("A", "B"), vals):
        fns[vendor] = (lambda x: (lambda ctx: ({"close": 100.0, "f": x}, dt.date(2026, 12, 9))))(x)
    monkeypatch.setitem(dg.REG, "zz", fns)
    monkeypatch.setattr(dg, "chain", lambda name, cfg, policy: [("A", "A:x"), ("B", "B:x")])
    monkeypatch.setattr(validate, "check", lambda *a: None)
    return dg.resolve("zz", {"xcheck": {"field": "f", "tol": 0.5}}, _Ctx(), "p")


def test_xcheck_missing_value_is_not_a_match(monkeypatch):
    assert _xcheck(monkeypatch, (1.0, None))["xcheck"] == "n/a"
    assert _xcheck(monkeypatch, (1.0, 1.2))["xcheck"] == "match"
    e = _xcheck(monkeypatch, (1.0, 3.0))
    assert e["xcheck"] == "conflict" and e["status"] == "conflict"


def test_oi_change_counts_vanished_strikes():
    D = dt.date(2026, 11, 20)
    exp = dt.date(2026, 12, 16)
    r = lambda k, oi: {"contract": "202612", "cp": "put", "strike": float(k), "oi": oi, "settle": 1.0, "exp": exp}  # noqa: E731
    prev = [r(30000, 100), r(30500, 40), r(31000, 70)]
    cur = [r(30000, 120), r(31000, None)]                 # 30500 整列消失；31000 有列但未平倉缺值（不知道，不算）
    o = osx.oi_change(cur, prev, D)
    # 有未平倉的履約價不會在到期前下市：整列消失代表今天資料缺列，增減記為未知（Codex 事後覆核 #25）
    assert o["put_chg"] is None and o["vanished_rows"] == {"put": 1}
    rc = lambda k, oi: {**r(k, oi), "cp": "call"}  # noqa: E731
    both = osx.oi_change(cur + [rc(30000, 9)], prev + [rc(30000, 4)], D)
    assert both["put_chg"] is None and both["call_chg"] == 5          # 缺列只在賣權：買權照算（Codex 第 2 輪）
    assert osx.oi_change([r(30000, 120), r(30500, 40), r(31000, None)], prev, D)["put_chg"] == 20
    newk = osx.oi_change([r(30000, 100), r(30500, 40), r(31000, 70), r(31500, 15)], prev, D)
    assert newk["put_chg"] == 15                         # 新掛牌履約價以 0 為基期
    nxt = dict(r(30000, 5), contract="202701", exp=dt.date(2027, 1, 20))
    assert osx.oi_change([r(30000, 100), r(30500, 40), r(31000, 70), nxt], prev, D)["put_chg"] == 5   # 新月份不和舊月份抵銷


def test_cost_reversal_without_price_does_not_carry_old_cost():
    rows = [_row("d0", -100), _row("d1", -200, sell_px=22000)]
    nopx = dict(_row("d2", 50), buy_lots=0, buy_k=0)       # 反手翻多，當天買方均價缺
    assert history._cost(rows + [nopx]) == (50, None)
    later = rows + [nopx, _row("d3", 30, sell_px=21000),    # 減碼：仍不知道成本
                    _row("d4", 80, buy_px=18500)]          # 往多方加碼且有價：重新起算
    assert history._cost(later) == (80, 18500)
    keep = rows + [dict(_row("d2", -150), buy_lots=0, buy_k=0)]   # 同方向減碼缺價：成本不變
    assert history._cost(keep) == (-150, 21000)


def test_rv20_skips_nonpositive_close():
    rows = [{"date": "2026-11-%02d" % (i + 1), "close": 20000.0 + i} for i in range(21)]
    assert dv.derive(rows, 20020.0, None, "2026-11-21")["rv20_annual_pct"] is not None
    rows[10]["close"] = 0.0
    assert dv.derive(rows, 20020.0, None, "2026-11-21")["rv20_annual_pct"] is None


def test_rv20_needs_consecutive_trading_days():
    """無效列被略過後中間缺一天：有交易日清單時不算 RV20，不把跨日報酬當成單日報酬（Codex 事後覆核 #25）。"""
    days = [dt.date(2026, 10, 1) + dt.timedelta(days=i) for i in range(40)]
    days = [x for x in days if x.weekday() < 5]
    rows = [{"date": x.isoformat(), "close": 20000.0 + i * 3} for i, x in enumerate(days)]
    d = days[-1].isoformat()
    assert dv.derive(rows, 20100.0, None, d, days)["rv20_annual_pct"] is not None
    gap = rows[:-5] + rows[-4:]                                         # 倒數第 5 個交易日缺
    assert len([r for r in gap if r["date"] <= d]) >= 21
    assert dv.derive(gap, 20100.0, None, d, days)["rv20_annual_pct"] is None
    assert dv.derive(gap, 20100.0, None, d)["rv20_annual_pct"] is not None   # 不給日曆時維持原行為


def test_taiex_hist_side_written_only_after_main_item_ok(tmp_path):
    from pool.run import update_series
    from pool.store import Store
    st = Store(tmp_path)
    side = {"taiex_hist": [("2026-11-17", 20000.0, 20100.0, 19900.0, 20050.0, 3000.0),
                           ("2026-11-18", 0.0, 0.0, 0.0, 0.0, 0.0),                # 無效列放在主項目以外的日期
                           ("2026-11-14", None, None, None, 19980.0, None)]}       # 只有收盤：照收
    update_series(st, {"taiex": {"status": "missing"}}, side, "2026-11-19T15:00:00+08:00")
    assert st.rows("taiex_daily") == []                                       # 主項目沒過：不寫側帶歷史
    ok = {"taiex": {"status": "ok", "asof": "2026-11-19",
                    "v": {"open": 20060.0, "high": 20200.0, "low": 20000.0, "close": 20150.0, "turnover_bn": 3100.0}}}
    update_series(st, ok, side, "2026-11-19T15:00:00+08:00")
    got = {r["date"]: r for r in st.rows("taiex_daily")}
    assert set(got) == {"2026-11-14", "2026-11-17", "2026-11-19"}        # 收盤 0 的 11-18 沒有寫入
    assert float(got["2026-11-19"]["close"]) == 20150.0 and float(got["2026-11-14"]["close"]) == 19980.0


def _http(monkeypatch, auth_code, anon):
    calls = []

    def fake_json(self, url, params=None, headers=None):
        calls.append(dict(headers or {}))
        if headers and "Authorization" in headers:
            raise h.HttpStatus(auth_code)
        if anon is None:
            raise SourceError("免金鑰也失敗")
        return anon
    monkeypatch.setattr(h.Http, "json", fake_json)
    return h.Http(token="T"), calls


def test_finmind_403_on_one_dataset_keeps_token(monkeypatch):
    c, calls = _http(monkeypatch, 403, None)            # 資料集不在方案內：免金鑰也失敗
    with pytest.raises(SourceError):
        c.finmind("SponsorOnly", None, "2026-01-01", "2026-01-02")
    assert c.token_state != "invalid"
    c, _ = _http(monkeypatch, 401, None)                # 401：確定是金鑰被拒
    with pytest.raises(SourceError):
        c.finmind("X", None, "2026-01-01", "2026-01-02")
    assert c.token_state == "invalid"
