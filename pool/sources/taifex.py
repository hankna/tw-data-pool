"""期交所解析：OpenAPI（只給最新一日，須核對 Date；隔天早上才換日）、官網下載 futContractsDateDown／futDataDown／
optDataDown（CSV，Big5，收盤後當天公布）、VIX 月檔。"""
from __future__ import annotations
import csv
import datetime as dt
import math
import io
import json
import re
from .. import txo as txo_mod
from ..util import NotYet, SourceError, num, rnd, ymd, iso, parse_date

OPEN = "https://openapi.taifex.com.tw/v1/"
_FUT = "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
_OPT = "MarketDataOfMajorInstitutionalTradersDetailsOfCallsAndPutsBytheDate"


def _open(ctx, name):
    return ctx.cached(("tfx", name), lambda: ctx.http.json(OPEN + name))


def _check_date(rows, D, what):
    """整份都要是目標日。只看第一列不夠：更新途中新舊日期可能混在同一份，會把昨天的部位當成今天的。
    有一列不是就當成還沒公布完，由呼叫端改讀備援來源。"""
    days = {str(r.get("Date")) for r in rows or []}
    if days != {ymd(D)}:
        raise NotYet(f"期交所 {what} 的日期為 {'、'.join(sorted(days)) or None}，尚未公布 {iso(D)}")


def _i(s):
    """整數欄位；空白或缺值丟 SourceError（原本 int(None) 丟 TypeError，對帳路徑沒接住會中止整次抓取，#23 第 3 項）。"""
    x = num(s)
    if x is None:
        raise SourceError(f"整數欄位缺值：{str(s)[:20]!r}")
    return int(x)


_FUT_CSV_SRC = "TAIFEX:futContractsDateDown"


def _fut_csv(ctx, D):
    """官網「三大法人－區分各期貨契約」下載（futContractsDateDown，Big5 CSV），轉成 OpenAPI 的欄名。
    欄位順序：日期、商品名稱、身份別、多方交易口數、多方交易契約金額(千元)、空方交易口數、空方交易契約金額(千元)、
    多空交易口數淨額、多空交易契約金額淨額、多方未平倉口數、金額、空方未平倉口數、金額、多空未平倉口數淨額、金額。"""
    ctx.not_before(D, "15:00", "期交所三大法人下載")   # 讀穿與強制重抓不經 due：收盤後公布前不取
    key = iso(D).replace("-", "/")
    raw = ctx.cached(("csv", "futContractsDateDown", key), lambda: ctx.http.bytes(
        "https://www.taifex.com.tw/cht/3/futContractsDateDown",
        post={"queryStartDate": key, "queryEndDate": key, "commodityId": ""}))
    out = []
    for r in csv.reader(io.StringIO(raw.decode("big5", "ignore"))):
        if len(r) >= 14 and r[0].strip() == key:
            out.append({"Date": ymd(D), "ContractCode": r[1].strip(), "Item": r[2].strip(),
                        "TradingVolume(Long)": r[3], "TradingValue(Long)(Thousands)": r[4],
                        "TradingVolume(Short)": r[5], "TradingValue(Short)(Thousands)": r[6],
                        "OpenInterest(Net)": r[13]})
    if not out:
        raise NotYet(f"期交所 futContractsDateDown 尚無 {iso(D)}")
    return out


