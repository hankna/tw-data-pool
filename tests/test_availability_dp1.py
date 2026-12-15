"""DP-1（#23 第 1 項，2026-12-15）：availability 只增不改的版本列、年度封存、digest 每項加 available_at。

驗收：補跑不改既有列；值變更會新增版本。"""
import csv
import datetime as dt
import json

from pool import calendar as cal_mod, run as runmod
from pool.store import Store, value_sha256, SERIES
from tests.fixture_http import FixtureHttp

NOW = cal_mod.parse_now("2026-11-21T07:15:00")
TODAY = dt.date(2026, 12, 15)


def _row(date="2026-12-14", item="taiex", seen="2026-12-14T14:31:05+08:00", v=None, backfill=False, src="TWSE:x"):
    return {"date": date, "item": item, "seen_at": seen, "src": src,
            "value_sha256": value_sha256(v if v is not None else {"close": 1.0}), "backfill": backfill}


def _read(p):
    with open(p, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def test_columns_match_design():
    assert SERIES["availability"][:8] == ["date", "item", "rev", "seen_at", "pub_at", "src", "value_sha256", "backfill"]


def test_same_value_rewrite_and_backfill_do_not_touch_existing_rows(tmp_path):
    st = Store(tmp_path)
    assert len(st.append_availability([_row()], today=TODAY)) == 1
    before = (tmp_path / "series" / "availability.csv").read_text("utf-8")
    # 同值重寫（整數與同值浮點）、隔天用 --date 補跑取得同一個值：都不新增、不改既有列
    assert st.append_availability([_row(seen="2026-12-15T05:12:00+08:00", v={"close": 1})], today=TODAY) == []
    assert st.append_availability([_row(seen="2026-12-16T10:00:00+08:00", backfill=True)], today=TODAY) == []
    assert (tmp_path / "series" / "availability.csv").read_text("utf-8") == before
    r = st.rows("availability")[0]
    assert (r["rev"], r["seen_at"], r["backfill"], r["first_ok_at"]) == ("0", "2026-12-14T14:31:05+08:00", "false",
                                                                          "2026-12-14T14:31:05+08:00")


def test_value_change_appends_new_revision(tmp_path):
    st = Store(tmp_path)
    st.append_availability([_row()], today=TODAY)
    add = st.append_availability([_row(seen="2026-12-15T05:12:30+08:00", v={"close": 2.0})], today=TODAY)
    assert [x["rev"] for x in add] == ["1"]
    rows = st.rows("availability")
    assert [(r["rev"], r["seen_at"]) for r in rows] == [("0", "2026-12-14T14:31:05+08:00"), ("1", "2026-12-15T05:12:30+08:00")]
    assert rows[0]["value_sha256"] == value_sha256({"close": 1.0})        # 舊版原樣保留
    assert rows[1]["first_ok_at"] == "2026-12-14T14:31:05+08:00"          # 相容欄記這個鍵第一次取得的時間
    # 值改回原值也是新的一版（最新一版變了）
    assert [x["rev"] for x in st.append_availability([_row(seen="2026-12-15T06:00:00+08:00")], today=TODAY)] == ["2"]


def test_backfill_flag_and_new_key(tmp_path):
    st = Store(tmp_path)
    add = st.append_availability([_row(date="2026-12-01", seen="2026-12-15T09:00:00+08:00", backfill=True)], today=TODAY)
    assert add[0]["backfill"] == "true" and add[0]["rev"] == "0"


def test_legacy_rows_kept_verbatim(tmp_path):
    """建置前的舊列（date,item,first_ok_at,src）原值不動，只補新欄位的空值；之後新值記成 rev 1。"""
    p = tmp_path / "series" / "availability.csv"
    p.parent.mkdir(parents=True)
    p.write_text("date,item,first_ok_at,src\n2026-12-12,taiex,2026-12-12T14:12:00+08:00,TWSE:x\n", "utf-8")
    st = Store(tmp_path)
    assert st.append_availability([_row(date="2026-12-12", seen="2026-12-15T05:12:00+08:00")], today=TODAY)[0]["rev"] == "1"
    old, new = st.rows("availability")
    assert (old["date"], old["item"], old["first_ok_at"], old["src"], old["rev"], old["seen_at"], old["value_sha256"]) == \
        ("2026-12-12", "taiex", "2026-12-12T14:12:00+08:00", "TWSE:x", "0", "", "")
    assert new["first_ok_at"] == "2026-12-12T14:12:00+08:00"


def test_yearly_archive_survives_retention(tmp_path):
    st = Store(tmp_path)
    st.append_availability([_row(date="2025-12-30", seen="2025-12-30T14:31:00+08:00")], today=dt.date(2026, 1, 2))
    st.append_availability([_row(date="2026-12-14")], today=TODAY)          # 主檔只留 60 天：2025-12-30 被清掉
    assert [r["date"] for r in st.rows("availability")] == ["2026-12-14"]
    assert [r["date"] for r in _read(tmp_path / "series" / "availability_2025.csv")] == ["2025-12-30"]
    assert [r["date"] for r in _read(tmp_path / "series" / "availability_2026.csv")] == ["2026-12-14"]
    # 補跑很舊的日子取得不同的值：rev 接在封存的最新一版之後，不從 0 重來
    add = st.append_availability([_row(date="2025-12-30", seen="2026-12-15T10:00:00+08:00", v={"close": 9.0}, backfill=True)],
                                 today=TODAY)
    assert add[0]["rev"] == "1"
    arch = _read(tmp_path / "series" / "availability_2025.csv")
    assert [(r["rev"], r["backfill"]) for r in arch] == [("0", "false"), ("1", "true")]
    assert [r["date"] for r in st.rows("availability")] == ["2026-12-14"]


def test_missing_fields_rejected(tmp_path):
    import pytest
    with pytest.raises(ValueError):
        Store(tmp_path).append_availability([{"date": "2026-12-14", "item": "taiex", "seen_at": "", "value_sha256": "x"}])


class _Clock:
    """每呼叫一次往後推 1 秒的實際時鐘，驗證可用時間是「各項目抓取完成當下」而不是該輪開跑時間。"""

    def __init__(self, start):
        self.t = dt.datetime.fromisoformat(start)

    def __call__(self):
        self.t += dt.timedelta(seconds=1)
        return self.t


def test_run_records_wall_clock_available_at_in_digest_and_series(tmp_path):
    st = Store(tmp_path)
    clk = _Clock("2026-11-21T07:20:00+08:00")
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    done = {n: e for n, e in out["items"].items() if e["status"] in ("ok", "conflict")}
    assert done
    ats = [e["available_at"] for e in done.values()]
    assert all(a > "2026-11-21T07:20:00+08:00" for a in ats) and len(set(ats)) > 1   # 逐項時間，不是同一個開跑時間
    assert not any(e.get("backfill") for e in done.values())
    rows = {(r["date"], r["item"]): r for r in st.rows("availability")}
    for n, e in done.items():
        r = rows[(e["asof"], n)]
        assert (r["seen_at"], r["rev"], r["backfill"]) == (e["available_at"], "0", "false")
        assert r["value_sha256"] == value_sha256(e["v"])
    disk = json.loads((tmp_path / "latest" / "digest.json").read_text("utf-8"))
    assert disk["items"]["taiex"]["available_at"] == done["taiex"]["available_at"]
    # 再跑一次（項目都已完成、值沒變）：可用時間沿用、availability 不新增列、快照不變
    n_rows = len(st.rows("availability"))
    out2 = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    assert out2["items"]["taiex"]["available_at"] == done["taiex"]["available_at"]
    assert len(st.rows("availability")) == n_rows and out2["snapshot_id"] == out["snapshot_id"]
    # 強制重抓、值沒變：可用時間仍沿用第一次
    out3 = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk, force=True, only={"taiex"})
    assert out3["items"]["taiex"]["available_at"] == done["taiex"]["available_at"]
    assert len(st.rows("availability")) == n_rows


