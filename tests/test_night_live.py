"""台指期夜盤即時價 tx_night_live（判決層第 2 版，2026-12-08）：只在資料日當晚 21:00 後取、契約要和 tx_day 相同、日期與時間要對。"""
import datetime as dt
import json

import pytest

from pool import digest as dg
from pool.sources import Ctx, taifex
from pool.util import NotYet, SourceError

TW = dt.timezone(dt.timedelta(hours=8))
D = "2026-12-08"
CAL = {"tw_last": D}
TX_DAY = {"status": "ok", "asof": D, "v": {"contract": "202612", "close": 39069.0}}


def quote(symbol="TXFL6-M", price="39036.00", vol="3035", cdate="20261208", ctime="212158"):
    return {"SymbolID": symbol, "CLastPrice": price, "CTotalVolume": vol, "CDate": cdate, "CTime": ctime, "CRefPrice": "39043.00"}


class Http:
    def __init__(self, rows, code="0", server="Tue, 08 Dec 2026 13:22:40 GMT"):
        self.body = json.dumps({"RtCode": code, "RtData": {"QuoteList": rows}}).encode()
        self.sent = None
        self.last_headers = {"date": server} if server else {}

    def bytes(self, url, params=None, post=None, headers=None, body=None):
        assert url == taifex.MIS and headers == {"Content-Type": "application/json"}
        self.sent = json.loads(body)
        return self.body


def ctx(rows, now="2026-12-08T21:22:10", tx_day=TX_DAY, code="0", server="Tue, 08 Dec 2026 13:22:40 GMT"):
    c = Ctx(http=Http(rows, code, server), cal=CAL, now=dt.datetime.fromisoformat(now).replace(tzinfo=TW), days=[])
    if tx_day:
        c.items["tx_day"] = tx_day
    return c


def test_ok_near_month():
    rows = [{"SymbolID": "TXF-P", "CLastPrice": "", "CDate": "20261208"}, quote(), quote("TXFA7-M", "39119.00", "11")]
    c = ctx(rows)
    v, asof = taifex.tx_night_live(c)
    assert asof == dt.date(2026, 12, 8)
    assert v == {"contract": "202612", "price": 39036.0, "time": "21:21:58", "volume": 3035, "ref": 39043.0,
                 "day_close": 39069.0, "fetched_at": "21:22:40"}
    assert c.http.sent["MarketType"] == "1"                     # 夜盤


@pytest.mark.parametrize("now", ["2026-12-08T21:10:00", "2026-12-08T22:05:00", "2026-12-09T05:12:00"])
def test_only_that_evening(now):
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote()], now=now))


def test_needs_tx_day():
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote()], tx_day=None))


def test_wrong_date_or_contract():
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(cdate="20261207")]))
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote("TXFA7-M")]))           # 只有次月，沒有近月
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote()], code="1"))


def test_no_trade_or_future_time():
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(vol="0")]))
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(ctime="205959")]))      # 21:00 以前的成交不算
    with pytest.raises(SourceError):
        taifex.tx_night_live(ctx([quote(ctime="212600")]))      # 晚於取得時間 21:22:40 加 2 分鐘


def test_trade_after_batch_start_is_ok():
    """覆核 2026-12-08 必改：整批 21:22:10 開始，輪到這一項時成交已到 21:22:31，仍要接受（用實際取得的時刻核對）。"""
    v, _ = taifex.tx_night_live(ctx([quote(ctime="212231")], now="2026-12-08T21:22:10"))
    assert v["time"] == "21:22:31" and v["fetched_at"] == "21:22:40"


def test_fetched_at_clock():
    tw = dt.timezone(dt.timedelta(hours=8))
    c = ctx([quote()], server=None)
    before = dt.datetime.now(tw)
    assert abs((taifex._fetched_at(c, tw) - before).total_seconds()) < 5   # 沒有伺服器時間就用本機時鐘
    c = ctx([quote()], server="壞掉的日期")
    assert abs((taifex._fetched_at(c, tw) - before).total_seconds()) < 5
    assert taifex._fetched_at(ctx([quote()]), tw).strftime("%H:%M:%S") == "21:22:40"


def test_contract_code():
    assert taifex._mis_contract("TXFL6-M", dt.date(2026, 12, 8)) == "202612"
    assert taifex._mis_contract("TXFA7-M", dt.date(2026, 12, 8)) == "202701"
    assert taifex._mis_contract("TXFA0-M", dt.date(2029, 12, 20)) == "203001"
    assert taifex._mis_contract("TXFL6-F", dt.date(2026, 12, 8)) is None       # 日盤代號不算


def test_registered_and_cataloged():
    cat = dg.load_catalog()
    assert cat["items"]["tx_night_live"]["group"] == "tw_close"
    assert cat["items"]["tx_night_live"]["no_fallback"] is True
    assert dg.chain("tx_night_live", cat["items"]["tx_night_live"], "official_first") == [("TAIFEX", "TAIFEX:mis")]


