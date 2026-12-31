"""對帳式執行：只補「已到預計公布時間、但還不是 ok」的項目。

用法：python -m pool.run [--now ISO] [--date YYYY-MM-DD] [--items a,b] [--force] [--recheck]
                         [--data-dir DIR] [--trigger NAME] [--scheduled-for ISO]
"""
from __future__ import annotations
import argparse
import datetime as dt
import math
import sys
import time
from pathlib import Path
from . import calendar as cal_mod, digest as dg, fm_mirror, history, idx_weights, tx_legs
from .derive import derive
from .optstruct import series_row as _opt_row
from .http import Http
from .sources import Ctx
from .store import Store, value_sha256
from .util import iso, parse_date

DONE = ("ok", "conflict")
# 寫進序列的欄位（availability 記 series_sha256，歷史重跑據此核對序列現值是不是當時那一版）
SERIES_FIELDS = {"taiex": ("open", "high", "low", "close", "turnover_bn")}
TIMEOUT_H = 4   # 過預計公布時間 4 小時仍未公布，由 pending 改標 missing（會觸發警示）
CLOCK_LATE_MIN = 30   # 時鐘觸發的執行晚於時段這麼多分鐘，health 標警示
PRIOR_KEEP = 5        # digest 項目保留同一資料日的前幾版值（修訂前），供歷史重跑取當時那一版


def load_days(http, store: Store, today: dt.date, refresh: bool = False, notes: list | None = None):
    """交易日曆：本機夠新就直接用，否則重抓。

    重抓成功而且完整時，用 replace_range 替換整個索取區間：來源撤回的日期要跟著消失。
    原本用 upsert 只覆蓋同日期，撤回的日期會留在本機檔案裡，下一次讀取又回到舊日期
    （2026-12-12 GitHub 品質評估 P2-05）。下載結果不完整就保留前版並標示資料待確認。"""
    def _note(msg):
        if notes is not None:
            notes.append(msg)
    rows = store.rows("tw_calendar")
    days = sorted(parse_date(r["date"]) for r in rows)
    age = store.age_days("tw_calendar")
    # 首尾日期夠不代表內容還新：來源事後修正過的日子不會自己浮出來，所以超過 CAL_MAX_AGE_DAYS 就主動重抓
    stale = age is not None and age > cal_mod.CAL_MAX_AGE_DAYS
    if refresh or stale or not cal_mod.enough(days, today, back=cal_mod.POOL_BACK):
        try:
            got = cal_mod.fetch_days(http, today)
        except Exception as ex:  # noqa: BLE001
            got = None
            _note(f"交易日曆重抓失敗（{type(ex).__name__}），沿用本機前版，資料待確認")
        if got is not None:
            rng = cal_mod.replaceable(got, today)
            if rng:
                store.replace_range("tw_calendar", [{"date": iso(d)} for d in got], iso(rng[0]), iso(rng[1]))
                days = sorted(set(parse_date(r["date"]) for r in store.rows("tw_calendar")))
            else:
                _note(f"交易日曆下載結果不完整（{len(got)} 天），保留本機前版，資料待確認")
        if not days:   # 完全沒有日曆：退而用「週一至週五」，國定假日會誤判，健康檢查會標註
            days = [today - dt.timedelta(days=60) + dt.timedelta(days=i) for i in range(160)]
            days = [d for d in days if d.weekday() < 5]
            _note("沒有交易日曆，暫以週一至週五推算，國定假日會誤判")
    return days