def test_run_revision_gets_new_available_at_and_version(tmp_path, monkeypatch):
    from pool import digest as dg
    st = Store(tmp_path)
    clk = _Clock("2026-11-21T07:20:00+08:00")
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    first = out["items"]["taiex"]
    real = dg.resolve

    def revised(name, cfg, ctx, policy):
        e = real(name, cfg, ctx, policy)
        if name == "taiex" and e["status"] == "ok":
            e = {**e, "v": {**e["v"], "close": e["v"]["close"] + 1}}
        return e
    monkeypatch.setattr(dg, "resolve", revised)
    out2 = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk, force=True, only={"taiex"})
    e = out2["items"]["taiex"]
    assert e["rev"] == 1 and e["available_at"] > first["available_at"]
    vers = [r for r in st.rows("availability") if r["item"] == "taiex"]
    assert [(r["rev"], r["seen_at"]) for r in vers] == [("0", first["available_at"]), ("1", e["available_at"])]


def test_cli_date_backfill_marks_backfill(tmp_path, monkeypatch):
    """--date 補跑：digest 與 availability 都標 backfill；可用時間是實際時鐘，不是該日 18:00。"""
    import pool.run as pr
    from pool import digest as dg
    days = [dt.date(2026, 12, x) for x in (14, 15, 16, 17, 18)]
    monkeypatch.setattr(pr, "load_days", lambda http, store, today, refresh=False, notes=None: days)
    monkeypatch.setattr(pr, "Http", lambda: None)
    cat = dg.load_catalog()
    monkeypatch.setattr(dg, "load_catalog", lambda: {**cat, "items": {"tpex": cat["items"]["tpex"]}})
    monkeypatch.setattr(dg, "resolve", lambda name, cfg, ctx, policy: {
        "status": "ok", "asof": ctx.cal["tw_last"], "src": "TPEx:x", "v": {"close": 300.0, "chg_pct": 0.1}})
    monkeypatch.setattr(cal_mod, "now_tw", lambda: dt.datetime.fromisoformat("2026-12-18T10:00:00+08:00"))
    pr.main(["--date", "2026-12-16", "--data-dir", str(tmp_path)])
    d = json.loads((tmp_path / "daily" / "2026-12-16" / "digest.json").read_text("utf-8"))
    assert d["items"]["tpex"]["backfill"] is True
    assert d["items"]["tpex"]["available_at"] == "2026-12-18T10:00:00+08:00"
    r = Store(tmp_path).rows("availability")[0]
    assert (r["date"], r["seen_at"], r["backfill"]) == ("2026-12-16", "2026-12-18T10:00:00+08:00", "true")


