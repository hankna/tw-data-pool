"""D1：idx_weights（期交所權重表解析、產業別分類、每週更新、失敗不影響）。"""
import datetime as dt
import tempfile
from pathlib import Path
from pool import idx_weights as W
from pool.store import Store
from pool.util import SourceError

HTML = (Path(__file__).parent / "fixtures" / "2026-11-20" / "taifex_weights.html").read_text("utf-8")


def make_html(n=1000, total=99.0, date="2026/11/30"):
    """產生 n 檔、權重合計 total% 的權重頁（八格一列＝左右兩檔），用正式門檻驗證，不調降門檻。"""
    w = [total / n] * n
    rows = []
    for i in range(0, n, 2):
        cells = []
        for j in (i, i + 1):
            cells += [str(j + 1), f"{1000 + j}", f"股{j}", f"{w[j]:.6f}%"] if j < n else ["", "", "", ""]
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    return f"<html><body><p>資料日期：{date}</p><table>{''.join(rows)}</table></body></html>"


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
    def __init__(self, fail_ind=False, fail_page=False, html=None):
        self.fail_ind, self.fail_page, self.n = fail_ind, fail_page, 0
        self.html = html if html is not None else make_html()

    def bytes(self, url, params=None, post=None, headers=None):
        self.n += 1
        if self.fail_page:
            raise SourceError("斷線")
        return self.html.encode("utf-8")

    def json(self, url, params=None, headers=None):
        if self.fail_ind:
            raise SourceError("斷線")
        return [{"公司代號": "2330", "產業別": "24"}, {"公司代號": "2454", "產業別": "24"}]


def test_ensure_weekly_and_failure_isolated():
    st = Store(tempfile.mkdtemp())
    h = FakeHttp()
    assert W.ensure(h, st, dt.date(2026, 12, 3))
    rows = W.read(st)
    assert len(rows) == 1000 and rows[0]["code"] == "1000" and rows[0]["industry"] == "" and rows[5]["industry"] == ""
    n = h.n
    assert W.ensure(h, st, dt.date(2026, 12, 4)) == [] and h.n == n          # 7 天內不重抓
    assert W.ensure(h, st, dt.date(2026, 12, 8)) != [] and h.n == n + 1       # 超過 7 天重抓（整份取代）
    assert len(W.read(st)) == 1000


def test_failure_keeps_old_and_tries_once_per_day():
    st = Store(tempfile.mkdtemp())
    h = FakeHttp(fail_page=True)
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and W.read(st) == []
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and h.n == 1           # 同一天只試一次


def test_industry_failure_still_writes():
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(fail_ind=True), st, dt.date(2026, 12, 3))
    assert all(r["industry"] == "" for r in W.read(st))


def test_formal_thresholds_reject_bad_tables():
    # 正式門檻：至少 800 檔、合計 95～100.5%；不合格一律拒絕更新、保留舊檔
    for html in (make_html(n=700, total=99.0),      # 檔數不足
                 make_html(n=1000, total=94.0),     # 合計太低
                 make_html(n=1000, total=101.0)):   # 合計太高
        st = Store(tempfile.mkdtemp())
        assert W.ensure(FakeHttp(html=html), st, dt.date(2026, 12, 3)) == []
        assert W.read(st) == []
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(html=make_html(n=1000, total=95.0)), st, dt.date(2026, 12, 3))    # 邊界合格
    assert W.ensure(FakeHttp(html=make_html(n=1000, total=100.5)), Store(tempfile.mkdtemp()), dt.date(2026, 12, 3))


def test_invalid_calendar_date_rejected():
    for bad in ("2026/11/31", "2026/13/01", "2026/02/30"):
        try:
            W.parse(make_html(n=10, total=99.0, date=bad))
        except SourceError:
            continue
        raise AssertionError(f"應拒絕無效日期 {bad}")
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(html=make_html(date="2026/11/31")), st, dt.date(2026, 12, 3)) == []
    assert W.read(st) == []


def test_corrupt_stored_date_triggers_refresh():
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-11-31", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    assert W.ensure(FakeHttp(), st, dt.date(2026, 12, 3))             # 舊檔日期壞掉：視為過期、整份取代
    assert W.read(st)[0]["date"] == "2026-11-30"


def test_stored_csv_without_date_column_is_stale():
    st = Store(tempfile.mkdtemp())
    p = st.root / "series" / "idx_weights.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("code,name,weight_pct,industry\n2330,a,1.0,\n", "utf-8")     # 缺 date 欄
    assert W.ensure(FakeHttp(), st, dt.date(2026, 12, 3))
    assert W.read(st)[0]["date"] == "2026-11-30"


