"""加權指數成分股權重（idx_weights）：期交所公布的單一表（全部成分股）＋證交所 OpenAPI 的產業別。

每週更新一次，整份取代 series/idx_weights.csv（只留最新一版，不累積；歷史版本由 data 分支的 git 歷史保存）。
欄位：date（期交所資料日）、code、name、weight_pct、industry（證交所產業別代碼，查不到留空）。
金融保險＝產業別 17；電子工業＝24～31（半導體、電腦週邊、光電、通信網路、電子零組件、電子通路、資訊服務、其他電子）。
取不到時不影響其他項目：計算包改用恆等式估算貢獻，並標明精度較低（規格第 4 節）。
"""
from __future__ import annotations
import csv
import os
import tempfile
from pathlib import Path
import datetime as dt
import json
import math
import re
import sys
from decimal import Decimal
from .util import SourceError, num

URL = "https://www.taifex.com.tw/cht/9/futuresQADetail"
IND_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
COLS = ["date", "code", "name", "weight_pct", "industry"]
FIN, ELEC = {"17"}, {str(i) for i in range(24, 32)}
REFRESH_DAYS = 7
MIN_ROWS, SUM_RANGE = 800, (95.0, 100.5)     # 全部成分股約 1,000 檔、權重合計應接近 100%


def _cells(row_html: str) -> list:
    return [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.S)]


def parse(html: str):
    """回傳 (資料日 ISO, [{code, name, weight_pct}])。一列八格＝左右兩檔（名次、代號、名稱、權重）。"""
    m = re.search(r"資料日期[：:]\s*(\d{4})/(\d{2})/(\d{2})", html)
    if not m:
        raise SourceError("期交所權重頁找不到資料日期")
    out = {}
    for r in re.findall(r"<tr[^>]*>.*?</tr>", html, re.S):
        c = _cells(r)
        if len(c) != 8:
            continue
        for rank, code, name, w in (c[0:4], c[4:8]):
            if not (rank.replace(",", "").isdigit() and re.fullmatch(r"[0-9A-Z]{4,6}", code)):
                continue                                      # 表頭、說明列等非成分股列
            # 成分股列的原始權重在去重、略過之前先驗證：缺值、非有限值、負值或重複代號都拒絕整份快照，
            # 避免壞列被後面的合法列蓋掉、或被靜默略過後仍通過檔數與合計檢查
            wv = num(w.rstrip("%"))
            if wv is None or not math.isfinite(wv) or wv < 0:
                raise SourceError(f"期交所權重表有無效權重：{code}")
            if code in out:
                raise SourceError(f"期交所權重表代號重複：{code}")
            out[code] = {"code": code, "name": name, "weight_pct": wv}
    try:
        d = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))      # 字面合格不等於日期有效（例：2026/11/31）
    except ValueError:
        raise SourceError(f"期交所權重頁資料日期無效：{m.group(0)}") from None
    return d.isoformat(), sorted(out.values(), key=lambda x: -x["weight_pct"])


def _dsum(rows) -> Decimal:
    """權重以十進位加總（浮點逐項加總會讓剛好落在門檻的合法資料誤差到門檻外）。"""
    return sum((Decimal(repr(r["weight_pct"])) for r in rows), Decimal(0))


def industries(http) -> dict:
    j = http.json(IND_URL)
    return {str(r["公司代號"]).strip(): str(r["產業別"]).strip() for r in j if r.get("公司代號") and r.get("產業別")}


def fetch(http, check_total=True):
    raw = http.bytes(URL).decode("utf-8", "ignore")
    d, rows = parse(raw)
    for r in rows:                              # 逐檔驗證權重為有限且非負，任一檔異常就拒絕整份快照
        w = r["weight_pct"]
        if not isinstance(w, (int, float)) or isinstance(w, bool) or w != w or w in (float("inf"), float("-inf")) or w < 0:
            raise SourceError(f"期交所權重表有無效權重：{r.get('code')}")
    total = _dsum(rows)
    if check_total and (len(rows) < MIN_ROWS or not Decimal(str(SUM_RANGE[0])) <= total <= Decimal(str(SUM_RANGE[1]))):
        raise SourceError(f"期交所權重表異常（{len(rows)} 檔、合計 {total:.2f}%）")
    try:
        ind = industries(http)
    except Exception as e:  # noqa: BLE001
        print(f"[權重] 產業別取不到：{type(e).__name__}", file=sys.stderr)
        ind = {}
    for r in rows:
        r["industry"] = ind.get(r["code"], "")
    return d, rows


def summary(rows: list) -> dict:
    """金融、電子與前十大的權重合計（%）；產業別缺漏的檔數一併回報。"""
    s = lambda f: round(sum(r["weight_pct"] for r in rows if f(r)), 4)
    # 產業別 API 失敗時整份 industry 是空的，金融、電子權重會算成 0；缺產業別的權重超過 5% 就不給這兩個數（Codex 稽核 2026-12-09）
    gap = sum(r["weight_pct"] for r in rows if not r["industry"])
    ok = gap <= 5
    return {"fin_pct": s(lambda r: r["industry"] in FIN) if ok else None, "elec_pct": s(lambda r: r["industry"] in ELEC) if ok else None,
            "top10_pct": round(sum(r["weight_pct"] for r in rows[:10]), 4),
            "no_industry": sum(1 for r in rows if not r["industry"]), "n": len(rows)}


