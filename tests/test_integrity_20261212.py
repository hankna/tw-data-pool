"""2026-12-12 GitHub 程式品質評估的修正驗收（P1-01 讀檔失敗、P2-05 日曆撤回）。

每一項都做過破壞測試：把程式改回原本的寫法，對應的測試必須失敗。
"""
import builtins
import datetime as dt
import hashlib

import pytest

from pool import calendar as cal_mod
from pool.run import load_days
from pool.store import Store


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


# ───────────────────────── P1-01：讀檔失敗不得當成空資料 ─────────────────────────

def test_read_error_raises_and_keeps_file_intact(tmp_path, monkeypatch):
    st = Store(tmp_path)
    st.upsert("taiex_long", [{"date": "2026-12-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5},
                             {"date": "2026-12-02", "open": 2, "high": 3, "low": 1.5, "close": 2.5}])
    p = tmp_path / "series" / "taiex_long.csv"
    before = _sha(p)
    real = builtins.open

    def boom(f, *a, **k):
        if str(f) == str(p) and "r" in (k.get("mode") or (a[0] if a else "r")):
            raise OSError(5, "Input/output error")
        return real(f, *a, **k)

    monkeypatch.setattr(builtins, "open", boom)
    with pytest.raises(OSError):
        st.rows("taiex_long")
    with pytest.raises(OSError):                      # 更新也要停下來，不可改寫檔案
        st.upsert("taiex_long", [{"date": "2026-12-03", "open": 3, "high": 4, "low": 2.5, "close": 3.5}])
    monkeypatch.undo()
    assert _sha(p) == before                          # 原檔逐位不變
    st.upsert("taiex_long", [{"date": "2026-12-03", "open": 3, "high": 4, "low": 2.5, "close": 3.5}])
    assert [r["date"] for r in st.rows("taiex_long")] == ["2026-12-01", "2026-12-02", "2026-12-03"]


def test_missing_file_still_starts_from_empty(tmp_path):
    st = Store(tmp_path)
    assert st.rows("taiex_long") == []                # 檔案還沒建立：照舊從空表開始
    st.upsert("taiex_long", [{"date": "2026-12-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5}])
    assert len(st.rows("taiex_long")) == 1


# ───────────────────────── P2-05：來源撤回的交易日要跟著消失 ─────────────────────────

class _Cal:
    """只回傳指定日期清單的 http 替身。"""

    def __init__(self, days):
        self.days = days

    def finmind(self, dataset, *a, **k):
        assert dataset == "TaiwanStockTradingDate"
        return [{"date": d} for d in self.days]


def _span(today, drop=()):
    """今天往前 130 天、往後 90 天的所有週一至週五，扣掉 drop。"""
    lo, hi = cal_mod.window(today)
    out = [lo + dt.timedelta(days=i) for i in range((hi - lo).days + 1)]
    return [cal_mod.iso(d) for d in out if d.weekday() < 5 and cal_mod.iso(d) not in drop]


def test_withdrawn_day_is_removed_now_and_after_restart(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    days1 = load_days(_Cal(_span(today)), st, today, refresh=True)
    assert dt.date(2026, 12, 10) in days1
    # 來源撤回 12/10 的開市紀錄
    days2 = load_days(_Cal(_span(today, drop={"2026-12-10"})), st, today, refresh=True)
    assert dt.date(2026, 12, 10) not in days2                       # 當次就不見
    reread = sorted(cal_mod.parse_date(r["date"]) for r in Store(tmp_path).rows("tw_calendar"))
    assert dt.date(2026, 12, 10) not in reread                      # 重啟後再讀也不見
    assert dt.date(2026, 12, 11) in reread and dt.date(2026, 12, 9) in reread


def test_history_outside_the_fetched_span_is_kept(tmp_path):
    """來源只回近期一段時，不得刪掉更早的本機歷史。"""
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    st.upsert("tw_calendar", [{"date": "2005-01-03"}, {"date": "2020-06-01"}])
    load_days(_Cal(_span(today)), st, today, refresh=True)
    have = {r["date"] for r in st.rows("tw_calendar")}
    assert {"2005-01-03", "2020-06-01"} <= have


@pytest.mark.parametrize("days", [[], ["2026-12-10", "2026-12-11"]])
def test_incomplete_download_keeps_previous_version_and_notes_it(tmp_path, days):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}
    notes: list = []
    load_days(_Cal(days), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before    # 前版原樣保留
    assert any("待確認" in n for n in notes)


def test_fetch_failure_keeps_previous_version_and_notes_it(tmp_path):
    today = dt.date(2026, 12, 12)
    st = Store(tmp_path)
    load_days(_Cal(_span(today)), st, today, refresh=True)
    before = {r["date"] for r in st.rows("tw_calendar")}

    class _Down:
        def finmind(self, *a, **k):
            raise OSError("來源不通")

    notes: list = []
    days = load_days(_Down(), st, today, refresh=True, notes=notes)
    assert {r["date"] for r in st.rows("tw_calendar")} == before
    assert days and any("待確認" in n for n in notes)
