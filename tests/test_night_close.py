"""八成圖卡早上版要用的 tx_night_close 序列（05:00 夜盤收盤＋同契約日盤收盤），以及池的日曆往前涵蓋範圍。"""
import datetime as dt

import pytest

from pool import calendar as cal
from pool.run import update_series
from pool.store import Store


def items(night_contract="202612", day_contract="202612", night_close=39695.0, day_close=38633.0,
          trading_date="2026-12-10", asof="2026-12-09", night_status="ok"):
    return {"tx_night": {"status": night_status, "asof": trading_date,
                         "v": {"trading_date": trading_date, "contract": night_contract, "close": night_close}},
            "tx_day": {"status": "ok", "asof": asof, "v": {"contract": day_contract, "close": day_close}}}


def test_writes_one_row_keyed_by_data_day(tmp_path):
    st = Store(tmp_path)
    update_series(st, items(), {}, "x")
    update_series(st, items(night_close=39700.0), {}, "x")        # 同一天重寫覆蓋，不重複
    assert st.rows("tx_night_close") == [{"date": "2026-12-09", "trading_date": "2026-12-10", "contract": "202612",
                                          "day_close": "38633.0", "px": "39700.0"}]


@pytest.mark.parametrize("kw", [
    {"night_contract": "202701"},                      # 換月：夜盤與日盤不是同一契約
    {"night_close": 0.0}, {"night_close": float("nan")}, {"night_close": True}, {"day_close": -1.0},
    {"trading_date": "2026-12-09"},                    # 夜盤日期必須晚於資料日
    {"night_status": "pending"},
])
def test_rejects_bad_rows(tmp_path, kw):
    st = Store(tmp_path)
    update_series(st, items(**kw), {}, "x")
    assert st.rows("tx_night_close") == []


def test_calendar_pool_needs_95_days_back():
    today = dt.date(2026, 12, 12)
    days = [dt.date(2026, 9, 23) + dt.timedelta(days=i) for i in range(0, 120)]
    assert cal.enough(days, today)                                    # 報告端仍用 20 天
    assert not cal.enough(days, today, back=cal.POOL_BACK)            # 池要往前 95 天，從 9/23 起的舊日曆需重抓
    older = [dt.date(2026, 8, 1) + dt.timedelta(days=i) for i in range(0, 200)]
    assert cal.enough(older, today, back=cal.POOL_BACK)


def test_fetch_days_asks_130_days_back():
    got = {}

    class H:
        def finmind(self, ds, sym, a, b):
            got["a"], got["b"] = a, b
            return [{"date": "2026-08-05"}]
    cal.fetch_days(H(), dt.date(2026, 12, 12))
    assert got == {"a": "2026-08-04", "b": "2027-03-12"}
