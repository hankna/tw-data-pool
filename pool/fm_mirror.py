"""FinMind 鏡像：用 Sponsor 權杖抓判決層與波段研究要的 FinMind 原始資料，放在 data 分支 series/ 給雲端排程讀。

為什麼（2026-12-11）：tw-index-forecast 的判決程式在雲端排程裡跑，那裡沒有 FinMind 權杖，只能匿名抓，
匿名每小時額度一用完，朝邸錄當天就沒有判決。資料池的 GitHub Actions 已經有 Sponsor 權杖（secrets.FINMIND_TOKEN），
所以改由資料池代抓，判決先讀這裡的鏡像，讀不到才自己連 FinMind。

規則：
- 只用權杖抓，不走匿名：沒有權杖、權杖已判定失效，或任何一次回應是 401／403／非 200，這一輪就停，舊鏡像不動。
  （http.finmind 在金鑰被拒時會改免金鑰重試，所以這裡不用它，直接帶 Authorization 標頭呼叫 http.json。）
- 欄位照 FinMind 原樣，只留判決用得到的欄；只留一般交易時段（position）、不含價差委託（契約代碼含 /）。
- 第一次回補 DEPTH 天（分 182 天一段）；之後每輪從最後一天往前 REFETCH_DAYS 天重抓，蓋掉那段，補上新的一天。
- 狀態寫 logs/fm_mirror.json，只記日期、筆數與狀態碼，不記上游訊息文字（可能回顯金鑰）。
"""
from __future__ import annotations
import datetime as dt
import json
import time

from .store import _atomic_write, _csv_text

FINMIND = "https://api.finmindtrade.com/api/v4/data"
SEG_DAYS = 182          # 每次請求的日曆天數（和判決程式的分段一致）
REFETCH_DAYS = 10       # 增量更新時往回重抓的天數（盤後修正、晚到的法人資料）
KEEP_EXTRA = 60         # 超過回補深度再多留的天數，之後才修剪

# 名稱: (FinMind 資料集, data_id, 欄位, 回補日曆天數)
MIRRORS = {
    "fm_mtx_inst": ("TaiwanFuturesInstitutionalInvestors", "MTX",
                    ["date", "futures_id", "institutional_investors",
                     "long_open_interest_balance_volume", "short_open_interest_balance_volume"], 800),
    "fm_mtx_daily": ("TaiwanFuturesDaily", "MTX",
                     ["date", "futures_id", "contract_date", "trading_session", "open_interest"], 800),
    "fm_tx_daily": ("TaiwanFuturesDaily", "TX",
                    ["date", "futures_id", "contract_date", "trading_session", "open", "close"], 1360),
    # 2026-12-18 Hank 核准：波段目標圖卡的研究要長期的融資餘額與選擇權法人部位，雲端排程沒有權杖抓不到，改由資料池代抓。
    # 欄位照 FinMind 原樣全留（None＝全部欄位）。融資回補約 20 年、選擇權法人約 13 年。
    "fm_margin_total": ("TaiwanStockTotalMarginPurchaseShortSale", None, None, 7400),
    "fm_txo_inst": ("TaiwanOptionInstitutionalInvestors", "TXO", None, 4800),
    # 2027-01-01：期交所拒絕連線時想用它備援 large_traders，先抓近 60 天和期交所核對口徑，相同才註冊成來源。
    # 放最後一組：抓取失敗會停掉後面的組別。
    "fm_large_tx": ("TaiwanFuturesOpenInterestLargeTraders", "TX", None, 60),
}


# 一次性歷史檔（2026-12-31 Hank 指示做右側交易研究階段三）：固定區間、只在檔案不存在時抓一次，之後不再重抓、不修剪，
# 所以 data 分支不會每天多一份大檔。補的是 fm_tx_daily 回補深度（約 1360 天）以前的台指期日資料，
# 兩檔的日期區間不重疊；研究端自己把兩檔接起來。名稱: (資料集, data_id, 欄位, 起日, 迄日)
ARCHIVES = {
    "fm_tx_daily_hist": ("TaiwanFuturesDaily", "TX",
                         ["date", "futures_id", "contract_date", "trading_session", "open", "close"],
                         "2005-01-01", "2023-03-21"),
}


class MirrorStop(Exception):
    """這一輪不再抓（沒權杖、權杖被拒、回應不是 200）。只帶狀態碼，不帶上游訊息。"""


def _keep(name: str, r: dict) -> bool:
    if not isinstance(r, dict) or not r.get("date"):
        return False
    if name in ARCHIVES:
        if r.get("trading_session") != "position" or "/" in str(r.get("contract_date", "")):
            return False
        return r.get("futures_id") == ARCHIVES[name][1]
    if name in ("fm_vix", "fm_margin_total"):
        return True
    if name == "fm_txo_inst":
        return r.get("option_id") == "TXO"
    if name == "fm_large_tx":
        return str(r.get("futures_id")).strip() in ("TX", "TXF")
    if name == "fm_mtx_inst":
        return r.get("futures_id") == "MTX"
    if r.get("trading_session") != "position" or "/" in str(r.get("contract_date", "")):
        return False
    return r.get("futures_id") == MIRRORS[name][1]


