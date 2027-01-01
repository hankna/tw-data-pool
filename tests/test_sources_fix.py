"""資料不齊的三個根因修正（2026-12-03）：
1. 期交所 OpenAPI 隔天早上才換日 → 外資期貨成交（fut_flow）、散戶多空比（fut_retail）當晚改用官網下載。
2. 美債殖利率只靠 FinMind、晚一到兩天 → 美國財政部官方檔優先。
3. 美股 VIX 只靠 FinMind → Cboe 官方檔優先。
另：FinMind 美股資料 06:32 之後才上線，時刻表補上 07:12～08:42 四個時段（test_schedule.py）。
"""
import datetime as dt
import tempfile

import pytest

from pool import calendar as cal, digest as dg, http as http_mod, run as runmod
from pool.sources import Ctx, cboe, taifex, ustreasury
from pool.store import Store
from pool.util import NotYet, SourceError
from tests.fixture_http import FixtureHttp
from tests.test_golden import GOLD, NOW

CSV_SRC = "TAIFEX:futContractsDateDown"


class StaleOpenApi(FixtureHttp):
    """OpenAPI 還停在前一交易日（實際情形：當天 15:31 官網下載已有當日，OpenAPI 仍是前一日）。"""

    def json(self, url, params=None):
        rows = super().json(url, params)
        if "MajorInstitutionalTradersDetailsOfFutures" in url:
            rows = [dict(r, Date="20261119") for r in rows]
        return rows


def _csv_calls(http):
    return sum(1 for c in http.calls if c[0] == "bytes" and "futContractsDateDown" in c[1])


@pytest.mark.parametrize("make", [StaleOpenApi, lambda: FixtureHttp(off={"openapi.taifex.com.tw"})],
                         ids=["openapi-stale", "openapi-down"])
def test_futures_items_use_official_download_when_openapi_lags(make):
    base = runmod.run(FixtureHttp(), Store(tempfile.mkdtemp()), NOW, trigger="test")["items"]
    out = runmod.run(make(), Store(tempfile.mkdtemp()), NOW, trigger="test")["items"]
    for k in ("fut_inst", "fut_flow", "fut_retail"):
        assert out[k]["status"] == "ok" and out[k]["asof"] == "2026-11-20", k
        assert out[k]["v"] == base[k]["v"], k                # 與 OpenAPI 同一份資料，數字完全相同
        assert "_src" not in out[k]["v"]
        assert "openapi" in base[k]["src"]
    assert out["fut_inst"]["v"] == GOLD["items"]["fut_inst"]["v"]
    assert out["fut_inst"]["src"] == CSV_SRC and out["fut_flow"]["src"] == CSV_SRC
    assert out["fut_retail"]["src"] == CSV_SRC + "+futDataDown"


def _three(http, now="2026-11-20T16:17:00"):
    ctx = Ctx(http=http, cal={"tw_last": "2026-11-20", "tw_prev": "2026-11-19"}, now=cal.parse_now(now))
    res = {}
    for fn in (taifex.fut_inst, taifex.fut_flow, taifex.fut_retail):
        try:
            res[fn.__name__] = fn(ctx)[0]
        except (NotYet, SourceError) as e:
            res[fn.__name__] = e
    return res


def test_openapi_current_keeps_openapi_and_skips_download():
    http = FixtureHttp()
    res = _three(http)
    assert all(isinstance(v, dict) and "_src" not in v for v in res.values())
    assert _csv_calls(http) == 0


def test_one_decision_per_run_shared_by_three_items():
    http = StaleOpenApi()
    res = _three(http)
    assert all(isinstance(v, dict) for v in res.values()) and _csv_calls(http) == 1
    assert res["fut_flow"]["_src"] == CSV_SRC


def test_both_taifex_sources_not_ready_stays_pending_and_fut_inst_falls_back():
    class Neither(StaleOpenApi):
        def bytes(self, url, params=None, post=None):
            if "futContractsDateDown" in url:
                self.calls.append(("bytes", url))
                return "查無資料".encode("big5")
            return super().bytes(url, params, post)
    res = _three(Neither())
    assert all(isinstance(v, NotYet) for v in res.values())      # 還沒公布，不是來源失敗
    out = runmod.run(Neither(), Store(tempfile.mkdtemp()), cal.parse_now("2026-11-20T16:17:00"), trigger="test")["items"]
    base = runmod.run(FixtureHttp(), Store(tempfile.mkdtemp()), NOW, trigger="test")["items"]     # 2027-01-01 起三項都有 FinMind 備援
    for k in ("fut_flow", "fut_retail"):
        assert out[k]["status"] == "ok" and out[k]["src"].startswith("FinMind") and out[k]["v"] == base[k]["v"], k
    assert out["fut_inst"]["status"] == "ok" and out["fut_inst"]["src"].startswith("FinMind")


