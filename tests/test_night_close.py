"""八成圖卡早上版要用的 tx_night_close 序列（05:00 夜盤收盤＋同契約日盤收盤），以及池的日曆往前涵蓋範圍。"""
import datetime as dt

import pytest

from pool import calendar as cal
from pool.run import update_series
from pool.store import Store


CAL = "date\n2026-12-08\n2026-12-09\n2026-12-10\n2026-12-11\n2026-12-14\n"


def store_with_cal(tmp_path):
    (tmp_path / "series").mkdir()
    (tmp_path / "series" / "tw_calendar.csv").write_text(CAL, encoding="utf-8")
    return Store(tmp_path)


def items(night_contract="202612", day_contract="202612", night_close=39695.0, day_close=38633.0,
          trading_date="2026-12-10", asof="2026-12-09", night_status="ok", chg=1050.0):
    return {"tx_night": {"status": night_status, "asof": trading_date,
                         "v": {"trading_date": trading_date, "contract": night_contract, "close": night_close, "chg": chg}},
            "tx_day": {"status": "ok", "asof": asof, "v": {"contract": day_contract, "close": day_close}}}


def test_writes_one_row_keyed_by_data_day(tmp_path):
    st = store_with_cal(tmp_path)
    update_series(st, items(), {}, "x", "2026-12-10T07:49:59")
    update_series(st, items(night_close=39700.0), {}, "x", "2026-12-10T08:10:00")   # 同一天重寫覆蓋，不重複
    assert st.rows("tx_night_close") == [{"date": "2026-12-09", "trading_date": "2026-12-10", "contract": "202612",
                                          "day_close": "38633.0", "px": "39700.0", "ref": "close",
                                          "first_ok_at": "2026-12-10T08:10:00"}]


def test_first_ok_at_resets_on_revision_and_holds_when_unchanged(tmp_path):
    """P1-03：夜盤價事後被修訂，first_ok_at 要改成修訂時刻；數值沒變則保留第一次的時刻。
    原本只靠 availability 的 date+item 記第一次時間，07:50 之後改過的價格會被當成截止前已知。"""
    st = store_with_cal(tmp_path)
    update_series(st, items(night_close=39695.0), {}, "x", "2026-12-10T07:49:59")
    assert st.rows("tx_night_close")[0]["first_ok_at"] == "2026-12-10T07:49:59"
    update_series(st, items(night_close=39695.0), {}, "x", "2026-12-10T08:10:00")   # 同一組數值重抓：不改時刻
    assert st.rows("tx_night_close")[0]["first_ok_at"] == "2026-12-10T07:49:59"
    update_series(st, items(night_close=39830.0), {}, "x", "2026-12-10T08:10:00")   # 修訂：重設
    r = st.rows("tx_night_close")[0]
    assert r["px"] == "39830.0" and r["first_ok_at"] == "2026-12-10T08:10:00"
    update_series(st, items(night_close=39830.0, day_close=38600.0), {}, "x", "2026-12-10T08:40:00")  # 參考價改了也算修訂
    assert st.rows("tx_night_close")[0]["first_ok_at"] == "2026-12-10T08:40:00"


@pytest.mark.parametrize("kw", [
    {"night_contract": "202701", "chg": None},         # 換月但夜盤沒有漲跌：推不出同契約的前一日參考價
    {"night_contract": "202701", "chg": float("nan")}, {"night_contract": "202701", "chg": True},
    {"night_contract": "202701", "chg": 39695.0},      # 推出來的參考價不是正數
    {"night_contract": None}, {"day_contract": None},
    {"trading_date": "2026-12-11"},                    # 夜盤歸屬日不是資料日的下一個交易日（tx_day 沿用舊值時）
    {"night_close": 0.0}, {"night_close": float("nan")}, {"night_close": True}, {"day_close": -1.0},
    {"trading_date": "2026-12-09"},                    # 夜盤日期必須晚於資料日
    {"night_status": "pending"},
])
def test_rejects_bad_rows(tmp_path, kw):
    st = store_with_cal(tmp_path)
    update_series(st, items(**kw), {}, "x")
    assert st.rows("tx_night_close") == []


def test_rollover_uses_night_contract_own_settle(tmp_path):
    """每月結算日早上：夜盤近月已是次月、tx_day 還是到期月。參考價改用夜盤收盤−漲跌（同契約前一日結算價）。"""
    st = store_with_cal(tmp_path)
    update_series(st, items(night_contract="202701", night_close=39800.0, chg=-120.5), {}, "x", "2026-12-10T05:12:00")
    assert st.rows("tx_night_close") == [{"date": "2026-12-09", "trading_date": "2026-12-10", "contract": "202701",
                                          "day_close": "39920.5", "px": "39800.0", "ref": "settle",
                                          "first_ok_at": "2026-12-10T05:12:00"}]


def test_old_rows_without_ref_column_survive(tmp_path):
    st = store_with_cal(tmp_path)
    (tmp_path / "series" / "tx_night_close.csv").write_text(
        "date,trading_date,contract,day_close,px\n2026-12-08,2026-12-09,202612,39069.0,39100.0\n", encoding="utf-8")
    update_series(st, items(), {}, "x")
    rows = st.rows("tx_night_close")
    assert [r["date"] for r in rows] == ["2026-12-08", "2026-12-09"] and rows[0]["ref"] == "" and rows[0]["px"] == "39100.0"


def test_no_calendar_no_row(tmp_path):
    st = Store(tmp_path)
    update_series(st, items(), {}, "x")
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
