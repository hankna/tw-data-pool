"""DP-6（#23 第 6 項，2026-12-15）：美股 05:00 換日規則不改，用美東時區逐日驗證全年每一天 05:00 都不早於收盤。"""
import datetime as dt

import pytest

from pool import calendar as cal_mod, digest as dg

zoneinfo = pytest.importorskip("zoneinfo")
try:
    NY = zoneinfo.ZoneInfo("America/New_York")
except zoneinfo.ZoneInfoNotFoundError:            # 沒有時區資料庫的環境略過（GitHub Actions 的 ubuntu 有）
    pytest.skip("沒有 America/New_York 時區資料", allow_module_level=True)

TW = cal_mod.TZ
YEARS = (2025, 2026, 2027)


def _us_days(y):
    d = dt.date(y, 1, 1)
    while d.year == y:
        if d.weekday() < 5 and d not in cal_mod.us_holidays(y):
            yield d
        d += dt.timedelta(days=1)


def test_0500_never_before_ny_close_all_year():
    """紐約 16:00 收盤換成台灣時間：夏令 04:00、冬令 05:00，都不晚於隔天台灣 05:00。"""
    seen = set()
    for y in YEARS:
        for x in _us_days(y):
            close_tw = dt.datetime.combine(x, dt.time(16, 0), NY).astimezone(TW)
            line = dt.datetime.combine(x + dt.timedelta(days=1), dt.time(5, 0), TW)
            assert close_tw <= line, x
            seen.add(close_tw.time())
    assert seen == {dt.time(4, 0), dt.time(5, 0)}          # 兩季都有涵蓋到


def test_compute_rolls_over_at_0500_taipei():
    """cal.compute：X+1 台灣 05:00 起 us_last＝X；04:59 還是前一個美股交易日。夏令與冬令各取整年逐日驗證。"""
    days = [dt.date(2024, 12, 1) + dt.timedelta(days=i) for i in range(1200)]
    days = [d for d in days if d.weekday() < 5]
    for y in YEARS:
        us = list(_us_days(y))
        for i, x in enumerate(us[1:], 1):
            at = dt.datetime.combine(x + dt.timedelta(days=1), dt.time(5, 0), TW)
            assert cal_mod.compute(at, days)["us_last"] == x.isoformat(), x
            before = cal_mod.compute(at - dt.timedelta(minutes=1), days)["us_last"]
            assert before == us[i - 1].isoformat(), x


def test_us_items_not_due_before_0500():
    """美股群組的預計時間都不早於 05:00（實際最早的抓取時段是 05:12）。"""
    for name, cfg in dg.load_catalog()["items"].items():
        if cfg["group"] == "us_close":
            assert cfg["due"] >= "05:00", name
