#!/usr/bin/env python3
"""報告端讀取程式（只用標準函式庫）。

  python3 -I tools/pool_read.py --profile chaodilu --date 2026-11-23 --out pool.json

做法：讀 data 分支 latest/digest.json → 依 profile 檢查每個項目的資料日 → 不符、pending、missing 或整份過期
就「讀穿」（匯入 pool/ 同一套程式直接抓，標 via: direct）。報告不寫入資料池。
結束碼：0 全部來自資料池；1 部分讀穿補齊；2 仍有缺項；3 完全失敗（報告退回現行做法）。

歷史重跑（報告日早於今天，DP-2，2026-12-15）：一律讀 daily/<資料日>/digest.json，逐項要求可用時間
available_at 不晚於報告視角時間、而且不是 --date 補跑取得的值；沒有可用時間、時間太晚或是補跑的項目標
「當時不可得」（status not_available_then），不讀穿直抓（直抓拿到的是今天的版本）。項目修訂過時，依可用時間
取當時那一版（digest 項目的 prior）。當日執行的行為不變，只多一條：資料年齡為負的 latest 拒用。
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import math
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

REPO = "hankna/tw-data-pool"
STALE_HOURS = 26
LATE_MIN = 60   # 關鍵項目過預計公布時間這麼久還要讀穿，判定資料池排程失靈並設 health.alert
CLOCK_LATE_MIN = 30   # 與 pool/run.py 相同：時鐘觸發晚到這麼多分鐘算警示
CLOCK_WINDOW_H = 6    # 報告只看最近幾小時內的時鐘延遲事件，避免同一事件在後面每份報告都再發一次簡訊
DONE = ("ok", "conflict")


def _sh(cmd, cwd=None, timeout=60):
    r = subprocess.run(cmd, capture_output=True, timeout=timeout, cwd=cwd)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode("utf-8", "ignore")[:120])
    return r.stdout


def _prev_ok(e, tw_prev: str, fields=()):
    """前一交易日的有效值：結構正確、狀態完成、資料日剛好是前一交易日、目錄列的欄位都是數值；否則回傳 None。"""
    if (isinstance(e, dict) and e.get("status") in DONE and isinstance(e.get("asof"), str) and e["asof"] == tw_prev
            and isinstance(e.get("src"), str) and isinstance(e.get("v"), dict) and e["v"]
            and all(isinstance(e["v"].get(f), (int, float)) and not isinstance(e["v"].get(f), bool)
                    and math.isfinite(e["v"][f]) for f in fields)):
        return e
    return None


NA_THEN = "not_available_then"   # 歷史重跑時，報告視角時間當下資料池還沒有這一版值
PRIOR_FIELDS = ("v", "src", "status", "xcheck", "alt", "available_at", "backfill", "rev")   # 與 pool/run.py 的 prior 欄位一致


def _ts(s):
    """可用時間字串 → 有時區的時間；沒有、格式不對或沒標時區都回 None（判為不可得）。"""
    try:
        t = dt.datetime.fromisoformat(s) if isinstance(s, str) and len(s) > 10 else None
    except ValueError:
        return None
    return t if t and t.tzinfo else None


def _avail_version(e, now: dt.datetime):
    """歷史重跑：回傳 now 當下資料池讀得到的那一版（dict），讀不到回 None。
    取由新到舊第一個 available_at 不晚於 now 的版本（最新一版或 prior）；它是補跑取得或沒記狀態就回 None。"""
    if not (isinstance(e, dict) and e.get("status") in DONE):
        return None
    vers = [e] + list(reversed([x for x in (e.get("prior") or []) if isinstance(x, dict)]))
    for i, x in enumerate(vers):
        t = _ts(x.get("available_at"))
        if t is None or t > now:
            continue
        # 由新到舊第一個在視角前取得的版本，就是當時有效的那一版：它是補跑取得、或沒記狀態（可能是 conflict）時
        # 直接當不可得，不再往更舊的版本找（那些當時已被取代，覆核 #47 指正 4、#49 指正 3）
        if x.get("backfill") or (i > 0 and "status" not in x):
            return None
        if i == 0:
            return {k: y for k, y in e.items() if k != "prior"}
        # 修訂前的版本只用那一版自己記的欄位（狀態、對帳結果都可能在修訂後改變，覆核 #36 指正 2）
        out = {"asof": e.get("asof"), "status": x["status"]}
        if e.get("label"):
            out["label"] = e["label"]
        out.update({k: x[k] for k in PRIOR_FIELDS if k in x and k != "status"})
        out["note"] = f"歷史重跑取當時那一版（rev {x.get('rev', 0)}；之後修訂過）"
        return out
    return None


def _pit_days(data_dir, item: str, now: dt.datetime, series_rows: dict, fields) -> set:
    """序列 series_rows（{日期: 列}）裡，能證明 now 當下就是這個值的日期。條件（2026-12-15 覆核 #36 指正 1、#47 指正 1、2）：
    availability（主檔＋年度封存）有 item 這一天的版本，全部有 seen_at、最早一版 ≤ now 而且不是補跑、沒有任何一版 > now，
    而且最新一版的 series_sha256 等於序列現值（fields 欄位）的雜湊——序列被別的路徑改過、或版本紀錄缺漏時，雜湊對不上就不留。
    主檔讀不到就全部不留；某年度封存讀不到（含不存在），那一年的日期都不留（版本紀錄可能不完整）。"""
    import csv, io
    from pool.store import value_sha256
    need = {"date", "item", "rev", "seen_at"}

    def load(rel):
        """讀一個版本紀錄檔並逐列驗證（覆核 #49 指正 2、4）：空檔、缺必要欄、rev 缺漏／空白／負數／不是整數都算無效，回 None。"""
        try:
            rd = csv.DictReader(io.StringIO(read_data_file(rel, data_dir).decode("utf-8")))
            if not rd.fieldnames or not need <= set(rd.fieldnames):
                return None
            out = []
            for r in rd:
                raw = r.get("rev")
                if raw is None or not str(raw).strip():
                    return None                       # 截斷列或空白版本號不能當第 0 版（第 5 輪覆核 #50 指正 2）
                r["rev"] = int(raw)
                if r["rev"] < 0:
                    return None
                out.append(r)
            return out
        except Exception:  # noqa: BLE001
            return None

    rows = load("series/availability.csv")
    if rows is None:
        return set()
    bad_years = set()
    for y in sorted({d[:4] for d in series_rows}):
        got = load(f"series/availability_{y}.csv")
        if got is None:
            bad_years.add(y)
        else:
            rows += got
    by: dict = {}
    for r in rows:
        if r.get("item") == item and r.get("date"):
            by.setdefault(r["date"], {})[r["rev"]] = r
    out = set()
    for d, srow in series_rows.items():
        vers = by.get(d)
        if not vers or d[:4] in bad_years:
            continue
        ts = [(_ts(v.get("seen_at")), v.get("backfill") == "true") for v in vers.values()]
        if any(t is None for t, _ in ts):
            continue
        first = min(ts, key=lambda x: x[0])
        if not (first[0] <= now and not first[1] and all(t <= now for t, _ in ts)):
            continue
        try:
            cur = value_sha256({f: (float(srow[f]) if srow.get(f) not in ("", None) else None) for f in fields})
        except (TypeError, ValueError):
            continue
        if vers[max(vers)].get("series_sha256") == cur:
            out.add(d)
    return out


