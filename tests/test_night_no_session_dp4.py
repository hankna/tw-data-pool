"""DP-4（#23 第 6 項，2026-12-15）：夜盤歸屬日沒有盤後列時，期限前 pending、期限後 no_session，不沿用舊值。

驗收：來源無盤後列、日曆臨時休市各一例。"""
import datetime as dt
import json

import pytest

from pool import calendar as cal_mod, digest as dg, run as runmod
from pool.sources import Ctx, finmind, taifex
from pool.store import Store
from pool.util import NotYet

DAYS = [dt.date(2026, 7, 1) + dt.timedelta(days=i) for i in range(240)]
DAYS = [d for d in DAYS if d.weekday() < 5]          # 週一至週五（12/15 週二、12/16 週三）


def row(d, contract="202612", session="盤後", close="23000", vol="1000"):
    r = [""] * 19
    r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[17] = (
        d, "TX", contract, close, close, close, close, "10", "0.04", vol, session)
    return r


class Src:
    """期交所 futDataDown 與 FinMind TaiwanFuturesDaily 的假來源：rows[日期] 是當天檔案的列。"""

    def __init__(self):
        self.rows = {}

    def taifex(self, ctx, kind, cid, d):
        return list(self.rows.get(d.isoformat(), []))

    def finmind(self, ctx, dataset, data_id, start, end):
        out = []
        for d, rs in self.rows.items():
            for r in rs:
                out.append({"date": d, "contract_date": r[2], "trading_session": "after_market" if r[17] == "盤後" else "position",
                            "open": 23000.0, "max": 23000.0, "min": 23000.0, "close": float(r[6]), "spread": 10.0,
                            "spread_per": 0.04, "volume": int(r[9])})
        return out


@pytest.fixture
def env(monkeypatch, tmp_path):
    src = Src()
    monkeypatch.setattr(taifex, "_csv", src.taifex)
    monkeypatch.setattr(finmind, "_rows", src.finmind)
    monkeypatch.setattr(runmod, "load_days", lambda http, store, today, refresh=False, notes=None: DAYS)
    cat = dg.load_catalog()
    cat = {**cat, "items": {"tx_night": cat["items"]["tx_night"]}}
    st = Store(tmp_path)

    def go(now):
        n = cal_mod.parse_now(now)
        return runmod.run(None, st, n, trigger="test", catalog=cat, clock=lambda: n)
    return src, go, tmp_path


def test_source_has_no_night_rows(env):
    """12/15 晚上颱風停止夜盤：12/16 的檔案只有一般時段的列、沒有盤後列。"""
    src, go, root = env
    src.rows["2026-12-15"] = [row("2026/12/15")]
    out = go("2026-12-15T05:30:00")
    assert out["items"]["tx_night"]["status"] == "ok" and out["items"]["tx_night"]["v"]["trading_date"] == "2026-12-15"
    src.rows["2026-12-16"] = [row("2026/12/16", session="一般")]
    e = go("2026-12-16T06:00:00")["items"]["tx_night"]                    # 期限（05:10＋4 小時）前：等待
    assert e["status"] == "pending" and "v" not in e
    e = go("2026-12-16T09:30:00")["items"]["tx_night"]                    # 期限後：未開盤，不沿用 12/15 的值
    assert e == {"status": "no_session", "asof": "2026-12-16", "notes": [e["notes"][0]]}
    assert "沒有夜盤" in e["notes"][0] and "prev" not in e
    d = json.loads((root / "latest" / "digest.json").read_text("utf-8"))
    assert d["items"]["tx_night"]["status"] == "no_session" and d["health"]["alert"] is False
    assert any("no_session" in n for n in d["health"]["notes"])
    # 來源晚到：之後的時段照樣重抓，取到就改回 ok
    src.rows["2026-12-16"].append(row("2026/12/16", contract="202701"))   # 12/16 是 202612 的結算日，近月取 202701
    assert go("2026-12-16T10:00:00")["items"]["tx_night"]["status"] == "ok"


def test_calendar_listed_but_market_closed(env):
    """日曆列 12/16 為交易日、實際臨時休市：12/16 的檔案整份沒有列。"""
    src, go, root = env
    src.rows["2026-12-15"] = [row("2026/12/15")]
    go("2026-12-15T05:30:00")
    assert go("2026-12-16T06:00:00")["items"]["tx_night"]["status"] == "pending"
    e = go("2026-12-16T09:30:00")["items"]["tx_night"]
    assert e["status"] == "no_session" and e["asof"] == "2026-12-16" and "v" not in e and "prev" not in e


def test_source_errors_still_missing(env, monkeypatch):
    """來源出錯（不是單純還沒有列）過期限仍是 missing，不當成未開盤。"""
    src, go, root = env
    from pool.util import SourceError

    def bad(*a, **k):
        raise SourceError("連線失敗")
    monkeypatch.setattr(taifex, "_csv", bad)
    monkeypatch.setattr(finmind, "_rows", bad)
    assert go("2026-12-16T09:30:00")["items"]["tx_night"]["status"] == "missing"


def test_pool_read_honors_no_session(env):
    """報告端：no_session 照實交出，不讀穿、不算缺項、不沿用舊值。"""
    from tests.test_more import pool_read
    src, go, root = env
    src.rows["2026-12-15"] = [row("2026/12/15")]
    go("2026-12-15T05:30:00")
    go("2026-12-16T09:30:00")
    import tempfile
    from pathlib import Path
    f = tempfile.mktemp()

    class NoNet:
        def __getattr__(self, n):
            raise AssertionError("no_session 不得讀穿")
    (root / "series").mkdir(exist_ok=True)
    (root / "series" / "tw_calendar.csv").write_text("date\n" + "".join(f"{d}\n" for d in DAYS), "utf-8")
    pool_read.main(["--profile", "ustw", "--date", "2026-12-16", "--out", f, "--data-dir", str(root),
                    "--now", "2026-12-16T09:40:00", "--no-direct"], http=NoNet())
    r = json.loads(Path(f).read_text("utf-8"))
    e = r["items"]["tx_night"]
    assert e["status"] == "no_session" and e["via"] == "pool" and "v" not in e
    assert "tx_night" not in r["read"]["missing"] and r["read"]["no_session"] == ["tx_night"]


def test_fallback_gate_not_a_gap(env, monkeypatch):
    """備援檢查：no_session 是定案狀態，不算缺口（missing 仍算）。"""
    import pathlib
    from tools import fallback_gate
    src, go, root = env
    cat = {**dg.load_catalog()}
    cat = {**cat, "items": {"tx_night": cat["items"]["tx_night"]}}
    monkeypatch.setattr(dg, "load_catalog", lambda path=None: cat)
    go("2026-12-16T09:30:00")
    (root / "series").mkdir(exist_ok=True)
    (root / "series" / "tw_calendar.csv").write_text("date\n" + "".join(f"{d}\n" for d in DAYS), "utf-8")
    now = dt.datetime(2026, 12, 16, 9, 40, tzinfo=cal_mod.TZ)
    assert fallback_gate.incomplete(pathlib.Path(root), now) == []
    p = root / "latest" / "digest.json"
    d = json.loads(p.read_text("utf-8"))
    d["items"]["tx_night"]["status"] = "missing"
    p.write_text(json.dumps(d), "utf-8")
    assert fallback_gate.incomplete(pathlib.Path(root), now) == ["tx_night"]
