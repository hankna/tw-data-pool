"""夜盤收盤的第三來源：FinMind 期貨快照（2027-01-02）。樣本是 1/2 取得的真實回應，停在 1/1 05:00 的夜盤收盤。"""
import datetime as dt
import json
from pathlib import Path

import pytest

from pool import calendar as cal
from pool.http import Http
from pool.sources import Ctx, finmind
from pool.util import NotYet, SourceError

SNAP = json.loads((Path(__file__).parent / "fixtures/fm_futures_snapshot_20270101.json").read_text("utf-8"))
# 同一晚期交所 futDataDown 的值（資料池 2027-01-01 05:12 取得）
OFFICIAL = {"trading_date": "2027-01-04", "contract": "202701", "open": 38780, "high": 39041, "low": 38065, "close": 38366,
            "chg": -509, "chg_pct": -1.31, "volume": 25859}
OFF = {dt.date(2026, 12, 25), dt.date(2027, 1, 1)}
DAYS = [d for d in (dt.date(2026, 9, 1) + dt.timedelta(days=i) for i in range(200)) if d.weekday() < 5 and d not in OFF]


class Fake:
    def __init__(self, snap=SNAP, daily=()):
        self.snap, self.daily, self.asked = snap, daily, 0

    def finmind(self, ds, i, a, b):
        if isinstance(self.daily, Exception):
            raise self.daily
        return [dict(r) for r in self.daily]

    def finmind_futures_snapshot(self, i):
        self.asked += 1
        if isinstance(self.snap, Exception):
            raise self.snap
        return [dict(r) for r in self.snap]


def go(http, now="2027-01-01T05:12:00", start="2026-12-31", trade="2027-01-04"):
    c = Ctx(http=http, cal={"tw_last": start, "_night_start": start, "_night_trade": trade, "_night_session": "s"}, now=cal.parse_now(now), days=DAYS)
    return finmind.tx_night(c)


def edit(code, **kw):
    return [dict(r, **kw) if r["futures_id"] == code else dict(r) for r in SNAP]


def test_snapshot_equals_the_exchange_when_daily_is_not_there_yet():
    v, d = go(Fake())
    assert d == dt.date(2027, 1, 4) and v.pop("_src") == "FinMind:taiwan_futures_snapshot" and v.pop("session") == "s" and v == OFFICIAL


def test_daily_row_is_preferred_and_snapshot_not_asked():
    row = dict(date="2027-01-04", futures_id="TX", contract_date="202701", open=1.0, max=2.0, min=1.0, close=2.0, spread=1.0,
               spread_per=100.0, volume=9, trading_session="after_market")
    http = Fake(daily=[row])
    v, _ = go(http)
    assert v["close"] == 2.0 and "_src" not in v and http.asked == 0


@pytest.mark.parametrize("snap,now", [
    (SNAP, "2027-01-01T04:58:00"),                                                        # 還沒收盤
    (edit("TXFA7", date="2027-01-01 03:10:00.000"), "2027-01-01T05:12:00"),               # 近月停在半夜
    (edit("TXFA7", date="2026-12-31 13:44:59.000"), "2027-01-01T05:12:00"),               # 還是日盤
    (edit("TXFA7", date="2027-01-04 08:45:01.000"), "2027-01-04T08:50:00"),               # 日盤已開：不能改拿 02 月的夜盤價
    (edit("TXFA7", close=99999.0), "2027-01-01T05:12:00"), (edit("TXFA7", change_rate=1.31), "2027-01-01T05:12:00"),
    (edit("TXFA7", close=None), "2027-01-01T05:12:00"), (edit("TXFA7", total_volume=-1), "2027-01-01T05:12:00"),
    (SNAP + [dict(SNAP[0])], "2027-01-01T05:12:00"), ([], "2027-01-01T05:12:00"), (SourceError("x"), "2027-01-01T05:12:00"),
    (KeyError("x"), "2027-01-01T05:12:00")],
    ids=["open", "stale", "day", "next-day", "range", "sign", "blank", "negative", "duplicate", "empty", "error", "shape"])
def test_unusable_snapshot_leaves_the_original_outcome(snap, now):
    with pytest.raises(NotYet, match="尚無"):
        go(Fake(snap), now)
    with pytest.raises(SourceError, match="日成交壞了"):
        go(Fake(snap, SourceError("日成交壞了")), now)


def test_contract_rolls_like_the_exchange_source():
    """歸屬日就是結算日：近月改看次月；前一天剛結算、還留在快照裡的契約不收。"""
    night = [dict(r, date="2027-01-20 04:59:58.000") for r in SNAP]
    assert go(Fake(night), "2027-01-20T05:12:00", "2027-01-19", "2027-01-20")[0]["contract"] == "202702"
    after = [dict(r, date="2027-01-20 13:29:59.000" if r["futures_id"] == "TXFA7" else "2027-01-21 04:59:58.000") for r in SNAP]
    assert go(Fake(after), "2027-01-21T05:12:00", "2027-01-20", "2027-01-21")[0]["contract"] == "202702"


def test_snapshot_needs_a_token_and_hides_upstream_text():
    with pytest.raises(SourceError, match="有效金鑰"):
        Http(token="").finmind_futures_snapshot("TXF")
    h = Http(token="SECRET")
    seen = {}
    h.json = lambda url, p, headers: seen.update(url=url, p=p, h=headers) or {"status": 402, "msg": "SECRET"}
    with pytest.raises(SourceError) as e:
        h.finmind_futures_snapshot("TXF")
    assert "SECRET" not in str(e.value) and "SECRET" not in seen["url"] + str(seen["p"]) and seen["h"]["Authorization"] == "Bearer SECRET"
