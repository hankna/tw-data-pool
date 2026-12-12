"""data 目錄讀寫：digest、series、run_log、保留規則。"""
from __future__ import annotations
import csv
import datetime as dt
import json
import io
import os
import re
import stat
import tempfile
from pathlib import Path
from .optstruct import SERIES_COLS as _OPT_COLS

SERIES = {
    "taiex_long": ["date", "open", "high", "low", "close"],
    "taiex_daily": ["date", "open", "high", "low", "close", "turnover_bn"],
    "inst_daily": ["date", "foreign_bn", "trust_bn", "dealer_bn", "total_bn"],
    "fut_oi": ["date", "foreign_net_oi", "trust_net_oi", "dealer_net_oi"],
    "fut_flow": ["date", "buy_lots", "buy_k", "sell_lots", "sell_k", "net_oi"],
    "retail_daily": ["date", "tx_inst_net", "tx_oi", "tx_retail_pct", "mtx_inst_net", "mtx_oi", "mtx_retail_pct",
                      "tmf_inst_net", "tmf_oi", "tmf_retail_pct"],
    "opt_pc": ["date", "pc_oi_pct", "pc_vol_pct", "put_oi", "call_oi"],
    "vix_daily": ["date", "close", "close_1min_avg"],
    "margin_daily": ["date", "balance_bn", "short_balance"],
    "sector_daily": ["date"] + [f"{k}_{f}" for k in ("fin", "elec", "xfe", "xf", "xe", "tsmc") for f in ("close", "pct")],
    "opt_struct": _OPT_COLS,
    "tw_calendar": ["date"],
    "availability": ["date", "item", "first_ok_at", "src"],
    "tx_night_live": ["date", "contract", "price", "time", "volume", "day_close", "fetched_at"],
    "tx_night_close": ["date", "trading_date", "contract", "day_close", "px", "ref", "first_ok_at"],   # 05:00 夜盤收盤；date＝夜盤開始日（資料日）；day_close 為同契約前一日盤收盤（ref=close）或結算價（換月日，ref=settle）；first_ok_at＝這一組數值（契約、夜盤價、參考價）首次取得的實際時刻，修訂後重設
    "tx_final": ["date", "contract", "settle", "src", "first_ok_at"],          # 月結算日的到期契約最後結算價（#422）
}
RUN_LOG = ["run_at", "trigger", "scheduled_for", "delay_min", "filled", "pending", "missing", "conflict", "seconds", "note"]
KEEP_DAILY, KEEP_RUNLOG, KEEP_AVAIL_DAYS = 5, 300, 60



_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")


def _atomic_write(p: Path, text: str) -> None:
    """同目錄暫存檔寫完、flush 後再 os.replace：寫到一半中斷不會留下半份檔（2026-12-09 月稽核）。
    每次寫入用自己的暫存檔，失敗時清掉；權限沿用原檔，新檔用 0644（和原本 open 覆寫的結果相同）。"""
    fd, name = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(name, stat.S_IMODE(os.stat(p).st_mode) if p.exists() else 0o666 & ~_umask())
        os.replace(name, p)
    except BaseException:
        if os.path.exists(name):
            os.unlink(name)
        raise


def _umask() -> int:
    """目前的 umask（新檔權限照部署設定，和原本 open 建檔一樣）。"""
    m = os.umask(0)
    os.umask(m)
    return m


def _day_dirs(daily: Path, need_digest=False) -> list:
    """daily/ 底下名稱是有效日期、不是符號連結的目錄；need_digest 時只算已寫好 digest.json 的。"""
    out = []
    if not daily.exists():
        return out
    for d in daily.iterdir():
        if d.is_symlink() or not d.is_dir() or not _ISO.fullmatch(d.name):
            continue
        try:
            dt.date.fromisoformat(d.name)
        except ValueError:
            continue
        if need_digest and not (d / "digest.json").is_file():
            continue
        out.append(d.name)
    return sorted(out)


def _csv_text(cols, rows) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()

