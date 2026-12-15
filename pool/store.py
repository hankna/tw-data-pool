"""data 目錄讀寫：digest、series、run_log、保留規則。"""
from __future__ import annotations
import csv
import datetime as dt
import hashlib
import json
import math
import io
import os
import re
import stat
import tempfile
from decimal import Decimal, localcontext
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
    # 逐項可用時間（#23 第 1 項，2026-12-15 DP-1）：只增不改的版本列。同一資料日、同一項目的值變了就新增一列 rev，
    # 不覆蓋舊列。seen_at＝本池第一次成功取得這一版值的實際時鐘時間（抓取完成當下）；pub_at＝來源自己標的時間，
    # 有才填、只供參考；value_sha256＝值的正規化雜湊；backfill＝用 --date 補跑取得（證據級別 L1）。
    # first_ok_at 是相容欄：建置前的舊列只有它（L1，沒有真實取得時間）；新列填這個鍵第一次取得的時間，
    # 讓只認 first_ok_at 的讀取端（tw-index-forecast verdict_compare.load_avail）照舊可用。
    # hash_v＝value_sha256 用的編碼版本（2026-12-15 第 3 輪覆核 #45 起新列記 "3"；空白是那之前的 v1／v2 編碼或舊列）；
    # series_sha256＝這一版值寫進序列的欄位雜湊（目前只有 taiex 對 taiex_daily），讓歷史重跑能核對序列現值是不是這一版
    "availability": ["date", "item", "rev", "seen_at", "pub_at", "src", "value_sha256", "backfill", "first_ok_at",
                     "hash_v", "series_sha256"],
    "tx_night_live": ["date", "contract", "price", "time", "volume", "day_close", "fetched_at"],
    "tx_night_close": ["date", "trading_date", "contract", "day_close", "px", "ref", "first_ok_at"],   # 05:00 夜盤收盤；date＝夜盤開始日（資料日）；day_close 為同契約前一日盤收盤（ref=close）或結算價（換月日，ref=settle）；first_ok_at＝這一組數值（契約、夜盤價、參考價）首次取得的實際時刻，修訂後重設
    "tx_final": ["date", "contract", "settle", "src", "first_ok_at"],          # 月結算日的到期契約最後結算價（#422）
}
RUN_LOG = ["run_at", "trigger", "scheduled_for", "delay_min", "filled", "pending", "missing", "conflict", "seconds", "note"]
KEEP_DAILY, KEEP_RUNLOG, KEEP_AVAIL_DAYS = 5, 300, 60



_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")


def _num_text(x) -> str:
    """數字的精確正規化（不受 decimal context 精度影響）：整數與整數值浮點一律 str(int)（23456＝23456.0、
    2**60＝float(2**60)），0 與 -0.0 相同，大整數不碰撞；其他浮點用 repr 轉 Decimal 後在足夠精度下去掉尾端 0。
    （2026-12-15 第 2 輪覆核 #41 指正 3）"""
    if isinstance(x, float):
        if not math.isfinite(x):
            return str(x)
        if x.is_integer():
            return str(int(x))
        with localcontext() as ctx:
            ctx.prec = 60
            return format(Decimal(repr(x)).normalize(), "f")
    return str(int(x))


