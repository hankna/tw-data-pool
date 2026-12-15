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


def _series_hash(d, day, bump=0.0):
    """taiex_daily 這一天的序列欄位雜湊（和 pool.run 寫 series_sha256 同一個算法）；bump 用來造出對不上的雜湊。"""
    from pool.run import SERIES_FIELDS
    from pool.store import value_sha256
    r = next(x for x in Store(d).rows("taiex_daily") if x["date"] == day)
    return value_sha256({f: (float(r[f]) + (bump if f == "close" else 0)) if r[f] else None for f in SERIES_FIELDS["taiex"]})


def _avail_rows(d, rows, bump=None):
    from pool.store import value_sha256
    bump = bump or {}
    Store(d).append_availability([{"date": dd, "item": it, "seen_at": seen, "src": "x",
                                   "value_sha256": value_sha256({"k": vv}), "backfill": bf,
                                   "series_sha256": _series_hash(d, dd, bump.get(dd, 0.0)) if it == "taiex" else ""}
                                  for dd, it, seen, vv, bf in rows], today=dt.date(2026, 11, 21))


def test_rerun_history_series_health_vixcheck(monkeypatch):
    """盤後總覽重跑 11/20 18:23：值都在 11/21 07:15 才入池 → taiex 當時不可得。
    覆核 #36 指正 1、6：近 60 日序列只留能證明當時版本的日子（有 availability、最早一版在視角前取得、之後沒修訂），
    資料日當天的 K 棒不帶入；快照的衍生值、健康狀態與 vix_check（產生在視角之後）都不沿用。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    ok, mism, revised, bf = series[-6:-3], series[-3], series[-2], series[-1]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in ok + [mism, revised]]
                + [(revised, "taiex", "2026-11-20T19:00:00+08:00", 2, False),           # 視角之後才修訂
                   (bf, "taiex", "2026-11-20T10:00:00+08:00", 1, True)],                # 補跑取得
                bump={mism: 5.0})                                                        # 序列現值和版本對不上（#47 指正 1）
    def edit(g):
        g.update(health={"alert": True, "bad": ["taiex"], "notes": ["未來的警示"]})
        g["items"]["opt_struct"]["v"]["vol"]["vix_check"] = {"suspect": True, "iv30": 20.0, "diff_pct": -50.0}
    _edit_daily(d, "2026-11-20", edit)
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["items"]["taiex"]["status"] == "not_available_then"
    assert [h[0] for h in r["taiex_hist"]] == ok
    assert any("加權序列排除" in n for n in r["read"]["notes"])
    assert r["derived"] is None
    assert "未來的警示" not in json.dumps(r["health"], ensure_ascii=False) and r["health"].get("bad") in (None, [])
    assert not any("台指 VIX 疑似異常" in n for n in r["read"]["notes"])


def test_rerun_allow_prev_respects_available_at(monkeypatch):
    """allow_prev：前一交易日的值也要視角時間前已入池。11/23（週一）重跑盤後總覽：當天快照不存在，
    margin 取 11/20 的值；它 11/21 07:15 入池，早於 11/23 18:23 → 可用；改成 11/24 才入池 → 當時不可得。"""
    d = _build()
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-23")
    assert r["items"]["margin"]["via"] == "pool" and r["items"]["margin"]["asof"] == "2026-11-20"
    assert r["items"]["taiex"]["status"] == "not_available_then"
    _edit_daily(d, "2026-11-20", lambda g: g["items"]["margin"].update(available_at="2026-11-24T08:00:00+08:00"))
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-23")
    assert r["items"]["margin"]["status"] == "not_available_then"


def test_rerun_series_excluded_when_availability_unreadable(monkeypatch):
    """覆核 #47 指正 2：年度封存讀不到（版本紀錄可能不完整）時，那一年的日期都不留；主檔讀不到則全部不留。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert [h[0] for h in r["taiex_hist"]] == series[-3:]
    (Path(d) / "series" / "availability_2026.csv").unlink()
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    (Path(d) / "series" / "availability.csv").unlink()
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []


def test_rerun_calendar_not_enough_even_if_computable(monkeypatch):
    """覆核 #47 指正 3：日曆涵蓋不足但仍算得出日期時，也直接當不可得（不拿不足的日曆硬算）。"""
    d = _build()
    days = [r["date"] for r in Store(d).rows("tw_calendar")]
    keep = [x for x in days if "2026-11-01" <= x <= "2026-11-30"]               # 算得出 tw_last，但不夠 95 天
    (Path(d) / "series" / "tw_calendar.csv").write_text("date\n" + "".join(f"{x}\n" for x in keep), "utf-8")
    from pool import calendar as cm
    assert not cm.enough([dt.date.fromisoformat(x) for x in keep], dt.date(2026, 11, 21))
    cm.compute(cm.parse_now("2026-11-21T07:50:00"), [dt.date.fromisoformat(x) for x in keep])     # 算得出來
    code, r = _rerun(d, monkeypatch)
    assert code == 2 and all(e["status"] == "not_available_then" for e in r["items"].values())