def _na_reason(e, now: dt.datetime) -> str:
    if not (isinstance(e, dict) and e.get("status") in DONE):
        return "當時不可得：資料池當時沒有這個項目的完成值"
    if e.get("backfill"):
        return "當時不可得：這個值是事後用 --date 補跑取得的"
    t = _ts(e.get("available_at"))
    if t is None:
        return "當時不可得：沒有可用時間（建置前的舊資料）"
    return f"當時不可得：資料池到 {e['available_at']} 才取得這一版"


def read_data_file(rel: str, data_dir: str | None):
    """讀 data 分支的檔案：本機目錄（測試）→ gh api raw → git fetch。回傳 bytes。"""
    if data_dir:
        return (Path(data_dir) / rel).read_bytes()
    try:   # 公開 repo：免權限直接讀（排程報告的環境沒有 add_repo，也沒有本 repo 的 GitHub 權限）
        import urllib.request
        req = urllib.request.Request(f"https://raw.githubusercontent.com/{REPO}/data/{rel}",
                                     headers={"User-Agent": "tw-data-pool-reader", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception:  # noqa: BLE001
        pass
    try:
        return _sh(["gh", "api", "-H", "Accept: application/vnd.github.raw", f"repos/{REPO}/contents/{rel}?ref=data"])
    except Exception:  # noqa: BLE001
        _sh(["git", "fetch", "--depth", "1", "origin", "data"], cwd=ROOT)
        return _sh(["git", "show", f"FETCH_HEAD:{rel}"], cwd=ROOT)


def _run_log(data_dir: str | None, now: dt.datetime):
    """讀 logs/run_log.csv，回傳 (排程與時鐘執行時間清單, 近 CLOCK_WINDOW_H 小時內的時鐘延遲事件)。
    只認 trigger 為 clock 或 schedule、且 run_at 不晚於 now 的列：手動補抓（可能只補單一項目，或用 --date
    以模擬時間重算）不代表各項目都有按時抓過。讀不到日誌時回傳 (None, [])，由呼叫端略過排程檢查，
    不拿 digest 的 generated_at 充當執行證據（它可能來自手動補抓）。"""
    runs, late = [], []
    try:
        import csv, io
        rows = list(csv.DictReader(io.StringIO(read_data_file("logs/run_log.csv", data_dir).decode("utf-8"))))
    except Exception:  # noqa: BLE001
        return None, late
    for r in rows:
        try:
            if r.get("trigger") not in ("clock", "schedule") or not r.get("run_at"):
                continue
            t = dt.datetime.fromisoformat(r["run_at"])
            if not t.tzinfo or t > now:
                continue
            runs.append(t)
            if r["trigger"] == "clock" and r.get("scheduled_for") and r.get("delay_min"):
                sf = dt.datetime.fromisoformat(r["scheduled_for"])
                if (sf.tzinfo and now - dt.timedelta(hours=CLOCK_WINDOW_H) < sf <= now
                        and float(r["delay_min"]) > CLOCK_LATE_MIN):
                    late.append(f"時鐘觸發延遲 {r['delay_min']} 分（應於 {r['scheduled_for'][5:16].replace('T', ' ')} 執行）")
        except ValueError:
            continue
    return runs, late


_ZH = [
    ("FinMind:", lambda s: f"FinMind（{s.split(':', 1)[1]}）"),
    ("TWSE:fund/BFI82U", lambda s: "證交所 三大法人買賣金額（BFI82U）"),
    ("TWSE:afterTrading/MI_INDEX", lambda s: "證交所 每日收盤行情（MI_INDEX）"),
    ("TWSE:marginTrading/MI_MARGN", lambda s: "證交所 信用交易統計（MI_MARGN）"),
    ("TWSE:", lambda s: "證交所"),
    ("TPEx:", lambda s: "櫃買中心 OpenAPI 指數"),
    ("BOT:", lambda s: "臺灣銀行 牌告匯率"),
    ("TAIFEX:openapi/MarketDataOfMajorInstitutionalTradersDetailsOfFutures", lambda s: "期交所 OpenAPI 三大法人期貨"),
    ("TAIFEX:openapi/MarketDataOfMajorInstitutionalTradersDetailsOfCalls", lambda s: "期交所 OpenAPI 三大法人選擇權"),
    ("TAIFEX:openapi/PutCallRatio", lambda s: "期交所 OpenAPI 賣權買權比"),
    ("TAIFEX:openapi/OpenInterestOfLargeTraders", lambda s: "期交所 OpenAPI 大額交易人未沖銷部位"),
    ("TAIFEX:futContractsDateDown", lambda s: "期交所 三大法人期貨（官網下載）"),
    ("TAIFEX:futDataDown", lambda s: "期交所 期貨每日交易行情下載"),
    ("TAIFEX:optDataDown+callsAndPutsDateDown", lambda s: "期交所 選擇權每日行情與三大法人買賣權分計（資料池計算）"),
    ("TAIFEX:optDataDown", lambda s: "期交所 選擇權每日交易行情下載"),
    ("TAIFEX:file", lambda s: "期交所 臺指選擇權波動率指數每日檔"),
    ("USTreasury:", lambda s: "美國財政部 每日公債殖利率曲線"),
    ("CBOE:", lambda s: "Cboe VIX 每日歷史檔"),
    ("derived:", lambda s: "資料池自算（逐履約價加總，已排除當日到期）"),
]


def src_zh(src: str | None) -> str:
    for k, f in _ZH:
        if src and src.startswith(k):
            return f(src)
    return src or ""


def brief(name: str, e: dict) -> str:
    v = e.get("v")
    if not isinstance(v, dict):
        return ""
    pick = {
        "taiex": ("close", "chg", "chg_pct", "turnover_bn"), "tpex": ("close", "chg_pct"),
        "inst_spot": ("foreign_bn", "trust_bn", "dealer_bn", "total_bn"),
        "fut_inst": None, "opt_inst": None, "tx_day": ("close", "chg", "oi", "basis"),
        "tx_night": ("close", "chg", "chg_pct", "session"), "tx_night_live": ("price", "time", "contract"),
        "txo_oi": ("monthly", "weekly"),
        "pc_ratio": ("oi_pct", "vol_pct", "put_oi", "call_oi"), "large_traders": ("market_oi",),
        "vix": ("close", "chg"), "margin": ("balance_bn", "chg_bn"), "usd_twd": ("mid",),
        "us_vix": ("close", "chg"), "us_yield": ("y10", "y2"),
    }.get(name, ())
    if name == "fut_inst":
        return " ".join(f"{k}={v[k]['net_oi']}({v[k]['chg']:+d})" if v[k].get("chg") is not None else f"{k}={v[k]['net_oi']}" for k in v)
    if name == "txo_oi":
        parts = []
        for c, tp in v.get("top", {}).items():
            cl, pu = tp.get("call") or [[None, None]], tp.get("put") or [[None, None]]
            parts.append(f"{c} 買權最大 {cl[0][0]}({cl[0][1]}) 賣權最大 {pu[0][0]}({pu[0][1]})")
        exp = "、".join(v.get("expiring_today") or []) or "無"
        return "；".join(parts) + f"；當日到期已排除：{exp}"
    if name == "opt_inst":
        f = v["foreign"]
        return f"外資 call_net={f['call_net_oi']} put_net={f['put_net_oi']}"
    if name == "opt_struct":
        return brief_opt_struct(v)
    if name in ("us_index", "us_stock"):
        miss = e.get("missing_ids") or []
        return " ".join(f"{k}={x['close']}({x['chg_pct']:+}%)" for k, x in v.items() if isinstance(x, dict)) + \
            (f" 缺：{'、'.join(miss)}（過期限仍未更新到 {e.get('asof')}）" if miss else "")
    return " ".join(f"{k}={v[k]}" for k in (pick or ()) if k in v)


UNRELIABLE_ZH = {"vix_suspect": "官方台指 VIX 與自算月選隱含波動率差太多",
                 "prev_vix_outlier": "前一交易日台指 VIX 疑似異常，當日變動只是跳回來"}


def brief_opt_struct(v: dict) -> str:
    """選擇權籌碼與波動結構的一行摘要（細項讀 pool.json；定義見 docs/OPT_STRUCT.md）。"""
    sg = lambda x: "無" if x is None else f"{x:+d}" if isinstance(x, int) else f"{x:+.2f}"   # noqa: E731
    fl, oi, vol = v.get("flow") or {}, v.get("oi") or {}, v.get("vol") or {}
    parts = []
    zh = {"dealer": "自營商", "foreign": "外資", "others": "三大法人以外"}
    for who in ("dealer", "foreign", "others"):
        w = fl.get(who)
        if w:
            parts.append(f"{zh[who]} 買權淨 {sg(w['call']['oi_net'])}（當日 {sg(w['call']['trade_net'])}）"
                         f"賣權淨 {sg(w['put']['oi_net'])}（當日 {sg(w['put']['trade_net'])}）")
    vr = oi.get("vanished_rows") or {}
    vr = vr if isinstance(vr, dict) else {}
    zh_cp = {"call": "買權", "put": "賣權"}
    parts.append(f"未平倉增減 買權 {sg(oi.get('call_chg'))} 賣權 {sg(oi.get('put_chg'))}"
                 + ("（今日未見前一日有未平倉的履約價：" + "、".join(f"{zh_cp[k]} {n} 列" for k, n in vr.items() if k in zh_cp)
                    + "，該側增減不明）" if vr else ""))
    iv = "／".join(f"{vol[k]['contract']} {vol[k]['iv_atm']}%" for k in ("front", "month", "next") if vol.get(k))
    if iv:
        parts.append("價平 IV " + iv)
    if vol.get("rr25"):
        parts.append(f"25Δ 風險逆轉 {sg(vol['rr25']['rr'])}")
    if vol.get("vrp") is not None:
        parts.append(f"VIX−RV20 {sg(vol['vrp'])}")
    r = vol.get("iv_resid")
    if r and r.get("unreliable"):
        parts.append("波動率殘差不判讀（" + UNRELIABLE_ZH.get(r["unreliable"], r["unreliable"]) + "）")
    elif r:
        parts.append(f"波動率殘差 {sg(r['resid_pts'])} 點（z {sg(r['z'])}）")
    if oi.get("expiring_today"):
        parts.append("當日到期 " + "、".join(oi["expiring_today"]) + "（當日買賣含到期契約，部位看淨部位）")
    if (vol.get("vix_check") or {}).get("suspect"):
        parts.append(f"台指 VIX 疑似異常（與自算月選隱含波動率差 {sg(vol['vix_check']['diff_pct'])}%）")
    return "；".join(parts)


def _vix_check_for(out_items: dict, digest, vix_asof, now: dt.datetime):
    """找與台指 VIX 同一資料日的 opt_struct.vol.vix_check：先看本次輸出，再看資料池快照（profile 沒列 opt_struct 時）。
    VIX 沒有資料日就不判定，不拿別天的檢查套用（Codex MROC-181 指正 2）；快照產生時間晚於報告時點不用，
    重跑較早時點時不會用到當時還沒產生的檢查（指正 1）；本次輸出缺 vix_check 時仍會再看快照（指正 3）。"""
    if not vix_asof:
        return None
    snap = None
    try:
        if digest and dt.datetime.fromisoformat(digest["generated_at"]) <= now:
            snap = (digest.get("items") or {}).get("opt_struct")
    except (KeyError, TypeError, ValueError):
        snap = None
    for e in (out_items.get("opt_struct"), snap):
        if not (isinstance(e, dict) and e.get("status") in DONE and isinstance(e.get("v"), dict)):
            continue
        if e.get("asof") != vix_asof:
            continue
        vol = e["v"].get("vol")
        chk = vol.get("vix_check") if isinstance(vol, dict) else None
        if isinstance(chk, dict):
            return chk
    return None


def vix_note(chk):
    """官方 VIX 疑似異常時給報告的備註（2026-11-24 發生過單日跳動，用它推的一日 1σ 會跟著失真）。
    依快照實際有的欄位標名稱：新版是 30 天價平隱含波動率（iv30），舊快照只有月選（iv_month）（Codex #10 指正 3）。"""
    if not isinstance(chk, dict) or not chk.get("suspect"):
        return None
    if "iv30" in chk:
        own = f"30 天價平隱含波動率（{chk['iv30']}%）"
    elif "iv_month" in chk:
        own = f"月選價平隱含波動率（{chk['iv_month']}%）"
    else:
        own = "價平隱含波動率"
    return f"台指 VIX 疑似異常：官方值與資料池自算的{own}相差 {chk.get('diff_pct', 0):+}%，一日 1σ 請改用 sigma1_rv_pts"


class _SeriesReader:
    """讀穿時給來源程式用的序列讀取器（只讀 data 分支的 series/*.csv；讀不到回傳空清單）。"""

    def __init__(self, data_dir):
        self.data_dir, self._c = data_dir, {}

    def rows(self, name):
        if name not in self._c:
            try:
                import csv, io
                self._c[name] = list(csv.DictReader(io.StringIO(
                    read_data_file(f"series/{name}.csv", self.data_dir).decode("utf-8"))))
            except Exception:  # noqa: BLE001
                self._c[name] = []
        return self._c[name]


def main(argv=None, http=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--out", default="pool.json")
    ap.add_argument("--data-dir", help="測試用：本機 data 目錄")
    ap.add_argument("--now", help="測試用：覆寫現在時間")
    ap.add_argument("--no-direct", action="store_true", help="不啟動讀穿")
    a = ap.parse_args(argv)

    from pool import calendar as cal_mod, digest as dg
    from pool.http import Http
    from pool.sources import Ctx
    from pool.util import parse_date

    cat = dg.load_catalog()
    prof = cat["profiles"].get(a.profile)
    if not prof:
        print(f"未知 profile：{a.profile}（可用：{', '.join(k for k in cat['profiles'] if not k.startswith('_'))}）")
        return 3
    http = http or Http()
    rdate = parse_date(a.date)
    wall = cal_mod.parse_now(a.now) if a.now else cal_mod.now_tw()
    # 歷史重跑：沒帶 --now、報告日早於今天。當日執行（報告日＝今天）走原本的路；
    # --now 是測試用的視角覆寫，照舊讀 latest（只多套用「資料年齡為負拒用」）
    rerun = not a.now and rdate < wall.date()
    if a.now:
        now = wall
    elif rdate == wall.date():
        now = wall
    else:
        hh, mm = prof["report"].split()[-1].split(":")
        now = dt.datetime.combine(rdate, dt.time(int(hh), int(mm)), cal_mod.TZ)

    digest, notes = None, []
    if not rerun:
        try:
            digest = json.loads(read_data_file("latest/digest.json", a.data_dir))
        except Exception as e:  # noqa: BLE001
            notes.append(f"讀不到資料池 digest：{str(e)[:60]}")

    # 交易日曆：先看資料池，再退回 FinMind
    days = []
    try:
        import csv, io
        days = sorted(parse_date(r["date"]) for r in csv.DictReader(io.StringIO(read_data_file("series/tw_calendar.csv", a.data_dir).decode("utf-8"))))
    except Exception:  # noqa: BLE001
        pass
    try:
        if not cal_mod.enough(days, now.date()):
            if rerun:
                # 歷史重跑時日曆不足就直接當不可得，不拿涵蓋不足的日曆硬算交易日（覆核 #47 指正 3）
                raise ValueError("資料池交易日曆涵蓋不足")
            days = cal_mod.fetch_days(http, now.date())
        cal = cal_mod.compute(now, days)
    except Exception as e:  # noqa: BLE001
        if rerun:
            # 歷史重跑不向外補抓日曆（拿到的是今天的版本，覆核 #36 指正 3）；也不回結束碼 3（會讓報告退回外部抓取）
            res = {"profile": a.profile, "date": a.date, "read_at": now.isoformat(timespec="seconds"),
                   "items": {n: {"status": NA_THEN, "asof": None, "via": "none", "notes": ["當時不可得：資料池交易日曆不足"]}
                             for n in prof["need"]},
                   "derived": None, "taiex_hist": [], "health": {"alert": False, "notes": []},
                   "read": {"exit": 2, "rerun": True, "not_available_then": list(prof["need"]), "missing": list(prof["need"]),
                            "notes": [f"歷史重跑：資料池交易日曆不足（{str(e)[:60]}），不向外補抓"]}}
            Path(a.out).write_text(json.dumps(res, ensure_ascii=False, indent=1) + "\n", "utf-8")
            print(f"歷史重跑：資料池交易日曆不足，全部項目標當時不可得（{str(e)[:60]}）")
            return 2
        print(f"完全失敗：無交易日曆（{str(e)[:60]}）")
        return 3

    if rerun:
        # 歷史重跑只讀當時資料日的逐日快照；latest 是今天的版本，不讀
        try:
            digest = json.loads(read_data_file(f"daily/{cal['tw_last']}/digest.json", a.data_dir))
            if not isinstance(digest, dict):
                raise ValueError("格式不符")
        except Exception as e:  # noqa: BLE001
            digest = None
            notes.append(f"歷史重跑讀不到 daily/{cal['tw_last']}/digest.json（{str(e)[:40]}），全部項目標當時不可得")
        notes.append(f"歷史重跑：只用 {now.isoformat(timespec='minutes')} 以前已入池的值，其餘標當時不可得，不讀穿")

    stale = digest is None
    future = False                       # 快照產生在報告時間之後（資料年齡為負）
    if digest and not rerun:
        age = (now - dt.datetime.fromisoformat(digest["generated_at"])).total_seconds() / 3600
        if age < 0:
            # 快照產生時間晚於報告時間：讀到的是之後才產生的快照，拒用（DP-2）；它的健康狀態也不沿用（覆核 #36 指正 4）
            stale = future = True
            notes.append(f"資料池快照產生時間晚於報告時間（資料年齡 {age:.1f} 小時），拒用")
        elif age > STALE_HOURS:
            stale = True
            notes.append(f"資料池已過期（{age:.0f} 小時前產生）")
    ctx = Ctx(http=http, cal=cal, now=now, days=days, series=_SeriesReader(a.data_dir))
    out_items, via_direct, missing, used_prev = {}, [], [], []
    # optional：只在固定時窗取得的項目（tx_night_live 只有 21:15～22:00），時窗外本來就不會有。照樣讀、照樣讀穿，
    # 缺了另列 optional_missing，不算進缺項與結束碼，報告端不必另外補抓（2026-12-08 判決層第 2 版）
    optional = set(prof.get("optional", []))
    opt_direct, opt_missing = [], []
    na_then, no_session = [], []
    for name in prof["need"]:
        cfg = cat["items"][name]
        tgt = dg._target(cfg["group"], cal)
        e = (digest or {}).get("items", {}).get(name)
        if rerun:
            got = _avail_version(e, now) if isinstance(e, dict) and e.get("asof") == tgt else None
            if got is None and name in prof.get("allow_prev", []):
                pe = _avail_version(e, now) if isinstance(e, dict) else None
                prev = _prev_ok(pe, cal["tw_prev"], cfg.get("fields", {}))
                if prev is None:
                    try:
                        pd = json.loads(read_data_file(f"daily/{cal['tw_prev']}/digest.json", a.data_dir).decode("utf-8"))
                        pe = _avail_version(pd.get("items", {}).get(name) if isinstance(pd, dict) else None, now)
                        prev = _prev_ok(pe, cal["tw_prev"], cfg.get("fields", {}))
                    except Exception:  # noqa: BLE001
                        prev = None
                if prev:
                    out_items[name] = {**prev, "via": "pool", "note": "資料日早於目標日（此項目允許前一日）"}
                    used_prev.append(name)
                    continue
            if got is not None:
                out_items[name] = {**got, "via": "pool"}
                ctx.items[name] = got
                continue
            why = _na_reason(e if isinstance(e, dict) and e.get("asof") == tgt else None, now)
            out_items[name] = {"status": NA_THEN, "asof": None, "via": "none", "notes": [why]}
            na_then.append(name)
            (opt_missing if name in optional else missing).append(name)
            continue
        if (cfg["group"] == "tw_night" and not future and e and e.get("status") == "no_session"
                and e.get("asof") == tgt):
            # 只限夜盤群組（覆核 #38 指正 2）；快照過期也照用（同一歸屬日的定案，讀穿只會拿到 pending，指正 1），
            # 資料年齡為負的未來快照不用
            # 夜盤歸屬日沒有開盤（資料池過期限後定案，DP-4）：照實交出，不讀穿、不算缺項，也不沿用別天的值
            out_items[name] = {**e, "via": "pool"}
            no_session.append(name)
            if stale:
                # 過期快照的結論沒有重新確認：來源若在期限後補齊、排程又中斷，這個未開盤可能已過時（覆核 #43 指正 1）
                notes.append(f"{name} 未開盤（no_session）取自過期的資料池快照，尚未重新確認")
            continue
        ok = (not stale) and e and e.get("status") in DONE and e.get("asof") == tgt
        if ok:
            out_items[name] = {**e, "via": "pool"}
            ctx.items[name] = e
            continue
        if name in prof.get("allow_prev", []) and not stale:
            # latest 在新交易日開盤後就把今日改成 pending，前一日的值只留在 daily/{前一交易日}/digest.json；
            # 兩條路都只接受資料日剛好是前一交易日的有效值，不拿更舊或錯位的資料
            prev = _prev_ok(e, cal["tw_prev"], cfg.get("fields", {}))
            if prev is None:
                try:
                    pd = json.loads(read_data_file(f"daily/{cal['tw_prev']}/digest.json", a.data_dir).decode("utf-8"))
                    prev = _prev_ok(pd.get("items", {}).get(name) if isinstance(pd, dict) else None, cal["tw_prev"],
                                    cfg.get("fields", {}))
                except Exception:  # noqa: BLE001
                    prev = None   # 留存不存在、損毀或結構不符：照舊走讀穿／列缺
            if prev:
                out_items[name] = {**prev, "via": "pool", "note": "資料日早於目標日（此項目允許前一日）"}
                used_prev.append(name)
                continue
        if a.no_direct:
            if e and e.get("status") in DONE and (stale or e.get("asof") != tgt):
                e = {**e, "status": "stale", "status_orig": e.get("status")}   # 舊值不能帶著 ok 狀態交出去，讀取端會當成今天的資料（Codex 稽核 2026-12-09）
            out_items[name] = e or {"status": "missing", "asof": None}
            (opt_missing if name in optional else missing).append(name)
            continue
        r = dg.resolve(name, cfg, ctx, cat.get("source_policy", "official_first"))
        ctx.items[name] = r
        if r["status"] in DONE:
            # 讀穿的值也要有取得時間（抓完當下的時鐘，與 pool/run.py 的 seen 同義），報告端才能判斷是不是截稿前拿到。
            # 來源函式自己標的時間不沿用；--now 是測試視角，直接用視角時間
            got_at = now if a.now else cal_mod.now_tw()
            out_items[name] = {**r, "via": "direct", "available_at": got_at.isoformat(timespec="seconds")}
            (opt_direct if name in optional else via_direct).append(name)
        else:
            old = e if (e and e.get("status") in DONE) else None
            out_items[name] = {**r, "via": "none", **({"stale": {"asof": old["asof"], "v": old.get("v")}} if old else {})}
            (opt_missing if name in optional else missing).append(name)

    # 選用項目缺了要分清楚：時窗外本來就不會有（正常），還是時窗內讀穿也失敗（該有卻沒有，報告會標缺項；
    # 2026-12-10 Codex 事後覆核 #19 第 1 項）。只標示、附原因，不改結束碼，報告端照樣不得手動補價
    opt_in_window, opt_unknown, opt_reason = [], [], {}
    for name in opt_missing:
        cfg, e = cat["items"][name], out_items[name]
        opt_reason[name] = "；".join(e.get("notes") or []) or e.get("status") or "missing"
        tgt, due = dg._target(cfg["group"], cal), cfg.get("due")
        if not (tgt and due):
            opt_unknown.append(name)          # 判斷不了時窗：另外標示，不說成「時窗外」（Codex 第 2 輪）
            continue
        start = dt.datetime.combine(dt.date.fromisoformat(tgt), dt.time.fromisoformat(due), cal_mod.TZ)
        if start <= now < start + dt.timedelta(hours=float(cfg.get("timeout_h", 1))):
            opt_in_window.append(name)

    for e in out_items.values():
        e.pop("prior", None)                 # 修訂前的版本只供歷史重跑挑選，不放進輸出
        if e.get("src"):
            e["src_zh"] = src_zh(e["src"])

    # 資料池沒按時更新：關鍵項目已過「預計公布＋LATE_MIN」，而在 [預計公布, 預計公布＋LATE_MIN] 之間沒有任何排程或
    # 時鐘執行，就是排程失靈。期限後才到的備援不算準時；資料池有準時跑、只是交易所晚公布的情形不算（那由 pool.run
    # 逾 4 小時轉 missing 警示）。檢查對象：仍要讀穿或仍缺的關鍵項目（late），以及雖已由資料池提供、但預計公布在
    # 最近 CLOCK_WINDOW_H 小時內的關鍵項目（late_filled：逾時後才補齊，排程仍失靈；更早的不再重複發簡訊）。
    runs, clock_late = _run_log(a.data_dir, now)
    last_run = max(runs) if runs else None
    late, late_filled = [], []
    if runs is None:
        notes.append("讀不到資料池執行紀錄（logs/run_log.csv），未檢查排程是否準時")
    for name in ([] if runs is None else prof["need"]):
        cfg = cat["items"][name]
        if not cfg.get("key"):
            continue
        try:
            due = cal_mod.due_at(cfg["group"], cfg["due"], cal)
        except Exception:  # noqa: BLE001
            continue
        limit = due + dt.timedelta(minutes=LATE_MIN)
        if now <= limit or any(due <= t <= limit for t in runs):
            continue
        if name in via_direct or name in missing or name in used_prev:   # 用前一日值不算當日已補齊
            late.append(name)
        elif now - due <= dt.timedelta(hours=CLOCK_WINDOW_H):
            late_filled.append(name)

    hist, series = [], []
    try:
        import csv, io
        series = [r for r in csv.DictReader(io.StringIO(read_data_file("series/taiex_daily.csv", a.data_dir).decode("utf-8")))
                  if r["date"] < cal["tw_last"] or (r["date"] == cal["tw_last"] and not rerun)]
        if rerun:
            # 序列存的是現值：只留能證明視角時間當時就是這個值的日子（條件見 _pit_days）。建置前的舊列沒有取得時間（L1），不留
            from pool.run import SERIES_FIELDS
            from collections import Counter
            dup = {d for d, c in Counter(r["date"] for r in series).items() if c > 1}   # 同日多列無法判定哪一列是當時版本（#49 指正 1）
            ok_days = _pit_days(a.data_dir, "taiex", now, {r["date"]: r for r in series if r["date"] not in dup},
                                SERIES_FIELDS["taiex"])
            drop = [r["date"] for r in series if r["date"] not in ok_days]
            series = [r for r in series if r["date"] in ok_days]
            if drop:
                notes.append(f"歷史重跑：加權序列排除 {len(drop)} 天沒有可證明當時版本的資料（最近一天 {drop[-1]}）")
        # 歷史重跑時資料日當天的 K 棒只取當時入池的 taiex 項目（下面補進），不讀序列裡事後才寫入的值
        hist = [[r["date"], *(float(r[k]) if r[k] else None for k in ("open", "high", "low", "close"))] for r in series][-60:]
    except Exception:  # noqa: BLE001
        notes.append("讀不到加權指數歷史序列")
    tx = out_items.get("taiex") or {}
    if tx.get("status") in DONE and tx.get("asof") == cal["tw_last"] and (
            tx.get("via") == "direct" or not hist or hist[-1][0] != cal["tw_last"]):
        # 當日加權補進近 60 日序列；讀穿值一律覆蓋序列裡同日的舊 K 棒（可能是修訂前的值），RV 與點數才用同一個收盤
        v, d0 = tx["v"], tx["asof"]
        hist = ([h for h in hist if h[0] != d0] + [[d0, v.get("open"), v.get("high"), v.get("low"), v.get("close")]])[-60:]
        series = [r for r in series if r["date"] != d0] + [{"date": d0, "close": v.get("close")}]
    # 歷史重跑讀不到逐日快照不算完全失敗：結束碼 3 會讓報告退回外部抓取，拿到的是今天的版本
    ex = 3 if (digest is None and not via_direct and not rerun) else 2 if missing else 1 if via_direct else 0
    # 歷史重跑不沿用快照的衍生值（可能算自之後才入池的 VIX 等），改用當時可得的項目在本機算
    derived = (digest or {}).get("derived") if (digest and tx.get("via") == "pool" and not stale and not rerun) else None
    if derived and ((derived.get("closes_7") or [[None]])[-1][0] != tx.get("asof")):
        derived = None   # 資料池的衍生值算自別的資料日（例如當日加權仍缺），不沿用
    derived_via = "pool" if derived else None
    vx = out_items.get("vix") or {}
    vc_today = vx["v"]["close"] if vx.get("status") in DONE and vx.get("asof") == cal["tw_last"] else None
    if derived and vx.get("via") == "direct" and vc_today is not None:
        # 加權來自資料池、VIX 是讀穿的：資料池的 VIX 1σ 算在 VIX 公布前（為空或舊值），用同一支 derive() 重算這一欄
        from pool.derive import derive
        derived = {**derived, "sigma1_vix_pts": derive([], tx["v"]["close"], vc_today, cal["tw_last"])["sigma1_vix_pts"]}
        notes.append("VIX 1σ 以讀穿的當日台指 VIX 本機重算")
    if derived is None and tx.get("status") in DONE and tx.get("asof") == cal["tw_last"] and series:
        # 加權是讀穿來的：用同一支 derive() 在本機算，定義與資料池完全相同
        from pool.derive import derive
        try:
            derived = derive(series, tx["v"]["close"], vc_today, cal["tw_last"], days or None)
            derived_via = "direct"
        except Exception as e:  # noqa: BLE001
            notes.append(f"衍生值本機計算失敗：{str(e)[:60]}")
    # 官方 VIX 疑似異常：所有 profile 都要知道，不只盤後總覽（朝邸錄、美台股市、盤中簡報用的是前一交易日的 VIX）
    vn = vix_note(_vix_check_for(out_items, digest, vx.get("asof") if vx.get("status") in DONE else None, now))
    if vn:
        notes.append(vn)
        if vx.get("status") in DONE:
            vx["suspect"] = True                     # 項目照樣提供，但標明不可直接引用
        if derived and derived.get("sigma1_vix_pts") is not None:
            derived = {**derived, "sigma1_vix_pts": None}   # 用異常 VIX 推的一日 1σ 不提供，報告改用 sigma1_rv_pts
    base = None if future else digest
    if rerun and digest:
        try:   # 歷史重跑：快照產生在報告時間之後，它的健康狀態不是當時的狀態，不沿用
            if dt.datetime.fromisoformat(digest["generated_at"]) > now:
                base = None
        except (KeyError, TypeError, ValueError):
            base = None
    health = dict((base or {}).get("health") or {"alert": False, "notes": []})
    if "bad" in health:
        # 資料健康（缺漏、衝突）照沿用；digest 裡的時鐘延遲可能是幾小時前的事件，改由 run_log 時間窗重新判斷
        health["alert"] = bool(health["bad"])
        health["notes"] = [n for n in (health.get("notes") or []) if not n.startswith("時鐘觸發延遲")]
        health["clock_late"] = bool(clock_late)
    if clock_late:
        health["alert"] = True
        health["notes"] = [n for n in clock_late if n not in (health.get("notes") or [])] + list(health.get("notes") or [])
    if late_filled:
        health["alert"] = True
        health["notes"] = [f"資料池排程失靈但已補齊（{'、'.join(late_filled)} 在預計公布後 {LATE_MIN} 分鐘內沒有排程執行紀錄，"
                           f"目前資料已齊）"] + list(health.get("notes") or [])
    if late:
        health["alert"] = True
        health["notes"] = [f"資料池未按時更新（{'、'.join(late)} 已過預計公布時間 {LATE_MIN} 分鐘仍未取得目標資料日的資料池值，"
                           f"資料池在預計公布後 {LATE_MIN} 分鐘內沒有執行紀錄），最後執行於 "
                           f"{last_run.isoformat(timespec='minutes') if last_run else '無紀錄'}"] + list(health.get("notes") or [])
    result = {
        "snapshot_id": (digest or {}).get("snapshot_id"), "generated_at": (digest or {}).get("generated_at"),
        "profile": a.profile, "date": a.date, "read_at": now.isoformat(timespec="seconds"),
        "calendar": {k: v for k, v in cal.items() if not k.startswith("_")},
        "items": out_items,
        "derived": derived,
        "derived_via": derived_via,
        "taiex_hist": hist,
        "taiex_hist_cols": ["date", "open", "high", "low", "close"],
        "health": health,
        "read": {"exit": ex, "via_direct": via_direct, "missing": missing, "late": late, "late_filled": late_filled,
                 "optional_direct": opt_direct, "optional_missing": opt_missing,
                 "optional_failed_in_window": opt_in_window, "optional_window_unknown": opt_unknown,
                 "optional_reasons": opt_reason, "notes": notes,
                 **({"no_session": no_session} if no_session else {}),
                 **({"rerun": True, "not_available_then": na_then} if rerun else {})},
    }
    Path(a.out).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", "utf-8")

    print(f"資料池快照 {result['snapshot_id'] or '無'}｜產生 {result['generated_at'] or '無'}｜報告日 {a.date}｜結束碼 {ex}")
    print("項目｜狀態｜資料日｜取得｜來源｜數值")
    for n in prof["need"]:
        e = out_items[n]
        b = brief(n, e) + ("（疑似異常，勿引用）" if e.get("suspect") else "")
        print(f"{n}｜{e.get('status', '?')}｜{e.get('asof') or '-'}｜{e.get('via', '-')}｜{e.get('src_zh', '-')}｜{b}")
    d = result["derived"]
    if d:
        tag = "（讀穿資料本機計算）" if derived_via == "direct" else ""
        print(f"衍生{tag}：rv20={d['rv20_annual_pct']}% 1σ(rv)={d['sigma1_rv_pts']} 1σ(vix)={d['sigma1_vix_pts']}")
    elif a.profile != "midday":
        notes.append("衍生值未提供（加權資料非資料池當日版本）")
    for n in notes:
        print("備註：" + n)
    if via_direct:
        print("讀穿補齊：" + "、".join(via_direct))
    if missing:
        print("缺：" + "、".join(missing))
    if na_then:
        print("歷史重跑當時不可得（不讀穿）：" + "、".join(na_then))
    if no_session:
        print("夜盤未開盤（no_session，不沿用舊值）：" + "、".join(no_session))
    if opt_in_window:
        print("選用項目在取價時窗內取得失敗（報告會自動標缺項，不得手動補價）：" +
              "、".join(f"{n}（{opt_reason[n][:80]}）" for n in opt_in_window))
    if opt_unknown:
        print("選用項目未取得（判斷不了取價時窗）：" + "、".join(f"{n}（{opt_reason[n][:80]}）" for n in opt_unknown))
    if rest := [n for n in opt_missing if n not in opt_in_window and n not in opt_unknown]:
        print("選用項目未取得（時窗外，不必補抓）：" + "、".join(rest))
    if result["health"] and result["health"].get("alert"):
        print("警示：health.alert=true；" + "；".join(result["health"].get("notes", [])[:2]))
    return ex


if __name__ == "__main__":
    sys.exit(main())