def test_maintain_health_uses_first_version_and_skips_backfill(tmp_path):
    from pool import maintain, digest as dg
    st = Store(tmp_path)
    rows = [_row(date=f"2026-12-{d:02d}", seen=f"2026-12-{d:02d}T14:{30 + d:02d}:00+08:00") for d in range(1, 7)]
    rows.append(_row(date="2026-12-07", seen="2026-12-15T23:59:00+08:00", backfill=True))
    st.append_availability(rows, today=TODAY)
    st.append_availability([_row(date="2026-12-06", seen="2026-12-07T05:12:00+08:00", v={"close": 3.0})], today=TODAY)
    h = maintain.health(st, dg.load_catalog())
    assert h["items"]["taiex"]["n"] == 6 and h["items"]["taiex"]["p90_hhmm"] == "14:36"


# ---- 2026-12-15 Codex 覆核 #35 的修正 ----

def test_hash_types_and_exact_numbers():
    """指正 5：數字與字串分開；大整數不經浮點；0 與 -0.0、整數與同值浮點相同。"""
    assert value_sha256({"a": 1}) != value_sha256({"a": "1.0"}) and value_sha256({"a": 1}) != value_sha256({"a": "1"})
    assert value_sha256({"a": 2 ** 60}) != value_sha256({"a": 2 ** 60 + 1})
    assert value_sha256({"a": 0}) == value_sha256({"a": -0.0}) == value_sha256({"a": 0.0})
    assert value_sha256({"a": 23456}) == value_sha256({"a": 23456.0}) and value_sha256({"a": 100}) == value_sha256({"a": 1e2})
    assert value_sha256({"a": 1.5}) != value_sha256({"a": 1.25})


