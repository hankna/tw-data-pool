"""H6 要的兩份正式資料（2026-12-30）：三大法人大台多空分開口數、已確認的調整結算日。

1. series/tx_inst_oi.csv：date,contract,identity,long_oi,short_oi。只收臺股期貨（TX），一天三列（foreign、trust、dealer）。
   來源是期交所 futContractsDateDown，和 fut_inst 同一份資料。只補 series/fut_oi.csv 已經有的日子，而且多方減空方
   要和該檔的淨額相同才寫。期交所在 15:00 公布前，當天的未平倉欄會先放 0（2026-12-30 14:16 實測），全部是 0 也不收。
   淨額事後修訂時，舊列會對不上，下一輪自動重抓。
2. series/tx_settle.csv：date,contract,scheduled,settle。期交所「最後結算價」頁列出的月契約實際結算日，scheduled 是第三個星期三。
   series/tx_settle_adjusted.csv 是其中 date 和 scheduled 不同的列；檔案在、沒有列，代表查過而且沒有調整。

每輪重新驗證最近兩筆口數及結算日，各最多一次請求。失敗保留快取；正式 H6 須核對本輪驗證紀錄。

口數的備援（2027-01-01）：期交所官網回 HTTP 錯誤碼（2027-01-01 06:32 起連續 403）時，改向 FinMind 取同一份多空口數，
多一次請求。核對條件相同，另外已存的期交所口數和 FinMind 不同時，那一天不算核對過，也不改寫。逾時不改抓，免得拖慢
盤前那輪。實際來源記在收據的 legs_source，改抓的原因記在 notes。
結算日同樣處理：改向 FinMind 取最後結算價，和已存的期交所紀錄重疊至少 6 個月、日期與價格全部相同才採用，
來源記在 settle_source。"""
from __future__ import annotations
import copy
import csv
import datetime as dt
import html
import hashlib
import io
import json
import re
import sys
from .http import HttpStatus
from .store import _atomic_write, _csv_text
from .txo import _nth_weekday
from .util import SourceError, iso, parse_date

LEGS, LEG_COLS = "tx_inst_oi", ["date", "contract", "identity", "long_oi", "short_oi"]
SETTLE, SETTLE_COLS = "tx_settle", ["date", "contract", "scheduled", "settle"]
ADJUSTED = "tx_settle_adjusted"
LEGS_URL = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
SETTLE_URL = "https://www.taifex.com.tw/cht/5/futIndxFSP"
WHO = {"外資及陸資": "foreign", "投信": "trust", "自營商": "dealer"}
FM_LEGS = "TaiwanFuturesInstitutionalInvestors"
FM_SETTLE, FM_OVERLAP = "TaiwanFuturesFinalSettlementPrice", 6
FM_WHO = {"外資": "foreign", "投信": "trust", "自營商": "dealer"}
TIMEOUT = 10              # 秒。每輪都要重核，來源慢的時候寧可這一輪不核，也不能拖住整份資料（盤前 08:12 那輪只有三分鐘餘裕）
BACK = 40                 # 往回檢查的交易日數
MAX_DELAY = 20            # 結算日順延超過這麼多天就當成解析錯誤


def _write(store, name, cols, rows):
    p = store._path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = _csv_text(cols, rows)
    if not p.exists() or p.read_text("utf-8") != text:
        _atomic_write(p, text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha_file(store, name):
    p=store._path(name)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None


def _integer(s, signed=False):
    s = str(s).strip()
    pattern = (r"[+-]?" if signed else "") + r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)"
    if not re.fullmatch(pattern, s):
        raise SourceError(f"口數格式錯誤：{s[:20]!r}")
    return int(s.replace(",", ""))


def _day(s):
    s = str(s).strip().replace("/", "-")
    d = dt.date.fromisoformat(s)
    if d.isoformat() != s:
        raise ValueError("日期格式錯誤")
    return s


def _lots(s):
    return _integer(s)


