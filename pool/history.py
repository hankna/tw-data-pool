"""歷史回補與兩個需要長序列的衍生值（外資期貨估計成本、台指 VIX 一年百分位）。

資料池每天只追加當天一列，外資成本要從夠早的起點累算、VIX 百分位要盡量長的收盤，所以序列太短時
自動向期交所回補一次（三大法人區間查詢、大台／小台／微台日行情最近 13 個月、小台再往前補到 27 個月、VIX 月檔）。
小台散戶多空比要夠 500 個開市日：判決層 C2 的百分位窗是 500 個開市日，排程環境的 FinMind 是匿名額度，
額度用完時判決程式改讀這裡（2026-12-11 朝邸錄沒有判決）。所以 retail_daily 少於 RETAIL_MIN 列就回補到
RETAIL_MONTHS 個月；期交所給不到那麼早的資料時，每 RETAIL_RETRY_DAYS 天才再試一次，不天天重抓。
期交所官網的 VIX 月檔只保留最近幾個月（更早的歷史要向期交所 E-Data Shop 購買），所以 VIX 百分位
先用現有的天數算、標明樣本數，之後每天累積，滿 250 個交易日後才是真正的一年百分位。
回補失敗不影響當天的項目，只是衍生值暫時算不出來；同一天最多重試一次（logs/backfill.json）。
"""
from __future__ import annotations
import csv
import datetime as dt
import io
import json
import statistics
import sys
from .sources import taifex
from .util import SourceError, iso, num, rnd, parse_date

FLOW_MIN, RETAIL_MIN, VIX_MIN = 400, 520, 60      # 序列少於這些列數就回補（VIX 官網只留幾個月，門檻放低）
RETAIL_MONTHS = 27            # 小台散戶多空比回補的月數（約 540 個開市日，夠判決層 C2 的 500 日百分位窗）
RETAIL_ALL_MONTHS = 13        # 最近幾個月連大台、微台一起補；更早只補小台（判決層只用小台，請求數少一半以上）
RETAIL_RETRY_DAYS = 7         # 回補後仍不足（期交所給不到那麼早）就隔這麼多天才再試
COST_MIN_ROWS = 120                              # 成本至少要累算這麼多個交易日才輸出
VIX_WIN, VIX_MIN_N = 250, 60                     # 百分位用最近 250 個交易日（不足就用現有的），少於 60 個不輸出
TX_POINT = 200                                    # 臺股期貨每點 200 元


# ---------------- 回補 ----------------
def _inst_range(http, a: dt.date, b: dt.date):
    """futContractsDateDown：所有期貨商品的三大法人，可一次查一年。回傳 CSV 列（Big5 已解碼）。"""
    raw = http.bytes("https://www.taifex.com.tw/cht/3/futContractsDateDown",
                     post={"queryStartDate": iso(a).replace("-", "/"), "queryEndDate": iso(b).replace("-", "/"), "commodityId": ""})
    return list(csv.reader(io.StringIO(raw.decode("big5", "ignore"))))


def _month_ranges(D: dt.date, months: int):
    """往回 months 個月份，每段為 (該月第一天, 該月最後一天或 D)。日行情一次只能查一個月。"""
    out, y, m = [], D.year, D.month
    for _ in range(months):
        first = dt.date(y, m, 1)
        nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
        out.append((first, min(nxt - dt.timedelta(days=1), D)))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out


