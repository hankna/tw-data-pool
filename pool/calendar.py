"""交易日曆與各群組的目標日。時區固定 UTC+8（台灣無日光節約）。"""
from __future__ import annotations
import datetime as dt
from .util import parse_date, iso

TZ = dt.timezone(dt.timedelta(hours=8))


def now_tw() -> dt.datetime:
    return dt.datetime.now(TZ)


def parse_now(s: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(s)
    return t.replace(tzinfo=TZ) if t.tzinfo is None else t.astimezone(TZ)


POOL_BACK = 95    # 池的日曆最早日至少要早於今天 95 天
BACK_DAYS = 130   # 往前抓 130 個日曆日：八成圖卡要求日曆涵蓋資料日前 60 個交易日（至少 61 個），含長假仍夠


FWD_DAYS = 90     # 往後抓 90 個日曆日
COVER_MIN = 0.80  # 下載結果至少要涵蓋區間內過去段這麼高比例的週一至週五，才視為完整、可替換該區間
MIN_DAYS = 20     # 下載結果至少要有這麼多天，才視為有內容


def window(today: dt.date) -> tuple[dt.date, dt.date]:
    """每次向來源索取、也是本機可替換的日期區間 [lo, hi]。"""
    return today - dt.timedelta(days=BACK_DAYS), today + dt.timedelta(days=FWD_DAYS)


def fetch_days(http, today: dt.date) -> list[dt.date]:
    lo, hi = window(today)
    rows = http.finmind("TaiwanStockTradingDate", None, iso(lo), iso(hi))
    return sorted({parse_date(r["date"]) for r in rows})


def enough(days: list[dt.date], today: dt.date, back: int = 20) -> bool:
    """日曆要涵蓋到今天之後至少 10 天、往前至少 back 天，否則視為過期、需重抓。
    池本身（load_days）要求往前 95 天（八成圖卡的 61 個交易日），報告端與備援閘門維持 20 天。"""
    return bool(days) and days[-1] >= today + dt.timedelta(days=10) and days[0] <= today - dt.timedelta(days=back)


# 農曆年連假是台灣最長的休市，含前後週末約 9～12 天，門檻要留在那之上，否則每年過年前
# 來源把假期標進日曆時會被自己擋掉、反而卡在舊日曆（2026-12-12 自我稽核時發現 14 天會誤擋）。
MAX_GAP_DAYS = 16    # 日曆內部允許的最長連續非交易日
CAL_MAX_AGE_DAYS = 7  # 本機日曆超過這麼多天沒更新就主動重抓，不只看首尾日期夠不夠


def replaceable(days: list[dt.date], today: dt.date) -> tuple[dt.date, dt.date] | None:
    """下載結果可以替換本機的哪一段日期；不足以替換就回 None（保留本機前版）。

    只替換來源這次實際涵蓋的區間 [min, max]，不動更早的歷史：來源有時不理會起始日、只回近期一段，
    整段替換會把本機既有的舊交易日刪掉。完整性條件：
    - 至少 MIN_DAYS 天，且往後涵蓋到今天之後 10 天；
    - 今天以前與今天以後，開市日各佔週一至週五至少 COVER_MIN。只看最晚日期不夠：2026-12-12 第二次稽核（05）
      把未來日期刪到只剩 2027/03/12，144 筆剩 90 筆照樣通過，下一交易日從 12/14 跳到隔年 3/12；
    - 區間內沒有超過 MAX_GAP_DAYS 的連續非交易日。

    稽核另建議比對前版的下一交易日。實測那一條沒有自己管得到的案例：下一交易日往後跳，不是在
    回傳的區間內留下長缺口（上面那一條會擋），就是區間起點落在今天之後，而依區間替換的做法，
    起點之前的本機日期本來就原樣保留、不會被動到。多一條只會多一個在連假前誤擋的機會，所以不加。"""
    if not days:
        return None
    lo, hi = min(days), max(days)
    if len(days) < MIN_DAYS or hi < today + dt.timedelta(days=10):
        return None
    for a, b in ((lo, min(hi, today)), (today + dt.timedelta(days=1), hi)):
        if b < a:
            continue
        wk = [a + dt.timedelta(days=i) for i in range((b - a).days + 1)]
        wk = [d for d in wk if d.weekday() < 5]
        have = len([d for d in days if a <= d <= b])
        if wk and have < COVER_MIN * len(wk):
            return None
    ds = sorted(days)
    if max([(b - a).days for a, b in zip(ds, ds[1:])] or [0]) > MAX_GAP_DAYS:
        return None
    return lo, hi


def _easter(y: int) -> dt.date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mo = (h + l - 7 * m + 114) // 31
    return dt.date(y, mo, (h + l - 7 * m + 114) % 31 + 1)


def _nth(y, m, wd, n):
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(wd - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last(y, m, wd):
    d = (dt.date(y, m + 1, 1) if m < 12 else dt.date(y + 1, 1, 1)) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)


def _observed(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=1) if d.weekday() == 5 else d + dt.timedelta(days=1) if d.weekday() == 6 else d


def us_holidays(y: int) -> set:
    """紐約證交所全日休市（規則推算）：元旦、金恩紀念日、總統日、耶穌受難日、陣亡將士紀念日、
    六月節、獨立紀念日、勞動節、感恩節、聖誕節。元旦逢週六不補假（NYSE 規則）。"""
    s = {_nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _easter(y) - dt.timedelta(days=2), _last(y, 5, 0),
         _observed(dt.date(y, 6, 19)), _observed(dt.date(y, 7, 4)), _nth(y, 9, 0, 1), _nth(y, 11, 3, 4),
         _observed(dt.date(y, 12, 25))}
    nd = dt.date(y, 1, 1)
    if nd.weekday() != 5:
        s.add(_observed(nd))
    return s


def compute(now: dt.datetime, days: list[dt.date]) -> dict:
    today = now.date()
    done = [d for d in days if d < today or (d == today and now.time() >= dt.time(13, 45))]
    if len(done) < 2:
        raise ValueError("交易日曆不足")
    tw_last, tw_prev = done[-1], done[-2]
    nxt = [d for d in days if d > tw_last]
    tw_next = nxt[0] if nxt else None
    # 夜盤：S 為最近一個「夜盤已於隔日 05:00 結束」的交易日；歸屬日 N 為 S 之後的下一個交易日
    ended = [d for d in days if dt.datetime.combine(d + dt.timedelta(days=1), dt.time(5, 0), TZ) <= now]
    s = ended[-1]
    after = [d for d in days if d > s]
    night_trade = after[0] if after else None
    night_session = f"{s.month:02d}/{s.day:02d} 15:00～{(s + dt.timedelta(days=1)).month:02d}/{(s + dt.timedelta(days=1)).day:02d} 05:00"
    # 美股：X 日收盤在台灣 (X+1) 05:00 之後可得。紐約 16:00 收盤＝台灣 04:00（夏令）或 05:00（冬令），
    # 05:00 這條線兩季都不早於收盤（夏令只是晚 1 小時認定），池子最早 05:10 的時段才抓美股，結果相同；
    # 所以不隨夏令時間調整（#23 第 6 項 DP-6，2026-12-15；tests/test_us_rollover_dp6.py 逐日驗證）
    x = (now - dt.timedelta(hours=5)).date() - dt.timedelta(days=1)
    while x.weekday() >= 5 or x in us_holidays(x.year):
        x -= dt.timedelta(days=1)
    return {
        "tw_last": iso(tw_last), "tw_prev": iso(tw_prev),
        "tw_next": iso(tw_next) if tw_next else None,
        "us_last": iso(x),
        "_night_start": iso(s),
        "_night_trade": iso(night_trade) if night_trade else None,
        "_night_session": night_session,
    }


def due_at(group: str, hhmm: str, cal: dict) -> dt.datetime:
    """各群組某項目的預計公布時間點（台灣時間）。"""
    h, m = map(int, hhmm.split(":"))
    if group == "tw_close":
        base = parse_date(cal["tw_last"])
    elif group == "tw_night":   # 夜盤 05:10＝夜盤開始日的隔天
        base = parse_date(cal["_night_start"]) + dt.timedelta(days=1)
    else:                        # us_close：X+1 日台灣時間
        base = parse_date(cal["us_last"]) + dt.timedelta(days=1)
    return dt.datetime.combine(base, dt.time(h, m), TZ)