class Store:
    def __init__(self, root):
        self.root = Path(root)

    # ---- digest ----
    def read_digest(self):
        p = self.root / "latest" / "digest.json"
        try:
            return json.loads(p.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def write_digest(self, digest: dict, data_date: str):
        """寫逐日快照與 latest。補舊日（資料日早於已有的最新逐日快照）只寫逐日，不讓 latest 倒退；
        清理只認 YYYY-MM-DD 的日期目錄，其他目錄不占留存名額、也不刪（2026-12-09 月稽核）。"""
        text = json.dumps(digest, ensure_ascii=False, indent=1, sort_keys=False) + "\n"
        daily = self.root / "daily"
        days = _day_dirs(daily, need_digest=True)          # 只算已寫好 digest 的逐日快照，空目錄不算
        if (daily / data_date).is_symlink():                # 寫入日期本身是連結時不寫，免得寫到 daily 以外
            raise OSError(f"daily/{data_date} 是符號連結，拒絕寫入")
        rels = [f"daily/{data_date}/digest.json"]
        if not days or data_date >= days[-1]:
            rels.append("latest/digest.json")
        for rel in rels:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(p, text)
        full = _day_dirs(daily, need_digest=True)            # 留存名額只算完整快照；空目錄不占名額
        cut = full[-KEEP_DAILY] if len(full) >= KEEP_DAILY else ""
        days = [x for x in _day_dirs(daily) if x < cut]     # 符號連結與無效日期不清，免得刪到 daily 以外的檔
        for old in days:
            d = daily / old
            for f in d.iterdir():
                if f.is_file():
                    f.unlink()
            if not any(d.iterdir()):
                d.rmdir()

    # ---- series ----
    def _path(self, name):
        return self.root / "series" / f"{name}.csv"

    def age_days(self, name) -> float | None:
        """序列檔距今幾天沒有更新；檔案不存在回 None。"""
        try:
            m = self._path(name).stat().st_mtime
        except OSError:
            return None
        return (dt.datetime.now().timestamp() - m) / 86400

    def rows(self, name):
        """讀序列。檔案還沒建立才回空表；其他讀取錯誤（I/O 錯誤、權限、是目錄）一律丟出。
        原本把所有 OSError 都當成空資料：讀檔失敗時 upsert 會以為歷史是空的，
        接著安全替換檔案，整份歷史只剩這次新增的列（2026-12-12 GitHub 品質評估 P1-01）。"""
        try:
            with open(self._path(name), encoding="utf-8", newline="") as f:
                return list(csv.DictReader(f))
        except FileNotFoundError:
            return []
        except NotADirectoryError:   # series/ 這一段路徑還不存在，等同尚未建立
            return []

    def replace_range(self, name, new_rows, lo: str, hi: str):
        """只替換 [lo, hi] 這段日期：區間內改用 new_rows，區間外的歷史原樣保留。
        用於來源會「撤回」日期的序列（交易日曆）：upsert 只覆蓋同日期，撤回的日期會留在本機檔案裡
        （2026-12-12 GitHub 品質評估 P2-05）。"""
        cols = SERIES[name]
        if not lo or not hi or lo > hi:
            raise ValueError(f"replace_range 區間不合法：{lo}～{hi}")
        keep = [r for r in self.rows(name) if not (lo <= r["date"] <= hi)]
        add = [{c: str("" if r.get(c) is None else r.get(c)) for c in cols} for r in new_rows
               if lo <= str(r["date"]) <= hi]
        out = sorted({r["date"]: r for r in keep + add}.values(), key=lambda r: r["date"])
        p = self._path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(p, _csv_text(cols, out))

    def upsert(self, name, new_rows):
        """依 date（availability 依 date+item）覆蓋同鍵、其餘保留；日期遞增排序。"""
        cols = SERIES[name]
        key = (lambda r: (r["date"], r.get("item"))) if name == "availability" else (lambda r: r["date"])
        cur = {key(r): r for r in self.rows(name)}
        for r in new_rows:
            r = {c: ("" if r.get(c) is None else r.get(c)) for c in cols}
            if name == "availability" and key(r) in cur:
                continue                      # 首次取得時間只記第一次
            cur[key(r)] = {c: str(r[c]) for c in cols}
        out = sorted(cur.values(), key=lambda r: (r["date"], r.get("item") or ""))
        if name == "availability":
            cutoff = (dt.date.today() - dt.timedelta(days=KEEP_AVAIL_DAYS)).isoformat()
            out = [r for r in out if r["date"] >= cutoff]
        p = self._path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(p, _csv_text(cols, out))

    # ---- run_log ----
    def log_run(self, row: dict):
        p = self.root / "logs" / "run_log.csv"
        p.parent.mkdir(parents=True, exist_ok=True)
        old = []
        if p.exists():
            with open(p, encoding="utf-8", newline="") as f:
                r = csv.DictReader(f)
                if r.fieldnames == RUN_LOG:
                    old = list(r)
        old.append({c: str(row.get(c, "")) for c in RUN_LOG})
        _atomic_write(p, _csv_text(RUN_LOG, old[-KEEP_RUNLOG:]))