def test_openapi_down_and_download_empty_reports_the_failure():
    class DownAndEmpty(FixtureHttp):
        def bytes(self, url, params=None, post=None):
            if "futContractsDateDown" in url:
                return b""
            return super().bytes(url, params, post)
    res = _three(DownAndEmpty(off={"openapi.taifex.com.tw"}))
    assert all(isinstance(v, SourceError) for v in res.values())


def test_official_download_not_used_before_publication_time():
    ctx = Ctx(http=StaleOpenApi(), cal={"tw_last": "2026-11-20", "tw_prev": "2026-11-19"},
              now=cal.parse_now("2026-11-20T14:30:00"))
    with pytest.raises(NotYet):
        taifex.fut_flow(ctx)
    assert not any("futContractsDateDown" in c[1] for c in ctx.http.calls if c[0] == "bytes")


# ---- 美國財政部、Cboe（樣本為 2026-12-03 實測的回應內容）----
UST = (b'Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr","7 Yr","10 Yr","20 Yr","30 Yr"\n'
       b"12/02/2026,4.29,4.31,4.30,4.33,4.45,4.52,4.72,4.86,4.88,4.91,4.98,5.07,5.46,5.42\n"
       b"12/01/2026,4.30,4.32,4.30,4.32,4.41,4.52,4.69,4.84,4.85,4.89,4.96,5.06,5.46,5.41\n")
VIX = (b"DATE,OPEN,HIGH,LOW,CLOSE\n01/02/1990,17.240000,17.240000,17.240000,17.240000\n"
       b"11/30/2026,23.260000,24.080000,21.490000,21.960000\n12/01/2026,21.370000,21.410000,19.100000,19.260000\n"
       b"12/02/2026,19.860000,19.930000,18.190000,18.380000\n")


class Us:
    def __init__(self, files):
        self.files, self.calls = files, []

    def bytes(self, url, params=None, post=None):
        self.calls.append(url)
        for k, v in self.files.items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return v
        raise SourceError("無樣本")


def _ctx(files, us_last="2026-12-02", now="2026-12-03T05:12:00"):
    return Ctx(http=Us(files), cal={"us_last": us_last}, now=cal.parse_now(now))


def test_treasury_yield_latest_and_change_in_bp():
    v, asof = ustreasury.us_yield(_ctx({"rates-2026.csv": UST}))
    assert asof == dt.date(2026, 12, 2)
    assert v == {"y10": 5.07, "y10_chg_bp": 1.0, "y2": 4.86, "y2_chg_bp": 2.0}


def test_treasury_not_published_yet_then_holiday_rule():
    old = UST.replace(b"12/02/2026,4.29,4.31,4.30,4.33,4.45,4.52,4.72,4.86,4.88,4.91,4.98,5.07,5.46,5.42\n", b"")
    old += b"11/30/2026,4.31,4.33,4.31,4.33,4.42,4.53,4.70,4.85,4.86,4.90,4.97,5.08,5.47,5.43\n"
    with pytest.raises(NotYet):
        ustreasury.us_yield(_ctx({"rates-2026.csv": old}))
    # 過了期限（X+1 日 15:00）仍沒有：視為該日債市休市，採最新一筆
    v, asof = ustreasury.us_yield(_ctx({"rates-2026.csv": old}, now="2026-12-03T15:05:00"))
    assert asof == dt.date(2026, 12, 1) and v["y10"] == 5.06 and v["y10_chg_bp"] == -2.0


def test_treasury_ignores_rows_after_target_day():
    # 05:00 前執行時目標日還是前一天，檔案卻已有更新的一列：只取目標日（含）以前
    v, asof = ustreasury.us_yield(_ctx({"rates-2026.csv": UST + b"11/30/2026,4,4,4,4,4,4,4,4.85,4,4,4,5.08,5,5\n"},
                                       us_last="2026-12-01", now="2026-12-03T04:58:00"))
    assert asof == dt.date(2026, 12, 1) and v == {"y10": 5.06, "y10_chg_bp": -2.0, "y2": 4.84, "y2_chg_bp": -1.0}