def _canon(v):
    """雜湊前的正規化，每種型別各有標記、彼此不會碰撞：數字 ["#n", 精確文字]、陣列 ["#l", [...]]、其他 ["#s", 文字]；
    字串、布林、None 原樣，dict 依鍵排序（第 2 輪覆核 #41 指正 5：原本數字 1 與陣列 ["#n","1"] 編碼相同）。
    digest 判斷修訂用 Python 的 ==（1 == 1.0、0 == -0.0），這裡的規則與它一致。"""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return ["#n", _num_text(v)]
    if isinstance(v, dict):
        return {str(k): _canon(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return ["#l", [_canon(x) for x in v]]
    return ["#s", str(v)]


def _canon_v1(v):
    """DP-1（#35）上線當天用過的第一版正規化（數字一律轉浮點 repr）。只用來比對那段時間寫進 availability 的雜湊，
    避免同值因為編碼換版而被當成修訂（第 2 輪覆核 #41 指正 4）。"""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return repr(f) if math.isfinite(f) else str(f)
    if isinstance(v, dict):
        return {str(k): _canon_v1(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_canon_v1(x) for x in v]
    return str(v)


def _canon_v2(v):
    """#41 第一輪修正用過的第二版正規化（數字 ["#n", ...]，陣列沒有標記）。用途同 _canon_v1。"""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return ["#n", str(v)]
        d = Decimal(v) if isinstance(v, int) else Decimal(repr(v))
        return ["#n", "0" if d == 0 else format(d.normalize(), "f")]
    if isinstance(v, dict):
        return {str(k): _canon_v2(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_canon_v2(x) for x in v]
    return ["#s", str(v)]


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


HASH_V = "3"


_VARIANT_CAP = 12      # 整數值數字超過這麼多個就不逐一組合（2**12 種），改用全轉整數／全轉浮點兩種


def _swappable(x) -> bool:
    """可在整數與浮點之間精確互換的數字（舊版編碼對兩者的表示不同）。"""
    if isinstance(x, bool):
        return False
    if isinstance(x, int):
        try:
            return int(float(x)) == x
        except OverflowError:              # 超出浮點範圍的大整數不能轉（第 4 輪覆核 #48 指正 3）
            return False
    return isinstance(x, float) and math.isfinite(x) and x.is_integer()


def _flip(x):
    return float(x) if isinstance(x, int) else int(x)


def _num_variants(v):
    """把可互換的數字逐一在整數與浮點之間組合出所有變體（第 4 輪覆核 #48 指正 2：混合型別的陣列也要還原得到）。
    超過 _VARIANT_CAP 個就只給原值、全轉浮點、全轉整數三種。"""
    paths = []

    def walk(x, path):
        if isinstance(x, dict):
            for k, y in x.items():
                walk(y, path + (k,))
        elif isinstance(x, (list, tuple)):
            for i, y in enumerate(x):
                walk(y, path + (i,))
        elif _swappable(x):
            paths.append(path)
    walk(v, ())

    def rebuild(x, path, flips):
        if isinstance(x, dict):
            return {k: rebuild(y, path + (k,), flips) for k, y in x.items()}
        if isinstance(x, (list, tuple)):
            return [rebuild(y, path + (i,), flips) for i, y in enumerate(x)]
        return _flip(x) if path in flips else x

    if len(paths) <= _VARIANT_CAP:
        out = []
        for m in range(1 << len(paths)):
            out.append(rebuild(v, (), {pp for i, pp in enumerate(paths) if m >> i & 1}))
        return out

    def every(x, to_float):
        if isinstance(x, dict):
            return {k: every(y, to_float) for k, y in x.items()}
        if isinstance(x, (list, tuple)):
            return [every(y, to_float) for y in x]
        if _swappable(x) and isinstance(x, int) == to_float:
            return _flip(x)
        return x
    return [v, every(v, True), every(v, False)]


def legacy_value_sha256s(v) -> list:
    """同一個值在舊版編碼（v1、v2，含整數／浮點互換的各種組合）下的雜湊。只拿來比對 hash_v 空白、確定是舊版編碼的列
    （append_availability 只在最新一版是這種列時才算，平常不算）。"""
    out = []
    try:
        variants = _num_variants(v)
    except Exception:  # noqa: BLE001
        variants = [v]
    for f in (_canon_v1, _canon_v2):
        for x in variants:
            try:
                h = _sha(f(x))
            except Exception:  # noqa: BLE001
                continue
            if h not in out:
                out.append(h)
    return out


def value_sha256(v) -> str:
    """項目值的正規化 sha256（availability 判斷「值有沒有變」用；整數與同值浮點視為相同）。"""
    return _sha(_canon(v))


def _avail_norm(r: dict) -> dict:
    """availability 列補齊成新欄位。建置前的舊列（只有 date,item,first_ok_at,src）原值不動，rev 記 0，
    seen_at、value_sha256、backfill 留空（沒有真實取得時間，證據級別 L1）。"""
    out = {c: ("" if r.get(c) is None else str(r.get(c))) for c in SERIES["availability"]}
    if not out["rev"]:
        out["rev"] = "0"
    return out


def _avail_key(r: dict):
    return (r["date"], r["item"], int(r["rev"] or 0))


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
        """依 date 覆蓋同鍵、其餘保留；日期遞增排序。availability 改走只增不改的 append_availability。"""
        if name == "availability":
            return self.append_availability(new_rows)
        cols = SERIES[name]
        cur = {r["date"]: r for r in self.rows(name)}
        for r in new_rows:
            r = {c: ("" if r.get(c) is None else r.get(c)) for c in cols}
            cur[r["date"]] = {c: str(r[c]) for c in cols}
        out = sorted(cur.values(), key=lambda r: r["date"])
        p = self._path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(p, _csv_text(cols, out))

    def append_availability(self, new_rows, today: dt.date | None = None, effective: dict | None = None) -> list:
        """availability 版本列只增不改（#23 第 1 項，DP-1）。

        每筆新列帶 date、item、seen_at、src、value_sha256（可選 pub_at、backfill、series_sha256；不寫進檔案的
        _value＝原值（最新一版是舊編碼的列時用來算舊編碼雜湊；也可直接給 _alt_hashes）、_reuse＝沿用前一輪的值、_seen_obs＝本輪實際抓取時間，只有重抓到同一個值而最新一版已是別的值時才取代過舊的 seen_at）。
        版本比對看主檔與該年度封存兩邊（取 rev 最大的一版），規則：
        - 最新一版的 value_sha256 相同：略過（同值重寫、補跑取得同一個值都不改既有列）。
        - 最新一版是建置前的舊列（沒有雜湊、沒有取得時間）而新列是補跑：略過。補跑沒有前值可比，分不出是修訂還是同值，
          而舊列已證明更早就取得過（2026-12-15 覆核 #35 指正 1）。
        - 新列的 seen_at 早於最新一版：略過（過時的觀測不能排到新版後面，指正 2）。
        - 其餘新增一版，rev＝主檔與封存的最大值＋1（封存先寫、主檔沒寫成也不會重用 rev，指正 4）。
        主檔留 KEEP_AVAIL_DAYS 天（today 預設系統日期；run 傳實際時鐘的日期）；寫主檔前先把所有列併進
        series/availability_YYYY.csv，年度封存不刪。effective 給 dict 時，填入每個送進來的鍵處理後的
        {"row": 最新一版, "same": 最新一版是否就是送進來的值}。沿用的值（_reuse）已有任何一版就不追加，只在完全沒有紀錄時補寫。
        回傳這次新增的列。"""
        cols = SERIES["availability"]
        cur = [_avail_norm(r) for r in self.rows("availability")]
        known = list(cur)
        years = {str(n.get("date") or "")[:4] for n in new_rows if _ISO.fullmatch(str(n.get("date") or ""))}
        for y in sorted(years):
            known += [_avail_norm(x) for x in self.rows(f"availability_{y}")]
        latest: dict = {}
        first: dict = {}
        for r in sorted(known, key=_avail_key):
            k = (r["date"], r["item"])
            latest[k] = r                                    # 依 rev 排序，最後一個就是最新一版
            first.setdefault(k, r.get("first_ok_at") or r.get("seen_at") or "")
        added = []
        same_of: dict = {}
        for raw in new_rows:
            n = {c: ("" if raw.get(c) is None else str(raw.get(c))) for c in cols}
            if not n["date"] or not n["item"] or not n["seen_at"] or not n["value_sha256"]:
                raise ValueError(f"availability 新列缺欄位：{n}")
            n["backfill"] = "true" if n["backfill"] in ("true", "True", "1") else "false"
            n["hash_v"] = HASH_V
            k = (n["date"], n["item"])
            last = latest.get(k)
            if last is not None:
                # 同值：新編碼直接比；舊版編碼（hash_v 空白）的列才比舊編碼雜湊（第 3 輪覆核 #45 指正 1）
                same = last["value_sha256"] == n["value_sha256"]
                if not same and not last.get("hash_v") and last["value_sha256"]:
                    alts = raw.get("_alt_hashes")
                    if alts is None and "_value" in raw:
                        alts = legacy_value_sha256s(raw["_value"])       # 只有最新一版是舊編碼的列才算
                    same = last["value_sha256"] in (alts or ())
                if same:
                    same_of[k] = True
                    continue                                   # 值沒變：不新增版本，也不改既有列
                same_of[k] = False
                if raw.get("_reuse"):
                    continue                                   # 沿用前一輪的值不是新觀測：已有任何一版就不追加（指正 3）
                if not last["value_sha256"] and n["backfill"] == "true":
                    continue                                   # 舊列＋補跑：分不出是否修訂，保留舊列
                if last["seen_at"] and n["seen_at"] < last["seen_at"]:
                    # 過時的觀測。但本輪實際重抓到的值（_seen_obs）是新觀測：值沒變所以沿用舊的取得時間，
                    # 而最新一版已是別的值、取得時間又不早於它時，改記本輪實際抓取時間，版本順序才不倒置
                    # （第 5 輪覆核 #50 指正 1）。沒有 _seen_obs（沿用或舊 digest 的值）照舊略過
                    obs_at = raw.get("_seen_obs") or ""
                    if obs_at and obs_at >= last["seen_at"]:
                        n["seen_at"] = str(obs_at)
                    else:
                        continue
            n["rev"] = str(int(last["rev"]) + 1) if last is not None else "0"
            n["first_ok_at"] = first.setdefault(k, n["seen_at"])
            latest[k] = n
            same_of[k] = True
            added.append(n)
        if effective is not None:
            # 每個送進來的鍵：處理後的最新一版，以及它是不是送進來的這個值（由這裡判斷，run 對齊 digest 時共用，指正 2）
            for n in new_rows:
                k = (str(n.get("date")), str(n.get("item")))
                effective[k] = {"row": latest[k], "same": bool(same_of.get(k))}
        # 主檔寫回時聯集主檔、封存（已讀的年份）與新增列：主檔曾落後封存時（封存先寫、主檔沒寫成）一併補齊
        # （第 2 輪覆核 #41 指正 6）
        allrows = sorted({_avail_key(r): r for r in known + added}.values(), key=_avail_key)
        self._archive_availability(allrows)
        today = today or dt.date.today()
        cutoff = (today - dt.timedelta(days=KEEP_AVAIL_DAYS)).isoformat()
        out = [r for r in allrows if r["date"] >= cutoff]
        p = self._path("availability")
        p.parent.mkdir(parents=True, exist_ok=True)
        text = _csv_text(cols, out)
        if not p.exists() or p.read_text("utf-8") != text:
            _atomic_write(p, text)
        return added

    def _archive_availability(self, rows):
        """把 rows 併進各年度封存檔 series/availability_YYYY.csv（date+item+rev 為鍵；已封存的列原樣保留、不刪）。"""
        cols = SERIES["availability"]
        by_year: dict = {}
        for r in rows:
            if _ISO.fullmatch(r["date"] or ""):
                by_year.setdefault(r["date"][:4], []).append(r)
        for y, rs in sorted(by_year.items()):
            name = f"availability_{y}"
            merged = {_avail_key(r): r for r in (_avail_norm(x) for x in self.rows(name))}
            changed = False
            for r in rs:
                if _avail_key(r) not in merged:
                    merged[_avail_key(r)] = r
                    changed = True
            if not changed and self._path(name).exists():
                continue
            p = self._path(name)
            p.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(p, _csv_text(cols, [merged[k] for k in sorted(merged)]))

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