def test_prior_without_status_not_replayed(monkeypatch):
    """覆核 #47 指正 4：沒記狀態的修訂前版本（可能是 conflict）無法還原，當不可得，不推定為 ok。"""
    d = _build()

    def edit(g):
        e = g["items"]["taiex"]
        old = {k: e[k] for k in ("v", "src", "available_at") if k in e}
        e.update(rev=1, v={**e["v"], "close": e["v"]["close"] + 9}, available_at="2026-11-21T09:00:00+08:00",
                 prior=[{**old, "rev": 0}])
    _edit_daily(d, "2026-11-20", edit)
    code, r = _rerun(d, monkeypatch)
    assert r["items"]["taiex"]["status"] == "not_available_then"


def test_rerun_calendar_missing_no_external_fetch(monkeypatch):
    """覆核 #36 指正 3：歷史重跑不向外補抓交易日曆；日曆不足時全部標當時不可得、結束碼 2（不是 3）。"""
    d = _build()
    (Path(d) / "series" / "tw_calendar.csv").write_text("date\n2026-11-20\n", "utf-8")
    code, r = _rerun(d, monkeypatch)
    assert code == 2 and r["read"]["rerun"] is True
    assert all(e["status"] == "not_available_then" for e in r["items"].values())


def test_prior_replay_uses_version_status(monkeypatch):
    """覆核 #36 指正 2：修訂前是 ok、修訂後是 conflict，回放取舊版時狀態也是舊版的 ok，不帶事後的對帳結果。"""
    d = _build()

    def edit(g):
        e = g["items"]["taiex"]
        old = {k: e[k] for k in ("v", "src", "status", "available_at") if k in e}
        e.update(status="conflict", xcheck="conflict", alt={"src": "x", "v": {}}, rev=1,
                 v={**e["v"], "close": e["v"]["close"] + 9}, available_at="2026-11-21T09:00:00+08:00", prior=[{**old, "rev": 0}])
    _edit_daily(d, "2026-11-20", edit)
    code, r = _rerun(d, monkeypatch)
    e = r["items"]["taiex"]
    assert e["status"] == "ok" and "xcheck" not in e and "alt" not in e and e["rev"] == 0


def test_prior_capped_and_unchanged_refetch_keeps_snapshot(monkeypatch):
    """覆核 #36 指正 7：連續修訂超過 5 次只留最近 5 版；內容相同的重抓不改 prior 與快照編號。"""
    from pool import digest as dg
    d = tempfile.mkdtemp()
    st = Store(d)
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_clock("2026-11-21T07:15:00+08:00"))
    real = dg.resolve
    bump = [0]

    def revised(name, cfg, ctx, policy):
        e = real(name, cfg, ctx, policy)
        if name == "taiex" and e["status"] == "ok":
            e = {**e, "v": {**e["v"], "close": e["v"]["close"] + bump[0]}}
        return e
    monkeypatch.setattr(dg, "resolve", revised)
    for i in range(1, 8):
        bump[0] = i
        out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_clock(f"2026-11-21T0{8 + i // 6}:{(i * 7) % 60:02d}:00+08:00"),
                         force=True, only={"taiex"})
    e = out["items"]["taiex"]
    assert e["rev"] == 7 and len(e["prior"]) == 5 and [x["rev"] for x in e["prior"]] == [2, 3, 4, 5, 6]
    again = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_clock("2026-11-21T10:00:00+08:00"),
                       force=True, only={"taiex"})
    assert again["items"]["taiex"]["prior"] == e["prior"] and again["snapshot_id"] == out["snapshot_id"]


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


def test_negative_age_latest_health_not_inherited():
    """覆核 #36 指正 4：被拒用的未來快照，它的 health（bad、alert、notes）也不沿用。"""
    d = _build()
    p = Path(d) / "latest" / "digest.json"
    g = json.loads(p.read_text("utf-8"))
    g["health"] = {"alert": True, "bad": ["taiex"], "notes": ["未來的警示"], "clock_late": False}
    p.write_text(json.dumps(g, ensure_ascii=False), "utf-8")
    code, r = _sameday(d, now="2026-11-21T06:15:00")
    assert "未來的警示" not in json.dumps(r["health"], ensure_ascii=False) and not r["health"].get("bad")
    code, r = _sameday(d, now="2026-11-21T07:50:00")             # 正常年齡照舊沿用
    assert "未來的警示" in r["health"]["notes"]


