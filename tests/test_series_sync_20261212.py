"""第三、四次稽核 01：加權指數長期日 K（taiex_long）與類股指數（sector_daily）寫入失敗要被看見。

原本這兩條路徑失敗只往錯誤輸出印一行：摘要值已是新值（103），序列檔還是舊值（100），
健康檢查沒有警示、錯誤清單是空的。夜盤收盤那條路徑已經會回報，這裡讓兩條路徑沿用同一套做法，
再加一道「摘要與序列要一致」的回讀檢查。

破壞測試：把 pool/run.py 的兩條路徑改回原寫法（只 print、不回讀），本檔的失敗與不一致測試必須失敗。
"""
import json

import pytest

from pool import calendar as cal, history, idx_weights, fm_mirror, run as pr
from pool.store import Store
from tests.fixture_http import FixtureHttp

ASOF = "2026-12-10"
SECTORS = ("fin", "elec", "xfe", "xf", "xe")


def _items(px: float) -> dict:
    """加權指數與類股指數都用同一個基準值 px，方便看哪條序列停在舊值。"""
    return {
        "taiex": {"status": "ok", "asof": ASOF,
                  "v": {"open": px - 1, "high": px + 2, "low": px - 2, "close": px, "turnover_bn": 500.0}},
        "sector_idx": {"status": "ok", "asof": ASOF,
                       "v": {k: {"close": px + i, "chg_pct": 0.5} for i, k in enumerate(SECTORS)}},
        "inst_spot": {"status": "ok", "asof": ASOF,
                      "v": {"foreign_bn": px, "trust_bn": 1.0, "dealer_bn": 2.0, "total_bn": px + 3}},
    }


def _flaky(monkeypatch, failing: set, silent: bool = False):
    """指定序列的 upsert 失敗；silent=True 時不丟例外也不寫入（模擬寫了卻沒寫進去）。"""
    real = Store.upsert

    def upsert(self, name, rows):
        if name in failing:
            if silent:
                return None
            raise OSError(5, "Input/output error")
        return real(self, name, rows)

    monkeypatch.setattr(Store, "upsert", upsert)


def _close(st, name, col="close"):
    return {r["date"]: float(r[col]) for r in st.rows(name)}


def _seed_100(tmp_path):
    st = Store(tmp_path)
    assert pr.update_series(st, _items(100.0), {}, "2026-12-10T18:00:00") == []
    return st


def test_taiex_long_failure_is_reported_and_others_keep_updating(tmp_path, monkeypatch):
    st = _seed_100(tmp_path)
    _flaky(monkeypatch, {"taiex_long"})
    errs = pr.update_series(st, _items(103.0), {}, "2026-12-10T18:05:00")
    assert [e["series"] for e in errs] == ["taiex_long"]
    assert "OSError" in errs[0]["error"] and errs[0]["last_ok"] == ASOF
    assert _close(st, "taiex_long")[ASOF] == 100.0                   # 序列停在舊值，要被抓到
    assert _close(st, "taiex_daily")[ASOF] == 103.0                  # 其他序列照常更新
    assert _close(st, "sector_daily", "fin_close")[ASOF] == 103.0
    assert _close(st, "inst_daily", "foreign_bn")[ASOF] == 103.0


def test_sector_failure_is_reported_and_others_keep_updating(tmp_path, monkeypatch):
    st = _seed_100(tmp_path)
    _flaky(monkeypatch, {"sector_daily"})
    errs = pr.update_series(st, _items(103.0), {}, "2026-12-10T18:05:00")
    assert [e["series"] for e in errs] == ["sector_daily"]
    assert errs[0]["last_ok"] == ASOF and "OSError" in errs[0]["error"]
    assert _close(st, "sector_daily", "fin_close")[ASOF] == 100.0
    assert _close(st, "taiex_long")[ASOF] == 103.0 and _close(st, "taiex_daily")[ASOF] == 103.0


def test_both_fail_in_turn_then_retry_clears_alert(tmp_path, monkeypatch):
    """長期日 K 與類股指數輪流失敗、同時失敗，再重試成功：警示隨之解除。"""
    st = _seed_100(tmp_path)
    for failing, want in (({"taiex_long"}, ["taiex_long"]), ({"sector_daily"}, ["sector_daily"]),
                          ({"taiex_long", "sector_daily"}, ["sector_daily", "taiex_long"])):
        monkeypatch.undo()
        _flaky(monkeypatch, failing)
        errs = pr.update_series(st, _items(103.0), {}, "2026-12-10T18:05:00")
        assert sorted(e["series"] for e in errs) == want
        assert _close(st, "inst_daily", "foreign_bn")[ASOF] == 103.0   # 不相干的序列照常
    monkeypatch.undo()                                                 # 重試成功
    assert pr.update_series(st, _items(103.0), {}, "2026-12-10T18:10:00") == []
    assert _close(st, "taiex_long")[ASOF] == 103.0
    assert _close(st, "sector_daily", "fin_close")[ASOF] == 103.0