def _pos(x) -> bool:
    """正的有限實數（布林不算）。"""
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def _same_num(a, b) -> bool:
    """兩個值當作數字看是否相同（字串、浮點混用都可）；不能轉成數字就算不同。"""
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def night_close_row(nv: dict, dv: dict, asof: str, cal: list) -> dict | None:
    """tx_night_close 的一列；不合規回 None。
    夜盤歸屬日必須恰好是資料日 asof 在交易日曆上的下一個交易日（tx_day 沿用舊值時不會把別天的夜盤寫到舊日期上）。
    同契約：day_close＝tx_day 收盤，ref＝close。
    換月（每月結算日當天早上，夜盤近月已換到次月、tx_day 還是到期月）：day_close＝夜盤收盤−漲跌，
    也就是夜盤那個契約自己的前一日盤結算價，ref＝settle。期交所 2017-06～2026-12 共 2,321 天逐日核對，
    「夜盤收盤−漲跌」和同契約前一日結算價完全相同；結算價和收盤價的差 95% 在 14 點以內。"""
    nxt = next((d for d in sorted(cal) if d > asof), None)
    if not nxt or str(nv.get("trading_date", "")) != nxt or not nv.get("contract") or not dv.get("contract") or not _pos(nv.get("close")):
        return None
    if nv["contract"] == dv["contract"]:
        ref, src = dv.get("close"), "close"
    else:
        chg = nv.get("chg")
        if isinstance(chg, bool) or not isinstance(chg, (int, float)) or not math.isfinite(chg):
            return None
        ref, src = round(nv["close"] - chg, 2), "settle"
    if not _pos(ref):
        return None
    return {"date": asof, "trading_date": nv["trading_date"], "contract": nv["contract"], "day_close": ref, "px": nv["close"], "ref": src}