def parse_legs(text: str) -> dict:
    """拒絕同日同身份的短列、無效列及重複列；逐日驗證。"""
    out, bad = {}, set()
    for r in csv.reader(io.StringIO(text)):
        if len(r) < 2 or r[1].strip() != "臺股期貨":
            continue
        try:
            d = _day(r[0])
        except ValueError:
            continue
        who = WHO.get(r[2].strip()) if len(r) > 2 else None
        try:
            if who is None or len(r) < 14:
                raise SourceError("欄位缺漏")
            pair = _lots(r[9]), _lots(r[11])
            if pair[0] - pair[1] != _integer(r[13], signed=True) or who in out.get(d, {}):
                raise SourceError("淨額不符或重複")
            out.setdefault(d, {})[who] = pair
        except (SourceError, ValueError):
            bad.add(d)
    return {d: v for d, v in out.items() if d not in bad and len(v) == 3 and any(map(any, v.values()))}


def parse_fm_legs(rows) -> dict:
    """FinMind 的 TX 多空口數。身份不明、重複、缺漏、非整數或負數的那一天整天不收，和 parse_legs 相同。"""
    out, bad = {}, set()
    for r in rows:
        d = None
        try:
            d = _day(r["date"])
            who = FM_WHO.get(r["institutional_investors"])
            pair = r["long_open_interest_balance_volume"], r["short_open_interest_balance_volume"]
            if r["futures_id"] != "TX" or who is None or who in out.get(d, {}) or any(type(x) is not int or x < 0 for x in pair):
                raise SourceError("列不合格")
            out.setdefault(d, {})[who] = pair
        except (KeyError, TypeError, ValueError, SourceError):
            if d is None:
                raise SourceError("FinMind 多空口數日期錯誤") from None
            bad.add(d)
    return {d: v for d, v in out.items() if d not in bad and len(v) == 3 and any(map(any, v.values()))}


def ensure_legs(http, store, D: dt.date, status=None) -> str | None:
    """期交所至多一次請求，被拒時再向 FinMind 取一次：補最近 40 筆，並重新確認最近兩筆，攔截同淨額的多空修訂。"""
    status = {} if status is None else status
    wanted, invalid = {}, set()
    net_sha = _sha_file(store, "fut_oi")
    for r in store.rows("fut_oi"):
        try:
            d = _day(r["date"])
            if d > iso(D):
                continue
            vals = {w: _integer(r[f"{w}_net_oi"], signed=True) for w in WHO.values()}
            if d in wanted and wanted[d] != vals:
                invalid.add(d)
            wanted[d] = vals
        except (KeyError, ValueError, SourceError):
            if r.get("date") and r["date"] <= iso(D):
                invalid.add(r["date"])
    recent = sorted(set(wanted) | invalid)[-BACK:]
    want = {d: wanted[d] for d in recent if d in wanted and d not in invalid}
    old, have = store.rows(LEGS), {}
    for r in old:
        have.setdefault(r["date"], []).append(r)

    def good(d):
        x = have.get(d, [])
        try:
            pairs = {r["identity"]: (_lots(r["long_oi"]), _lots(r["short_oi"])) for r in x if r["contract"] == "TX"}
            return len(x) == len(pairs) == 3 and any(map(any, pairs.values())) and {w: a-b for w, (a,b) in pairs.items()} == want[d]
        except (KeyError, TypeError, ValueError, SourceError):
            return False
    # 最近二個來源日每輪重新驗證，即使淨額未變也不能沿用舊的 gross lots。
    refresh = set(recent[-2:])
    lack = [d for d in want if d in refresh or not good(d)]
    fill = []
    if lack:
        try:
            raw = http.bytes(LEGS_URL, post={"queryStartDate": lack[0].replace("-", "/"), "queryEndDate": lack[-1].replace("-", "/"), "commodityId": ""})
            got, source = parse_legs(raw.decode("big5", "strict")), "TAIFEX:futContractsDateDown"
        except HttpStatus as first:
            try:
                rows = http.finmind(FM_LEGS, "TX", lack[0], lack[-1])
                raw = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
                got, source = parse_fm_legs(rows), f"FinMind:{FM_LEGS}"
            except Exception as e:  # noqa: BLE001
                raise SourceError(f"{first}；FinMind 也失敗（{type(e).__name__}）") from None
            # 期交所的舊列和 FinMind 不同，分不出誰對：那一天不算核對過，舊列留著
            kept = {d: {r["identity"]: (_lots(r["long_oi"]), _lots(r["short_oi"])) for r in have[d]} for d in lack if good(d)}
            got = {d: v for d, v in got.items() if kept.get(d, v) == v}
            status.setdefault("notes", []).append(f"{LEGS} 改用 FinMind：{first}")
        status["legs_raw_sha256"], status["legs_source"] = hashlib.sha256(raw).hexdigest(), source
        fill = [d for d in lack if d in got and {w: a-b for w, (a,b) in got[d].items()} == want[d]]
        if net_sha != _sha_file(store, "fut_oi"):      # 抓取期間淨額被改過，就不能拿舊淨額當依據寫檔
            raise SourceError("抓取期間 fut_oi 變動")
        if fill:
            rows = [r for r in old if r["date"] not in fill]
            rows += [dict(zip(LEG_COLS, (d, "TX", w, *got[d][w]))) for d in fill for w in WHO.values()]
            order = {w: i for i,w in enumerate(WHO.values())}
            status["legs_expected_sha256"] = _write(store, LEGS, LEG_COLS, sorted(rows, key=lambda r: (r["date"], order.get(r.get("identity"), 99))))
    # Only these fresh dates can authorize consumer H6; retained old rows are never proof of freshness.
    status["fut_expected_sha256"] = net_sha
    if net_sha != _sha_file(store,"fut_oi"):
        raise SourceError("核對中 fut_oi 變動")
    status["legs_verified_dates"] = sorted(fill)
    rest = sorted(set(lack)-set(fill) | (set(recent)&invalid) | ({iso(D)}-set(want)))
    return f"{LEGS} 缺 {'、'.join(rest[-3:])}（來源無效、尚未公布或和 fut_oi 淨額不符）" if rest else None


