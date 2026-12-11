"""外資期貨估計成本、小台與微台散戶多空比、台指 VIX 百分位、歷史回補（2026-11-29 Hank 核准的報告補強）。"""
import csv
import datetime as dt
import io
import json
import tempfile
from pathlib import Path

from pool import calendar as cal, history, run as runmod
from pool.sources import taifex
from pool.store import Store
from pool.util import SourceError
from tests.fixture_http import FixtureHttp

FIX = Path(__file__).parent / "fixtures" / "2026-11-20"


def _k(price, lots):
    """成交均價 → 契約金額（千元）。"""
    return round(price * lots * history.TX_POINT / 1000)


def _row(d, net, buy_px=None, sell_px=None, lots=10):
    bp, sp = buy_px or 20000, sell_px or 20000
    return {"date": d, "buy_lots": lots, "buy_k": _k(bp, lots), "sell_lots": lots, "sell_k": _k(sp, lots), "net_oi": net}


def test_retail_ratio_is_minus_institutional_net_over_market_oi():
    v = taifex.retail_calc(565, 31483)
    assert v == {"inst_net_oi": 565, "market_oi": 31483, "retail_net": -565, "retail_pct": -1.79}
    assert taifex.retail_calc(-47192, 89064)["retail_pct"] == 52.99
    assert taifex.retail_calc(10, 0)["retail_pct"] is None


def test_market_oi_sums_single_contracts_of_the_regular_session():
    for code, want in (("TX", 129679), ("MTX", 31483), ("TMF", 89064)):
        rows = list(csv.reader(io.StringIO((FIX / f"taifex_futDataDown_{code}_20261120.csv").read_bytes().decode("big5", "ignore"))))
        assert taifex.market_oi(rows, dt.date(2026, 11, 20), code) == want
        assert taifex.market_oi(rows, dt.date(2026, 11, 21), code) is None


def test_items_flow_into_digest_and_series():
    d = tempfile.mkdtemp()
    out = runmod.run(FixtureHttp(), Store(d), cal.parse_now("2026-11-21T06:35:00"), trigger="test")
    f, r = out["items"]["fut_flow"], out["items"]["fut_retail"]
    assert f["status"] == "ok" and f["v"] == {"buy_lots": 118873, "buy_k": 888954284, "sell_lots": 117563,
                                             "sell_k": 879148033, "net_oi": -97863}
    assert f["v"]["net_oi"] == out["items"]["fut_inst"]["v"]["foreign"]["net_oi"]
    assert r["status"] == "ok" and r["v"]["mtx"]["retail_pct"] == -1.79 and r["v"]["tmf"]["retail_pct"] == 52.99
    assert r["v"]["tx"]["retail_pct"] == 7.7            # 大台（TX）：外資＋投信＋自營淨未平倉 −9982 ÷ 全市場 129679
    st = Store(d)
    assert st.rows("fut_flow")[-1]["net_oi"] == "-97863"
    assert st.rows("retail_daily")[-1] == {"date": "2026-11-20",
                                           "tx_inst_net": "-9982", "tx_oi": "129679", "tx_retail_pct": "7.7",
                                           "mtx_inst_net": "565", "mtx_oi": "31483", "mtx_retail_pct": "-1.79",
                                           "tmf_inst_net": "-47192", "tmf_oi": "89064", "tmf_retail_pct": "52.99"}
    # 序列太短、回補又抓不到（樣本沒有歷史）時，衍生值留空，不影響其他項目
    assert out["derived"]["fi_cost"] is None and out["derived"]["vix_rank"] is None
    assert json.loads((Path(d) / "logs" / "backfill.json").read_text("utf-8"))["tried"] == "2026-11-21"


def test_average_cost_method():
    rows = [_row("d0", -100),                           # 起點：以當天均價 20,000 入帳
            _row("d1", -200, sell_px=22000),            # 加空 100 口，用賣方均價 → (100×20000＋100×22000)/200
            _row("d2", -150, buy_px=19000),             # 回補 50 口：成本不變
            _row("d3", -150),                           # 部位不變：略過
            _row("d4", 50, buy_px=18000)]               # 反手翻多：以買方均價重新起算
    assert history._cost(rows[:3]) == (-150, 21000)
    assert history._cost(rows) == (50, 18000)