def test_negative_age_latest_rejected():
    """資料年齡為負的 latest（快照產生在報告時間之後）拒用：改讀穿，不把之後才產生的快照當成當時可得。"""
    d = _build()
    code, r = _sameday(d, now="2026-11-21T06:15:00")
    assert any("資料年齡" in n for n in r["read"]["notes"])
    assert code == 1 and r["read"]["via_direct"] and not any(e["via"] == "pool" for e in r["items"].values())


# ---- 2026-12-15 覆核 #49 的修正 ----

def test_rerun_duplicate_series_dates_excluded(monkeypatch):
    """指正 1：序列同一天有兩列時無法判定哪一列是當時版本，那一天整個排除。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    p = Path(d) / "series" / "taiex_daily.csv"
    lines = p.read_text("utf-8").splitlines()
    dup = next(l for l in lines if l.startswith(series[-1]))
    p.write_text("\n".join(lines[:1] + [dup.replace(dup.split(",")[4], "1.0", 1)] + lines[1:]) + "\n", "utf-8")
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert [h[0] for h in r["taiex_hist"]] == series[-3:-1]


@pytest.mark.parametrize("content", ["", "foo,bar\n1,2\n"])
def test_rerun_invalid_availability_files(monkeypatch, content):
    """指正 2：主檔空檔或表頭不對 → 全部不留；年度封存空檔或表頭不對 → 那一年不留。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    arch = Path(d) / "series" / "availability_2026.csv"
    keep = arch.read_text("utf-8")
    arch.write_text(content, "utf-8")
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []
    arch.write_text(keep, "utf-8")
    (Path(d) / "series" / "availability.csv").write_text(content, "utf-8")
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []


def test_rerun_bad_rev_in_archive_limited_to_that_year(monkeypatch):
    """指正 4：年度封存有非數字 rev → 只排除那一年，不中斷整個判斷（主檔的日期照常可用）。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    arch = Path(d) / "series" / "availability_2026.csv"
    arch.write_text(arch.read_text("utf-8") + "2026-01-02,taiex,abc,2026-01-02T14:31:00+08:00,,x,h,false,,3,\n", "utf-8")
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []                        # 2026 年封存無效 → 2026 的日期都不留（序列都在 2026）


import pytest


@pytest.mark.parametrize("bad_line", [
    "2026-11-10,taiex",                                                       # 截斷列：rev 欄整個沒有
    "2026-11-10,taiex,,2026-11-10T14:31:00+08:00,,x,h,false,,3,",             # rev 空白
    "2026-11-10,taiex,-1,2026-11-10T14:31:00+08:00,,x,h,false,,3,",           # rev 負數
])
@pytest.mark.parametrize("where", ["availability.csv", "availability_2026.csv"])
def test_rerun_missing_blank_negative_rev_invalidates_that_file(monkeypatch, where, bad_line):
    """第 5 輪覆核 #50 指正 2：缺漏、空白、負數的版本號都不能當合法的第 0 版（會蓋掉真正的第 0 版，或讓不完整的紀錄通過）。
    主檔無效 → 全部不留；某年度封存無效 → 只有那一年的日期不留（這裡序列都在 2026，所以兩種都清空）。"""
    d = _build()
    series = [r["date"] for r in Store(d).rows("taiex_daily") if r["date"] < "2026-11-20"]
    _avail_rows(d, [(x, "taiex", f"{x}T14:31:00+08:00", 1, False) for x in series[-3:]])
    code, r0 = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert [h[0] for h in r0["taiex_hist"]] == series[-3:]                   # 對照：沒有壞列時三天都留
    f = Path(d) / "series" / where
    f.write_text(f.read_text("utf-8") + bad_line + "\n", "utf-8")
    code, r = _rerun(d, monkeypatch, profile="panhou", date="2026-11-20")
    assert r["taiex_hist"] == []


def test_prior_newest_at_view_without_status_returns_none(monkeypatch):
    """指正 3：視角前最近的一版沒記狀態時直接不可得，不回放更舊（當時已被取代）的版本。"""
    d = _build()

    def edit(g):
        e = g["items"]["taiex"]
        base = {k: e[k] for k in ("v", "src") if k in e}
        e.update(rev=2, v={**e["v"], "close": e["v"]["close"] + 9}, available_at="2026-11-21T09:00:00+08:00",
                 prior=[{**base, "status": "ok", "available_at": "2026-11-21T07:00:00+08:00", "rev": 0},
                        {**base, "available_at": "2026-11-21T07:30:00+08:00", "rev": 1}])
    _edit_daily(d, "2026-11-20", edit)
    code, r = _rerun(d, monkeypatch)                    # 視角 07:50：當時有效的是 rev 1（沒記狀態）
    assert r["items"]["taiex"]["status"] == "not_available_then"