def test_legacy_row_then_same_value_backfill_not_a_revision(tmp_path):
    """指正 1：最新一版是舊列（沒有雜湊）而新列是補跑：分不出是否修訂，不新增版本；非補跑的修訂照常新增。"""
    p = tmp_path / "series" / "availability.csv"
    p.parent.mkdir(parents=True)
    p.write_text("date,item,first_ok_at,src\n2026-12-12,taiex,2026-12-12T14:12:00+08:00,TWSE:x\n", "utf-8")
    st = Store(tmp_path)
    eff = {}
    assert st.append_availability([_row(date="2026-12-12", seen="2026-12-15T10:00:00+08:00", backfill=True)],
                                  today=TODAY, effective=eff) == []
    x = eff[("2026-12-12", "taiex")]
    assert x["same"] is False and x["row"]["seen_at"] == "" and x["row"]["first_ok_at"].startswith("2026-12-12T14")
    assert len(st.rows("availability")) == 1


def test_stale_observation_not_appended_after_newer_version(tmp_path):
    """指正 2：seen_at 早於最新一版的觀測（舊 digest 的值）不得排到新版後面。"""
    st = Store(tmp_path)
    st.append_availability([_row(seen="2026-12-14T14:31:00+08:00")], today=TODAY)
    st.append_availability([_row(seen="2026-12-15T05:12:00+08:00", v={"close": 2.0})], today=TODAY)
    assert st.append_availability([_row(seen="2026-12-14T15:00:00+08:00", v={"close": 3.0})], today=TODAY) == []
    assert [r["rev"] for r in st.rows("availability")] == ["0", "1"]


def test_archive_written_but_main_lagging_does_not_reuse_rev(tmp_path):
    """指正 4：年度封存已寫、主檔沒寫成（中斷）時，下一次依兩邊最大 rev 接續，不重用 rev、不遺失封存紀錄。"""
    st = Store(tmp_path)
    st.append_availability([_row(seen="2026-12-14T14:31:00+08:00")], today=TODAY)
    main_before = (tmp_path / "series" / "availability.csv").read_text("utf-8")
    st.append_availability([_row(seen="2026-12-15T05:12:00+08:00", v={"close": 2.0})], today=TODAY)
    (tmp_path / "series" / "availability.csv").write_text(main_before, "utf-8")     # 模擬主檔寫入前中斷
    add = st.append_availability([_row(seen="2026-12-15T06:00:00+08:00", v={"close": 3.0})], today=TODAY)
    assert [x["rev"] for x in add] == ["2"]
    arch = _read(tmp_path / "series" / "availability_2026.csv")
    assert [(r["rev"], r["value_sha256"]) for r in arch] == [("0", value_sha256({"close": 1.0})),
                                                             ("1", value_sha256({"close": 2.0})),
                                                             ("2", value_sha256({"close": 3.0}))]