def update_series(store: Store, items: dict, side: dict, now_iso: str, wall_iso: str | None = None) -> list:
    """把本次取得的值寫進各序列。回傳寫入失敗的序列清單（每筆含序列名、原因與該序列最後一筆的日期）。

    原本失敗只往錯誤輸出印一行，最新摘要照常更新、健康檢查也沒有警示，下游分不出哪一個序列沒跟上
    （2026-12-12 第二次稽核 01）。失敗要能被看見，而且不影響其他獨立項目照常更新。"""
    errs: list = []

    def _last_date(name):
        try:
            rows = store.rows(name)
        except OSError:
            return ""
        return rows[-1]["date"] if rows else ""

    def _report(name, reason):
        if any(x["series"] == name for x in errs):      # 同一序列一次只報一筆（寫入失敗已報就不再報不一致）
            return
        errs.append({"series": name, "error": reason, "last_ok": _last_date(name)})
        print(f"[序列] {name} 未同步：{reason}", file=sys.stderr)

    def _fail(name, ex):
        _report(name, f"{type(ex).__name__}：{str(ex)[:80]}")

    def _verify(name, asof, want):
        """寫入後回讀：該日的序列值要和摘要值一致。寫入沒丟例外卻沒寫進去（或寫到別的值）也會被抓到。
        每次執行都會重寫並重驗，所以重試成功而且數值一致後，警示自然解除（2026-12-12 第三、四次稽核 01）。"""
        if any(x["series"] == name for x in errs):
            return
        try:
            row = next((r for r in store.rows(name) if r["date"] == asof), None)
        except Exception as ex:  # noqa: BLE001
            return _fail(name, ex)
        if row is None:
            return _report(name, f"摘要已有 {asof} 的值，序列沒有該日")
        diff = [f"{k} 摘要 {want[k]}、序列 {row.get(k)}" for k in sorted(want, key=lambda c: not c.endswith("close"))
                if not (row.get(k) in ("", None) if want[k] is None else _same_num(want[k], row.get(k)))]   # 收盤欄排最前
        if diff:
            _report(name, f"摘要與序列不一致（{asof}）：" + "；".join(diff[:4]) + ("…" if len(diff) > 4 else ""))

    g = lambda n: items.get(n, {}) if items.get(n, {}).get("status") in DONE else None
    if side.get("taiex_hist") and g("taiex"):
        # 側帶的加權歷史只在主項目通過檢核後才寫，而且逐列檢核：收盤不是正的有限數就略過（#23 第 4 項：
        # 原本在主項目驗證前寫入，收盤 0 會讓 RV20 除以零）
        ok = [r for r in side["taiex_hist"] if _pos(r[4]) and all(x is None or _pos(x) for x in r[1:4])]
        if len(ok) != len(side["taiex_hist"]):
            print(f"[序列] taiex_hist 略過 {len(side['taiex_hist']) - len(ok)} 列無效值", file=sys.stderr)
        if ok:
            store.upsert("taiex_daily", [dict(zip(("date", "open", "high", "low", "close", "turnover_bn"), r)) for r in ok])
    if (e := g("taiex")):
        v = e["v"]
        store.upsert("taiex_daily", [{"date": e["asof"], "open": v["open"], "high": v["high"], "low": v["low"], "close": v["close"], "turnover_bn": v["turnover_bn"]}])
        if None not in (v["open"], v["high"], v["low"]):
            row = {"date": e["asof"], "open": v["open"], "high": v["high"], "low": v["low"], "close": v["close"]}
            try:                        # 新增序列的讀寫失敗不得中止其他序列，但要列進回報（不能只印到執行紀錄）
                store.upsert("taiex_long", [row])
            except Exception as ex:  # noqa: BLE001
                _fail("taiex_long", ex)
            _verify("taiex_long", e["asof"], {k: x for k, x in row.items() if k != "date"})
    if (e := g("sector_idx")):
        row = None
        try:
            row = {"date": e["asof"], **{f"{k}_{f}": x[src] for k, x in e["v"].items()
                                         for f, src in (("close", "close"), ("pct", "chg_pct"))}}
            store.upsert("sector_daily", [row])
        except Exception as ex:  # noqa: BLE001
            _fail("sector_daily", ex)
        if row:
            _verify("sector_daily", e["asof"], {k: x for k, x in row.items() if k != "date"})
    if (e := g("inst_spot")):
        v = e["v"]
        store.upsert("inst_daily", [{"date": e["asof"], "foreign_bn": v["foreign_bn"], "trust_bn": v["trust_bn"], "dealer_bn": v["dealer_bn"], "total_bn": v["total_bn"]}])
    if (e := g("fut_inst")):
        v = e["v"]
        store.upsert("fut_oi", [{"date": e["asof"], "foreign_net_oi": v["foreign"]["net_oi"], "trust_net_oi": v["trust"]["net_oi"], "dealer_net_oi": v["dealer"]["net_oi"]}])
    if (e := g("pc_ratio")):
        v = e["v"]
        store.upsert("opt_pc", [{"date": e["asof"], "pc_oi_pct": v["oi_pct"], "pc_vol_pct": v["vol_pct"], "put_oi": v["put_oi"], "call_oi": v["call_oi"]}])
    if (e := g("vix")):
        v = e["v"]
        store.upsert("vix_daily", [{"date": e["asof"], "close": v["close"], "close_1min_avg": v["close_1min_avg"]}])
    if (e := g("fut_flow")):
        store.upsert("fut_flow", [{"date": e["asof"], **e["v"]}])
    if (e := g("fut_retail")):
        v = e["v"]
        store.upsert("retail_daily", [{"date": e["asof"], **{f"{k}_{f}": v[k][src] for k in ("tx", "mtx", "tmf")
                                       for f, src in (("inst_net", "inst_net_oi"), ("oi", "market_oi"), ("retail_pct", "retail_pct"))}}])
    if (e := g("margin")):
        v = e["v"]
        store.upsert("margin_daily", [{"date": e["asof"], "balance_bn": v["balance_bn"], "short_balance": v["short_balance"]}])
    if (e := g("tx_night_live")):
        try:                            # 判決層第 2 版估夜盤占比要用到的逐日紀錄
            store.upsert("tx_night_live", [{"date": e["asof"], **{k: e["v"].get(k) for k in
                                            ("contract", "price", "time", "volume", "day_close", "fetched_at")}}])
        except Exception as ex:  # noqa: BLE001
            _fail("tx_night_live", ex)
    if (nt := g("tx_night")) and (dy := g("tx_day")):
        try:                            # 八成圖卡早上版：夜盤 05:00 收盤與同契約的前一日盤參考價，一天一列（夜盤開始日為鍵）
            row = night_close_row(nt["v"], dy["v"], dy["asof"], [r["date"] for r in store.rows("tw_calendar")])
            if row:
                # first_ok_at 綁在「這一組數值」上：契約、夜盤價或參考價任一改變（夜盤價事後被修訂）就重設為修訂時刻。
                # 原本只靠 availability 的 date+item 記第一次取得時間，07:50 之後改過的夜盤價會沿用修訂前的時間，
                # 判決層會把截止後才知道的價格當成截止前已知（2026-12-12 GitHub 品質評估 P1-03）。
                old_n = next((r for r in store.rows("tx_night_close") if r["date"] == row["date"]), None)
                same_n = (old_n and old_n.get("contract") == str(row["contract"])
                          and _same_num(old_n.get("px"), row.get("px"))
                          and _same_num(old_n.get("day_close"), row.get("day_close"))
                          and old_n.get("ref") == str(row.get("ref")) and old_n.get("first_ok_at"))
                row["first_ok_at"] = (old_n["first_ok_at"] if same_n
                                      else (wall_iso or cal_mod.now_tw().isoformat()))
                store.upsert("tx_night_close", [row])
        except Exception as ex:  # noqa: BLE001
            _fail("tx_night_close", ex)
    if (e := g("tx_day")) and (f := (e.get("v") or {}).get("final")):
        try:                            # 月結算日的最後結算價留成序列：當晚沒抓到、事後補跑該日（--date）也能讓命題帳本補結（#422）
            # first_ok_at 用實際時鐘（--date 補跑時 now 是該日 18:00 的視角，不能拿來當取得時間），同一筆值重寫時保留第一次
            old = next((r for r in store.rows("tx_final") if r["date"] == e["asof"]), None)
            same = old and old["contract"] == str(f["contract"]) and _same_num(old["settle"], f["settle"]) and old.get("first_ok_at")
            first = old["first_ok_at"] if same else (wall_iso or cal_mod.now_tw().isoformat())
            store.upsert("tx_final", [{"date": e["asof"], "contract": f["contract"], "settle": f["settle"], "src": e.get("src", ""),
                                       "first_ok_at": first}])
        except Exception as ex:  # noqa: BLE001
            _fail("tx_final", ex)
    if (e := g("opt_struct")):
        store.upsert("opt_struct", [_opt_row(e["asof"], e["v"])])
    # 逐項可用時間（DP-1）：每個帶 available_at 的完成項目都送一列。本輪實際抓到的（_obs，含值沒變）是新觀測；
    # 沿用前一輪的標 _reuse，只在 availability 完全沒有這個鍵時補寫（前一輪寫入失敗，第 2 輪覆核 #41 指正 2），
    # 已有任何一版就不追加（同時間戳的舊值也不會排到新版後面，第 3 輪覆核 #45 指正 3）。now_iso 不用於可用時間。
    # 寫入後對齊 digest：append_availability 判斷最新一版就是這個值（same）才沿用那一版的取得時間與補跑標記；
    # 最新一版是舊列（沒有雜湊）時 digest 不給可用時間；是別的值時保留這個值自己的時間（第 3 輪指正 2）
    obs = {n: e for n, e in items.items() if e.get("status") in DONE and e.get("asof") and e.get("available_at")}
    avail = []
    for n, e in obs.items():
        row = {"date": e["asof"], "item": n, "seen_at": e["available_at"], "pub_at": e.get("pub_at") or "",
               "src": e.get("src", ""), "value_sha256": value_sha256(e.get("v")), "backfill": bool(e.get("backfill")),
               "_value": e.get("v"), "_reuse": not e.get("_obs")}
        if e.get("_obs") and e.get("_seen"):
            row["_seen_obs"] = e["_seen"]
        flds = SERIES_FIELDS.get(n)
        if flds and isinstance(e.get("v"), dict):
            row["series_sha256"] = value_sha256({f: e["v"].get(f) for f in flds})
        avail.append(row)
    if avail:
        try:
            eff: dict = {}
            today = dt.date.fromisoformat(wall_iso[:10]) if wall_iso else None
            store.append_availability(avail, today=today, effective=eff)
            for n, e in obs.items():
                x = eff.get((e["asof"], n))
                if x is None:
                    continue
                r = x["row"]
                if not r.get("value_sha256"):
                    e.pop("available_at", None)        # 舊列沒有真實取得時間：digest 也不給可用時間（回放判為當時不可得）
                    e.pop("backfill", None)
                elif x["same"]:
                    e["available_at"] = r["seen_at"]
                    if r.get("backfill") == "true":
                        e["backfill"] = True
                    else:
                        e.pop("backfill", None)
        except Exception as ex:  # noqa: BLE001
            _fail("availability", ex)
    return errs