def scheduled(contract: str) -> dt.date:
    return _nth_weekday(int(contract[:4]), int(contract[4:6]), 2, 3)


def parse_settle(text: str) -> dict:
    """月契約資料有無效列或衝突即整份拒收，不吞掉另一筆錯誤。"""
    out = {}
    for block in re.split(r"(?i)<tr\b", text)[1:]:
        c = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in re.findall(r"(?is)<td\b[^>]*>(.*?)</td>", block)]
        if len(c) < 2 or not re.fullmatch(r"[0-9]{6}", c[1]):
            continue
        if len(c) < 3 or not re.fullmatch(r"[0-9]{4}/[0-9]{2}/[0-9]{2}", c[0]):
            raise SourceError(f"{c[1]} 結算資料缺漏")
        day, price = parse_date(_day(c[0])), c[2].strip()
        if not re.fullmatch(r"(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", price):
            raise SourceError(f"{c[1]} 結算價不合理")
        price = price.replace(",", "")
        if not any(ch in "123456789" for ch in price):
            raise SourceError(f"{c[1]} 結算價不合理")
        if not 0 <= (day - scheduled(c[1])).days <= MAX_DELAY:
            raise SourceError(f"{c[1]} 的結算日 {c[0]} 不合理")
        if out.setdefault(c[1], (day, price)) != (day, price):
            raise SourceError(f"{c[1]} 有兩個結算日或結算價")
    return out


def parse_fm_settle(rows, old: dict) -> dict:
    """FinMind 的 TX 月契約最後結算價。無效列、衝突、或和已存的期交所紀錄有任何一筆不同，整份拒收。"""
    out = {}
    for r in rows:
        c = str(r["contract_month"]).strip()
        if r["futures_id"] != "TX":
            raise SourceError("FinMind 結算資料混入其他商品")
        if not re.fullmatch(r"[0-9]{6}", c):
            continue
        day, x = parse_date(_day(r["date"])), r["settlement_price"]
        if type(x) not in (int, float) or not 0 < x < 10**7 or not 0 <= (day - scheduled(c)).days <= MAX_DELAY:
            raise SourceError(f"FinMind {c} 的結算日或結算價不合理")
        if out.setdefault(c, (day, x)) != (day, x):
            raise SourceError(f"FinMind {c} 有兩個結算日或結算價")
    both = set(out) & set(old)
    if len(both) < FM_OVERLAP or any((old[c]["date"], float(old[c]["settle"])) != (iso(out[c][0]), float(out[c][1])) for c in both):
        raise SourceError("FinMind 結算資料和期交所紀錄不同或重疊不足")
    return {c: (day, str(int(x)) if x == int(x) else str(x)) for c, (day, x) in out.items()}