def test_digest_aligned_with_availability_when_digest_lost(tmp_path, monkeypatch):
    """指正 3：digest 留存已清掉，補跑取得同一個值：availability 不新增版本，digest 沿用原本的取得時間、不標補跑。"""
    import pool.run as pr
    from pool import digest as dg
    days = [dt.date(2026, 12, x) for x in (14, 15, 16, 17, 18)]
    monkeypatch.setattr(pr, "load_days", lambda http, store, today, refresh=False, notes=None: days)
    monkeypatch.setattr(pr, "Http", lambda: None)
    cat = dg.load_catalog()
    monkeypatch.setattr(dg, "load_catalog", lambda: {**cat, "items": {"tpex": cat["items"]["tpex"]}})
    monkeypatch.setattr(dg, "resolve", lambda name, cfg, ctx, policy: {
        "status": "ok", "asof": ctx.cal["tw_last"], "src": "TPEx:x", "v": {"close": 300.0, "chg_pct": 0.1}})
    st = Store(tmp_path)
    st.append_availability([{"date": "2026-12-16", "item": "tpex", "seen_at": "2026-12-16T14:13:00+08:00", "src": "TPEx:x",
                             "value_sha256": value_sha256({"close": 300.0, "chg_pct": 0.1})}], today=dt.date(2026, 12, 18))
    monkeypatch.setattr(cal_mod, "now_tw", lambda: dt.datetime.fromisoformat("2026-12-18T10:00:00+08:00"))
    pr.main(["--date", "2026-12-16", "--data-dir", str(tmp_path)])
    d = json.loads((tmp_path / "daily" / "2026-12-16" / "digest.json").read_text("utf-8"))
    assert d["items"]["tpex"]["available_at"] == "2026-12-16T14:13:00+08:00" and "backfill" not in d["items"]["tpex"]
    assert len(st.rows("availability")) == 1
    assert "_obs" not in d["items"]["tpex"]


def test_reused_items_submitted_but_deduped_and_retry_after_failed_write(tmp_path, monkeypatch):
    """第 2 輪覆核 #41 指正 2：沿用前一輪的項目也送（前一輪寫入失敗時下一輪補上），同值不新增列。"""
    st = Store(tmp_path)
    clk = _Clock("2026-11-21T07:20:00+08:00")
    real = Store.append_availability

    def boom(self, rows, **kw):
        raise OSError("磁碟寫入失敗")
    monkeypatch.setattr(Store, "append_availability", boom)
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    assert any(x["series"] == "availability" for x in out["health"]["series_errors"])
    assert st.rows("availability") == []
    monkeypatch.setattr(Store, "append_availability", real)
    out2 = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)     # 全部沿用，但補寫進 availability
    rows = st.rows("availability")
    assert {(r["item"], r["seen_at"]) for r in rows} == {(n, e["available_at"]) for n, e in out2["items"].items()
                                                         if e.get("available_at")}
    n = len(rows)
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    assert len(st.rows("availability")) == n


def test_stale_observation_digest_keeps_own_time(tmp_path):
    """第 2 輪覆核 #41 指正 1：觀測被當成過時擋下時（最新一版是別的值），digest 保留這個值自己的時間，
    不拿別的值的時間配它。"""
    from pool.run import update_series
    st = Store(tmp_path)
    st.append_availability([_row(date="2026-11-20", item="tpex", seen="2026-11-21T09:00:00+08:00", v={"close": 2.0})],
                           today=TODAY)
    e = {"status": "ok", "asof": "2026-11-20", "src": "TPEx:x", "v": {"close": 1.0}, "available_at": "2026-11-21T08:00:00+08:00"}
    update_series(st, {"tpex": e}, {}, "x", wall_iso="2026-11-21T10:00:00+08:00")
    assert e["available_at"] == "2026-11-21T08:00:00+08:00"
    assert len(st.rows("availability")) == 1


def test_hash_exact_beyond_decimal_context_and_float_int_equal():
    """第 2 輪覆核 #41 指正 3：10**30 與 10**30+1 不同；2**60 與 float(2**60) 相同。指正 5：陣列與數字標記不碰撞。"""
    assert value_sha256({"a": 10 ** 30}) != value_sha256({"a": 10 ** 30 + 1})
    assert value_sha256({"a": 2 ** 60}) == value_sha256({"a": float(2 ** 60)})
    assert value_sha256({"a": 1}) != value_sha256({"a": ["#n", "1"]})
    assert value_sha256({"a": [1, 2]}) != value_sha256({"a": ["#n", "1"]})
    assert value_sha256({"a": 0.1}) == value_sha256({"a": 0.1}) and value_sha256({"a": 0.1}) != value_sha256({"a": 0.10000000000000002})