def _fut_rows(ctx, D):
    """三大法人各期貨契約列（OpenAPI 欄名），以及實際來源標籤（走 OpenAPI 時為 None）。
    OpenAPI 只給「最新一日」，而且要到隔天早上才換成當日：2026-12-03 15:31 實測官網下載已有當日資料、
    OpenAPI 仍是前一日；11-27～12-02 連續四個交易日，只靠 OpenAPI 的 fut_flow、fut_retail 都到隔天上午才補到。
    所以 OpenAPI 日期不符或連不上時，改用官網下載（同一份資料，15:00 左右公布）。同一次執行只判斷一次。"""
    key = ("fut_rows", iso(D))
    if key not in ctx._cache:
        try:
            rows = _open(ctx, _FUT)
            _check_date(rows, D, "期貨法人")
            ctx._cache[key] = (rows, None, None)
        except (NotYet, SourceError) as first:
            try:
                ctx._cache[key] = (_fut_csv(ctx, D), _FUT_CSV_SRC, None)
            except NotYet as e:
                # 兩邊都還沒有：OpenAPI 是連線失敗的話回報失敗（讓有 FinMind 備援的項目照樣往下試）
                ctx._cache[key] = (None, None, first if isinstance(first, SourceError) else e)
            except SourceError as e:
                ctx._cache[key] = (None, None, e)
    rows, src, err = ctx._cache[key]
    if err is not None:
        raise err
    return rows, src


_ITEM = {"外資及陸資": "foreign", "投信": "trust", "自營商": "dealer"}


def fut_inst(ctx):
    D = ctx.d("tw_last")
    rows, src = _fut_rows(ctx, D)
    cur = {_ITEM[r["Item"]]: _i(r["OpenInterest(Net)"]) for r in rows if r["ContractCode"] == "臺股期貨" and r["Item"] in _ITEM}
    if len(cur) < 3:
        raise SourceError("期貨法人缺列")
    prev = _prev_fut(ctx)
    out = {k: {"net_oi": v, "chg": (v - prev[k]) if k in prev else None} for k, v in cur.items()}
    if src:
        out["_src"] = src
    return out, D


def _prev_fut(ctx):
    """前一交易日各法人淨未平倉：先看 series/fut_oi.csv，沒有再向 FinMind 取。"""
    prev_day = ctx.cal["tw_prev"]
    if ctx.series is not None:
        for r in ctx.series.rows("fut_oi"):
            if r["date"] == prev_day:
                return {"foreign": int(r["foreign_net_oi"]), "trust": int(r["trust_net_oi"]), "dealer": int(r["dealer_net_oi"])}
    try:
        from . import finmind
        return finmind.fut_net_by_date(ctx).get(prev_day, {})
    except Exception:  # noqa: BLE001
        return {}


# ---- 外資臺股期貨的當日成交（估計外資期貨成本用）與小台、微台散戶多空比 ----
_RETAIL = {"tx": ("臺股期貨", "TX"), "mtx": ("小型臺指期貨", "MTX"), "tmf": ("微型臺指期貨", "TMF")}


def flow_row(r) -> dict:
    """OpenAPI 或 futContractsDateDown 的外資臺股期貨列 → 買賣口數、契約金額（千元）與淨未平倉。"""
    return {"buy_lots": _i(r[0]), "buy_k": _i(r[1]), "sell_lots": _i(r[2]), "sell_k": _i(r[3]), "net_oi": _i(r[4])}


def fut_flow(ctx):
    """外資臺股期貨當日多空交易口數與契約金額、淨未平倉（OpenAPI，和 fut_inst 同一份回應）。
    契約金額 ÷ 口數 ÷ 每點 200 元＝外資當天的買進或賣出成交均價，資料池用它估計外資期貨的持倉成本。"""
    D = ctx.d("tw_last")
    rows, src = _fut_rows(ctx, D)
    hit = [r for r in rows if r["ContractCode"] == "臺股期貨" and r["Item"] == "外資及陸資"]
    if len(hit) != 1:
        raise SourceError("外資臺股期貨缺列")
    r = hit[0]
    out = flow_row([r["TradingVolume(Long)"], r["TradingValue(Long)(Thousands)"], r["TradingVolume(Short)"],
                    r["TradingValue(Short)(Thousands)"], r["OpenInterest(Net)"]])
    if src:
        out["_src"] = src
    return out, D


def market_oi(rows, d, code):
    """futDataDown 一般時段、單式契約（到期月份不含「/」）的未沖銷契約數合計＝全市場未平倉。"""
    key = iso(d).replace("-", "/")
    vals = [num(r[11]) for r in rows if len(r) > 17 and r[1].strip() == code and r[0] == key
            and "/" not in r[2] and r[17].strip() == "一般" and num(r[11]) is not None]
    return int(sum(vals)) if vals else None


