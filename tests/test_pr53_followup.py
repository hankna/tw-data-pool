"""#53 複驗（TWPool-PR53-20261229）：取得時間小數秒、大額交易人混日、櫃買備援假零與精度。"""
import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

from pool import calendar as cal, run as runmod
from pool.sources import finmind, taifex, tpex
from pool.store import Store
from pool.util import NotYet, SourceError
from tests.fixture_http import FixtureHttp
from tests.test_more import pool_read

D = "2026-11-20"
CUT = cal.parse_now(D + "T16:40:00")
LATE = cal.parse_now(D + "T16:40:00.500000")


@pytest.mark.parametrize("at,late", [("16:39:59.900000", False), ("16:40:00", False), ("16:40:00.000001", True), ("16:40:00.500000", True)])
def test_pool_stamp_keeps_fraction(at, late):
    t = cal.parse_now(f"{D}T{at}"); store = Store(tempfile.mkdtemp())
    out = runmod.run(FixtureHttp(), store, cal.parse_now(D + "T16:39:00"), only=["large_traders", "usd_twd"], clock=lambda: t)
    for k in ("large_traders", "usd_twd"):
        got = dt.datetime.fromisoformat(out["items"][k]["available_at"])
        assert got == t and (got > CUT) is late
    seen = {r["item"]: r["seen_at"] for r in store.rows("availability")}      # 版本紀錄和 digest 同一個時間
    assert {seen[k] for k in ("large_traders", "usd_twd")} == {t.isoformat()}


def test_direct_stamp_keeps_fraction(monkeypatch):
    d = tempfile.mkdtemp(); f = tempfile.mktemp()
    runmod.run(FixtureHttp(), Store(d), cal.parse_now(D + "T16:17:00"), clock=lambda: cal.parse_now(D + "T16:17:00"))
    monkeypatch.setattr(cal, "now_tw", lambda: LATE)
    pool_read.main(["--profile", "panhou", "--date", D, "--data-dir", d, "--out", f], http=FixtureHttp())
    it = json.loads(Path(f).read_text("utf-8"))["items"]
    for k in ("large_traders", "usd_twd"):
        assert it[k]["via"] == "direct" and dt.datetime.fromisoformat(it[k]["available_at"]) == LATE


def test_whole_second_and_fraction_stamps_keep_version_order():
    """舊列是整秒、新列帶小數：版本紀錄用字串比先後，同一秒內也不能倒置。"""
    s = Store(tempfile.mkdtemp())
    base = {"date": D, "item": "usd_twd", "src": "x", "backfill": False}
    s.append_availability([{**base, "seen_at": "2026-11-20T16:40:00+08:00", "value_sha256": "a"}], today=dt.date(2026, 11, 20))
    s.append_availability([{**base, "seen_at": "2026-11-20T16:40:00.500000+08:00", "value_sha256": "b"}], today=dt.date(2026, 11, 20))
    assert [r["value_sha256"] for r in s.rows("availability") if r["item"] == "usd_twd"] == ["a", "b"]


class _Ctx:
    cal = {"tw_last": "2026-12-29", "tw_prev": "2026-12-28"}

    def __init__(self, http): self.http = http; self._c = {}
    def d(self, k): return dt.date.fromisoformat(self.cal[k])
    def cached(self, key, fn): return self._c.setdefault(key, None) or self._c.__setitem__(key, fn()) or self._c[key]


def _big(day, kind, buy): return {"Date": day, "Contract": "TX", "SettlementMonth": "999912", "TypeOfTraders": kind, "Top5Buy": buy, "Top5Sell": "2", "Top10Buy": "3", "Top10Sell": "4", "OIOfMarket": "9"}


class _Large:
    def __init__(self, rows, csv=True): self.rows, self.csv = rows, csv
    def json(self, url, params=None): return self.rows

    def bytes(self, url, params=None, post=None):
        day = "2026/12/29" if self.csv else "2026/12/28"
        return "".join(f"{day},TX,x,999999,{k},7{k},2,3,4,9\n" for k in "01").encode("big5")


@pytest.mark.parametrize("rows", [
    [_big("20261229", "0", "1"), _big("20261228", "1", "1")],            # 第一列是今天，另一類還是昨天
    [_big("20261229", "0", "1")],                                        # 只到一半
    [dict(_big("20261229", "0", "1"), Contract="TE"), _big("20261228", "0", "1"), _big("20261228", "1", "1")],
])
def test_large_traders_never_mixes_days(rows):
    v, day = taifex.large_traders(_Ctx(_Large(rows)))                    # 改讀 CSV，兩類都是目標日
    assert (v["all"]["top5_buy"], v["specific"]["top5_buy"]) == (70, 71) and "Down" in v["_src"]
    with pytest.raises(NotYet):
        taifex.large_traders(_Ctx(_Large(rows, csv=False)))              # 兩邊都沒有就等，不拿昨天的湊