def backfill(http, store, D: dt.date, retail: bool | None = None) -> list:
    """序列太短就回補，回傳做了哪些事（只印到執行日誌，不進 digest）。
    retail：要不要回補散戶多空比；None 就看列數（ensure 會依重試間隔傳入）。"""
    done = []
    need_flow = len(store.rows("fut_flow")) < FLOW_MIN
    need_retail = len(store.rows("retail_daily")) < RETAIL_MIN if retail is None else retail
    if need_flow or need_retail:
        rows = []
        # 三大法人區間查詢一次最多一年：往回切成一年一段，涵蓋回補最早的月份
        oldest = _month_ranges(D, RETAIL_MONTHS if need_retail else 24)[-1][0]
        b = D
        while b >= oldest:
            a = max(oldest, b - dt.timedelta(days=365))
            rows += _inst_range(http, a, b)
            b = a - dt.timedelta(days=1)
        flow, inst = {}, {}
        for r in rows:
            if len(r) < 14 or not r[0][:4].isdigit():
                continue
            d, name, who = r[0].strip().replace("/", "-"), r[1].strip(), r[2].strip()
            if name == "臺股期貨" and who == "外資及陸資" and d >= iso(D - dt.timedelta(days=730)):
                # 外資成本從回補起點累算：起點維持兩年，不因散戶多空比回補得更早而改變
                flow[d] = {"date": d, **taifex.flow_row([r[3], r[4], r[5], r[6], r[13]])}
            for k, (cname, _code) in taifex._RETAIL.items():
                if name == cname and who in taifex._ITEM:
                    inst.setdefault(d, {}).setdefault(k, 0)
                    inst[d][k] += int(num(r[13]) or 0)
        if need_flow and flow:
            store.upsert("fut_flow", sorted(flow.values(), key=lambda x: x["date"]))
            done.append(f"fut_flow 回補 {len(flow)} 日")
        if need_retail and inst:
            oi = {}
            for i, (a, b) in enumerate(_month_ranges(D, RETAIL_MONTHS)):
                for k, (_cname, code) in taifex._RETAIL.items():
                    if i >= RETAIL_ALL_MONTHS and k != "mtx":
                        continue
                    raw = http.bytes("https://www.taifex.com.tw/cht/3/futDataDown", post={
                        "down_type": "1", "commodity_id": code,
                        "queryStartDate": iso(a).replace("-", "/"), "queryEndDate": iso(b).replace("-", "/")})
                    crow = list(csv.reader(io.StringIO(raw.decode("big5", "ignore"))))
                    for d in {x[0] for x in crow if x and x[0][:4].isdigit()}:
                        v = taifex.market_oi(crow, parse_date(d), code)
                        if v:
                            oi.setdefault(d.replace("/", "-"), {})[k] = v
            out, have = [], {r["date"] for r in store.rows("retail_daily")}
            for d, by in sorted(inst.items()):
                if d not in oi or d > iso(D) or d in have:
                    continue                    # 已有的日子不覆蓋（每日抓取寫的值為準），只補缺的
                row = {"date": d}
                for k in taifex._RETAIL:
                    if k in by and k in oi[d]:
                        v = taifex.retail_calc(by[k], oi[d][k])
                        row.update({f"{k}_inst_net": v["inst_net_oi"], f"{k}_oi": v["market_oi"], f"{k}_retail_pct": v["retail_pct"]})
                out.append(row)
            if out:
                store.upsert("retail_daily", out)
                done.append(f"retail_daily 回補 {len(out)} 日")
    if len(store.rows("vix_daily")) < VIX_MIN:
        from .sources import Ctx
        ctx = Ctx(http=http, cal={}, now=dt.datetime.combine(D, dt.time(18)), series=store)
        vrows = taifex.vix_history(ctx, D, months=6)
        if vrows:
            have = {r["date"] for r in store.rows("vix_daily")}
            store.upsert("vix_daily", [{"date": d, "close": c, "close_1min_avg": ""} for d, c in vrows if d not in have])
            done.append(f"vix_daily 回補 {len(vrows)} 日")
    return done


def ensure(http, store, D: dt.date, today: dt.date) -> list:
    """回補的入口：同一天只試一次，失敗只印日誌。"""
    p = store.root / "logs" / "backfill.json"
    try:
        last = json.loads(p.read_text("utf-8")).get("tried")
    except (OSError, ValueError):
        last = None
    try:
        retail_last = json.loads(p.read_text("utf-8")).get("retail_tried")
    except (OSError, ValueError):
        retail_last = None
    retail_short = len(store.rows("retail_daily")) < RETAIL_MIN
    if retail_short and retail_last:              # 上次回補過小台仍不足：期交所多半給不到更早，隔幾天再試
        try:
            retail_short = (today - parse_date(retail_last)).days >= RETAIL_RETRY_DAYS
        except (TypeError, ValueError):
            pass
    short = len(store.rows("fut_flow")) < FLOW_MIN or retail_short or len(store.rows("vix_daily")) < VIX_MIN
    if not short or last == iso(today):
        return []
    try:
        done = backfill(http, store, D, retail=retail_short)
    except Exception as e:  # noqa: BLE001
        done = []
        print(f"[回補] 失敗：{type(e).__name__}", file=sys.stderr)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"tried": iso(today), "done": done,
           "retail_tried": iso(today) if retail_short else retail_last}
    p.write_text(json.dumps(rec, ensure_ascii=False) + "\n", "utf-8")
    for x in done:
        print(f"[回補] {x}", file=sys.stderr)
    return done


# ---------------- 加權指數長期日 K（taiex_long） ----------------
TL_START = (2005, 1)          # R3 歷史條件觸及率要用的起點
MARKER_V = 2                  # 標記檔版本：v2 起 empty 只收來源明確回報無資料的月份
TL_MAX_MONTHS = 24            # 每次執行最多補幾個月（回補分多天完成，避免單次太久）
TL_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"


def _roc_iso(s: str):
    try:
        y, m, d = (int(x) for x in str(s).strip().split("/"))
        return dt.date(y + 1911, m, d).isoformat()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None