def retail_calc(inst_net: int, oi: int) -> dict:
    """散戶多空比＝散戶淨部位 ÷ 全市場未平倉。散戶多單＝全市場−法人多單、散戶空單＝全市場−法人空單，
    兩者相減就是「三大法人淨未平倉」的相反數。正值代表散戶偏多。"""
    return {"inst_net_oi": inst_net, "market_oi": oi, "retail_net": -inst_net,
            "retail_pct": rnd(-inst_net / oi * 100, 2) if oi else None}


def fut_retail(ctx):
    """大台（TX）、小台（MTX）與微台（TMF）散戶多空比：三大法人淨未平倉取 OpenAPI，全市場未平倉取 futDataDown。
    2026-12-03 新增大台：和小台、微台同一套算法，臺股期貨（TX）的三大法人淨未平倉已在 fut_inst 用過同一份 rows。"""
    D = ctx.d("tw_last")
    rows, src = _fut_rows(ctx, D)
    prev = {}
    if ctx.series is not None:
        for r in ctx.series.rows("retail_daily"):
            if r["date"] < iso(D):
                prev = r
    out = {}
    for k, (name, code) in _RETAIL.items():
        inst = [r for r in rows if r["ContractCode"] == name and r["Item"] in _ITEM]
        if len(inst) != 3:
            raise SourceError(f"{name}法人缺列")
        oi = market_oi(_csv(ctx, "futDataDown", code, D), D, code)
        if not oi:
            raise NotYet(f"期交所 futDataDown 尚無 {code} {iso(D)} 未平倉")
        v = retail_calc(sum(_i(r["OpenInterest(Net)"]) for r in inst), oi)
        old = num(prev.get(f"{k}_retail_pct")) if prev else None
        v["chg_pct"] = rnd(v["retail_pct"] - old, 2) if old is not None and v["retail_pct"] is not None else None
        out[k] = v
    if src:
        out["_src"] = src + "+futDataDown"
    return out, D


def opt_inst(ctx):
    D = ctx.d("tw_last")
    rows = _open(ctx, _OPT)
    _check_date(rows, D, "選擇權法人")
    hit = {r["CallPut"]: r for r in rows if r["ContractCode"] == "臺指選擇權" and r["Item"] == "外資及陸資"}
    if set(hit) != {"CALL", "PUT"}:
        raise SourceError("選擇權法人缺列")
    c, p = hit["CALL"], hit["PUT"]
    k = "ContractValueofOpenInterest(Net)(Thousands)"
    return {"foreign": {"call_net_oi": _i(c["OpenInterest(Net)"]), "call_net_oi_amt_k": _i(c[k]),
                        "put_net_oi": _i(p["OpenInterest(Net)"]), "put_net_oi_amt_k": _i(p[k])}}, D


def pc_ratio(ctx):
    D = ctx.d("tw_last")
    rows = _open(ctx, "PutCallRatio")
    hit = [r for r in rows if str(r.get("Date")) == ymd(D)]
    if not hit:
        raise NotYet("期交所 P/C 尚未公布目標日")
    r = hit[0]
    return {"oi_pct": num(r["PutCallOIRatio%"]), "vol_pct": num(r["PutCallVolumeRatio%"]),
            "put_oi": _i(r["PutOI"]), "call_oi": _i(r["CallOI"])}, D


def _large_open(ctx, D):
    rows = ctx.cached(("tfx", "ltf"), lambda: ctx.http.json(OPEN + "OpenInterestOfLargeTradersFutures"))
    _check_date(rows, D, "大額交易人")
    pick = {r["TypeOfTraders"]: [r["Top5Buy"], r["Top5Sell"], r["Top10Buy"], r["Top10Sell"], r["OIOfMarket"]]
            for r in rows if r["Contract"] == "TX" and r["SettlementMonth"] == "999912"}
    if set(pick) != {"0", "1"}:
        raise NotYet(f"期交所大額交易人 {iso(D)} 的 TX 全部月份還沒到齊")
    return pick