def test_fallback_gate_skips_no_fallback(tmp_path):
    """覆核 2026-12-08 建議：tx_night_live 過了時窗就補不了，不能讓晚到的備援一直判定有缺口而照常執行。"""
    import csv
    from tools import fallback_gate as fg
    (tmp_path / "series").mkdir()
    (tmp_path / "latest").mkdir()
    days = [dt.date(2026, 11, 2) + dt.timedelta(days=i) for i in range(80)]
    days = [d for d in days if d.weekday() < 5]
    with open(tmp_path / "series" / "tw_calendar.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date"])
        w.writerows([[d.isoformat()] for d in days])
    cat = dg.load_catalog()
    items = {n: {"status": "ok", "asof": D} for n, c in cat["items"].items() if c["group"] == "tw_close"}
    items.pop("tx_night_live")
    (tmp_path / "latest" / "digest.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    now = dt.datetime(2026, 12, 8, 21, 52, tzinfo=TW)
    assert "tx_night_live" not in fg.incomplete(tmp_path, now)


def test_panhou_profile_reads_it_after_tx_day_as_optional():
    """盤後總覽讀取清單：排在 tx_day 之後（讀穿時才核對得到近月契約），而且是選用項目。"""
    prof = dg.load_catalog()["profiles"]["panhou"]
    need = prof["need"]
    assert need.index("tx_day") < need.index("tx_night_live")
    assert set(prof.get("optional", [])) <= set(need) and "tx_night_live" in prof["optional"]


def test_optional_missing_does_not_change_exit_code(capsys):
    """時窗外（18:23）讀盤後：夜盤價取不到，列在 optional_missing，不進 missing、不改結束碼。"""
    import tempfile
    from pathlib import Path
    from tests.test_optstruct import FixtureHttp, build
    from tools import pool_read
    _, d = build()
    f = tempfile.mktemp()
    code = pool_read.main(["--profile", "panhou", "--date", "2026-11-20", "--out", f, "--data-dir", d,
                           "--now", "2026-11-20T18:23:00"], http=FixtureHttp())
    r = json.loads(Path(f).read_text("utf-8"))
    assert code in (0, 1)
    assert "tx_night_live" in r["read"]["optional_missing"] and "tx_night_live" not in r["read"]["missing"]
    assert r["items"]["tx_night_live"]["status"] != "ok"
    assert "選用項目未取得" in capsys.readouterr().out


def test_fetch_after_window_is_rejected():
    """批次 21:59 開跑、實際 22:07 才取得：不收（Codex 稽核 2026-12-09）。"""
    with pytest.raises(NotYet):
        taifex.tx_night_live(ctx([quote(ctime="220630")], now="2026-12-08T21:59:00", server="Tue, 08 Dec 2026 14:07:00 GMT"))


def _read_panhou(now, extra=(), drop=(), before_read=None):
    import tempfile
    from pathlib import Path
    from tests.test_optstruct import FixtureHttp, build
    from tools import pool_read
    _, d = build()
    for dg_path in Path(d).rglob("digest.json"):                 # 讓指定的必要項目在資料池裡缺席
        j = json.loads(dg_path.read_text("utf-8"))
        for n in drop:
            j.get("items", {}).pop(n, None)
        dg_path.write_text(json.dumps(j, ensure_ascii=False), "utf-8")
    if before_read:
        before_read()                                             # 資料池建好之後、讀取之前才改設定
    f = tempfile.mktemp()
    code = pool_read.main(["--profile", "panhou", "--date", "2026-11-20", "--out", f, "--data-dir", d,
                           "--now", now, *extra], http=FixtureHttp())
    return code, json.loads(Path(f).read_text("utf-8"))


def test_optional_missing_in_window_is_flagged_with_reason(capsys):
    """時窗內（21:30）讀穿也拿不到夜盤價：另列 optional_failed_in_window 並附原因，仍不改結束碼（Codex 事後覆核 #19）。"""
    code, r = _read_panhou("2026-11-20T21:30:00")
    rd = r["read"]
    assert "tx_night_live" in rd["optional_missing"] and "tx_night_live" in rd["optional_failed_in_window"]
    assert rd["optional_reasons"]["tx_night_live"]
    assert "tx_night_live" not in rd["missing"] and code == rd["exit"]
    out = capsys.readouterr().out
    assert "時窗內取得失敗" in out and "不必補抓" not in out


def test_optional_out_of_window_not_flagged():
    _, r = _read_panhou("2026-11-20T18:23:00")
    assert r["read"]["optional_failed_in_window"] == []


def test_required_missing_still_exit_2_with_optional_missing():
    """必要項目與選用項目同時缺：必要項目留在 missing、結束碼 2，選用項目不混進去。"""
    code, r = _read_panhou("2026-11-20T21:30:00", ["--no-direct"], drop=("pc_ratio",))
    rd = r["read"]
    assert rd["missing"] and "tx_night_live" not in rd["missing"] and "tx_night_live" in rd["optional_missing"]
    assert code == 2 == rd["exit"]


def test_optional_without_due_is_window_unknown(monkeypatch, capsys):
    """選用項目沒有 due：判斷不了時窗，另列 optional_window_unknown，不說成「時窗外」（Codex 第 2 輪）。"""
    orig = dg.load_catalog

    def no_due():
        c = orig()
        c["items"]["tx_night_live"] = {k: v for k, v in c["items"]["tx_night_live"].items() if k != "due"}
        return c
    _, r = _read_panhou("2026-11-20T18:23:00", before_read=lambda: monkeypatch.setattr(dg, "load_catalog", no_due))
    rd = r["read"]
    assert rd["optional_window_unknown"] == ["tx_night_live"] and rd["optional_failed_in_window"] == []
    out = capsys.readouterr().out
    assert "判斷不了取價時窗" in out and "不必補抓" not in out


def test_opt_struct_brief_names_the_side_with_missing_rows():
    from tools import pool_read
    v = {"oi": {"call_chg": 5, "put_chg": None, "vanished_rows": {"put": 2}}, "flow": {}, "vol": {}}
    s = pool_read.brief_opt_struct(v)
    assert "賣權 2 列" in s and "該側增減不明" in s