def run(http, store: Store, now: dt.datetime, *, only=None, force=False, recheck=False, trigger="manual",
        scheduled_for=None, catalog=None, date=None, backfill=False, clock=None) -> dict:
    """backfill：用 --date 補跑（取得的值在 digest 與 availability 標 backfill，證據級別 L1）。
    clock：實際時鐘（測試注入用；預設台灣時間 now_tw）。可用時間一律取實際時鐘，不用視角時間 now。"""
    t0 = time.time()
    clock = clock or cal_mod.now_tw
    # 保留小數秒：截到整秒會把 16:40:00.9 記成 16:40:00，截稿後才拿到的值被當成準時
    wall = lambda: clock().isoformat()   # noqa: E731
    cat = catalog or dg.load_catalog()
    policy = cat.get("source_policy", "official_first")
    cal_notes: list = []
    days = load_days(http, store, now.date(), notes=cal_notes)
    cal = cal_mod.compute(now, days)
    # 05:12 修訂重抓要查的是「原時段當下的目標日」。執行延遲到目標日已換（過了下一個收盤）就略過，
    # 否則會把當天的資料當成修訂重抓，前一交易日的修訂反而沒查到。目標日沒變就照常重抓，不論晚多久。
    skip_recheck = bool(recheck and scheduled_for
                        and cal_mod.compute(cal_mod.parse_now(scheduled_for), days)["tw_last"] != cal["tw_last"])
    if skip_recheck:
        recheck = False
    old = store.read_digest() or {}
    old_items = old.get("items", {})
    ctx = Ctx(http=http, cal=cal, now=now, days=days, series=store)
    items, notes, recheck_failed = {}, list(cal_notes), []
    if skip_recheck:
        notes.append(f"修訂重抓略過（應於 {scheduled_for[5:16].replace('T', ' ')} 執行，執行時目標日已換），前一交易日的修訂未檢查")
    for name, cfg in cat["items"].items():
        tgt = dg._target(cfg["group"], cal)
        prev = old_items.get(name)
        asked = only is None or name in only
        due = cal_mod.due_at(cfg["group"], cfg["due"], cal)
        done = prev and prev.get("status") in DONE and prev.get("asof") == tgt
        again = force and asked or (recheck and cfg.get("key") and cfg["group"] == "tw_close" and asked)
        if done and not again:
            items[name] = prev
            ctx.items[name] = prev
            continue
        if now < due and not force:
            e = {"status": "pending", "asof": None}
        elif not asked:
            e = prev if prev else {"status": "pending", "asof": None}
        else:
            e = dg.resolve(name, cfg, ctx, policy)
            seen = wall()                       # 這個項目抓取完成的當下（可用時間；不用該輪開跑時間）
            if e["status"] not in DONE and done:
                # 重抓（修訂偵測或強制）失敗時沿用原值，不讓暫時性的連線問題蓋掉已取得的資料
                notes.append(f"{name} 重抓失敗，沿用原值")
                if recheck and cfg.get("key") and cfg["group"] == "tw_close":
                    recheck_failed.append(name)
                e = prev
            elif e["status"] == "pending" and now > due + dt.timedelta(hours=cfg.get("timeout_h", TIMEOUT_H)):
                h = cfg.get("timeout_h", TIMEOUT_H)
                if cfg["group"] == "tw_night":
                    # 夜盤歸屬日 N 過了期限，各來源都還沒有 N 的盤後列（pending＝全部來源 NotYet，沒有連線或格式錯誤）：
                    # 颱風等臨時停止交易、或日曆列為交易日但實際休市，夜盤沒有開。標 no_session，不沿用舊值
                    # （#23 第 6 項，DP-4）。之後每一輪仍會重抓，來源晚到就改回 ok
                    e = {"status": "no_session", "asof": tgt,
                         "notes": [f"{tgt} 沒有夜盤盤後列（逾預計時間 {h} 小時），視為未開盤，不沿用舊值"]}
                    notes.append(f"{name}：{tgt} 沒有夜盤（no_session）")
                else:
                    e = {**e, "status": "missing", "notes": e.get("notes", []) + [f"逾預計時間 {h} 小時仍未公布"]}
            if e is prev:
                pass
            elif e["status"] in DONE:
                e["fresh"] = not done
                # 本輪實際抓到的值都是新觀測（值沒變也算）：修訂值第一次寫 availability 失敗時，下一輪重抓到同值仍會補記
                # （第 4 輪覆核 #48 指正 1）；沿用前一輪的項目才標 _reuse
                e["_obs"] = True
                e["_seen"] = seen                  # 本輪實際抓取完成的時鐘（值沒變時 available_at 沿用舊版，順序倒置時才用它）
                changed = not done or prev.get("v") != e["v"]
                if done and changed:
                    e["rev"] = prev.get("rev", 0) + 1
                    notes.append(f"{name} 修訂（rev {e['rev']}）")
                elif done:
                    e["rev"] = prev.get("rev", 0)
                # 可用時間綁在「這一版值」上：首次取得與修訂記本次抓取完成的實際時鐘；值沒變沿用前一版的時間與補跑標記
                if changed:
                    e["available_at"] = seen
                    if backfill:
                        e["backfill"] = True
                    if done and prev.get("available_at"):
                        # 同一資料日的前幾版留在 prior（最多 PRIOR_KEEP 版）：歷史重跑依可用時間取「當時那一版」（DP-2）。
                        # 建置前沒有可用時間的舊版不留（回放用不到）
                        old_v = {k: prev[k] for k in ("v", "src", "status", "xcheck", "alt", "available_at", "backfill", "rev")
                                 if k in prev}
                        e["prior"] = (list(prev.get("prior") or []) + [old_v])[-PRIOR_KEEP:]
                else:
                    for k in ("available_at", "backfill", "prior"):
                        if k in prev:
                            e[k] = prev[k]
        if e["status"] not in DONE + ("no_session",) and prev and prev.get("status") in DONE and prev.get("asof") != tgt:
            e["prev"] = {k: prev[k] for k in ("asof", "v", "src") if k in prev}
        items[name] = e
        ctx.items[name] = e
    if recheck:
        # 修訂重抓成功＝每個關鍵 tw_close 項目都有原目標日的有效值；本來就沒抓到、這次仍缺的也算失敗，
        # 讓 05:12 的備援再補一次
        for name, cfg in cat["items"].items():
            e = items.get(name) or {}
            if (cfg.get("key") and cfg["group"] == "tw_close" and name not in recheck_failed
                    and (e.get("status") not in DONE or e.get("asof") != dg._target(cfg["group"], cal))):
                recheck_failed.append(name)
    series_errors = update_series(store, items, ctx.side, now.isoformat(timespec="seconds"), wall_iso=wall()) or []
    for e in series_errors:
        notes.append(f"序列 {e['series']} 未同步（{e['error']}），最後一筆 {e['last_ok'] or '無'}，請勿採用該序列")
    tc = items.get("taiex", {}).get("v", {}).get("close") if items.get("taiex", {}).get("status") in DONE else None
    vc = items.get("vix", {}).get("v", {}).get("close") if items.get("vix", {}).get("status") in DONE else None
    derived = derive(store.rows("taiex_daily"), tc, vc, cal["tw_last"], days)
    # 外資期貨估計成本、VIX 一年百分位要長序列：太短就先回補（同一天只試一次，失敗不影響其他項目）
    if items.get("fut_flow", {}).get("status") in DONE or items.get("vix", {}).get("status") in DONE:
        history.ensure(http, store, parse_date(cal["tw_last"]), now.date())
    # 補抓程序的讀寫與解析錯誤一律隔離：既有項目與衍生值不受影響
    if items.get("taiex", {}).get("status") in DONE:
        try:
            history.ensure_taiex_long(http, store, parse_date(cal["tw_last"]), sleep=getattr(http, "pause", 1.0))
        except Exception as e:  # noqa: BLE001
            print(f"[回補] taiex_long 例外：{type(e).__name__}：{str(e)[:80]}", file=sys.stderr)
    try:
        idx_weights.ensure(http, store, now.date())
    except Exception as e:  # noqa: BLE001
        print(f"[權重] 例外：{type(e).__name__}：{str(e)[:80]}", file=sys.stderr)
    # 判決層要的 FinMind 原始資料：用 Sponsor 權杖鏡像到 series/fm_*.csv（沒有有效權杖就不抓，不走匿名）
    try:
        fm_mirror.ensure(http, store, parse_date(cal["tw_last"]), sleep=getattr(http, "pause", 1.0))
    except Exception as e:  # noqa: BLE001
        print(f"[鏡像] 例外：{type(e).__name__}", file=sys.stderr)
    # 盤前信 H6 要的大台多空口數與調整結算日：缺了才抓，失敗只記在 logs/tx_legs.json，不影響其他項目
    try:
        tx_legs.ensure(http, store, parse_date(cal["tw_last"]))
    except Exception as e:  # noqa: BLE001
        print(f"[H6 資料] 例外：{type(e).__name__}：{str(e)[:80]}", file=sys.stderr)
    txd = items.get("tx_day", {})
    settle = txd.get("v", {}).get("settle") if txd.get("status") in DONE and txd.get("asof") == cal["tw_last"] else None
    derived["fi_cost"] = history.fi_cost(store.rows("fut_flow"), cal["tw_last"], settle)
    derived["vix_rank"] = history.vix_rank(store.rows("vix_daily"), cal["tw_last"], derived.get("rv20_annual_pct"))
    filled = sum(1 for e in items.values() if e.get("fresh"))
    for e in items.values():
        e.pop("fresh", None)
        e.pop("_obs", None)
        e.pop("_seen", None)
    bad = [n for n, e in items.items() if cat["items"][n].get("key") and e["status"] in ("missing", "conflict")]
    delay = ""
    if scheduled_for:
        delay = round((now - cal_mod.parse_now(scheduled_for)).total_seconds() / 60, 1)
    # 時鐘觸發卻晚到，代表 clock.yml 的鏈出了問題；GitHub 自己的 cron（備援）本來就會晚，不列入
    late = trigger == "clock" and delay != "" and delay > CLOCK_LATE_MIN
    # bad 與 clock_late 分開存：報告端可只沿用資料健康狀態，時鐘延遲改依 run_log 的時間窗判斷
    if getattr(http, "token_state", "none") == "invalid":
        notes.append(f"FinMind 金鑰被拒（{getattr(http, 'token_reason', '原因不明')}），本次改用免金鑰額度")
    health = {"alert": bool(bad) or late or bool(series_errors), "bad": bad, "clock_late": late,
              "series_errors": series_errors, "token": getattr(http, "token_state", "none"),
              "notes": notes + [f"{n}：{items[n]['status']}" for n in bad]
              + ([f"時鐘觸發延遲 {delay} 分（應於 {scheduled_for[11:16]} 執行）"] if late else [])}
    out = {"schema": cat["schema"], "generated_at": now.isoformat(timespec="seconds"),
           "snapshot_id": dg.snapshot_id(items, derived),
           "calendar": {k: v for k, v in cal.items() if not k.startswith("_")},
           "items": items, "derived": derived, "health": health}
    # 沒有任何變動就不覆寫，避免每次都產生無意義的提交
    if old and old.get("snapshot_id") == out["snapshot_id"] and old.get("health") == health:
        changed = False
    else:
        store.write_digest(out, cal["tw_last"])
        changed = True
    cnt = lambda s: sum(1 for e in items.values() if e["status"] == s)
    store.log_run({"run_at": now.isoformat(timespec="seconds"), "trigger": trigger, "scheduled_for": scheduled_for or "",
                   "delay_min": delay, "filled": filled,
                   "pending": cnt("pending"), "missing": cnt("missing"), "conflict": cnt("conflict"),
                   "seconds": round(time.time() - t0, 1), "note": _recheck_tag(recheck, skip_recheck, recheck_failed) + ";".join(notes)[:120]})
    out["_changed"] = changed
    return out