def test_decimal_sum_keeps_exact_boundary():
    # 1,000 檔 × 0.095% 剛好 95.0%：浮點逐項加總會略低於門檻，十進位加總才不誤拒
    rows = [{"weight_pct": 0.095} for _ in range(1000)]
    assert W._dsum(rows) == W.Decimal("95.000")
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(html=make_html(n=1000, total=95.0)), st, dt.date(2026, 12, 3))


def test_write_is_atomic_and_keeps_old_file_on_failure(monkeypatch):
    st = Store(tempfile.mkdtemp())
    old = [{"code": "2330", "name": "舊", "weight_pct": 50.0, "industry": "24"}]
    W.write(st, "2026-11-23", old)
    import os

    def boom(src, dst):
        raise OSError("磁碟已滿")

    monkeypatch.setattr(os, "replace", boom)
    try:
        W.write(st, "2026-11-30", [{"code": "9999", "name": "新", "weight_pct": 1.0, "industry": ""}])
    except OSError:
        pass
    rows = W.read(st)
    assert rows[0]["code"] == "2330" and rows[0]["date"] == "2026-11-23"      # 讀者仍看到完整舊檔
    assert not list((st.root / "series").glob("*.tmp"))                       # 暫存檔已清掉


def test_any_row_with_bad_date_makes_file_stale():
    for bad in ("", "2026-11-31", "garbage"):
        st = Store(tempfile.mkdtemp())
        W.write(st, "2026-12-01", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""},
                                   {"code": "2317", "name": "b", "weight_pct": 1.0, "industry": ""}])
        p = st.root / "series" / "idx_weights.csv"
        lines = p.read_text("utf-8").splitlines()
        lines[2] = lines[2].replace("2026-12-01", bad, 1)                  # 首列有效、後續列壞掉
        p.write_text("\n".join(lines) + "\n", "utf-8")
        h = FakeHttp()
        assert W.ensure(h, st, dt.date(2026, 12, 3)) and h.n == 1          # 首列仍在七天內，仍要重抓
        assert W.read(st)[0]["date"] == "2026-11-30"


def test_each_write_uses_its_own_temp_file(monkeypatch):
    import tempfile as tf
    names = []
    real = tf.mkstemp

    def spy(*a, **k):
        fd, name = real(*a, **k)
        names.append(name)
        return fd, name

    monkeypatch.setattr(W.tempfile, "mkstemp", spy)
    st = Store(tempfile.mkdtemp())
    rows = [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}]
    W.write(st, "2026-11-30", rows)
    W.write(st, "2026-12-01", rows)
    assert len(names) == 2 and names[0] != names[1]
    assert str(st.root / "series") == str(__import__("pathlib").Path(names[0]).parent)   # 暫存檔在目的目錄
    assert not list((st.root / "series").glob("*.tmp"))


def test_marker_json_null_or_list_is_treated_as_missing():
    for text in ("null", "[]", "5", '"x"'):
        st = Store(tempfile.mkdtemp())
        (st.root / "logs").mkdir(parents=True, exist_ok=True)
        (st.root / "logs" / "idx_weights.json").write_text(text, "utf-8")
        W.write(st, "2026-11-31", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
        assert W.ensure(FakeHttp(), st, dt.date(2026, 12, 3))     # 不因標記型別拋 AttributeError，照常重抓


def test_future_stored_date_is_stale_and_future_source_date_rejected():
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-12-20", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    assert W.ensure(FakeHttp(), st, dt.date(2026, 12, 3))             # 存檔日期在未來：視為過期、重抓
    assert W.read(st)[0]["date"] == "2026-11-30"
    st2 = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(), st2, dt.date(2026, 11, 20)) == []     # 來源回 11/30（晚於執行日 11/20）：不寫入
    assert W.read(st2) == []


def test_future_source_date_with_stale_csv_requests_refetch_but_keeps_old_content():
    st = Store(tempfile.mkdtemp())
    old_rows = [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}]
    W.write(st, "2026-11-20", old_rows)                               # 已過期（>7 天）的既有 CSV
    before = (st.root / "series" / "idx_weights.csv").read_text("utf-8")
    h = FakeHttp(html=make_html(date="2026/12/20"))                   # 來源回未來日期
    W.ensure(h, st, dt.date(2026, 12, 3))
    assert h.n == 1                                                   # 確實發出重抓請求
    assert (st.root / "series" / "idx_weights.csv").read_text("utf-8") == before   # 既有內容原樣保留


