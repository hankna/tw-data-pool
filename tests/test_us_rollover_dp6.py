"""DP-6（#23 第 6 項，2026-12-15）：美股 05:00 換日規則不改，用美東時區逐日驗證全年每一天 05:00 都不早於收盤。

覆核 #40 修正：時區資料只在需要的測試裡載入，CI 上缺時區資料直接失敗（不整個模組略過）；逐日驗證跨年度串接；
另用一份獨立寫死的紐約證交所休市日核對休市日隔天 05:00 不換日；先確認美股項目存在再檢查預計時間。"""
import datetime as dt
import os

import pytest

from pool import calendar as cal_mod, digest as dg

TW = cal_mod.TZ
YEARS = (2025, 2026, 2027)


def _ny():
    """只把「沒有時區資料」當成可略過（覆核 #46 低）；其他例外照常拋出。"""
    try:
        import zoneinfo
    except ImportError:
        if os.environ.get("CI"):
            raise
        pytest.skip("沒有 zoneinfo 模組")
    try:
        return zoneinfo.ZoneInfo("America/New_York")
    except zoneinfo.ZoneInfoNotFoundError:
        if os.environ.get("CI"):
            raise                                   # CI（GitHub Actions）一定要有時區資料，不得略過
        pytest.skip("本機沒有 America/New_York 時區資料")


def _us_days():
    """2024-12-31（2024 年最後一個美股交易日）起，跨 2025～2027 年串接的美股交易日。"""
    out = [dt.date(2024, 12, 31)]
    for y in YEARS:
        d = dt.date(y, 1, 1)
        while d.year == y:
            if d.weekday() < 5 and d not in cal_mod.us_holidays(y):
                out.append(d)
            d += dt.timedelta(days=1)
    return out


def test_0500_never_before_ny_close_all_year():
    """紐約 16:00 收盤換成台灣時間：夏令 04:00、冬令 05:00，都不晚於隔天台灣 05:00。"""
    ny = _ny()
    seen = set()
    for x in _us_days():
        close_tw = dt.datetime.combine(x, dt.time(16, 0), ny).astimezone(TW)
        line = dt.datetime.combine(x + dt.timedelta(days=1), dt.time(5, 0), TW)
        assert close_tw <= line, x
        seen.add(close_tw.time())
    assert seen == {dt.time(4, 0), dt.time(5, 0)}          # 兩季都有涵蓋到


DAYS = [d for d in (dt.date(2024, 12, 1) + dt.timedelta(days=i) for i in range(1200)) if d.weekday() < 5]


def test_compute_rolls_over_at_0500_taipei_across_years():
    """cal.compute：X+1 台灣 05:00 起 us_last＝X；04:59 還是前一個美股交易日。跨年度串接，每年第一個交易日也驗。"""
    us = _us_days()
    for prev, x in zip(us, us[1:]):
        at = dt.datetime.combine(x + dt.timedelta(days=1), dt.time(5, 0), TW)
        assert cal_mod.compute(at, DAYS)["us_last"] == x.isoformat(), x
        assert cal_mod.compute(at - dt.timedelta(minutes=1), DAYS)["us_last"] == prev.isoformat(), x


# 獨立寫死的紐約證交所全日休市日與其前一個交易日（不經 us_holidays，避免休市清單漏列時測試跟著錯）
NYSE_CLOSED = {
    "2025-01-01": "2024-12-31", "2025-01-20": "2025-01-17", "2025-04-18": "2025-04-17", "2025-07-04": "2025-07-03",
    "2025-11-27": "2025-11-26", "2025-12-25": "2025-12-24", "2026-01-01": "2025-12-31", "2026-04-03": "2026-04-02",
    "2026-07-03": "2026-07-02", "2026-11-26": "2026-11-25", "2026-12-25": "2026-12-24", "2027-01-01": "2026-12-31",
}


@pytest.mark.parametrize("closed,prev", sorted(NYSE_CLOSED.items()))
def test_no_rollover_after_us_holiday(closed, prev):
    """休市日 H 的隔天台灣 05:00：us_last 仍是 H 之前的交易日，不換成 H。"""
    h = dt.date.fromisoformat(closed)
    at = dt.datetime.combine(h + dt.timedelta(days=1), dt.time(5, 0), TW)
    assert cal_mod.compute(at, DAYS)["us_last"] == prev


def test_us_items_not_due_before_0500():
    """美股群組的預計時間都不早於 05:00（實際最早的抓取時段是 05:12）。先確認四個美股項目都在、而且歸在美股群組。"""
    items = dg.load_catalog()["items"]
    us = {n for n, c in items.items() if c["group"] == "us_close"}
    assert {"us_index", "us_stock", "us_vix", "us_yield"} <= us
    for name in us:
        assert items[name]["due"] >= "05:00", name