def ensure_settle(http, store, D: dt.date, status=None) -> str | None:
    """每次核對最近已到期月份及前月；缺月、調整或修訂不能由舊值掩蓋。"""
    status = {} if status is None else status
    month = D.replace(day=1) if D >= scheduled(f"{D:%Y%m}") else (D.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    need = f"{month:%Y%m}"
    previous = f"{month-dt.timedelta(days=1):%Y%m}"
    old = {r["contract"]: r for r in store.rows(SETTLE)}
    try:
        raw = http.bytes(SETTLE_URL, post={"commodityIds": "1", "start_year": str(month.year-1), "start_month": "01",
                                           "end_year": str(month.year), "end_month": f"{month.month:02d}", "button": "送出查詢"})
        parsed, source = parse_settle(raw.decode("utf-8","strict")), "TAIFEX:futIndxFSP"
    except HttpStatus as first:
        try:
            rows = http.finmind(FM_SETTLE, "TX", f"{month.year-1}-01-01", iso(D))
            raw = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
            parsed, source = parse_fm_settle(rows, old), f"FinMind:{FM_SETTLE}"
        except Exception as e:  # noqa: BLE001
            why = f"：{e}" if type(e) is SourceError else ""
            raise SourceError(f"{first}；FinMind 也失敗（{type(e).__name__}{why}）") from None
        status.setdefault("notes", []).append(f"{SETTLE} 改用 FinMind：{first}")
    status["settle_raw_sha256"], status["settle_source"] = hashlib.sha256(raw).hexdigest(), source
    verified = {c: (day, price) for c,(day,price) in parsed.items() if day <= D}
    for c,(day,price) in verified.items():
        old[c] = dict(zip(SETTLE_COLS,(iso(day),c,iso(scheduled(c)),price)))
    if old:
        rows = [old[c] for c in sorted(old)]
        status["settle_expected_sha256"] = _write(store, SETTLE, SETTLE_COLS, rows)
        status["adjusted_expected_sha256"] = _write(store, ADJUSTED, SETTLE_COLS, [r for r in rows if r["date"] != r["scheduled"]])
    status["settle_verified_contracts"] = sorted(verified)
    missing = sorted({need,previous}-set(verified))
    return f"{SETTLE} 尚無 {'、'.join(missing)} 的實際結算日" if missing else None


def _receipt(p, status):
    _atomic_write(p, json.dumps(status, ensure_ascii=False, sort_keys=True) + "\n")


def ensure(http, store, D: dt.date) -> list:
    out = []
    status = {"schema":"h6-source/1","through":iso(D),"legs_verified_dates":[],"settle_verified_contracts":[]}
    p = store.root / "logs" / "tx_legs.json"
    try:                                  # 第一步就換成未查證的收據，之後任何例外都不會留下上一輪的
        p.parent.mkdir(parents=True, exist_ok=True)
        _receipt(p, dict(status, problems=["本輪核對未完成"]))
    except Exception:
        p.unlink(missing_ok=True)
        raise
    http = copy.copy(http)                # 只影響這兩個請求：短逾時、不重試，其他項目照原設定
    http.timeout, http.retries = TIMEOUT, 0
    for name, fn in ((LEGS, ensure_legs), (SETTLE, ensure_settle)):
        try:
            said = fn(http, store, D, status)
        except Exception as e:  # noqa: BLE001
            status["legs_verified_dates" if name == LEGS else "settle_verified_contracts"] = []
            said = f"{name} 未更新：{type(e).__name__}：{str(e)[:80]}"
        if said:
            out.append(said)
            print(f"[H6 資料] {said}", file=sys.stderr)
    status["checked_at"] = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).isoformat()
    bound = (LEGS, SETTLE, ADJUSTED, "fut_oi")
    status["files"] = {n+".csv": _sha_file(store, n) for n in bound}
    for key, names in (("legs_verified_dates", {"legs_expected_sha256":LEGS,"fut_expected_sha256":"fut_oi"}),
                       ("settle_verified_contracts",{"settle_expected_sha256":SETTLE,"adjusted_expected_sha256":ADJUSTED})):
        if status[key] and any(status.get(k) != status["files"][n+".csv"] for k,n in names.items()):
            status[key] = []
            out.append(f"{key} 核對期間輸出檔變動")
    if status["files"] != {n+".csv": _sha_file(store, n) for n in bound}:
        status["legs_verified_dates"], status["settle_verified_contracts"] = [], []
        out.append("核對期間檔案變動")
    status["problems"] = out
    _receipt(p, status)
    return out
