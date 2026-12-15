"""當日執行（報告日＝今天、--now 視角）的固定情境，用來鎖住 pool_read 當日行為（覆核 #36 指正 5）。

tests/golden/pool_read_sameday/*.json 是 DP-2 之前的讀取程式（c03b311 的 tools/pool_read.py）在這些情境的輸出；
test_pool_read_sameday_golden.py 用現行程式重跑，輸出必須完全相同，而且不得帶出修訂前版本 prior。"""
import datetime as dt
import json
import tempfile
from pathlib import Path

from pool import calendar as cal_mod, run as runmod
from pool.store import Store
from tests.fixture_http import FixtureHttp

NOW = cal_mod.parse_now("2026-11-21T07:15:00")
OFF = {"FinMind", "twse.com.tw", "taifex.com.tw", "rate.bot.com.tw"}   # taifex.com.tw 已涵蓋 openapi 子網域；不重疊，錯誤訊息才固定


def _clock(start):
    t = [dt.datetime.fromisoformat(start)]

    def f():
        t[0] += dt.timedelta(seconds=1)
        return t[0]
    return f


def _build(now=NOW):
    d = tempfile.mkdtemp()
    runmod.run(FixtureHttp(), Store(d), now, trigger="test", clock=_clock("2026-11-21T07:15:00+08:00"))
    return d


def _next_day():
    d = _build()
    p = Path(d) / "latest" / "digest.json"
    g = json.loads(p.read_text("utf-8"))
    g["items"]["margin"] = {"status": "pending", "asof": None}
    g["generated_at"] = "2026-11-23T17:32:00+08:00"
    g["health"] = {"alert": True, "bad": ["margin"], "clock_late": False, "notes": ["margin：missing"]}
    p.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
    return d


def _pending():
    d = tempfile.mkdtemp()
    runmod.run(FixtureHttp(), Store(d), cal_mod.parse_now("2026-11-20T14:00:00"), trigger="test",
               clock=_clock("2026-11-20T14:00:00+08:00"))
    return d


def _with_prior():
    """latest 的 taiex 帶修訂前版本 prior（模擬當天修訂過）：現行讀取程式不得輸出 prior，其餘照舊。"""
    d = _build()
    p = Path(d) / "latest" / "digest.json"
    g = json.loads(p.read_text("utf-8"))
    e = g["items"]["taiex"]
    e["prior"] = [{"v": {**e["v"], "close": e["v"]["close"] - 1}, "src": e["src"], "status": "ok",
                   "available_at": "2026-11-21T07:10:00+08:00", "rev": 0}]       # 早於現行版（07:15:01）
    e["rev"] = 1
    p.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
    return d


def _with_prior_disorder():
    """prior 的取得時間晚於現行版（時間順序異常）：這是 c03b311 原本就有的當日相容性情境，第 4 輪誤改成正常順序，
    第 5 輪覆核 #50 指正 3 要求保留；正常順序另由 dialog_with_prior 覆蓋。"""
    d = _with_prior()
    p = Path(d) / "latest" / "digest.json"
    g = json.loads(p.read_text("utf-8"))
    g["items"]["taiex"]["prior"][0]["available_at"] = "2026-11-21T07:15:30+08:00"       # 晚於現行版（07:15:01）
    p.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
    return d


# 名稱: (建資料, profile, 報告日, --now, 讀穿用的 http, 其他參數)
SCENARIOS = {
    "chaodilu_all_pool": (_build, "chaodilu", "2026-11-21", "2026-11-21T07:50:00", lambda: FixtureHttp(), []),
    "midday_all_pool": (_build, "midday", "2026-11-21", "2026-11-21T11:12:00", lambda: FixtureHttp(), []),
    "dialog_all_pool": (_build, "dialog", "2026-11-21", "2026-11-21T19:07:00", lambda: FixtureHttp(), []),
    "ustw_read_through": (_pending, "ustw", "2026-11-21", "2026-11-21T05:37:00", lambda: FixtureHttp(), []),
    "chaodilu_stale": (_build, "chaodilu", "2026-11-22", "2026-11-22T10:00:00", lambda: FixtureHttp(), []),
    "chaodilu_stale_no_direct": (_build, "chaodilu", "2026-11-22", "2026-11-22T10:00:00", lambda: FixtureHttp(), ["--no-direct"]),
    "panhou_allow_prev_health": (_next_day, "panhou", "2026-11-23", "2026-11-23T18:23:00", lambda: FixtureHttp(off=OFF), []),
    "dialog_with_prior": (_with_prior, "dialog", "2026-11-21", "2026-11-21T19:07:00", lambda: FixtureHttp(), []),
    "dialog_with_prior_disorder": (_with_prior_disorder, "dialog", "2026-11-21", "2026-11-21T19:07:00", lambda: FixtureHttp(), []),
}


def run_one(pool_read, name, strip_prior=False):
    """strip_prior：只在用 DP-2 之前的讀取程式產生標準答案時使用（舊程式會原樣帶出 prior）；
    驗證現行程式時不移除，改由呼叫端斷言輸出裡沒有 prior（覆核 #47 指正 5）。"""
    build, profile, date, now, http, extra = SCENARIOS[name]
    d = build()
    f = tempfile.mktemp()
    code = pool_read.main(["--profile", profile, "--date", date, "--out", f, "--data-dir", d, "--now", now] + extra,
                          http=http())
    out = json.loads(Path(f).read_text("utf-8"))
    if strip_prior:
        for e in out.get("items", {}).values():
            e.pop("prior", None)
    return {"exit": code, "out": out}