def _write_pre_v3(tmp_path, rows):
    """直接寫入第 3 版之前的列（沒有 hash_v 欄），模擬 DP-1 上線當天以 v1／v2 編碼寫入的紀錄。"""
    p = tmp_path / "series" / "availability.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("date,item,rev,seen_at,pub_at,src,value_sha256,backfill,first_ok_at\n"
                 + "".join(f"{d},{it},0,{seen},,x,{h},false,{seen}\n" for d, it, seen, h in rows), "utf-8")


def _obs(d, v, backfill=True, reuse=False):
    from pool.store import legacy_value_sha256s
    return {"date": d, "item": "taiex", "seen_at": "2026-12-15T10:00:00+08:00", "src": "x", "value_sha256": value_sha256(v),
            "backfill": backfill, "_alt_hashes": legacy_value_sha256s(v), "_reuse": reuse}


def test_rows_hashed_by_older_encoding_are_same_value(tmp_path):
    """第 2 輪覆核 #41 指正 4：DP-1 上線當天以舊版編碼寫入的雜湊，同值補跑不得新增版本；
    第 3 輪覆核 #45 指正 4：整數與整數值浮點互換（2**60 與 float(2**60)）雙向都認得。"""
    from pool.store import _canon_v1, _canon_v2, _sha
    v = {"close": 23456, "chg": -12.5, "big": float(2 ** 60), "list": [1, 2]}
    _write_pre_v3(tmp_path, [("2026-12-10", "taiex", "2026-12-10T14:31:00+08:00", _sha(_canon_v1(v))),
                             ("2026-12-11", "taiex", "2026-12-11T14:31:00+08:00", _sha(_canon_v2(v)))])
    st = Store(tmp_path)
    w = {"close": 23456.0, "chg": -12.5, "big": 2 ** 60, "list": [1.0, 2]}      # 同值、整數浮點互換
    for d in ("2026-12-10", "2026-12-11"):
        eff = {}
        assert st.append_availability([_obs(d, w)], today=TODAY, effective=eff) == [] and eff[(d, "taiex")]["same"] is True
    assert len(st.rows("availability")) == 2


def test_old_encoding_compat_only_for_pre_v3_rows(tmp_path):
    """第 3 輪覆核 #45 指正 1：舊編碼相容只對 hash_v 空白的列。第 3 版的列存數字 1，之後觀測到陣列 ["#n","1"]
    （v2 編碼下兩者相同）必須記成修訂。"""
    st = Store(tmp_path)
    st.append_availability([{"date": "2026-12-14", "item": "taiex", "seen_at": "2026-12-14T14:31:00+08:00", "src": "x",
                             "value_sha256": value_sha256({"a": 1})}], today=TODAY)
    assert st.rows("availability")[0]["hash_v"] == "3"
    add = st.append_availability([_obs("2026-12-14", {"a": ["#n", "1"]}, backfill=False)], today=TODAY)
    assert [x["rev"] for x in add] == ["1"]


def test_reused_value_never_appended_when_key_has_a_version(tmp_path):
    """第 3 輪覆核 #45 指正 3：沿用前一輪的值不是新觀測；同時間戳、不同值也不追加（只在完全沒有紀錄時補寫）。"""
    st = Store(tmp_path)
    st.append_availability([_row(seen="2026-12-15T05:12:00+08:00", v={"close": 2.0})], today=TODAY)
    old = {**_obs("2026-12-14", {"close": 1.0}, backfill=False, reuse=True), "seen_at": "2026-12-15T05:12:00+08:00"}
    eff = {}
    assert st.append_availability([old], today=TODAY, effective=eff) == [] and eff[("2026-12-14", "taiex")]["same"] is False
    assert [r["rev"] for r in st.rows("availability")] == ["0"]
    assert [x["rev"] for x in st.append_availability([{**old, "date": "2026-12-13"}], today=TODAY)] == ["0"]   # 沒有紀錄：補寫