def _large_csv(ctx, D):
    """largeTraderFutDown：當晚就有目標日（OpenAPI 常晚一天）。欄位：日期、商品、名稱、到期月份、類別、前五買、前五賣、前十買、前十賣、全市場。
    全部月份在 CSV 記為 999999（OpenAPI 為 999912），2026-11-24 兩者數值逐欄相同。"""
    d = iso(D).replace("-", "/")
    raw = ctx.cached(("csv", "ltf", iso(D)), lambda: ctx.http.bytes(
        "https://www.taifex.com.tw/cht/3/largeTraderFutDown", post={"queryStartDate": d, "queryEndDate": d}))
    rows = list(csv.reader(io.StringIO(raw.decode("big5", "ignore"))))
    return {r[4].strip(): [c.strip() for c in r[5:10]] for r in rows
            if len(r) >= 10 and r[0].strip() == d and r[1].strip() == "TX" and r[3].strip() == "999999"}


def large_traders(ctx):
    D = ctx.d("tw_last")
    src = None
    try:
        pick = _large_open(ctx, D)
    except NotYet:
        pick = _large_csv(ctx, D)
        if not pick:
            raise NotYet(f"期交所大額交易人尚未公布 {iso(D)}（OpenAPI 與 CSV 皆無）")
        src = "TAIFEX:largeTraderFutDown（CSV 備援，OpenAPI 尚未更新到目標日）"
    if set(pick) != {"0", "1"}:
        raise SourceError("大額交易人缺 TX 全部月份")
    f = lambda r: {"top5_buy": _i(r[0]), "top5_sell": _i(r[1]), "top10_buy": _i(r[2]), "top10_sell": _i(r[3])}  # noqa: E731
    v = {"scope": "TX+MTX/4 全部月份", "all": f(pick["0"]), "specific": f(pick["1"]), "market_oi": _i(pick["0"][4])}
    return ({**v, "_src": src} if src else v), D


# ---- CSV 下載 ----
def _csv(ctx, kind, commodity, d):
    raw = ctx.cached(("csv", kind, commodity, iso(d)), lambda: ctx.http.bytes(
        f"https://www.taifex.com.tw/cht/3/{kind}", post={"down_type": "1", "commodity_id": commodity,
                                                         "queryStartDate": iso(d).replace("-", "/"),
                                                         "queryEndDate": iso(d).replace("-", "/")}))
    return list(csv.reader(io.StringIO(raw.decode("big5", "ignore"))))


def _near_row(rows, d, session, days=None):
    """近月：6 碼、不含「/」、成交量>0，且不是當日結算的契約（第三個週三的日盤結算後即失效）。"""
    cand = [r for r in rows if len(r) > 17 and r[1] == "TX" and r[0] == iso(d).replace("-", "/")
            and "/" not in r[2] and r[17].strip() == session and (num(r[9]) or 0) > 0
            and txo_mod.expiry(r[2].strip(), days) != d]
    if not cand:
        raise NotYet(f"期交所 futDataDown 尚無 {iso(d)} {session}")
    return min(cand, key=lambda r: r[2].strip())


def _final_row(rows, d, days=None):
    """當日最後結算的月契約（第三個週三，遇休市順延）那一列；當天不是月結算日回 None。
    期交所每日行情在最後交易日列出的結算價就是最後結算價（收盤前 30 分鐘指數平均）。"""
    cand = [r for r in rows if len(r) > 17 and r[1] == "TX" and r[0] == iso(d).replace("-", "/")
            and "/" not in r[2] and len(r[2].strip()) == 6 and r[17].strip() == "一般"
            and txo_mod.expiry(r[2].strip(), days) == d]
    return cand[0] if cand else None