def test_large_traders_any_stale_row_means_read_the_csv():
    rows = [_big("20261229", "0", "1"), _big("20261229", "1", "2")]
    v, _ = taifex.large_traders(_Ctx(_Large(rows))); assert v["specific"]["top5_buy"] == 2 and "_src" not in v
    v, _ = taifex.large_traders(_Ctx(_Large(rows + [_big("20261228", "1", "999")]))); assert v["specific"]["top5_buy"] == 71 and "Down" in v["_src"]


def _inst(day, who, net): return {"Date": day, "ContractCode": "臺股期貨", "Item": who, "OpenInterest(Net)": net}


class _Fut:
    """OpenAPI 給 rows；官網下載給目標日的三列，csv=False 時還沒公布。"""
    def __init__(self, rows, csv=True): self.rows, self.csv = rows, csv
    def json(self, url, params=None): return self.rows

    def bytes(self, url, params=None, post=None):
        if not self.csv: return b""
        return "".join(f"2026/12/29,臺股期貨,{w},1,1,1,1,0,0,1,1,1,1,{n},0\n" for w, n in (("自營商", -4364), ("投信", 101311), ("外資及陸資", -101994))).encode("big5")


class _FutCtx(_Ctx):
    items, days, series, now = {}, [], None, cal.parse_now("2026-12-29T16:17:00")
    def __init__(self, http): super().__init__(http); self._cache = {}
    def not_before(self, *a): pass


OLD, NEW = "20261228", "20261229"
MIXED = [_inst(NEW, "自營商", "-4364"), _inst(NEW, "投信", "101311"), _inst(OLD, "外資及陸資", "-98632")]


def test_futures_positions_never_mix_days(monkeypatch):
    monkeypatch.setattr(taifex, "_prev_fut", lambda ctx: {})
    v, _ = taifex.fut_inst(_FutCtx(_Fut(MIXED))); assert v["foreign"]["net_oi"] == -101994 and "Down" in v["_src"]
    with pytest.raises(NotYet): taifex.fut_inst(_FutCtx(_Fut(MIXED, csv=False)))
    same = [dict(r, Date=NEW) for r in MIXED]; v, _ = taifex.fut_inst(_FutCtx(_Fut(same))); assert v["foreign"]["net_oi"] == -98632 and "_src" not in v


def test_option_positions_never_mix_days():
    row = lambda day, cp: {"Date": day, "ContractCode": "臺指選擇權", "Item": "外資及陸資", "CallPut": cp, "OpenInterest(Net)": "1", "ContractValueofOpenInterest(Net)(Thousands)": "2"}
    assert taifex.opt_inst(_FutCtx(_Fut([row(NEW, "CALL"), row(NEW, "PUT")])))[0]["foreign"]["call_net_oi"] == 1
    for bad in ([row(NEW, "CALL"), row(OLD, "PUT")], [row(OLD, "CALL"), row(NEW, "PUT")], []):
        with pytest.raises(NotYet): taifex.opt_inst(_FutCtx(_Fut(bad)))


class _Otc:
    def __init__(self, rows): self.rows = rows
    def json(self, url, params=None): return [{"Date": d.replace("-", ""), "Close": c, "Change": s} for d, c, s in self.rows]
    def finmind(self, *a): return [{"date": d, "close": float(c), "spread": float(s)} for d, c, s in self.rows]


P, T = "2026-12-28", "2026-12-29"


@pytest.mark.parametrize("src", [tpex.tpex, finmind.tpex])
@pytest.mark.parametrize("rows,want", [
    ([(P, "288.87", "1"), (T, "300.75", "0")], 4.11), ([(P, "288.87", "1"), (T, "300.75", "11.88")], 4.11),
    ([(P, "288.87", "1"), (T, "288.87", "0")], 0.0), ([(T, "300.75", "11.88")], 4.11),
    ([(P, "300.00", "1"), (T, "300.01", "0")], .0033), ([(P, "300.01", "1"), (T, "300.00", "-0.01")], -.0033),
    ([(P, "320", "1"), (T, "320.40", "0.40")], .13),
    ([(T, "300.75", "0")], NotYet), ([(P, "-288.87", "1"), (T, "300.75", "0")], SourceError),
    ([(P, "288.87", "1"), (T, "300.75", "-1")], SourceError),
])
def test_tpex_both_sources_follow_the_same_rule(src, rows, want):
    if isinstance(want, type):
        with pytest.raises(want): src(_Ctx(_Otc(rows)))
    else:
        assert src(_Ctx(_Otc(rows)))[0]["chg_pct"] == want