def test_treasury_first_day_of_year_reads_previous_year_file():
    y27 = UST.split(b"\n")[0] + b"\n01/04/2027,4,4,4,4,4,4,4,4.80,4,4,4,5.00,5,5\n"
    v, asof = ustreasury.us_yield(_ctx({"rates-2027.csv": y27, "rates-2026.csv": UST}, us_last="2027-01-04",
                                       now="2027-01-05T05:12:00"))
    assert asof == dt.date(2027, 1, 4) and v["y10_chg_bp"] == -7.0 and v["y2_chg_bp"] == -6.0


def test_treasury_changed_layout_is_a_source_error():
    with pytest.raises(SourceError):
        ustreasury.us_yield(_ctx({"rates-2026.csv": b"<!doctype html><title>404 Page not found</title>"}))
    with pytest.raises(SourceError):
        ustreasury.parse(b"Date,2 Year,10 Year\n12/02/2026,4.86,5.07\n")


def test_cboe_vix_close_and_change():
    v, asof = cboe.us_vix(_ctx({"VIX_History.csv": VIX}))
    assert asof == dt.date(2026, 12, 2) and v == {"close": 18.38, "chg": -0.88}
    with pytest.raises(NotYet):
        cboe.us_vix(_ctx({"VIX_History.csv": VIX.rsplit(b"12/02/2026", 1)[0]}))
    with pytest.raises(SourceError):
        cboe.us_vix(_ctx({"VIX_History.csv": b"<html></html>"}))


def test_official_us_sources_come_first_and_finmind_is_fallback():
    cat = dg.load_catalog()
    assert dg.chain("us_yield", cat["items"]["us_yield"], "official_first")[0][0] == "USTreasury"
    assert dg.chain("us_vix", cat["items"]["us_vix"], "official_first")[0][0] == "CBOE"
    assert [v for v, _ in dg.chain("us_yield", cat["items"]["us_yield"], "official_first")][-1] == "FinMind"
    assert {"home.treasury.gov", "cdn-api.cboe.com"} <= http_mod.ALLOWED
    assert cboe.URL.split("/")[2] in http_mod.ALLOWED and ustreasury.URL.split("/")[2] in http_mod.ALLOWED

    class WithUs(FixtureHttp):       # 樣本日 2026-11-20：兩個官方檔都有當日 → 用官方；golden 測試則是官方檔不存在 → FinMind
        def bytes(self, url, params=None, post=None):
            if "par-yield-curve-rates-2026.csv" in url:
                return UST.split(b"\n")[0] + b"\n11/20/2026,4,4,4,4,4,4,4,4.63,4,4,4,4.92,5,5\n11/19/2026,4,4,4,4,4,4,4,4.76,4,4,4,5.04,5,5\n"
            if "VIX_History.csv" in url:
                return b"DATE,OPEN,HIGH,LOW,CLOSE\n11/19/2026,1,1,1,28.440000\n11/20/2026,1,1,1,35.890000\n"
            return super().bytes(url, params, post)
    out = runmod.run(WithUs(), Store(tempfile.mkdtemp()), NOW, trigger="test")
    y, x = out["items"]["us_yield"], out["items"]["us_vix"]
    assert (y["status"], y["src"], y["asof"]) == ("ok", "USTreasury:par-yield-curve-rates", "2026-11-20")
    assert y["v"] == GOLD["items"]["us_yield"]["v"]
    assert (x["status"], x["src"]) == ("ok", "CBOE:VIX_History.csv") and x["v"] == GOLD["items"]["us_vix"]["v"]


def test_us_index_waits_for_finmind_publication_time():
    # 06:35 時 FinMind 美股尚未上線（預計 07:05）：不呼叫來源、標 pending；殖利率與 VIX 的預計時間已到
    http = FixtureHttp()
    out = runmod.run(http, Store(tempfile.mkdtemp()), cal.parse_now("2026-11-21T06:35:00"), trigger="test")
    assert out["items"]["us_index"]["status"] == "pending" and out["items"]["us_stock"]["status"] == "pending"
    assert out["items"]["us_yield"]["status"] == "ok" and out["items"]["us_vix"]["status"] == "ok"
    assert not any(c[0] == "fm" and c[2] == "^GSPC" for c in http.calls)