def tx_day(ctx):
    D = ctx.d("tw_last")
    rows = _csv(ctx, "futDataDown", "TX", D)
    r = _near_row(rows, D, "一般", ctx.days)
    tc = ctx.items.get("taiex", {}).get("v", {}).get("close")
    out = {"contract": r[2].strip(), "open": num(r[3]), "high": num(r[4]), "low": num(r[5]), "close": num(r[6]),
           "settle": num(r[10]), "chg": num(r[7]), "volume": _i(r[9]), "oi": _i(r[11]),
           "basis": rnd(num(r[6]) - tc) if tc is not None else None}
    f = _final_row(rows, D, ctx.days)
    z = num(f[10]) if f is not None else None
    if z is not None and math.isfinite(z) and z > 0:   # 月結算日另記到期契約的最後結算價（#422：命題帳本結算區間要用）
        out["final"] = {"contract": f[2].strip(), "settle": z}
    return out, D


def tx_night(ctx):
    """夜盤歸屬日以來源列的交易日期為準（#23 第 6 項，DP-4）：只取交易日期欄等於 N 的盤後列，trading_date 照抄該列；
    N 沒有盤後列就 NotYet（期限前 pending，期限後由 run 標 no_session，不沿用別天的列）。"""
    N = parse_date(ctx.cal["_night_trade"])
    r = _near_row(_csv(ctx, "futDataDown", "TX", N), N, "盤後", ctx.days)
    td = parse_date(r[0].strip().replace("/", "-"))
    if td != N:
        raise NotYet(f"期交所盤後列的交易日期 {iso(td)} 不是歸屬日 {iso(N)}")
    return {"trading_date": iso(td), "session": ctx.cal["_night_session"], "contract": r[2].strip(),
            "open": num(r[3]), "high": num(r[4]), "low": num(r[5]), "close": num(r[6]), "chg": num(r[7]),
            "chg_pct": num(r[8]), "volume": _i(r[9])}, N


MIS = "https://mis.taifex.com.tw/futures/api/getQuoteList"
_MON = "ABCDEFGHIJKL"


def _mis_contract(symbol: str, D) -> str | None:
    """行情網站代號 TXF<月份字母><年尾數>-M（例如 TXFL6-M）換成 6 碼契約月份 202612。年份取離 D 最近、不早於 D 年的那一年。"""
    m = re.fullmatch(r"TXF([A-L])(\d)-M", symbol or "")
    if not m:
        return None
    mon = _MON.index(m.group(1)) + 1
    y = D.year - D.year % 10 + int(m.group(2))
    if y < D.year:
        y += 10
    return f"{y}{mon:02d}"


