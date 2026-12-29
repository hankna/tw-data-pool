"""盤後總覽 17:00 版試跑（2026-12-28、12-29）找到的兩個資料池問題。"""
import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

from pool import calendar as cal, run as runmod
from pool.sources import finmind
from pool.store import Store
from pool.util import NotYet
from tests.fixture_http import FixtureHttp
from tests.test_more import pool_read


def _read(extra=()):
    d = tempfile.mkdtemp()
    runmod.run(FixtureHttp(), Store(d), cal.parse_now("2026-11-20T14:00:00"))
    f = tempfile.mktemp()
    pool_read.main(["--profile", "ustw", "--date", "2026-11-21", "--out", f, "--data-dir", d, *extra], http=FixtureHttp())
    return json.loads(Path(f).read_text("utf-8"))


def test_direct_values_carry_fetch_time():
    r = _read(["--now", "2026-11-21T05:37:00"])
    direct = [e for e in r["items"].values() if e["via"] == "direct"]
    assert direct and all(e["available_at"] == "2026-11-21T05:37:00+08:00" for e in direct)
    assert not any("available_at" in e for e in r["items"].values() if e["via"] == "none")


def test_direct_fetch_time_is_the_clock_after_the_fetch(monkeypatch):
    """不帶 --now 時記抓完當下的時鐘，不是程式開始的時間。"""
    t = [dt.datetime(2026, 11, 21, 5, 37, tzinfo=cal.TZ)]

    def clock():
        t[0] += dt.timedelta(seconds=1)
        return t[0]
    monkeypatch.setattr(cal, "now_tw", clock)
    r = _read()
    got = [dt.datetime.fromisoformat(e["available_at"]) for e in r["items"].values() if e["via"] == "direct"]
    assert got and min(got) > dt.datetime.fromisoformat(r["read_at"]) and got == sorted(got) and len(set(got)) == len(got)


class _Ctx:
    cal = {"tw_last": "2026-12-29", "tw_prev": "2026-12-28"}

    def __init__(self, rows): self.rows = rows
    def d(self, k): return dt.date.fromisoformat(self.cal[k])
    def cached(self, key, fn): return self.rows


def _row(day, close, spread): return {"date": day, "close": close, "spread": spread}


@pytest.mark.parametrize("prev,close,spread,want", [
    (288.87, 300.75, 0, 4.11), (290.22, 288.87, 0.0, -0.47),      # 來源先填 0
    (288.87, 288.87, 0, 0.0),                                      # 真的平盤
    (288.87, 300.75, 11.88, 4.11),                                 # 來源已補正
])
def test_tpex_zero_spread_is_checked_against_previous_close(prev, close, spread, want):
    v, day = finmind.tpex(_Ctx([_row("2026-12-29", close, spread), _row("2026-12-28", prev, 1)]))
    assert v == {"close": close, "chg_pct": want} and day == dt.date(2026, 12, 29)


def test_tpex_zero_spread_without_previous_session_is_not_guessed():
    with pytest.raises(NotYet):
        finmind.tpex(_Ctx([_row("2026-12-24", 280.0, 1), _row("2026-12-29", 300.75, 0)]))      # 更舊的收盤不能代替
    assert finmind.tpex(_Ctx([_row("2026-12-29", 300.75, 11.88)]))[0]["chg_pct"] == 4.11


def test_tpex_window_reaches_the_session_before_lunar_new_year():
    """春節休市前後兩個交易日隔 12 天（2026-02-11、02-23），抓取範圍要涵蓋得到，否則封關後第一天會變成缺項。"""
    class Http:
        def finmind(self, dataset, data_id, start, end):
            rows = [_row("2026-02-11", 280.0, 1), _row("2026-02-23", 287.0, 0)]
            return [r for r in rows if start <= r["date"] <= end]

    class C(_Ctx):
        cal = {"tw_last": "2026-02-23", "tw_prev": "2026-02-11"}
        http = Http()

        def cached(self, key, fn): return fn()
    assert finmind.tpex(C([]))[0] == {"close": 287.0, "chg_pct": 2.5}