def test_series_sha256_recorded_for_taiex(tmp_path):
    """taiex 的版本列記 series_sha256（寫進 taiex_daily 的欄位雜湊），供歷史重跑核對序列現值。"""
    st = Store(tmp_path)
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=_Clock("2026-11-21T07:20:00+08:00"))
    r = next(x for x in st.rows("availability") if x["item"] == "taiex")
    s = next(x for x in st.rows("taiex_daily") if x["date"] == r["date"])
    assert r["series_sha256"] == value_sha256({k: float(s[k]) for k in ("open", "high", "low", "close", "turnover_bn")})
    assert all(not x["series_sha256"] for x in st.rows("availability") if x["item"] != "taiex")


def test_main_file_repaired_from_archive(tmp_path):
    """第 2 輪覆核 #41 指正 6：主檔落後封存時，寫回主檔聯集封存（保留期限內），版本完整。"""
    st = Store(tmp_path)
    st.append_availability([_row(seen="2026-12-14T14:31:00+08:00")], today=TODAY)
    main_before = (tmp_path / "series" / "availability.csv").read_text("utf-8")
    st.append_availability([_row(seen="2026-12-15T05:12:00+08:00", v={"close": 2.0})], today=TODAY)
    (tmp_path / "series" / "availability.csv").write_text(main_before, "utf-8")
    st.append_availability([_row(seen="2026-12-15T06:00:00+08:00", v={"close": 2.0})], today=TODAY)   # 同值重試
    assert [r["rev"] for r in st.rows("availability")] == ["0", "1"]


# ---- 2026-12-15 第 4 輪覆核 #48 的修正 ----

def test_revision_write_failure_recovered_on_same_value_refetch(tmp_path, monkeypatch):
    """指正 1：availability 已有 A；首次取得修訂值 B 時寫入失敗（digest 已存 B），下一輪重抓到同值 B 仍要補記。"""
    from pool import digest as dg
    st = Store(tmp_path)
    clk = _Clock("2026-11-21T07:20:00+08:00")
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    real = dg.resolve

    def revised(name, cfg, ctx, policy):
        e = real(name, cfg, ctx, policy)
        if name == "taiex" and e["status"] == "ok":
            e = {**e, "v": {**e["v"], "close": e["v"]["close"] + 3}}
        return e
    monkeypatch.setattr(dg, "resolve", revised)
    real_append = Store.append_availability
    monkeypatch.setattr(Store, "append_availability", lambda self, rows, **kw: (_ for _ in ()).throw(OSError("寫入失敗")))
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk, force=True, only={"taiex"})
    b_at = out["items"]["taiex"]["available_at"]
    assert [r["rev"] for r in st.rows("availability") if r["item"] == "taiex"] == ["0"]
    monkeypatch.setattr(Store, "append_availability", real_append)
    runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk, force=True, only={"taiex"})   # 重抓到同值 B
    vers = [r for r in st.rows("availability") if r["item"] == "taiex"]
    assert [(r["rev"], r["seen_at"]) for r in vers][-1] == ("1", b_at)


def test_legacy_variants_mixed_types_and_huge_ints(tmp_path):
    """指正 2：舊值 [float(2**60), 2**60]、新值 [2**60, float(2**60)] 逐欄同值，要認得；指正 3：超出浮點範圍的整數不中斷。"""
    from pool.store import _canon_v2, _sha, legacy_value_sha256s
    old = {"x": [float(2 ** 60), 2 ** 60]}
    _write_pre_v3(tmp_path, [("2026-12-11", "taiex", "2026-12-11T14:31:00+08:00", _sha(_canon_v2(old)))])
    st = Store(tmp_path)
    new = {"x": [2 ** 60, float(2 ** 60)]}
    row = {**_obs("2026-12-11", new), "_alt_hashes": None, "_value": new}
    eff = {}
    assert st.append_availability([row], today=TODAY, effective=eff) == [] and eff[("2026-12-11", "taiex")]["same"] is True
    huge = {"x": 10 ** 400, "y": 2.0}
    assert legacy_value_sha256s(huge) and value_sha256(huge)