def _get(http, dataset: str, data_id: str, start: str, end: str) -> list:
    tok = getattr(http, "token", None)
    if not tok or getattr(http, "token_state", "none") != "valid":
        raise MirrorStop("no-token")
    p = {"dataset": dataset, "start_date": start, "end_date": end}
    if data_id:
        p["data_id"] = data_id
    try:
        j = http.json(FINMIND, p, headers={"Authorization": f"Bearer {tok}"})
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        raise MirrorStop(f"http-{int(code)}" if isinstance(code, int) else type(e).__name__) from None
    st = j.get("status") if isinstance(j, dict) else None
    if st != 200:
        raise MirrorStop(f"status-{st}" if isinstance(st, int) and not isinstance(st, bool) else "status-?")
    return j.get("data") or []


def _fetch(http, name: str, start: dt.date, end: dt.date, sleep: float) -> list:
    dataset, data_id, cols = (MIRRORS[name] if name in MIRRORS else ARCHIVES[name])[:3]
    out, cur, first = [], start, True
    while cur <= end:
        nxt = min(end, cur + dt.timedelta(days=SEG_DAYS))
        if not first and sleep:
            time.sleep(sleep)
        first = False
        for r in _get(http, dataset, data_id, cur.isoformat(), nxt.isoformat()):
            if _keep(name, r):
                keys = cols or [k for k in r if isinstance(k, str)]
                out.append({c: ("" if r.get(c) is None else str(r.get(c))) for c in keys})
        cur = nxt + dt.timedelta(days=1)
    return out


def _sort_key(r: dict) -> tuple:
    return tuple(r.get(k, "") for k in ("date", "contract_date", "institutional_investors", "name", "call_put"))


def ensure(http, store, D: dt.date, sleep: float = 1.0) -> dict:
    """更新各組鏡像到資料日 D。回傳並寫入 logs/fm_mirror.json 的狀態。任何一組失敗都不影響其他項目與既有檔案。"""
    status = {"at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds"),
              "D": D.isoformat(), "series": {}}
    stop = None
    for name, (_, _, cols, depth) in MIRRORS.items():
        rows = store.rows(name)
        last = max((r["date"] for r in rows if r.get("date")), default="")
        floor = D - dt.timedelta(days=depth)
        full = not last or last < floor.isoformat()                   # 沒有或太舊：整段回補
        start = floor if full else max(floor, dt.date.fromisoformat(last) - dt.timedelta(days=REFETCH_DAYS))
        info = {}
        if stop is None:
            try:
                new = _fetch(http, name, start, D, sleep)
                if new:
                    s = start.isoformat()
                    rows = ([] if full else [r for r in rows if r["date"] < s]) + new
                    cut = (floor - dt.timedelta(days=KEEP_EXTRA)).isoformat()
                    rows = sorted((r for r in rows if r["date"] >= cut), key=_sort_key)
                    wcols = cols or ["date"] + sorted({k for r in rows for k in r if k != "date"})
                    store._path(name).parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write(store._path(name), _csv_text(wcols, rows))
                info["fetched"] = len(new)
            except MirrorStop as e:
                stop = str(e)
                info["error"] = stop
        else:
            info["error"] = "skipped:" + stop
        dates = sorted({r["date"] for r in rows if r.get("date")})
        info.update({"first": dates[0] if dates else None, "last": dates[-1] if dates else None, "rows": len(rows)})
        status["series"][name] = info
    for name, (_, _, cols, a, b) in ARCHIVES.items():
        rows = store.rows(name)
        info = {}
        if rows:
            info["kept"] = True                                         # 已有就不再抓（一次性、不重抓）
        elif stop is not None:
            info["error"] = "skipped:" + stop
        else:
            try:
                new = _fetch(http, name, dt.date.fromisoformat(a), dt.date.fromisoformat(b), sleep)
                if new:
                    rows = sorted(new, key=_sort_key)
                    store._path(name).parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write(store._path(name), _csv_text(cols, rows))
                info["fetched"] = len(new)
            except MirrorStop as e:                                     # 沒抓完整段就什麼都不寫，下一輪再試
                stop = str(e)
                info["error"] = stop
        dates = sorted({r["date"] for r in rows if r.get("date")})
        info.update({"first": dates[0] if dates else None, "last": dates[-1] if dates else None, "rows": len(rows)})
        status["series"][name] = info
    p = store.root / "logs" / "fm_mirror.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(p, json.dumps(status, ensure_ascii=False, indent=1) + "\n")
    return status