# ---- 外資期貨成交與散戶多空的 FinMind 備援（2027-01-01 期交所連續 403）。樣本是 2026-11-20 的真實回應 ----
class _Edit(FixtureHttp):
    """期交所全部失效；edit(dataset, data_id, rows) 改 FinMind 的列。"""
    def __init__(self, edit=lambda ds, i, rows: rows):
        super().__init__(off={"taifex.com.tw"})
        self.edit = edit

    def finmind(self, ds, i, a, b):
        return self.edit(ds, i, [dict(r) for r in super().finmind(ds, i, a, b)])


def _ctx2(http):
    return Ctx(http=http, cal={"tw_last": "2026-11-20", "tw_prev": "2026-11-19"}, now=cal.parse_now("2026-11-20T17:32:00"))


def test_exchange_refused_gives_identical_values_from_finmind():
    base = runmod.run(FixtureHttp(), Store(tempfile.mkdtemp()), NOW, trigger="test")["items"]
    out = runmod.run(_Edit(), Store(tempfile.mkdtemp()), NOW, trigger="test")["items"]
    for k in ("fut_flow", "fut_retail", "large_traders"):
        assert out[k]["v"] == base[k]["v"] and out[k]["src"].startswith("FinMind") and "openapi" in base[k]["src"], k


def _set(ds, i, who, **kw):
    def f(d, j, rows):
        for r in rows:
            if (d, j) == (ds, i) and r["date"] == "2026-11-20" and (who is None or r.get("institutional_investors") == who):
                r.update(kw)
        return rows
    return f


INST, DAILY = "TaiwanFuturesInstitutionalInvestors", "TaiwanFuturesDaily"


@pytest.mark.parametrize("edit,err", [
    (_set(INST, "TX", "外資", long_deal_volume=-1), SourceError), (_set(INST, "TX", "外資", long_deal_volume="118873"), SourceError),
    (_set(INST, "TX", "外資", long_deal_amount=None), SourceError), (_set(INST, "TX", "外資", long_deal_volume=0), NotYet),
    (_set(INST, "TX", "投信", institutional_investors="外資"), SourceError), (_set(INST, "TX", "投信", futures_id="MTX"), SourceError),
    (lambda d, i, rows: [r for r in rows if r.get("institutional_investors") != "投信"], NotYet),
    (lambda d, i, rows: [r for r in rows if r["date"] != "2026-11-20"], NotYet)],
    ids=["negative", "text", "blank", "zero", "duplicate", "other-product", "missing-one", "no-day"])
def test_finmind_flow_refuses_bad_rows(edit, err):
    from pool.sources import finmind
    with pytest.raises(err):
        finmind.fut_flow(_ctx2(_Edit(edit)))


@pytest.mark.parametrize("edit,err", [
    (_set(DAILY, "TMF", None, open_interest=0), NotYet), (_set(DAILY, "MTX", None, open_interest=1.5), SourceError),
    (lambda d, i, rows: rows + rows if (d, i) == (DAILY, "MTX") else rows, SourceError),
    (lambda d, i, rows: [] if (d, i) == (INST, "TMF") else rows, NotYet)],
    ids=["oi-not-yet", "fraction", "duplicate", "tmf-missing"])
def test_finmind_retail_is_all_or_nothing(edit, err):
    from pool.sources import finmind
    with pytest.raises(err):
        finmind.fut_retail(_ctx2(_Edit(edit)))


LARGE = "TaiwanFuturesOpenInterestLargeTraders"


@pytest.mark.parametrize("edit,err", [
    (lambda d, i, rows: [r for r in rows if r.get("contract_type") != "all"], SourceError),
    (lambda d, i, rows: rows + rows, SourceError), (_set(LARGE, "TX", None, buy_top5_trader_open_interest=None), SourceError),
    (_set(LARGE, "TX", None, market_open_interest=0), NotYet), (lambda d, i, rows: [r for r in rows if r["date"] != "2026-11-20"], NotYet)],
    ids=["no-all-row", "duplicate", "blank", "zero", "no-day"])
def test_finmind_large_traders_refuses_bad_rows(edit, err):
    from pool.sources import finmind
    with pytest.raises(err):
        finmind.large_traders(_ctx2(_Edit(edit)))
