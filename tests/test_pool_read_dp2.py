"""DP-2（#23 第 1 項，2026-12-15）：pool_read 歷史重跑依可用時間截止。

驗收：正常、隔天補抓、來源修訂、--date 補跑、舊資料五個情境；當日執行的行為不變（只多「資料年齡為負的 latest 拒用」）。"""
import datetime as dt
import json
import tempfile
from pathlib import Path

import pytest

from pool import calendar as cal_mod, run as runmod
from pool.store import Store
from tests.fixture_http import FixtureHttp
from tests.test_more import pool_read

NOW = cal_mod.parse_now("2026-11-21T07:15:00")          # 資料池在 11/21（週六）07:15 跑完
WALL = dt.datetime.fromisoformat("2026-12-15T10:00:00+08:00")   # 重跑當下的實際時間


class NoNet:
    """歷史重跑不得讀穿：任何連線都算失敗。"""

    def __getattr__(self, name):
        def boom(*a, **k):
            raise AssertionError(f"歷史重跑不得讀穿（呼叫了 http.{name}）")
        return boom


def _clock(start):
    t = [dt.datetime.fromisoformat(start)]

    def f():
        t[0] += dt.timedelta(seconds=1)
        return t[0]
    return f


def _build(clock_start="2026-11-21T07:15:00+08:00"):
    d = tempfile.mkdtemp()
    runmod.run(FixtureHttp(), Store(d), NOW, trigger="test", clock=_clock(clock_start))
    return d


def _edit_daily(d, day, fn):
    p = Path(d) / "daily" / day / "digest.json"
    dg = json.loads(p.read_text("utf-8"))
    fn(dg)
    p.write_text(json.dumps(dg, ensure_ascii=False), "utf-8")


def _rerun(d, monkeypatch, profile="chaodilu", date="2026-11-21", http=None):
    """不帶 --now、報告日早於今天：歷史重跑，視角時間＝報告日的報告時點（朝邸錄 07:50）。"""
    monkeypatch.setattr(cal_mod, "now_tw", lambda: WALL)
    f = tempfile.mktemp()
    code = pool_read.main(["--profile", profile, "--date", date, "--out", f, "--data-dir", d], http=http or NoNet())
    return code, json.loads(Path(f).read_text("utf-8"))


def test_normal_all_available_from_daily_snapshot(monkeypatch):
    """情境一：當日排程正常抓到（07:15 入池，07:50 視角）→ 全部來自資料池、不讀穿。"""
    d = _build()
    # latest 改成之後的樣子：重跑不得讀 latest
    p = Path(d) / "latest" / "digest.json"
    lt = json.loads(p.read_text("utf-8"))
    lt["items"]["taiex"] = {"status": "ok", "asof": "2026-11-20", "v": {"close": 1.0}, "available_at": "2026-11-21T07:16:00+08:00"}
    p.write_text(json.dumps(lt), "utf-8")
    code, r = _rerun(d, monkeypatch)
    assert code == 0 and r["read"]["rerun"] is True and r["read"]["not_available_then"] == []
    assert r["read"]["via_direct"] == [] and all(e["via"] == "pool" for e in r["items"].values())
    assert r["items"]["taiex"]["v"]["close"] != 1.0
    assert r["read_at"].startswith("2026-11-21T07:50")
    assert all("prior" not in e for e in r["items"].values())


def test_fetched_next_day_is_not_available_then(monkeypatch):
    """情境二：池子當晚故障、隔天才補抓 → 回放當時視角讀不到，標當時不可得，不讀穿。"""
    d = _build()
    _edit_daily(d, "2026-11-20", lambda g: g["items"]["taiex"].update(available_at="2026-11-22T10:00:00+08:00"))
    code, r = _rerun(d, monkeypatch)
    assert code == 2 and r["read"]["not_available_then"] == ["taiex"] and "taiex" in r["read"]["missing"]
    e = r["items"]["taiex"]
    assert e["status"] == "not_available_then" and e["via"] == "none" and "v" not in e
    assert "2026-11-22T10:00:00+08:00" in e["notes"][0]


def test_revision_returns_version_known_then(monkeypatch):
    """情境三：來源事後修訂 → digest 留修訂前版本，回放依可用時間取當時那一版。"""
    from pool import digest as dg
    d = tempfile.mkdtemp()
    st = Store(d)
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_clock("2026-11-21T07:15:00+08:00"))
    first = json.loads((Path(d) / "latest" / "digest.json").read_text("utf-8"))["items"]["taiex"]
    real = dg.resolve

    def revised(name, cfg, ctx, policy):
        e = real(name, cfg, ctx, policy)
        if name == "taiex" and e["status"] == "ok":
            e = {**e, "v": {**e["v"], "close": e["v"]["close"] + 5}}
        return e
    monkeypatch.setattr(dg, "resolve", revised)
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_clock("2026-11-21T09:00:00+08:00"), force=True, only={"taiex"})
    monkeypatch.setattr(dg, "resolve", real)
    daily = json.loads((Path(d) / "daily" / "2026-11-20" / "digest.json").read_text("utf-8"))["items"]["taiex"]
    assert daily["rev"] == 1 and daily["prior"][0]["v"] == first["v"]
    code, r = _rerun(d, monkeypatch)                          # 07:50 視角：修訂在 09:00 之後
    e = r["items"]["taiex"]
    assert e["via"] == "pool" and e["v"] == first["v"] and e["available_at"] == first["available_at"]
    assert "當時那一版" in e["note"] and "prior" not in e
    # 修訂早於視角時間時，取修訂後的版本
    _edit_daily(d, "2026-11-20", lambda g: g["items"]["taiex"].update(available_at="2026-11-21T07:40:00+08:00"))
    code, r = _rerun(d, monkeypatch)
    assert r["items"]["taiex"]["v"]["close"] == first["v"]["close"] + 5