def _recheck_tag(recheck, skipped, failed) -> str:
    """run_log note 開頭的修訂重抓結果（備援檢查據此判斷 05:12 是否真的查完；不放進截斷範圍）。"""
    if skipped:
        return "recheck=skipped;"
    if recheck:
        return f"recheck=failed:{','.join(failed)};" if failed else "recheck=ok;"
    return ""


def sched_from_cron(cron: str, now: dt.datetime) -> str:
    """cron（UTC，固定分與時）→ 最近一次應觸發的台灣時間。"""
    mi, hr = (int(x) for x in cron.split()[:2])
    u = now.astimezone(dt.timezone.utc)
    s = u.replace(hour=hr, minute=mi, second=0, microsecond=0)
    if s > u:
        s -= dt.timedelta(days=1)
    return s.astimezone(cal_mod.TZ).isoformat(timespec="seconds")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pool.run")
    ap.add_argument("--now")
    ap.add_argument("--date")
    ap.add_argument("--items")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--recheck", action="store_true")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--trigger", default="manual")
    ap.add_argument("--scheduled-for")
    ap.add_argument("--cron", help="排程觸發時帶入 cron 字串，用來計算排程延遲")
    a = ap.parse_args(argv)
    now = cal_mod.parse_now(a.now) if a.now else cal_mod.now_tw()
    if a.date:   # 指定日期：以該日 18:00 的視角重算
        now = dt.datetime.combine(parse_date(a.date), dt.time(18, 0), cal_mod.TZ)
    if a.cron and not a.scheduled_for:
        a.scheduled_for = sched_from_cron(a.cron, now)
    store = Store(a.data_dir)
    http = Http()
    out = run(http, store, now, only=set(a.items.split(",")) if a.items else None, force=a.force, recheck=a.recheck,
              trigger=a.trigger, scheduled_for=a.scheduled_for, backfill=bool(a.date))
    s = {k: sum(1 for e in out["items"].values() if e["status"] == k) for k in ("ok", "conflict", "pending", "missing")}
    print(f"snapshot {out['snapshot_id']} {s} alert={out['health']['alert']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
