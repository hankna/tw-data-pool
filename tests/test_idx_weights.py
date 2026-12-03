"""D1：idx_weights（期交所權重表解析、產業別分類、每週更新、失敗不影響）。"""
import datetime as dt
import tempfile
from pathlib import Path
from pool import idx_weights as W
from pool.store import Store
from pool.util import SourceError

HTML = (Path(__file__).parent / "fixtures" / "2026-11-20" / "taifex_weights.html").read_text("utf-8")


def test_parse_sample():
    d, rows = W.parse(HTML)
    assert d == "2026-11-30" and len(rows) == 80
    assert rows[0] == {"code": "2330", "name": "台積電", "weight_pct": 44.0187}
    assert [r["code"] for r in rows[:3]] == ["2330", "2454", "2317"]
    assert rows == sorted(rows, key=lambda r: -r["weight_pct"])


def test_parse_rejects_page_without_date():
    try:
        W.parse("<table></table>")
    except SourceError:
        return
    raise AssertionError("應拒絕沒有資料日期的頁面")


def test_summary_classes():
    rows = [{"code": "2330", "name": "a", "weight_pct": 40.0, "industry": "24"},
            {"code": "2881", "name": "b", "weight_pct": 3.0, "industry": "17"},
            {"code": "2317", "name": "c", "weight_pct": 2.0, "industry": "31"},
            {"code": "1301", "name": "d", "weight_pct": 1.0, "industry": "03"},
            {"code": "9999", "name": "e", "weight_pct": 0.5, "industry": ""}]
    s = W.summary(rows)
    assert s["fin_pct"] == 3.0 and s["elec_pct"] == 42.0 and s["no_industry"] == 1 and s["n"] == 5


class FakeHttp:
    def __init__(self, fail_ind=False, fail_page=False):
        self.fail_ind, self.fail_page, self.n = fail_ind, fail_page, 0

    def bytes(self, url, params=None, post=None, headers=None):
        self.n += 1
        if self.fail_page:
            raise SourceError("斷線")
        return HTML.encode("utf-8")

    def json(self, url, params=None, headers=None):
        if self.fail_ind:
            raise SourceError("斷線")
        return [{"公司代號": "2330", "產業別": "24"}, {"公司代號": "2454", "產業別": "24"}]


def test_ensure_weekly_and_failure_isolated(monkeypatch):
    monkeypatch.setattr(W, "MIN_ROWS", 50)                      # 樣本只有 80 檔
    monkeypatch.setattr(W, "SUM_RANGE", (0.0, 100.5))
    st = Store(tempfile.mkdtemp())
    h = FakeHttp()
    assert W.ensure(h, st, dt.date(2026, 12, 3))
    rows = W.read(st)
    assert len(rows) == 80 and rows[0]["code"] == "2330" and rows[0]["industry"] == "24" and rows[5]["industry"] == ""
    n = h.n
    assert W.ensure(h, st, dt.date(2026, 12, 4)) == [] and h.n == n          # 7 天內不重抓
    assert W.ensure(h, st, dt.date(2026, 12, 8)) != [] and h.n == n + 1       # 超過 7 天重抓（整份取代）
    assert len(W.read(st)) == 80


def test_failure_keeps_old_and_tries_once_per_day():
    st = Store(tempfile.mkdtemp())
    h = FakeHttp(fail_page=True)
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and W.read(st) == []
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and h.n == 1           # 同一天只試一次


def test_industry_failure_still_writes(monkeypatch):
    monkeypatch.setattr(W, "MIN_ROWS", 50)
    monkeypatch.setattr(W, "SUM_RANGE", (0.0, 100.5))
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(fail_ind=True), st, dt.date(2026, 12, 3))
    assert all(r["industry"] == "" for r in W.read(st))
