"""台指期夜盤即時價 tx_night_live（判決層第 2 版，2026-12-08）：只在資料日當晚 21:00 後取、契約要和 tx_day 相同、日期與時間要對。"""
import datetime as dt
import json

import pytest

from pool import digest as dg
from pool.sources import Ctx, taifex
from pool.util import NotYet, SourceError

TW = dt.timezone(dt.timedelta(hours=8))
D = "2026-12-08"
CAL = {"tw_last": D}
TX_DAY = {"status": "ok", "asof": D, "v": {"contract": "202612", "close": 39069.0}}


def quote(symbol="TXFL6-M", price="39036.00", vol="3035", cdate="20261208", ctime="212158"):
    return {"SymbolID": symbol, "CLastPrice": price, "CTotalVolume": vol, "CDate": cdate, "CTime": ctime, "CRefPrice": "39043.00"}


class Http:
    def __init__(self, rows, code="0"):
        self.body = json.dumps({"RtCode": code, "RtData": {"QuoteList": rows}}).encode()
        self.sent = None

    def bytes(self, url, params=None, post=None, headers=None, body=None):
        assert url == taifex.MIS and headers == {"Content-Type": "application/json"}
        self.sent = json.loads(body)
        return self.body


def ctx(rows, now="2026-12-08T21:22:30", tx_day=TX_DAY, code="0"):
    c = Ctx(http=Http(rows, code), cal=CAL, now=dt.datetime.fromisoformat(now).replace(tzinfo=TW), days=[])
    if tx_day:
        c.items["tx_day"] = tx_day
    return c


def test_ok_near_month():
    rows = [{"SymbolID": "TXF-P", "CLastPrice": "", "CDate": "20261208"}, quote(), quote("TXFA7-M", "39119.00", "11")]
    c = ctx(rows)
    v, asof = taifex.tx_night_live(c)
    assert asof == dt.date(2026, 12, 8)
    assert v == {"contract": "202612", "price": 39036.0, "time": "21:21:58", "volume": 3035, "ref": 39043.0,
                 "day_close": 39069.0, "fetched_at": "21:22:30"}
    assert c.http.sent["MarketType"] == "1"                     # 夜盤


@pytest.mark.parametrize("now", ["2026-12-08T20:59:00", "2026-12-09T05:12:00"])
def test_only_that_evening(now):
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote()], now=now))


def test_needs_tx_day():
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote()], tx_day=None))


def test_wrong_date_or_contract():
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(cdate="20261207")]))
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote("TXFA7-M")]))           # 只有次月，沒有近月
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote()], code="1"))


def test_no_trade_or_future_time():
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote(vol="0")]))
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote(ctime="134459")]))      # 日盤時間
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(ctime="213000")]))      # 晚於取得時間


def test_contract_code():
    assert taifex._mis_contract("TXFL6-M", dt.date(2026, 12, 8)) == "202612"
    assert taifex._mis_contract("TXFA7-M", dt.date(2026, 12, 8)) == "202701"
    assert taifex._mis_contract("TXFA0-M", dt.date(2029, 12, 20)) == "203001"
    assert taifex._mis_contract("TXFL6-F", dt.date(2026, 12, 8)) is None       # 日盤代號不算


def test_registered_and_cataloged():
    cat = dg.load_catalog()
    assert cat["items"]["tx_night_live"]["group"] == "tw_close"
    assert dg.chain("tx_night_live", cat["items"]["tx_night_live"], "official_first") == [("TAIFEX", "TAIFEX:mis")]