@pytest.mark.parametrize("name,col", [("taiex_long", "close"), ("sector_daily", "fin_close")])
def test_silent_write_that_never_landed_is_a_mismatch(tmp_path, monkeypatch, name, col):
    """寫入沒丟例外卻沒寫進去：摘要 103、序列 100，仍要被健康檢查看到；補寫成功後才解除。"""
    st = _seed_100(tmp_path)
    _flaky(monkeypatch, {name}, silent=True)
    errs = pr.update_series(st, _items(103.0), {}, "2026-12-10T18:05:00")
    assert [e["series"] for e in errs] == [name]
    assert "不一致" in errs[0]["error"] and "103" in errs[0]["error"] and "100" in errs[0]["error"]
    monkeypatch.undo()
    assert pr.update_series(st, _items(103.0), {}, "2026-12-10T18:10:00") == []
    assert _close(st, name, col)[ASOF] in (103.0,)


def test_missing_row_is_a_mismatch(tmp_path, monkeypatch):
    st = Store(tmp_path)                                               # 從沒有該日的列開始
    _flaky(monkeypatch, {"taiex_long"}, silent=True)
    errs = pr.update_series(st, _items(103.0), {}, "x")
    assert [e["series"] for e in errs] == ["taiex_long"] and "沒有該日" in errs[0]["error"]


def test_no_false_alarm_when_open_high_low_are_missing(tmp_path):
    """主項目沒有開高低時本來就不寫 taiex_long：不能因此誤報。"""
    st = Store(tmp_path)
    items = _items(103.0)
    items["taiex"]["v"].update(open=None, high=None, low=None)
    assert pr.update_series(st, items, {}, "x") == []
    assert st.rows("taiex_long") == []


def test_sector_none_field_is_not_a_false_alarm(tmp_path):
    st = Store(tmp_path)
    items = _items(103.0)
    items["sector_idx"]["v"]["fin"]["chg_pct"] = None                  # 寫成空字串，回讀要視為相同
    assert pr.update_series(st, items, {}, "x") == []


# ───────── 整條 run()：健康檢查要列出受影響的序列，重試成功才解除 ─────────

def _no_backfill(monkeypatch):
    for mod, fn in ((history, "ensure"), (history, "ensure_taiex_long"), (idx_weights, "ensure"), (fm_mirror, "ensure")):
        monkeypatch.setattr(mod, fn, lambda *a, **k: [])


def _digest_to_103(root):
    p = root / "latest" / "digest.json"
    d = json.loads(p.read_text("utf-8"))
    t = d["items"]["taiex"]["v"]
    t.update(open=t["open"] + 3, high=t["high"] + 3, low=t["low"] + 3, close=t["close"] + 3)
    for x in d["items"]["sector_idx"]["v"].values():
        x["close"] += 3
    p.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    return t["close"]


def test_health_lists_affected_series_and_clears_after_retry(tmp_path, monkeypatch):
    now = cal.parse_now("2026-11-21T07:15:00")
    _no_backfill(monkeypatch)
    st = Store(tmp_path)
    out = pr.run(FixtureHttp(), st, now, trigger="test")
    assert out["health"]["alert"] is False and out["health"]["series_errors"] == []
    new_close = _digest_to_103(tmp_path)                               # 摘要值先變成新值
    old_close = _close(st, "taiex_long")["2026-11-20"]
    assert old_close != new_close

    _flaky(monkeypatch, {"taiex_long", "sector_daily"})                 # 兩條路徑都寫不進去
    out = pr.run(FixtureHttp(), st, now, trigger="test")
    h = out["health"]
    assert h["alert"] is True and h["bad"] == []                       # 警示只來自序列，不是資料項目缺漏
    assert sorted(e["series"] for e in h["series_errors"]) == ["sector_daily", "taiex_long"]
    assert all(e["last_ok"] == "2026-11-20" and e["error"] for e in h["series_errors"])
    assert any("序列 taiex_long 未同步" in n for n in h["notes"]) and any("序列 sector_daily 未同步" in n for n in h["notes"])
    assert _close(st, "taiex_long")["2026-11-20"] == old_close          # 序列仍是舊值
    assert _close(st, "taiex_daily")["2026-11-20"] == new_close         # 其他序列已是新值
    assert json.loads((tmp_path / "latest" / "digest.json").read_text("utf-8"))["health"]["alert"] is True

    monkeypatch.undo()                                                 # 重試成功
    _no_backfill(monkeypatch)
    out = pr.run(FixtureHttp(), st, now, trigger="test")
    assert out["health"]["alert"] is False and out["health"]["series_errors"] == []
    assert _close(st, "taiex_long")["2026-11-20"] == new_close
    assert json.loads((tmp_path / "latest" / "digest.json").read_text("utf-8"))["health"]["alert"] is False


def test_health_flags_one_series_at_a_time(tmp_path, monkeypatch):
    now = cal.parse_now("2026-11-21T07:15:00")
    _no_backfill(monkeypatch)
    st = Store(tmp_path)
    pr.run(FixtureHttp(), st, now, trigger="test")
    _digest_to_103(tmp_path)
    for name in ("taiex_long", "sector_daily"):
        monkeypatch.undo()
        _no_backfill(monkeypatch)
        _flaky(monkeypatch, {name})
        out = pr.run(FixtureHttp(), st, now, trigger="test")
        assert [e["series"] for e in out["health"]["series_errors"]] == [name] and out["health"]["alert"] is True
        monkeypatch.undo()
        _no_backfill(monkeypatch)
        assert pr.run(FixtureHttp(), st, now, trigger="test")["health"]["alert"] is False