def test_fi_cost_output_and_confidence():
    base = dt.date(2025, 1, 1)
    rows = [_row((base + dt.timedelta(days=i)).isoformat(), -100 - i, sell_px=20000 + i) for i in range(500)]
    d = rows[-1]["date"]
    c = history.fi_cost(rows, d, 20000.0)
    assert c["net_oi"] == -599 and c["start"] == "2025-01-01" and c["alt_start"] is not None
    assert c["per100_bn"] == round(-599 * 200 * 100 / 1e8, 2)
    assert c["unreal_bn"] > 0 and c["distance_pts"] > 0          # 空單成本高於結算價：帳上賺錢，指數要漲回成本才打平
    assert c["confidence"] in ("高", "中", "低") and c["gap_pct"] is not None
    assert history.fi_cost(rows, "2026-12-31", 20000.0) is None    # 目標日不在序列裡就不算
    assert history.fi_cost(rows[:100], rows[99]["date"], 20000.0) is None   # 累算不到 120 日
    assert history.fi_cost(rows, d, None)["unreal_bn"] is None


def test_vix_rank_labels_the_window_honestly():
    rows = [{"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "close": str(20 + i % 30)} for i in range(80)]
    v = history.vix_rank(rows, rows[-1]["date"], rv20=40)
    assert v["n"] == 80 and v["window"] == "近 80 個交易日" and v["since"] == rows[0]["date"]
    assert 0 < v["pct"] <= 100 and v["lo"] == 20 and v["hi"] == 49 and v["close"] == 39 and v["vs_rv20"] == 0.98   # 39÷40＝0.975，逢五進位
    assert history.vix_rank(rows[:59], rows[58]["date"]) is None
    long = [{"date": f"d{i:04d}", "close": str(i)} for i in range(300)]
    assert history.vix_rank(long, "d0299")["window"] == "近一年" and history.vix_rank(long, "d0299")["pct"] == 100.0


class _FakeHttp:
    """回補用的假來源：三大法人區間檔、小台與微台月檔，其餘丟 SourceError。"""

    def __init__(self):
        self.calls = []

    def bytes(self, url, params=None, post=None):
        self.calls.append((url, dict(post or {})))
        if "futContractsDateDown" in url:
            lines = ["日期,商品名稱,身份別,多方交易口數,多方交易契約金額(千元),空方交易口數,空方交易契約金額(千元),多空交易口數淨額,"
                     "多空交易契約金額淨額(千元),多方未平倉口數,多方未平倉契約金額(千元),空方未平倉口數,空方未平倉契約金額(千元),"
                     "多空未平倉口數淨額,多空未平倉契約金額淨額(千元)"]
            if post["queryEndDate"] >= "2026/11/01":
                for d, net in (("2026/11/26", -106275), ("2026/11/27", -107503)):
                    lines.append(f"{d},臺股期貨,外資及陸資,100,{_k(39000, 100)},90,{_k(39100, 90)},10,0,0,0,0,0,{net},0")
                    for who, n in (("自營商", 1000), ("投信", 0), ("外資及陸資", 2711)):
                        lines.append(f"{d},小型臺指期貨,{who},0,0,0,0,0,0,0,0,0,0,{n},0")
                        lines.append(f"{d},微型臺指期貨,{who},0,0,0,0,0,0,0,0,0,0,{-n * 10},0")
            return "\n".join(lines).encode("big5")
        if "futDataDown" in url:
            code = post["commodity_id"]
            if post["queryStartDate"] != "2026/11/01":
                return b""
            out = []
            for d in ("2026/11/26", "2026/11/27"):
                out.append(f"{d},{code},202612  ,1,1,1,1,0,0%,1,1,30000,1,1,1,1,,一般,,")
                out.append(f"{d},{code},202612/202701,1,1,1,1,0,0%,1,1,999,1,1,1,1,,一般,,")   # 價差單不算
                out.append(f"{d},{code},202701  ,1,1,1,1,0,0%,1,-,-,1,1,1,1,,盤後,,")        # 盤後時段不算
            return "\n".join(out).encode("big5")
        raise SourceError("無樣本")


def test_backfill_fills_short_series_once_a_day():
    st = Store(tempfile.mkdtemp())
    http = _FakeHttp()
    done = history.ensure(http, st, dt.date(2026, 11, 27), dt.date(2026, 11, 29))
    assert done == ["fut_flow 回補 2 日", "retail_daily 回補 2 日"]
    assert st.rows("fut_flow")[-1] == {"date": "2026-11-27", "buy_lots": "100", "buy_k": str(_k(39000, 100)), "sell_lots": "90",
                                       "sell_k": str(_k(39100, 90)), "net_oi": "-107503"}
    r = st.rows("retail_daily")[-1]
    assert (r["mtx_inst_net"], r["mtx_oi"], r["mtx_retail_pct"]) == ("3711", "30000", "-12.37")
    assert (r["tmf_inst_net"], r["tmf_retail_pct"]) == ("-37110", "123.7")
    # 同一天第二次不再回補（避免每個時段都重抓幾十個檔）
    n = len(http.calls)
    assert history.ensure(http, st, dt.date(2026, 11, 27), dt.date(2026, 11, 29)) == [] and len(http.calls) == n
    # 隔天序列還是太短，才再試一次
    history.ensure(http, st, dt.date(2026, 11, 27), dt.date(2026, 11, 30))
    assert len(http.calls) > n


def test_backfill_failure_is_quiet():
    class Broken:
        def bytes(self, *a, **k):
            raise SourceError("斷線")
    st = Store(tempfile.mkdtemp())
    assert history.ensure(Broken(), st, dt.date(2026, 11, 27), dt.date(2026, 11, 29)) == []
    assert st.rows("fut_flow") == []


class _OldHttp(_FakeHttp):
    """2024-09 也有資料的假來源：用來看回補有沒有補到 27 個月前、舊月份只抓小台。"""

    def bytes(self, url, params=None, post=None):
        if "futContractsDateDown" in url and post["queryStartDate"] <= "2024/09/30":
            self.calls.append((url, dict(post or {})))
            lines = ["表頭"]
            for who, n in (("自營商", 500), ("投信", 0), ("外資及陸資", 1500)):
                lines.append(f"2024/09/30,小型臺指期貨,{who},0,0,0,0,0,0,0,0,0,0,{n},0")
            lines.append("2024/09/30,臺股期貨,外資及陸資,100,1,90,1,10,0,0,0,0,0,-1,0")   # 兩年前以前，外資成本不收
            return "\n".join(lines).encode("big5")
        if "futDataDown" in url and post["queryStartDate"] == "2024/09/01":
            self.calls.append((url, dict(post or {})))
            return f"2024/09/30,{post['commodity_id']},202410  ,1,1,1,1,0,0%,1,1,40000,1,1,1,1,,一般,,".encode("big5")
        return super().bytes(url, params, post)


def _seed_short(st, n=300):
    """每日抓取寫進來的近期列（不足 RETAIL_MIN）；外資與 VIX 序列都夠長，只有散戶多空比要回補。"""
    days = [dt.date(2025, 9, 1) + dt.timedelta(days=i) for i in range(n)]
    st.upsert("retail_daily", [{"date": d.isoformat(), "mtx_inst_net": 1, "mtx_oi": 100, "mtx_retail_pct": -1.0} for d in days])
    st.upsert("fut_flow", [_row((dt.date(2024, 1, 1) + dt.timedelta(days=i)).isoformat(), 0) for i in range(history.FLOW_MIN)])
    st.upsert("vix_daily", [{"date": (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat(), "close": 20}
                            for i in range(history.VIX_MIN)])


def test_retail_backfill_reaches_27_months_mtx_only_for_old_months():
    st = Store(tempfile.mkdtemp())
    _seed_short(st)
    flow_before = st.rows("fut_flow")
    keep = {r["date"]: r for r in st.rows("retail_daily")}
    http = _OldHttp()
    done = history.ensure(http, st, dt.date(2026, 11, 27), dt.date(2026, 11, 29))
    assert any(x.startswith("retail_daily 回補") for x in done)
    rows = {r["date"]: r for r in st.rows("retail_daily")}
    assert rows["2024-09-30"]["mtx_retail_pct"] == str(taifex.retail_calc(2000, 40000)["retail_pct"])
    assert rows["2026-11-27"]["mtx_retail_pct"] == "-12.37"
    for d, r in keep.items():                              # 每日抓取寫的列不被回補覆蓋
        assert rows[d] == r
    assert st.rows("fut_flow") == flow_before               # 外資序列夠長就不動，起點不變
    months = [p for u, p in http.calls if "futDataDown" in u]
    old = [p for p in months if p["queryStartDate"] < "2025/11/01"]
    assert old and {p["commodity_id"] for p in old} == {"MTX"}          # 13 個月以前只抓小台
    assert min(p["queryStartDate"] for p in months) == "2024/09/01"      # 往回 27 個月
    assert {p["commodity_id"] for p in months if p["queryStartDate"] == "2026/11/01"} == {"TX", "MTX", "TMF"}
    ranges = [p for u, p in http.calls if "futContractsDateDown" in u]
    assert min(p["queryStartDate"] for p in ranges) == "2024/09/01"


def test_retail_still_short_retries_weekly_not_daily():
    st = Store(tempfile.mkdtemp())
    _seed_short(st)
    http = _FakeHttp()                                       # 給不到舊資料：回補後仍不足
    history.ensure(http, st, dt.date(2026, 11, 27), dt.date(2026, 11, 29))
    assert len(st.rows("retail_daily")) < history.RETAIL_MIN
    n = len(http.calls)
    assert history.ensure(http, st, dt.date(2026, 12, 1), dt.date(2026, 12, 2)) == [] and len(http.calls) == n
    history.ensure(http, st, dt.date(2026, 12, 4), dt.date(2026, 12, 6))   # 滿 7 天才再試
    assert len(http.calls) > n
