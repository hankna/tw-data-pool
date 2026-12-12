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


def replaceable(days: list[dt.date], today: dt.date) -> tuple[dt.date, dt.date] | None:
    """下載結果可以替換本機的哪一段日期；不足以替換就回 None（保留本機前版）。

    只替換來源這次實際涵蓋的區間 [min, max]，不動更早的歷史：來源有時不理會起始日、只回近期一段
    （測試樁與實測都看得到），整段替換會把本機既有的舊交易日刪掉。
    完整性條件：
    - 至少 MIN_DAYS 天，且往後涵蓋到今天之後 10 天（來源已把未來日曆給齊）；
    - 區間內「今天以前」的開市日佔週一至週五至少 COVER_MIN，排除來源只回零星幾天的情況。
      台灣一年約 10 個國定假日，正常比例約 0.91～0.95。"""
    if not days:
        return None
    lo, hi = min(days), max(days)
    if len(days) < MIN_DAYS or hi < today + dt.timedelta(days=10):
        return None
    end = min(hi, today)
    if end >= lo:
        wk = [lo + dt.timedelta(days=i) for i in range((end - lo).days + 1)]
        wk = [d for d in wk if d.weekday() < 5]
        have = len([d for d in days if lo <= d <= end])
        if wk and have < COVER_MIN * len(wk):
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
    # 美股：X 日收盤在台灣 (X+1) 05:00 之後可得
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