def tx_night_live(ctx):
    """台指期夜盤即時價（2026-12-08 判決層第 2 版：盤後總覽的明日判斷要扣掉夜盤已經走掉的部分）。
    只在資料日 D 當晚 21:15～22:00 開跑的批次取（21:22 時段），晚到的備援與隔天清晨都不取，時點才一致。
    契約必須和同日的 tx_day 近月相同；成交日期是 D、成交時間在 21:00 之後、累計成交量大於 0，才接受。
    成交時間以實際取得的時刻核對（ctx.now 是整批開始的時間，排在後面的項目抓到的成交可能比它晚，覆核 2026-12-08）：
    優先用回應標頭的伺服器時間，沒有才用本機時鐘，容許 2 分鐘的時鐘誤差。"""
    D = ctx.d("tw_last")
    tw = dt.timezone(dt.timedelta(hours=8))
    now = ctx.now.astimezone(tw) if ctx.now.tzinfo else ctx.now
    if now.date() != D or not dt.time(21, 15) <= now.time() < dt.time(22, 0):
        raise NotYet(f"夜盤即時價只在 {iso(D)} 21:15～22:00 開跑的批次取")
    day = ctx.items.get("tx_day") or {}
    if day.get("status") not in ("ok", "conflict") or day.get("asof") != iso(D):
        raise NotYet("tx_day 尚未就緒，核對不了近月契約")
    want = str(day["v"]["contract"])
    q = {"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "", "RowSize": "全部",
         "PageNo": "", "SortColumn": "", "AscDesc": "A"}
    raw = ctx.http.bytes(MIS, body=json.dumps(q, ensure_ascii=False).encode("utf-8"),
                         headers={"Content-Type": "application/json"})
    got = _fetched_at(ctx, tw)
    try:
        d = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        raise SourceError("期交所行情網站回應不是 JSON") from None
    if str(d.get("RtCode")) != "0":
        raise SourceError(f"期交所行情網站 RtCode {d.get('RtCode')}")
    rows = ((d.get("RtData") or {}).get("QuoteList")) or []
    hit = [r for r in rows if _mis_contract(r.get("SymbolID"), D) == want]
    if not hit:
        raise SourceError(f"期交所行情網站沒有近月 {want} 的夜盤報價")
    r = hit[0]
    px, vol, t, cd = num(r.get("CLastPrice")), _i(r.get("CTotalVolume")), str(r.get("CTime") or ""), str(r.get("CDate") or "")
    if cd != iso(D).replace("-", ""):
        raise SourceError(f"夜盤報價日期 {cd} 不是 {iso(D)}")
    if not (px and px > 0 and vol and vol > 0 and re.fullmatch(r"\d{6}", t) and "210000" <= t <= "235959"):
        raise SourceError(f"夜盤沒有 21:00 之後的成交（成交時間 {t or '空白'}、量 {vol}）")
    hhmmss = f"{t[:2]}:{t[2:4]}:{t[4:]}"
    trade = dt.datetime.combine(D, dt.time(int(t[:2]), int(t[2:4]), int(t[4:])), tw)
    # 實際取得時刻也要在當晚取價時窗 21:15～22:00 內；兩端各容許 2 分鐘時鐘誤差（伺服器時間與批次時鐘不同步），
    # 批次晚跑時不收 22:02 之後取得的價（Codex 稽核 2026-12-09）
    if got.date() != D or not dt.time(21, 13) <= got.time() < dt.time(22, 2):
        raise NotYet(f"夜盤即時價實際取得時刻 {got:%F %H:%M:%S} 不在 {iso(D)} 21:15～22:00（各容許 2 分鐘時鐘誤差）")
    if trade > got + dt.timedelta(minutes=2):
        raise SourceError(f"夜盤成交時間 {hhmmss} 晚於取得時間 {got:%H:%M:%S}")
    return {"contract": want, "price": px, "time": hhmmss, "volume": vol, "ref": num(r.get("CRefPrice")),
            "day_close": day["v"].get("close"), "fetched_at": got.strftime("%H:%M:%S")}, D


def _fetched_at(ctx, tw):
    """實際取得的時刻：回應標頭的伺服器時間（RFC 1123），沒有或解析不了就用本機時鐘。"""
    from email.utils import parsedate_to_datetime
    h = (getattr(ctx.http, "last_headers", None) or {}).get("date")
    try:
        if h:
            return parsedate_to_datetime(h).astimezone(tw)
    except (TypeError, ValueError):
        pass
    return dt.datetime.now(tw)


def txo_rows(ctx):
    D = ctx.d("tw_last")
    rows = _csv(ctx, "optDataDown", "TXO", D)
    out = [(r[2].strip(), "call" if r[4].strip() == "買權" else "put", num(r[3]), int(num(r[11])))
           for r in rows if len(r) > 17 and r[1] == "TXO" and r[17].strip() == "一般" and num(r[11]) is not None
           and r[0] == iso(D).replace("-", "/")]
    if not out:
        raise NotYet("期交所 optDataDown 尚無目標日")
    return out


# ---- 選擇權籌碼與波動結構（opt_struct）用的原始列 ----
_WHO = {"自營商": "dealer", "投信": "trust", "外資及陸資": "foreign"}


