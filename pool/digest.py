"""依目錄逐項解析、雙來源比對、組出 digest。"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path
from . import calendar as cal_mod, optstruct, txo as txo_mod, validate
from .derive import derive
from .http import HttpStatus
from .sources import Ctx, bot, cboe, finmind, taifex, tpex, twse, ustreasury
from .util import NotYet, SourceError, iso, parse_date

CATALOG = Path(__file__).with_name("catalog.json")


def load_catalog(path=None) -> dict:
    return json.loads(Path(path or CATALOG).read_text("utf-8"))


def _txo_fm(ctx):
    D = ctx.d("tw_last")
    return txo_mod.calc(finmind.txo_rows(ctx), D, ctx.days), D


def _txo_tf(ctx):
    D = ctx.d("tw_last")
    return txo_mod.calc(taifex.txo_rows(ctx), D, ctx.days), D


def _pc_derived(ctx):
    t = ctx.items.get("txo_oi")
    if not t or t.get("status") not in ("ok", "conflict"):
        raise NotYet("txo_oi 尚未就緒")
    s = t["v"]["oi_sum_excl_expiring"]
    return {"oi_pct": round(s["put"] / s["call"] * 100, 2) if s["call"] else None, "vol_pct": None,
            "put_oi": s["put"], "call_oi": s["call"]}, parse_date(t["asof"])


def _closes(ctx, D):
    """加權指數每日收盤 [(日期, 收盤)]：資料池序列＋本次已取得的值；不足 62 個交易日再向 FinMind 取 130 天。"""
    got = {}
    if ctx.series is not None:
        for r in ctx.series.rows("taiex_daily"):
            if r.get("close"):
                got[r["date"]] = float(r["close"])
    for r in ctx.side.get("taiex_hist") or []:
        got[r[0]] = float(r[4])
    e = ctx.items.get("taiex") or {}
    if e.get("status") in ("ok", "conflict") and e.get("asof"):
        got[e["asof"]] = float(e["v"]["close"])
    if iso(D) not in got or sum(1 for d in got if d <= iso(D)) < optstruct.RESID_WIN + 2:
        try:
            for r in finmind._rows(ctx, "TaiwanStockPrice", "TAIEX", D - dt.timedelta(days=130), D + dt.timedelta(days=1)):
                got.setdefault(r["date"], float(r["close"]))
        except Exception:  # noqa: BLE001
            pass   # 歷史不足只影響波動率殘差與已實現波動率，其餘照算
    return sorted(got.items())


def _vix_saved(ctx, D):
    """期交所 VIX 月檔拿不到時：資料池序列加本輪已取得的收盤（同一份官方值，當日可能來自 FinMind 備援）。"""
    got = {r["date"]: float(r["close"]) for r in (ctx.series.rows("vix_daily") if ctx.series is not None else []) if r.get("close")}
    e = ctx.items.get("vix") or {}
    if e.get("status") in ("ok", "conflict") and e.get("asof"):
        got[e["asof"]] = float(e["v"]["close"])
    return sorted((d, v) for d, v in got.items() if d <= iso(D))[-110:]


def _from(ctx, src, fetch):
    """記下期交所是不是連不上。尚未公布、格式不對或口數對不上都不算：那時改用 FinMind 等於自己選邊。"""
    try:
        return fetch()
    except SourceError as e:
        if src is taifex and (isinstance(e, HttpStatus) or str(e).startswith("連線失敗")):
            ctx.side["opt_struct_refused"] = True
        raise


def _opt_struct_fm(ctx):
    """期交所拒絕連線時的備援（2027-01-01）。計算相同，只換來源；結果和期交所版逐欄核對相同的日期見 docs/OPT_STRUCT.md。"""
    if not ctx.side.get("opt_struct_refused"):
        raise NotYet("期交所連得上，不改用 FinMind")
    return _opt_struct(ctx, finmind, _vix_saved)


def _opt_struct(ctx, src=taifex, vix_hist=taifex.vix_history):
    """選擇權籌碼與波動結構：當日與前一交易日的逐履約價行情＋三大法人買賣權分計＋台指 VIX 與加權歷史。"""
    D, P = ctx.d("tw_last"), ctx.d("tw_prev")
    # 項目一旦標 ok 當天就不再重算，所以資料日當天 17:30 以前寧可等下一個時段，也不把缺一塊的結果定下來；
    # 17:30 之後（含盤後總覽的讀穿）才接受不完整的結果
    now = ctx.now if ctx.now.tzinfo else ctx.now.replace(tzinfo=cal_mod.TZ)
    early = now < dt.datetime.combine(D, dt.time(17, 30), cal_mod.TZ)
    cur = _from(ctx, src, lambda: src.opt_chain(ctx, D))
    try:
        prev = src.opt_chain(ctx, P)
    except (NotYet, SourceError):
        if early:
            raise NotYet("前一交易日選擇權行情暫時取不到，下一個時段再試") from None
        prev = None           # 取不到前一日：未平倉增減為空，其餘照算
    inst = _from(ctx, src, lambda: src.opt_inst_range(ctx, P, D))
    vix_rows = vix_hist(ctx, D)
    if early and not any(r[0] == iso(D) for r in vix_rows):
        raise NotYet("台指 VIX 當日值尚未取得，下一個時段再試")
    v = optstruct.calc(cur, prev, inst, D, P, ctx.days, vix_rows, _closes(ctx, D))
    if v["flow"] is None:
        raise NotYet("選擇權法人買賣權分計不完整")
    ref = _oi_reference(ctx, iso(D))
    if src is finmind and ref and ref[0].startswith("FinMind"):
        ref = None                            # 行情也是 FinMind，自己比自己不算獨立對帳
    v["oi"]["pc_ref"] = ref[0] if ref else None
    if ref is None:
        # 沒有獨立來源可對帳（官方賣權買權比還沒公布，逐履約價也只有期交所這一份）：17:30 前等下一個時段；
        # 之後照常發布，但 pc_match 留空，表示未經獨立對帳（Codex #10 指正 1）
        if early:
            raise NotYet("未平倉合計暫無獨立來源可對帳，下一個時段再試")
        v["oi"]["pc_match"] = None
        return v, D
    name, put_ref, call_ref = ref
    v["oi"]["pc_match"] = (put_ref == v["oi"]["put_oi"] and call_ref == v["oi"]["call_oi"])
    if not v["oi"]["pc_match"]:
        # 逐履約價檔缺列時合計會偏低：不發布（Codex #9 指正 7）。17:30 前等下一個時段，之後標 missing
        why = (f"未平倉合計（賣權 {v['oi']['put_oi']}、買權 {v['oi']['call_oi']}）與{name}口數"
               f"（{put_ref}、{call_ref}）不符")
        if early:
            raise NotYet(why)
        raise SourceError(why)
    return v, D


def _oi_reference(ctx, d: str):
    """未平倉合計的獨立對帳來源：(名稱, 賣權口數, 買權口數) 或 None。
    只採用和 opt_struct（期交所 optDataDown）不同來源的數字，避免同一份缺列檔案自己比自己（Codex #10 指正 1）：
    一、期交所 OpenAPI 公布的賣權買權比；二、txo_oi 取自 FinMind 逐履約價時的合計（排除當日到期，定義相同）。
    pc_ratio 若是由 txo_oi 自算，等同第二項，只在 txo_oi 來自 FinMind 時採用。"""
    done = ("ok", "conflict")
    pc = ctx.items.get("pc_ratio") or {}
    if pc.get("status") in done and pc.get("asof") == d and str(pc.get("src", "")).startswith("TAIFEX:openapi"):
        pv = pc.get("v") or {}
        # 口數缺漏的官方資料不能當參照，改用 FinMind，免得把缺值誤判成對帳不符（Codex #10 第 2 回合指正 3）
        # 布林值也是 int 的子類別，要排除（Codex MROC-178 低等級指正）
        if type(pv.get("put_oi")) is int and type(pv.get("call_oi")) is int:
            return "期交所賣權買權比", pv["put_oi"], pv["call_oi"]
    t = ctx.items.get("txo_oi") or {}
    if t.get("status") in done and t.get("asof") == d and str(t.get("src", "")).startswith("FinMind"):
        s = (t.get("v") or {}).get("oi_sum_excl_expiring") or {}
        if type(s.get("put")) is int and type(s.get("call")) is int:
            return "FinMind 逐履約價合計", s["put"], s["call"]
    return None


REG = {
    "taiex": {"FinMind": finmind.taiex, "TWSE": twse.taiex},
    "sector_idx": {"TWSE": twse.sector_idx},
    "tpex": {"FinMind": finmind.tpex, "TPEx": tpex.tpex},
    "inst_spot": {"TWSE": twse.inst_spot, "FinMind": finmind.inst_spot},
    "fut_inst": {"TAIFEX": taifex.fut_inst, "FinMind": finmind.fut_inst},
    "fut_flow": {"TAIFEX": taifex.fut_flow, "FinMind": finmind.fut_flow},
    "fut_retail": {"TAIFEX": taifex.fut_retail, "FinMind": finmind.fut_retail},
    "opt_inst": {"TAIFEX": taifex.opt_inst, "FinMind": finmind.opt_inst},
    "tx_day": {"TAIFEX": taifex.tx_day, "FinMind": finmind.tx_day},
    "tx_night": {"TAIFEX": taifex.tx_night, "FinMind": finmind.tx_night},
    "tx_night_live": {"TAIFEX": taifex.tx_night_live},
    "txo_oi": {"FinMind": _txo_fm, "TAIFEX": _txo_tf},
    "pc_ratio": {"TAIFEX": taifex.pc_ratio, "derived": _pc_derived},
    "large_traders": {"TAIFEX": taifex.large_traders, "FinMind": finmind.large_traders},
    "vix": {"TAIFEX": taifex.vix, "FinMind": finmind.vix},   # FinMind 備援 2026-12-15 核對 28 日收盤相同後註冊（DP-5）
    "opt_struct": {"TAIFEX": _opt_struct, "FinMind": _opt_struct_fm},
    "margin": {"TWSE": twse.margin, "FinMind": finmind.margin},
    "usd_twd": {"BOT": bot.usd_twd, "FinMind": finmind.usd_twd},
    "us_index": {"FinMind": finmind.us_index},
    "us_stock": {"FinMind": finmind.us_stock},
    "us_vix": {"CBOE": cboe.us_vix, "FinMind": finmind.us_vix},
    "us_yield": {"USTreasury": ustreasury.us_yield, "FinMind": finmind.us_yield},
}
OFFICIAL = {"TWSE", "TAIFEX", "TPEx", "BOT", "USTreasury", "CBOE", "derived"}


def chain(name: str, cfg: dict, policy: str):
    """依來源政策排出 [(vendor, label)]；目錄裡的順序已是 official_first 的結果。"""
    out = []
    for s in cfg["sources"]:
        vendor, _, rest = s.partition(":")
        if vendor in REG[name]:
            out.append((vendor, f"{vendor}:{rest.split('(')[0].split('?')[0]}"))
    if policy == "finmind_first":
        out.sort(key=lambda t: t[0] != "FinMind")
    return out


def _get(v, path):
    for p in path.split("."):
        v = v[p]
    return v


def _target(group: str, cal: dict):
    return {"tw_close": cal["tw_last"], "tw_night": cal["_night_trade"], "us_close": cal["us_last"]}[group]


def resolve(name: str, cfg: dict, ctx: Ctx, policy: str) -> dict:
    """回傳項目 entry。成功＝ok／conflict；否則 pending／missing。"""
    results, errors, notyet = [], [], 0
    for vendor, label in chain(name, cfg, policy):
        fn = REG[name][vendor]
        try:
            v, asof = fn(ctx)
            if isinstance(v, dict) and "_src" in v:   # 來源函式改走備援網址時，回報實際來源
                v = dict(v)
                label = v.pop("_src")
            miss = None
            if isinstance(v, dict) and "_missing_ids" in v:   # 同組美股過期限後剔除的代號（DP-3），放在項目層
                v = dict(v)
                miss = v.pop("_missing_ids")
            validate.check(name, v, cfg)
            results.append({"vendor": vendor, "label": label, "v": v, "asof": iso(asof), "missing_ids": miss})
            if len(results) == 1:
                # 只有需要雙來源比對的才多取一個來源，其餘第一個成功就停
                if not cfg.get("xcheck") or cfg["xcheck"].get("with") == "pc_ratio":
                    break
            else:
                break
        except NotYet:
            notyet += 1
        except Exception as e:  # noqa: BLE001
            # 只有程式自己組的 SourceError 保留訊息（帶金鑰的 FinMind 錯誤已不含回應文字）；其他例外（轉型錯誤等）
            # 的訊息可能夾帶上游原文，digest 與公開日誌都只記例外類型
            errors.append(f"{vendor}：{type(e).__name__}" + (f"：{str(e)[:80]}" if isinstance(e, SourceError) else ""))
    if not results:
        return {"status": "missing" if errors else "pending", "asof": None, **({"notes": errors} if errors else {})}
    if errors:
        # 前面的來源失敗、由後面的來源補上：原因只印到執行日誌（不進 digest，避免每次失敗都改變快照）。
        # 錯誤字串都由程式組成；帶金鑰的 FinMind 錯誤只含資料集與狀態碼。
        print(f"[來源備援] {name} 改用 {results[0]['vendor']}：" + "；".join(errors), file=sys.stderr)
    prim = results[0]
    entry = {"asof": prim["asof"], "status": "ok", "src": prim["label"], "v": prim["v"]}
    if prim.get("missing_ids"):
        entry["missing_ids"] = prim["missing_ids"]
    if cfg.get("label"):
        entry["label"] = cfg["label"]
    xc = cfg.get("xcheck")
    if xc and xc.get("with") == "pc_ratio":
        try:
            official, _ = taifex.pc_ratio(ctx)
            s = prim["v"]["oi_sum_excl_expiring"]
            if type(official.get("put_oi")) is not int or type(official.get("call_oi")) is not int:
                raise SourceError("官方 P/C 口數缺值")          # 缺值不能當吻合，也不能當不符（#23 第 5 項）
            same = s["put"] == official["put_oi"] and s["call"] == official["call_oi"]
            entry["xcheck"] = "match" if same else "conflict"
            if not same:
                entry["status"], entry["alt"] = "conflict", {"pc_ratio_put_call_oi": [official["put_oi"], official["call_oi"]]}
        except (NotYet, SourceError, KeyError, TypeError, ValueError):
            entry["xcheck"] = "n/a"
    elif xc:
        if len(results) == 2:
            a, b = results
            try:
                va, vb = _get(a["v"], xc["field"]), _get(b["v"], xc["field"])
                same = None if va is None or vb is None else abs(va - vb) <= xc.get("tol", 0) + 1e-9
            except (KeyError, TypeError):
                same = None
            # 任一邊缺值或取不到欄位：無法對帳，記 n/a，不當成吻合（#23 第 5 項）
            entry["xcheck"] = "n/a" if same is None else "match" if same else "conflict"
            if same is False:
                off = a if a["vendor"] in OFFICIAL else b
                oth = b if off is a else a
                entry.update(status="conflict", v=off["v"], src=off["label"], alt={"src": oth["label"], "v": oth["v"]})
        else:
            entry["xcheck"] = "n/a"
    return entry


def snapshot_id(items: dict, derived: dict) -> str:
    keep = {k: {x: v for x, v in e.items() if x not in ("notes",)} for k, e in items.items()}
    raw = json.dumps({"items": keep, "derived": derived}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:8]