def test_older_source_snapshot_does_not_overwrite_newer_valid_csv():
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-11-30", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    h = FakeHttp(html=make_html(date="2026/11/20"))                   # 既有 11/30 已超過 7 天（今天 12/9），來源回 11/20
    W.ensure(h, st, dt.date(2026, 12, 9))
    assert h.n == 1 and W.read(st)[0]["date"] == "2026-11-30"
    h2 = FakeHttp(html=make_html(date="2026/12/04"))                  # 較新的快照可以取代
    st2 = Store(tempfile.mkdtemp())
    W.write(st2, "2026-11-30", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    W.ensure(h2, st2, dt.date(2026, 12, 9))
    assert W.read(st2)[0]["date"] == "2026-12-04"


def test_negative_or_nonfinite_weight_rejects_whole_snapshot():
    import pytest
    html = make_html()
    bad = html.replace("0.099000%", "-0.099000%", 1)
    assert bad != html
    with pytest.raises(SourceError):
        W.fetch(FakeHttp(html=bad))
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-11-20", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    W.ensure(FakeHttp(html=bad), st, dt.date(2026, 12, 3))
    assert W.read(st)[0]["date"] == "2026-11-20"                   # 既有檔案不被含負權重的表覆蓋


def test_concurrent_older_snapshot_cannot_overwrite_newer_after_lock_reread():
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-11-20", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    # 兩個行程都在抓取前讀到 11/20；較新的 12/02 先寫入，較舊的 11/30 後到
    W.replace_if_newer(st, "2026-12-02", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}], dt.date(2026, 12, 3))
    import pytest
    with pytest.raises(ValueError):
        W.replace_if_newer(st, "2026-11-30", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}], dt.date(2026, 12, 3))
    assert W.read(st)[0]["date"] == "2026-12-02"


def _swap_weight(html, code_idx, new):
    """把第 code_idx 檔（0 起算）的權重文字換成 new，用來製造壞列。"""
    import re
    target = re.findall(r"<td>(\d+\.\d{6}%)</td>", html)[code_idx]
    return html.replace(f"<td>{target}</td>", f"<td>{new}</td>", 1)


def test_parse_rejects_bad_raw_weight_before_skip_or_dedupe():
    import pytest
    html = make_html()
    for bad in ("nan%", "inf%", "-1.0%", "--", ""):                   # 缺值、非有限、負值：不得被靜默略過
        with pytest.raises(SourceError):
            W.parse(_swap_weight(html, 5, bad))


def test_parse_rejects_duplicate_code_even_if_later_row_is_valid():
    import pytest
    html = make_html()
    dup = html.replace("<td>1001</td>", "<td>1000</td>", 1)           # 第二檔改成與第一檔同代號
    assert dup != html
    with pytest.raises(SourceError):
        W.parse(dup)
    bad_then_good = _swap_weight(html, 1, "nan%").replace("<td>1001</td>", "<td>1000</td>", 1)
    with pytest.raises(SourceError):                                  # 壞列不得被後面的合法重複列蓋掉
        W.parse(bad_then_good)


def test_mixed_date_csv_is_corrupt_and_gets_replaced_even_by_older_snapshot():
    """日期不一致的既有檔是壞檔（正常寫入是整份原子替換，不會混日期）：允許以一致的快照整份取代。"""
    st = Store(tempfile.mkdtemp())
    W.write(st, "2026-12-02", [{"code": "2330", "name": "a", "weight_pct": 1.0, "industry": ""}])
    p = st.root / "series" / "idx_weights.csv"
    p.write_text(p.read_text("utf-8") + "2026-11-10,2317,b,1.0,\n", "utf-8")
    h = FakeHttp()                                                    # 來源回 11/30，早於壞檔中的 12/02
    assert W.ensure(h, st, dt.date(2026, 12, 3)) and h.n == 1
    assert {r["date"] for r in W.read(st)} == {"2026-11-30"}         # 壞檔被一致快照取代，不會卡住


def test_marker_written_atomically_without_leftover_temp_files():
    st = Store(tempfile.mkdtemp())
    assert W.ensure(FakeHttp(), st, dt.date(2026, 12, 3))
    import json
    assert json.loads((st.root / "logs" / "idx_weights.json").read_text("utf-8")) == {"tried": "2026-12-03"}
    assert not list((st.root / "logs").glob("*.tmp"))


def test_marker_survives_failure_and_blocks_second_attempt_same_day():
    st = Store(tempfile.mkdtemp())
    h = FakeHttp(fail_page=True)
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and h.n == 1
    assert W.ensure(h, st, dt.date(2026, 12, 3)) == [] and h.n == 1   # 失敗也記標記，同日不重試


def test_concurrent_ensure_fetches_only_once():
    """並行呼叫 ensure：決策到標記在同一把鎖內，後到者讀到標記就跳過，只會抓一次。"""
    import threading
    st = Store(tempfile.mkdtemp())
    h = FakeHttp()
    results, start = [], threading.Barrier(4)

    def run():
        start.wait()
        results.append(W.ensure(h, st, dt.date(2026, 12, 3)))

    ts = [threading.Thread(target=run) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert h.n == 1 and sum(1 for r in results if r) == 1
    assert W.read(st)[0]["date"] == "2026-11-30"