def read(store) -> list:
    return store.rows("idx_weights")


def _write_marker(path: Path, today: dt.date):
    """原子寫入每日嘗試標記（同目錄暫存檔再替換），並行或中斷時讀者不會看到半截內容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"tried": today.isoformat()}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def ensure(http, store, today: dt.date) -> list:
    """資料超過 REFRESH_DAYS 天、且今天還沒試過才重抓；失敗只印日誌。回傳做了什麼。

    「讀標記與既有檔 → 判斷 → 抓取 → 替換 → 寫標記」整段在同一把跨行程檔案鎖內，
    並行執行時後到者等前一個做完，再讀到最新標記而跳過，不會重複抓取、也不會互相覆蓋標記。
    """
    with _lock(store):
        return _ensure_locked(http, store, today)


def _ensure_locked(http, store, today: dt.date) -> list:
    marker = store.root / "logs" / "idx_weights.json"
    try:
        mk = json.loads(marker.read_text("utf-8"))
        tried = mk.get("tried") if isinstance(mk, dict) else None     # null、陣列等合法 JSON：視為沒有更新標記
    except (OSError, ValueError):
        tried = None
    cur = read(store)
    cur_date = None
    try:
        # 檢查每一列的日期（不只首列）：任何一列缺欄、空值或無效日期，整份視同過期，重抓整份取代
        ds = [dt.date.fromisoformat(r["date"]) for r in cur]
        age = (today - ds[0]).days if ds else 10 ** 6
        if len(set(ds)) > 1 or age < 0:         # 日期不一致，或存檔日期晚於執行日（未來日期）：視為過期
            age = 10 ** 6
        elif ds:
            cur_date = ds[0]                    # 既有檔案日期一致、有效且未晚於執行日：來源不得回更舊的快照
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        age = 10 ** 6
    if age <= REFRESH_DAYS or tried == today.isoformat():
        return []
    done = []
    try:
        d, rows = fetch(http)
        if dt.date.fromisoformat(d) > today:       # 來源回傳未來日期：不取代既有 CSV
            raise ValueError(f"來源資料日 {d} 晚於執行日 {today.isoformat()}")
        if cur_date is not None and dt.date.fromisoformat(d) < cur_date:   # 不以更舊的快照覆蓋較新的
            raise ValueError(f"來源資料日 {d} 早於既有 {cur_date.isoformat()}")
        _replace_unlocked(store, d, rows, today)
        done = [f"idx_weights {d}：{len(rows)} 檔"]
        print("[權重] " + done[0], file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[權重] 失敗：{type(e).__name__}：{str(e)[:80]}", file=sys.stderr)
    _write_marker(marker, today)
    return done


def _lock(store):
    """跨行程檔案鎖（並行更新時，把重新讀取、日期比較與原子替換串成同一段臨界區）。"""
    import contextlib
    try:
        import fcntl
    except ImportError:                          # 沒有 fcntl 的平台（本專案只在 Linux 執行）：略過鎖
        return contextlib.nullcontext()
    p = store.root / "logs" / "idx_weights.lock"
    p.parent.mkdir(parents=True, exist_ok=True)

    @contextlib.contextmanager
    def cm():
        with open(p, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    return cm()


def _replace_unlocked(store, d: str, rows: list, today: dt.date | None = None):
    """呼叫端須已持鎖：重新讀取既有檔案，來源日期早於既有最新有效日期就拒絕，否則原子替換。"""
    try:
        ds = {dt.date.fromisoformat(r["date"]) for r in read(store)}
    except (ValueError, KeyError, TypeError, AttributeError):
        ds = set()
    # 只有既有檔是一致、有效、未晚於執行日的快照時才擋更舊的來源；
    # 日期不一致、無效或在未來的檔案屬於壞檔，與 ensure 的判斷一致，允許整份取代
    if len(ds) == 1:
        cur = next(iter(ds))
        if (today is None or cur <= today) and dt.date.fromisoformat(d) < cur:
            raise ValueError(f"來源資料日 {d} 早於既有 {cur.isoformat()}")
    write(store, d, rows)


def replace_if_newer(store, d: str, rows: list, today: dt.date | None = None):
    """持鎖重新讀取既有檔案：來源日期早於既有有效日期就拒絕，否則原子替換。"""
    with _lock(store):
        _replace_unlocked(store, d, rows, today)


def write(store, d: str, rows: list):
    p = store.root / "series" / "idx_weights.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    # 每次寫入在同目錄建立獨立暫存檔（並行更新不共用路徑），寫完再原子替換；只清理這次自己建立的檔案
    fd, name = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=p.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n")
            w.writeheader()
            w.writerows({"date": d, **r} for r in rows)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            tmp.unlink()