def taiex_long_month(http, y: int, m: int, until: dt.date | None = None) -> list:
    """證交所 MI_5MINS_HIST 月檔 → [{date, open, high, low, close}]；該月沒有資料回空串列。
    until＝資料截止日：晚於截止日的列一律不收（避免回溯計算讀到未來資料）。"""
    return _taiex_month(http, y, m, until)[0]


def _taiex_month(http, y: int, m: int, until: dt.date | None = None):
    """回 (列, 壞列數)：壞列＝日期落在請求月份、但欄位不足或數值無效的列。有壞列的月份不能標成已完成。"""
    j = http.json(TL_URL, {"date": f"{y}{m:02d}01", "response": "json"})
    if not isinstance(j, dict):
        raise SourceError("MI_5MINS_HIST 回應不是 JSON 物件")
    stat = j.get("stat")
    if stat != "OK":
        if isinstance(stat, str) and "沒有符合條件" in stat:    # 只有來源明確回報「沒有符合條件」才算空月份
            return [], 0
        raise SourceError(f"MI_5MINS_HIST 狀態異常：{str(stat)[:40]}")        # 缺 stat 或其他狀態：暫時性錯誤，下次重試
    data = j.get("data")
    if not isinstance(data, list) or not data:
        raise SourceError("MI_5MINS_HIST 缺資料欄或為空")                       # stat 正常卻沒資料：不能當成空月份
    out, want, bad, later = [], f"{y}-{m:02d}", 0, 0
    for r in data:
        if not isinstance(r, (list, tuple)) or not r:           # 先檢查列型別，再取值
            continue
        d = _roc_iso(r[0])
        if not d or not d.startswith(want):                     # 交易日必須屬於請求的年月（來源把別月資料回給這個月不能收）
            continue
        if until is not None and d > until.isoformat():         # 晚於資料截止日：不收
            later += 1
            continue
        vals = [num(x) for x in r[1:5]] if len(r) >= 5 else [None]
        if None in vals:
            bad += 1                                            # 當月日期的列但資料不全或無效：保留其他列，月份之後重試
            continue
        o, h, l, c = vals
        out.append({"date": d, "open": o, "high": h, "low": l, "close": c})
    if not out and later and not bad:
        return [], 0                                            # 該月資料全部晚於截止日（月初尚無交易日）：不是錯誤
    if not out:
        raise SourceError(f"MI_5MINS_HIST {want} 沒有屬於該月的有效資料列")   # 整批沒有當月有效列：拋出，不標空月也不標完成
    return out, bad


def ensure_taiex_long(http, store, today: dt.date, sleep=1.0) -> list:
    """補齊 taiex_long：本月一定重抓（盤中欄以月檔為準），更早的月份以「月檔成功處理的紀錄」判定是否補齊，
    不看有沒有任何一天的資料（每日追加會先寫入單日 K 線，不能代表整月已補齊）；最新的先補。
    任何一次連線失敗或回應異常就停手（不重試、不拖長整體執行時間），下次執行再接著補。"""
    import time
    mk = _read_marker(store)
    cur = f"{today.year}-{today.month:02d}"
    months, y, m = [], today.year, today.month
    while (y, m) >= TL_START:
        key = f"{y}-{m:02d}"
        if key == cur or key not in mk["done"] and key not in mk["empty"]:
            months.append((y, m, key))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    done = []
    for y, m, key in months[:TL_MAX_MONTHS + 1]:
        try:
            rows, bad = _taiex_month(http, y, m, today)
        except Exception as e:  # noqa: BLE001
            print(f"[回補] taiex_long {key} 失敗：{type(e).__name__}", file=sys.stderr)
            break
        if rows:
            store.upsert("taiex_long", rows)
            if key != cur and not bad:
                mk["done"].add(key)
            elif bad:
                print(f"[回補] taiex_long {key} 有 {bad} 列當月資料無效，保留有效列、下次重試", file=sys.stderr)
        elif key != cur:
            mk["empty"].add(key)          # 明確回報該月沒有資料（例如尚未開市的年月），不再重試
        done.append(f"{key}:{len(rows)}")
        time.sleep(sleep)
    _write_marker(store, mk)
    if done:
        print("[回補] taiex_long " + " ".join(done), file=sys.stderr)
    return done


def _read_marker(store) -> dict:
    try:
        j = json.loads((store.root / "logs" / "taiex_long.json").read_text("utf-8"))
        if j.get("v") != MARKER_V:       # 舊版標記的 empty 可能是暫時性錯誤誤標的：遷移時清除，讓月份重新驗證
            return {"empty": set(), "done": set(j.get("done", []))}
        return {"empty": set(j.get("empty", [])), "done": set(j.get("done", []))}
    except (OSError, ValueError, AttributeError, TypeError):
        return {"empty": set(), "done": set()}


