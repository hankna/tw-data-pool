"""DP-5（#23 第 6 項，2026-12-15）：台指 VIX 的 FinMind 備援。

核對紀錄：FinMind TaiwanOptionVix（盤中每 15 秒一筆）2026-11-05～12-14 共 28 個交易日，13:45:00 那一筆
和期交所官方月檔（log2data/{YYYYMM}new.txt）的收盤逐日相同，因此註冊；收盤前 1 分鐘平均重算不出官方值，留 null。
下表是核對用的 5 個交易日實際數值（官方月檔），測試用它驗證解析。"""
import datetime as dt

import pytest

from pool import digest as dg
from pool.calendar import TZ
from pool.sources import Ctx, finmind, taifex
from pool.util import NotYet, SourceError

OFFICIAL = {"2026-12-08": 43.41, "2026-12-09": 42.59, "2026-12-10": 40.60, "2026-12-11": 42.69, "2026-12-14": 40.10}


class FmHttp:
    def __init__(self, upto="13:45:00"):
        self.upto, self.calls = upto, []

    def finmind(self, dataset, data_id, start, end):
        self.calls.append((dataset, data_id))
        assert dataset == "TaiwanOptionVix" and not data_id
        out = []
        for d, c in OFFICIAL.items():
            for t, v in (("09:00:00", c + 1), ("13:44:45", c - 0.03), ("13:45:00", c)):
                if d < "2026-12-14" or t <= self.upto:
                    out.append({"date": d, "time": t, "vix": v})
        return out


def _ctx(http, d="2026-12-14", now="2026-12-14T14:40:00"):
    return Ctx(http=http, cal={"tw_last": d}, now=dt.datetime.fromisoformat(now).replace(tzinfo=TZ))


def test_close_is_1345_tick_and_chg_vs_prev_day():
    v, asof = finmind.vix(_ctx(FmHttp()))
    assert asof == dt.date(2026, 12, 14)
    assert v == {"close": 40.10, "close_1min_avg": None, "chg": round(40.10 - 42.69, 2)}
    for d, c in OFFICIAL.items():                       # 五個核對日逐日相同
        assert finmind.vix(_ctx(FmHttp(), d=d))[0]["close"] == c


def test_not_yet_before_1345_tick():
    with pytest.raises(NotYet):
        finmind.vix(_ctx(FmHttp(upto="13:44:45")))


def test_registered_as_backup_after_official(monkeypatch):
    """官方月檔失敗才用 FinMind；官方正常時不打 FinMind。"""
    cfg = dg.load_catalog()["items"]["vix"]
    assert [v for v, _ in dg.chain("vix", cfg, "official_first")] == ["TAIFEX", "FinMind"]
    h = FmHttp()

    def down(*a, **k):
        raise SourceError("官方月檔失敗")
    monkeypatch.setattr(taifex, "_vix_file", down)
    e = dg.resolve("vix", cfg, _ctx(h), "official_first")
    assert e["status"] == "ok" and e["src"] == "FinMind:TaiwanOptionVix" and e["v"]["close"] == 40.10
    monkeypatch.setattr(taifex, "_vix_file", lambda ctx, ym: [["20261211", 42.69, 42.69], ["20261214", 40.10, 40.10]])
    h2 = FmHttp()
    e2 = dg.resolve("vix", cfg, _ctx(h2), "official_first")
    assert e2["src"].startswith("TAIFEX") and e2["v"]["close_1min_avg"] == 40.10 and h2.calls == []