def test_unchanged_refetch_after_newer_other_version_records_this_run_time(tmp_path):
    """第 5 輪覆核 #50 指正 1：digest 是 A（取得時間 t0），availability 最新版已是 B（t1 > t0），本輪重抓到 A
    （值沒變，available_at 沿用 t0）。若照 t0 記就早於 B，版本順序倒置；要用本輪實際抓取時間 t2 追加為新的一版。"""
    from pool.run import update_series
    st = Store(tmp_path)
    st.append_availability([_row(date="2026-11-20", item="tpex", seen="2026-11-21T08:00:00+08:00", v={"close": 1.0})], today=TODAY)
    st.append_availability([_row(date="2026-11-20", item="tpex", seen="2026-11-21T09:00:00+08:00", v={"close": 2.0})], today=TODAY)
    e = {"status": "ok", "asof": "2026-11-20", "src": "TPEx:x", "v": {"close": 1.0}, "available_at": "2026-11-21T08:00:00+08:00",
         "_obs": True, "_seen": "2026-11-21T10:00:00+08:00"}
    update_series(st, {"tpex": e}, {}, "x", wall_iso="2026-11-21T10:00:01+08:00")
    rows = [r for r in st.rows("availability") if r["item"] == "tpex"]
    assert [(r["rev"], r["seen_at"], r["value_sha256"]) for r in rows] == [
        ("0", "2026-11-21T08:00:00+08:00", value_sha256({"close": 1.0})),
        ("1", "2026-11-21T09:00:00+08:00", value_sha256({"close": 2.0})),
        ("2", "2026-11-21T10:00:00+08:00", value_sha256({"close": 1.0}))]
    assert [r["seen_at"] for r in rows] == sorted(r["seen_at"] for r in rows)        # 版本順序與時間順序一致
    assert e["available_at"] == "2026-11-21T10:00:00+08:00"                           # digest 對齊新的一版
    # 再跑一次同值：最新一版就是這個值，不再追加
    e2 = {**e, "available_at": "2026-11-21T10:00:00+08:00", "_seen": "2026-11-21T11:00:00+08:00"}
    update_series(st, {"tpex": e2}, {}, "x", wall_iso="2026-11-21T11:00:01+08:00")
    assert len([r for r in st.rows("availability") if r["item"] == "tpex"]) == 3


def test_unchanged_refetch_run_level_keeps_order(tmp_path, monkeypatch):
    """同一個情境走完整的 run：先跑出 digest（值 A），availability 另外追加較晚的 B，再強制重抓到 A。"""
    from pool import digest as dg
    st = Store(tmp_path)
    clk = _Clock("2026-11-21T07:20:00+08:00")
    out = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk)
    e0 = out["items"]["taiex"]
    a_at = e0["available_at"]
    b_at = "2026-11-21T08:30:00+08:00"
    st.append_availability([{"date": e0["asof"], "item": "taiex", "seen_at": b_at, "src": "x",
                             "value_sha256": value_sha256({"close": 9.0})}], today=dt.date(2026, 11, 21))
    clk2 = _Clock("2026-11-21T09:00:00+08:00")
    out2 = runmod.run(FixtureHttp(), st, NOW, trigger="test", clock=clk2, force=True, only={"taiex"})
    vers = [r for r in st.rows("availability") if r["item"] == "taiex" and r["date"] == e0["asof"]]
    assert [r["rev"] for r in vers] == ["0", "1", "2"]
    assert [r["seen_at"] for r in vers] == sorted(r["seen_at"] for r in vers)
    assert vers[2]["seen_at"] > b_at and vers[2]["seen_at"] != a_at
    assert vers[2]["value_sha256"] == vers[0]["value_sha256"]
    assert out2["items"]["taiex"]["available_at"] == vers[2]["seen_at"]
    assert "_seen" not in out2["items"]["taiex"] and "_obs" not in out2["items"]["taiex"]