def test_backfill_is_not_available_then(monkeypatch):
    """情境四：用 --date 補跑取得的值 → 一律讀不到（L1）。"""
    d = _build()
    _edit_daily(d, "2026-11-20", lambda g: g["items"]["taiex"].update(backfill=True))
    code, r = _rerun(d, monkeypatch)
    assert r["items"]["taiex"]["status"] == "not_available_then" and "補跑" in r["items"]["taiex"]["notes"][0]


def test_legacy_without_available_at_is_not_available_then(monkeypatch):
    """情境五：建置前的舊資料沒有可用時間 → 當時不可得。"""
    d = _build()
    _edit_daily(d, "2026-11-20", lambda g: [e.pop("available_at", None) for e in g["items"].values()])
    code, r = _rerun(d, monkeypatch)
    assert code == 2 and r["read"]["via_direct"] == []
    assert set(r["read"]["not_available_then"]) == {n for n, e in r["items"].items() if e["via"] != "pool"}
    assert r["items"]["taiex"]["status"] == "not_available_then" and "沒有可用時間" in r["items"]["taiex"]["notes"][0]


def test_missing_daily_snapshot_is_not_total_failure(monkeypatch):
    """逐日快照只留 5 份：讀不到就全部標當時不可得、結束碼 2，不退回結束碼 3（退回外部抓取拿到的是今天的版本）。"""
    d = _build()
    (Path(d) / "daily" / "2026-11-20" / "digest.json").unlink()
    code, r = _rerun(d, monkeypatch)
    assert code == 2 and r["read"]["via_direct"] == [] and r["snapshot_id"] is None
    assert all(e["status"] == "not_available_then" for e in r["items"].values())


def test_rerun_history_excludes_later_kbar_and_snapshot_derived(monkeypatch):
    """盤後總覽重跑 11/20 18:23：值都在 11/21 07:15 才入池 → taiex 當時不可得；
    近 60 日序列不得帶入事後才寫的 11/20 K 棒，快照的衍生值與健康狀態（產生在視角之後）也不沿用。"""
    d = _build()
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["items"]["taiex"]["status"] == "not_available_then"
    assert r["taiex_hist"] and r["taiex_hist"][-1][0] < "2026-11-20"
    assert r["derived"] is None


# ---- 當日執行行為不變 ----

def _strip(r):
    for e in r["items"].values():
        for k in ("available_at", "backfill"):
            e.pop(k, None)
    return r


def _sameday(d, now="2026-11-21T07:50:00", profile="chaodilu", date="2026-11-21"):
    f = tempfile.mktemp()
    code = pool_read.main(["--profile", profile, "--date", date, "--out", f, "--data-dir", d, "--now", now],
                          http=FixtureHttp())
    return code, json.loads(Path(f).read_text("utf-8"))


@pytest.mark.parametrize("profile", ["chaodilu", "ustw", "midday"])
def test_same_day_output_unchanged_by_new_fields(profile):
    """當日執行：digest 多了 available_at、backfill、prior，讀取結果（狀態、數值、來源、結束碼）和沒有這些欄位時完全相同。"""
    d = _build()
    code1, r1 = _sameday(d, profile=profile)
    for rel in ("latest/digest.json", "daily/2026-11-20/digest.json"):
        p = Path(d) / rel
        g = json.loads(p.read_text("utf-8"))
        for e in g["items"].values():
            for k in ("available_at", "backfill", "prior"):
                e.pop(k, None)
        p.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
    code2, r2 = _sameday(d, profile=profile)
    assert code1 == code2 and _strip(r1) == _strip(r2)
    assert "rerun" not in r1["read"]


def test_same_day_without_now_reads_latest(monkeypatch):
    """排程報告的實際呼叫（不帶 --now、報告日＝今天）：照舊讀 latest，結果和 --now 同一時刻相同。"""
    d = _build()
    code1, r1 = _sameday(d)
    monkeypatch.setattr(cal_mod, "now_tw", lambda: dt.datetime.fromisoformat("2026-11-21T07:50:00+08:00"))
    f = tempfile.mktemp()
    code2 = pool_read.main(["--profile", "chaodilu", "--date", "2026-11-21", "--out", f, "--data-dir", d], http=FixtureHttp())
    r2 = json.loads(Path(f).read_text("utf-8"))
    assert code1 == code2 == 0 and r1["items"] == r2["items"] and "rerun" not in r2["read"]


def test_negative_age_latest_rejected():
    """資料年齡為負的 latest（快照產生在報告時間之後）拒用：改讀穿，不把之後才產生的快照當成當時可得。"""
    d = _build()
    code, r = _sameday(d, now="2026-11-21T06:15:00")
    assert any("資料年齡" in n for n in r["read"]["notes"])
    assert code == 1 and r["read"]["via_direct"] and not any(e["via"] == "pool" for e in r["items"].values())