def opt_chain(ctx, d):
    """optDataDown 一般時段逐履約價列：契約、買賣權、履約價、結算價、未平倉、到期日（CSV 第 21 欄，缺就用規則推算）。"""
    key = iso(d).replace("-", "/")
    out = []
    for r in _csv(ctx, "optDataDown", "TXO", d):
        if len(r) > 17 and r[1] == "TXO" and r[17].strip() == "一般" and r[0] == key:
            c, oi = r[2].strip(), num(r[11])
            raw_exp = r[20].strip() if len(r) > 20 else ""
            exp = parse_date(raw_exp) if len(raw_exp) == 8 and raw_exp.isdigit() else txo_mod.expiry(c, ctx.days)
            out.append({"contract": c, "cp": "call" if r[4].strip() == "買權" else "put", "strike": num(r[3]),
                        "settle": num(r[10]), "oi": int(oi) if oi is not None else None, "exp": exp})
    if not out or not any(x["settle"] is not None for x in out):
        raise NotYet(f"期交所 optDataDown 尚無 {iso(d)}（或結算價未公布）")
    return out


def opt_inst_range(ctx, d0, d1):
    """callsAndPutsDateDown：臺指選擇權三大法人買賣權分計，可查區間（一次取回當日與前一交易日）。"""
    a, b = iso(d0).replace("-", "/"), iso(d1).replace("-", "/")
    raw = ctx.cached(("csv", "callsAndPuts", a, b), lambda: ctx.http.bytes(
        "https://www.taifex.com.tw/cht/3/callsAndPutsDateDown",
        post={"queryStartDate": a, "queryEndDate": b, "commodityId": "TXO"}))
    out = []
    for r in csv.reader(io.StringIO(raw.decode("big5", "ignore"))):
        if len(r) > 12 and r[1].strip() == "臺指選擇權" and r[3].strip() in _WHO and r[2].strip().upper() in ("CALL", "PUT"):
            vals = [num(r[i]) for i in (4, 6, 10, 12)]
            if any(x is None for x in vals):
                raise SourceError("期交所選擇權法人買賣權分計有空白欄位")
            out.append({"date": r[0].strip().replace("/", "-"), "cp": r[2].strip().lower(), "who": _WHO[r[3].strip()],
                        "buy": int(vals[0]), "sell": int(vals[1]), "long_oi": int(vals[2]), "short_oi": int(vals[3])})
    if not any(x["date"] == iso(d1) for x in out):
        raise NotYet(f"期交所選擇權法人買賣權分計尚無 {iso(d1)}")
    return out


def vix_history(ctx, D, months=5):
    """台指 VIX 每日收盤 [(日期, 收盤)]：往回讀幾個月的官方月檔（每檔不到 1 KB）；讀不到的月份略過。"""
    out, y, m = {}, D.year, D.month
    for _ in range(months):
        try:
            for ymd_, close, _avg in _vix_file(ctx, f"{y}{m:02d}"):
                if close is not None:
                    out[f"{ymd_[:4]}-{ymd_[4:6]}-{ymd_[6:]}"] = close
        except SourceError:
            pass
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return sorted(out.items())


# ---- VIX ----
def _vix_file(ctx, ym):
    url = f"https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{ym}new.txt"
    raw = ctx.cached(("vix", ym), lambda: ctx.http.bytes(url))
    out = []
    for line in raw.decode("big5", "ignore").splitlines()[2:]:
        p = line.split()
        if len(p) >= 4 and p[0].isdigit():
            out.append((p[0], num(p[2]), num(p[3])))
    return out


def vix(ctx):
    D = ctx.d("tw_last")
    rows = _vix_file(ctx, f"{D.year}{D.month:02d}")
    hit = [r for r in rows if r[0] == ymd(D)]
    if not hit:
        raise NotYet("VIX 月檔尚無目標日")
    prev = [r for r in rows if r[0] < ymd(D)]
    if not prev:   # 月初第一個交易日：向上月檔取前一日
        pm = (D.replace(day=1) - dt.timedelta(days=1))
        prev = _vix_file(ctx, f"{pm.year}{pm.month:02d}")
    chg = rnd(hit[0][1] - prev[-1][1]) if prev else None
    return {"close": hit[0][1], "close_1min_avg": hit[0][2], "chg": chg}, D
