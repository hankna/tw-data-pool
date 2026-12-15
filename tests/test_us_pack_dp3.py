"""DP-3（#23 第 2 項，2026-12-15）：美股同組日期檢查與 missing_ids。

驗收：期限前後各一例。期限＝美股資料日隔天台灣 15:00。"""
import datetime as dt

import pytest

from pool import digest as dg
from pool.calendar import TZ
from pool.sources import Ctx, finmind
from pool.util import NotYet

X = "2026-12-11"   # 美股資料日（週五）


class FmHttp:
    """FinMind USStockPrice 假來源：每個代號給到自己的最後日期。"""

    def __init__(self, last: dict):
        self.last = last

    def finmind(self, dataset, data_id, start, end):
        assert dataset == "USStockPrice"
        end_d = self.last.get(data_id)
        if end_d is None:
            return []
        days = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
        return [{"date": d, "Close": 100.0 + i} for i, d in enumerate(days) if d <= end_d]


def _ctx(last, now):
    return Ctx(http=FmHttp(last), cal={"us_last": X}, now=dt.datetime.fromisoformat(now).replace(tzinfo=TZ))


IDX = ["^GSPC", "^IXIC", "^DJI", "^SOX"]
BEFORE = "2026-12-12T09:00:00"      # 期限前（12/12 15:00 之前）
AFTER = "2026-12-12T15:30:00"       # 期限後


def test_all_same_date_ok_with_per_id_date():
    v, asof = finmind.us_index(_ctx({k: X for k in IDX}, BEFORE))
    assert asof == dt.date(2026, 12, 11) and "_missing_ids" not in v
    assert all(v[k]["date"] == X for k in IDX)


def test_before_deadline_lagging_id_waits_whole_group():
    """期限前：^SOX 還停在 12/10，整組等下一個時段（原本會拿 ^GSPC 的日期當整組資料日、^SOX 用舊值標 ok）。"""
    last = {**{k: X for k in IDX}, "^SOX": "2026-12-10"}
    with pytest.raises(NotYet, match=r"\^SOX"):
        finmind.us_index(_ctx(last, BEFORE))
    # 落後的是第一個代號時也一樣
    with pytest.raises(NotYet):
        finmind.us_index(_ctx({**{k: X for k in IDX}, "^GSPC": "2026-12-10"}, BEFORE))
    # 期限前有代號完全沒有資料也等
    with pytest.raises(NotYet):
        finmind.us_index(_ctx({k: X for k in IDX if k != "^DJI"}, BEFORE))


def test_after_deadline_lagging_id_dropped_and_listed():
    """期限後：日期等於整組最新日的代號照出，落後與沒資料的拿掉並列 missing_ids。"""
    last = {"^GSPC": "2026-12-10", "^IXIC": X, "^DJI": X}        # ^GSPC 落後、^SOX 沒有資料
    v, asof = finmind.us_index(_ctx(last, AFTER))
    assert asof == dt.date(2026, 12, 11)
    assert set(k for k in v if not k.startswith("_")) == {"^IXIC", "^DJI"}
    assert v["_missing_ids"] == ["^GSPC", "^SOX"]


def test_after_deadline_us_holiday_uses_latest_common_date():
    """期限後整組都停在前一日（美國休市）：沿用原本的休市判斷，整組最新日照出。"""
    v, asof = finmind.us_index(_ctx({k: "2026-12-10" for k in IDX}, AFTER))
    assert asof == dt.date(2026, 12, 10) and "_missing_ids" not in v


STK = ["NVDA", "TSM", "AMD", "AVGO", "MU"]


@pytest.mark.parametrize("item,ids", [("us_index", IDX), ("us_stock", STK)])
def test_resolve_moves_missing_ids_to_item_level(item, ids):
    """resolve 走實際 catalog 與 validate.check：兩個項目都把 missing_ids 移到項目層（覆核 #37 低）。"""
    cfg = dg.load_catalog()["items"][item]
    lag = ids[-1]
    last = {**{k: X for k in ids}, lag: "2026-12-10"}
    e = dg.resolve(item, cfg, _ctx(last, AFTER), "official_first")
    assert e["status"] == "ok" and e["asof"] == X and e["missing_ids"] == [lag]
    assert "_missing_ids" not in e["v"] and lag not in e["v"] and all(e["v"][k]["date"] == X for k in ids[:-1])
    e2 = dg.resolve(item, cfg, _ctx(last, BEFORE), "official_first")
    assert e2["status"] == "pending"
    full = dg.resolve(item, cfg, _ctx({k: X for k in ids}, BEFORE), "official_first")
    assert full["status"] == "ok" and "missing_ids" not in full


@pytest.mark.parametrize("item,a,b", [("us_index", "^GSPC", "^SOX"), ("us_stock", "NVDA", "MU")])
def test_pool_read_brief_lists_missing_ids(item, a, b):
    from tests.test_more import pool_read
    e = {"status": "ok", "asof": X, "missing_ids": [b], "v": {a: {"close": 1.0, "chg_pct": 0.5, "date": X}}}
    s = pool_read.brief(item, e)
    assert f"{a}=1.0(+0.5%)" in s and f"缺：{b}" in s
    assert pool_read.brief(item, {**e, "missing_ids": None}) == f"{a}=1.0(+0.5%)"