def _write_marker(store, mk: dict):
    p = store.root / "logs" / "taiex_long.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"v": MARKER_V, "empty": sorted(mk["empty"]), "done": sorted(mk["done"])}, ensure_ascii=False) + "\n", "utf-8")


# ---------------- 衍生值 ----------------
def _px(lots, k):
    lots, k = num(lots), num(k)
    return k * 1000 / lots / TX_POINT if lots and k else None


def _cost(rows):
    """加權平均成本法：淨部位往同方向增加時，以當天外資的買進（淨買）或賣出（淨賣）成交均價併入成本；
    部位減少時成本不變；反手時以當天均價重新起算。起點那天的部位以當天成交均價入帳。"""
    first = rows[0]
    pos = int(num(first["net_oi"]))
    cost = _px(num(first["buy_lots"]) + num(first["sell_lots"]), num(first["buy_k"]) + num(first["sell_k"]))
    if cost is None:
        return None, None
    for r in rows[1:]:
        new = int(num(r["net_oi"]))
        delta = new - pos
        if delta == 0:
            continue
        px = _px(r["buy_lots"], r["buy_k"]) if delta > 0 else _px(r["sell_lots"], r["sell_k"])
        flip = pos == 0 or (new != 0 and (new > 0) != (pos > 0))      # 從零起算或反手：成本要用當天均價重新起算
        if px is None:
            if flip:
                cost = None          # 反手當天缺價：舊方向的成本不能沿用（#23 第 5 項），等下一個有價的加碼日重新起算
            pos = new
            continue
        if cost is None:             # 先前反手缺價：往目前方向加碼的第一個有價日重新起算
            if new != 0 and (new > 0) == (delta > 0):
                cost = px
            pos = new
            continue
        if pos == 0 or (pos > 0) == (delta > 0):
            cost = px if pos == 0 else (abs(pos) * cost + abs(delta) * px) / (abs(pos) + abs(delta))
        elif abs(delta) > abs(pos):
            cost = px
        pos = new
    return pos, cost


def fi_cost(flow_rows: list, d: str, settle) -> dict | None:
    """外資臺股期貨的估計持倉成本與浮動損益。兩個起點（最早一筆、一年前）都算，差距大就降低把握度。"""
    rows = [r for r in flow_rows if r["date"] <= d]
    if len(rows) < COST_MIN_ROWS or not rows or rows[-1]["date"] != d:
        return None
    pos, cost = _cost(rows)
    if cost is None:
        return None
    later = [r for r in rows if r["date"] >= iso(parse_date(d) - dt.timedelta(days=365))]
    _p2, cost2 = _cost(later) if len(later) >= COST_MIN_ROWS else (None, None)
    gap = abs(cost - cost2) / cost * 100 if cost2 else None
    out = {"method": "加權平均成本法：淨部位增加時以外資當天買進或賣出的成交均價入帳，減少時成本不變（只算臺股期貨）",
           "start": rows[0]["date"], "net_oi": pos, "avg_cost": rnd(cost, 0),
           "alt_start": later[0]["date"] if cost2 else None, "alt_cost": rnd(cost2, 0) if cost2 else None,
           "gap_pct": rnd(gap, 2) if gap is not None else None,
           "confidence": None if gap is None else ("高" if gap < 1 else "中" if gap < 3 else "低"),
           "per100_bn": rnd(pos * TX_POINT * 100 / 1e8, 2), "settle": settle, "unreal_bn": None, "distance_pts": None}
    if settle is not None:
        out["unreal_bn"] = rnd((settle - cost) * pos * TX_POINT / 1e8, 2)
        out["distance_pts"] = rnd(cost - settle, 0)    # 成本減結算價：空方部位時，正值＝指數還要漲這麼多點才回到成本
    return out


def vix_rank(vix_rows: list, d: str, rv20=None) -> dict | None:
    """台指 VIX 在最近 250 個交易日的百分位（小於等於當日值的比例），以及對 20 日實際波動的倍數。
    樣本不足 250 日時照樣輸出，window 寫「近 N 日」，報告要照實標示，不能寫成一年百分位。"""
    vals = [(r["date"], float(r["close"])) for r in vix_rows if r["date"] <= d and r.get("close")]
    if not vals or vals[-1][0] != d:
        return None
    win = [v for _d, v in vals[-VIX_WIN:]]
    if len(win) < VIX_MIN_N:
        return None
    cur = win[-1]
    return {"close": cur, "pct": rnd(sum(1 for v in win if v <= cur) / len(win) * 100, 1),
            "window": "近一年" if len(win) >= VIX_WIN else f"近 {len(win)} 個交易日", "since": vals[-len(win)][0],
            "lo": min(win), "hi": max(win), "median": rnd(statistics.median(win), 2), "n": len(win),
            "vs_rv20": rnd(cur / rv20, 2) if rv20 else None}
