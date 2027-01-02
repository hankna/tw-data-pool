# tw-data-pool 架構規格 v2.0

2026-11-22，Fable 5.2 設計。v1.0（同日 Opus 5.5）的假設經實測修正，差異見第 12 節。
本文件是建置依據；建置者照第 10 節工單做，不改架構。項目、來源、時間的唯一真相是 `pool/catalog.json`。

## 1. 目標

每個資料時點只抓一次，四份每日報告改讀資料池；同一天各報告的數字完全一致；舊資料自動淘汰；資料池故障時報告照常出刊。

## 2. 實測結論（2026-11-22，GitHub Actions 與雲端工作階段各測一次）

| 項目 | 結果 | 對設計的影響 |
|---|---|---|
| repo 內的 `FINMIND_TOKEN` | 失效，FinMind 回「Token is illegal」 | 資料池不能依賴金鑰；金鑰改為選用 |
| 交易所官方端點（證交所、期交所、櫃買，含 OpenAPI） | 從 GitHub Actions 全部連得上，0.1～3 秒 | 一手資料可當主來源，免金鑰、無額度 |
| 台指 VIX | 找到官方月檔固定網址 `…/vix/log2data/YYYYMMnew.txt`，652 bytes | 報告長期取不到 VIX 的問題解決 |
| FinMind 免金鑰 | 範圍內資料集都可用；只有台指 VIX、十大交易人需要 sponsor | 這兩項改走官方 |
| 夜盤歸屬 | 週五晚上的夜盤記在下週一（11/23），期交所已可取得，FinMind 尚未收錄 | 夜盤以期交所為主 |
| 賣權買權未平倉比 | 含當日到期契約算出 40.38%，排除後 30.05%，與期交所公布值完全相同 | 當日到期契約一律排除（現行抓取程式沒排除，見第 11 節） |
| 融資金額單位 | 證交所仟元、FinMind 元 | 寫進目錄，測試鎖住 |
| FinMind 與官方交叉比對 | 加權指數、三大法人、外資期貨淨未平倉、融資餘額四項完全一致 | 雙來源互為備援可行 |
| 手動觸發 workflow | 雲端工作階段可以呼叫 dispatch | 補抓不必進 GitHub 網頁 |

## 3. 架構

```
GitHub Actions（每天 9 次，見第 5 節）
  └─ python -m pool.run            對帳式抓取：只補「該有而還沒有」的項目
       ├─ 來源鏈：官方一手 → FinMind → 標記 missing
       ├─ 檢核、雙來源比對、衍生值
       └─ 寫入 data 分支
            latest/digest.json     給報告讀的精簡檔（實測 4.5 KB）
            daily/YYYY-MM-DD/      當日 digest 留底（最近 5 份）
            series/*.csv           長期序列（只追加）
            logs/                  執行紀錄、公布時間紀錄、健康狀態

報告排程（雲端 Claude）
  └─ python3 -I tools/pool_read.py --profile <報告>      一個指令
       ├─ 命中：直接輸出 digest 的所需項目
       └─ 缺項或過期：同一支程式當場直接抓（讀穿式快取），輸出格式相同
```

四個設計原則：

1. **對帳式抓取**。每次執行都問同一個問題：依目錄的預計公布時間，現在應該有哪些項目，哪些還不是 ok。只抓缺的。重跑不產生差異，漏跑一次由下一次補上，不需要為每個時段寫不同邏輯。
2. **讀穿式快取**。GitHub 排程會延遲，資料池難免有沒趕上的時候。讀取程式發現缺項時用同一套來源程式直接抓，報告端永遠只下一個指令，不再由 Claude 逐項手動查。
3. **定義只寫一次**。每個數字的算法（近月怎麼選、哪些契約排除、單位）寫在目錄與程式，報告不再各自加總。
4. **官方一手優先**。交易所端點免金鑰、無額度、公布最早。FinMind 作備援並用來交叉比對。兩者都不是媒體數字，2026-11-17「不用媒體數字」的原則不變；順序由 `catalog.json` 的 `source_policy` 一個設定值決定。

為什麼不放東京主機：主機 18:10 才跑每日流程，趕不上清晨與盤後報告；主機的抓取程式綁著 V3.4 驗收雜湊，不宜為報告需求改動。兩邊獨立，一邊故障不影響另一邊。主機整併列在第二期。

## 4. 資料契約

### 4.1 digest.json（schema `tw-data-pool/2`）

完整範例是 `tests/golden/digest_2026-11-20.json`（真實數字）。結構：

```json
{
  "schema": "tw-data-pool/2",
  "generated_at": "2026-11-21T06:35:00+08:00",
  "snapshot_id": "8 碼，items 與 derived 正規化後的 sha256 前 8 碼",
  "calendar": {"tw_last": "2026-11-20", "tw_prev": "2026-11-19", "tw_next": "2026-11-23", "us_last": "2026-11-20"},
  "items": {
    "taiex": {"asof": "2026-11-20", "status": "ok", "src": "FinMind:TaiwanStockPrice", "xcheck": "match", "v": {"close": 36033.29, "…": "…"}}
  },
  "derived": {"rv20_annual_pct": 48.97, "sigma1_rv_pts": 1111.7, "sigma1_vix_pts": 1183.3, "closes_7": []},
  "health": {"alert": false, "token": "none|valid|invalid", "notes": []}
}
```

- `status`：`ok`、`pending`（還沒到預計公布時間，或來源尚未公布）、`missing`（已過預計時間、所有來源都失敗）、`conflict`（兩個來源不一致；`v` 取官方值，`alt` 記另一來源的值）。
- `asof` 是資料日，不是抓取時間。各項目的 `asof` 可以不同（例如盤後 18:23 時融資還是前一日），報告依 `asof` 標示日期。
- `snapshot_id`：報告在資料來源狀態寫「資料池快照 xxxxxxxx」，日後對帳可以還原當時讀到的版本（`daily/` 留底）。
- 數值單位固定：金額億元（欄名結尾 `_bn`）、口數整數、指數與價格保留原始小數。

### 4.2 項目與來源

19 個項目的來源順序、欄位、單位、檢核範圍、預計公布時間全部在 `pool/catalog.json`。重點定義：

| 項目 | 主來源 | 備援 | 容易錯的地方 |
|---|---|---|---|
| taiex、tpex | FinMind | 證交所、櫃買 | 收盤與證交所 MI_INDEX 比對 |
| inst_spot 三大法人 | 證交所 BFI82U | FinMind | 外資含外資自營；自營含避險 |
| fut_inst、opt_inst | 期交所 OpenAPI | fut_inst：官網下載 futContractsDateDown，再 FinMind；opt_inst：FinMind | OpenAPI 只給最新一日，要核對 Date；而且隔天早上才換日（2026-12-03 15:31 實測官網下載已有當日、OpenAPI 仍是前一日），當晚由官網下載或 FinMind 提供 |
| tx_day、tx_night | 期交所 futDataDown | FinMind（夜盤在日成交未收錄時用期貨快照） | 夜盤歸屬下一個交易日；近月取 6 碼最小者 |
| txo_oi | FinMind（逐履約價） | 期交所 optDataDown | 排除當日到期契約；週選有 W（週三）與 F（週五）兩種 |
| pc_ratio | 期交所 OpenAPI | 由 txo_oi 自算 | 兩者必須相等，當作 txo_oi 的檢核 |
| large_traders | 期交所 OpenAPI | 期交所 largeTraderFutDown CSV（OpenAPI 晚一天時） | 取 TX、全部月份（OpenAPI 999912、CSV 999999）；2026-11-24 兩來源逐欄相同 |
| vix | 期交所月檔 | FinMind（需金鑰） | Big5、Tab 分隔 |
| opt_struct 選擇權籌碼與波動結構 | 期交所 optDataDown（當日與前一交易日）＋callsAndPutsDateDown＋VIX 月檔 | 無 | 2026-11-26 新增，定義見 `docs/OPT_STRUCT.md`；非關鍵項目，只給盤後事實 |
| fut_flow 外資臺股期貨當日成交 | 期交所 OpenAPI（和 fut_inst 同一份） | 官網下載 futContractsDateDown（同一份資料；fut_retail 的法人淨未平倉也一樣） | 2026-11-29 新增。契約金額（千元）×1000÷口數÷200＝外資當天買進或賣出成交均價，供 derived.fi_cost 估計外資期貨成本 |
| fut_retail 大台、小台、微台散戶多空比 | 期交所 OpenAPI（三大法人淨未平倉）＋futDataDown TX、MTX、TMF（全市場未平倉） | 無 | 2026-11-29 新增小台、微台；2026-12-03 新增大台（臺股期貨 TX，和既有 fut_inst 同一份三大法人未平倉）。散戶多空比＝−三大法人淨未平倉÷全市場未平倉；全市場只加一般時段、單式契約（不含「/」價差列） |
| margin | 證交所 MI_MARGN | FinMind | 單位仟元與元 |
| usd_twd | 臺灣銀行牌告匯率 CSV（rate.bot.com.tw/xrt/flcsv/0/日期） | FinMind | 這是臺銀牌告，不是台北外匯經紀收盤價；臺銀一天掛牌多次，當日牌價 16:30 後才收錄（讀穿、強制重抓同樣適用）；回應檔名（ExchangeRate@YYYYMMDDHHMM.csv）缺少或資料日與請求日不符就拒收改走 FinMind；11/20、11/24、11/25 兩來源相同 |
| us_yield | 美國財政部每日公債面額殖利率曲線（年度 CSV） | FinMind | 財政部台灣 05:00 前公布前一日數字（2026-12-03 實測 04:56）；FinMind 晚一到兩天。財政部是固定期限殖利率（CMT），和報價網站的指標券殖利率通常差幾個基點，漲跌 bp 用同一來源的前一筆算。財政部 2026-11 底改過網址，再改時自動退回 FinMind |
| us_vix | Cboe VIX 每日歷史檔（cdn-api.cboe.com） | FinMind | 尚未更新到目標日就用 FinMind 或等下個時段 |
| us_index、us_stock | FinMind | 無（報告自行外搜） | FinMind 文件寫 08:00 更新，實測 06:32～07:54 之間上線；07:12～08:42 排四個時段。免金鑰又合規的美股指數來源目前沒有（Stooq 2026 年起要驗證碼換金鑰、Yahoo 的 robots 禁止抓取），朝邸錄（2026-12-04 起 07:50 開跑，原 06:15）若讀到 pending，照自己的外部來源清單處理 |

不在範圍：盤中資料（照舊讀主機快照 `midday_latest.json`、`day_path_latest.json`）、新聞與事件、原油黃金比特幣、Apollo、SemiAnalysis、個股。

### 4.2.1 需要長序列的衍生值（2026-11-29 新增，`pool/history.py`）

| 衍生值 | 算法 | 限制 |
|---|---|---|
| `derived.fi_cost` 外資臺股期貨估計成本 | 加權平均成本法：淨部位往同方向增加時，以外資當天的買進（淨買）或賣出（淨賣）成交均價併入成本；減少時成本不變；反手時重新起算。另以一年前為起點再算一次，兩者差距決定把握度（<1% 高、<3% 中、其餘低）。輸出平均成本、浮動損益（以台指期近月結算價計，億元）、每 100 點損益、成本與結算價的距離 | 只算臺股期貨（不含小台、微台）；成交均價是當天全部買進或賣出的平均，不是那幾口新倉的真實成本。是估計值，報告引用時要標「估計」 |
| `derived.vix_rank` 台指 VIX 百分位 | 最近 250 個交易日裡小於等於當日值的比例，加上高低、中位數與對 20 日實際波動的倍數 | 期交所官網的 VIX 月檔只留最近幾個月，更早的要向期交所 E-Data Shop 購買。樣本不足 250 日時 `window` 寫「近 N 個交易日」，報告不得寫成一年百分位 |

序列太短時（外資成交少於 400 日、散戶多空比少於 200 日、VIX 少於 60 日），執行時會自動向期交所回補一次：三大法人兩次區間查詢（每次可查一年）、小台與微台日行情各 13 個月（一次只能查一個月）、VIX 月檔。實測約 80 秒，同一天只試一次（`logs/backfill.json`），失敗只印執行日誌，不影響當天的項目。

### 4.3 data 分支目錄

```
latest/digest.json
daily/2026-11-20/digest.json            每次有變動就覆蓋當日這一份
series/taiex_daily.csv                  date,open,high,low,close,turnover_bn
series/inst_daily.csv                   date,foreign_bn,trust_bn,dealer_bn,total_bn
series/fut_oi.csv                       date,foreign_net_oi,trust_net_oi,dealer_net_oi
series/tx_inst_oi.csv                   date,contract,identity,long_oi,short_oi（三大法人大台多空分開口數，一天三列；淨額和 fut_oi 相同才寫，缺的日子自動補最近 40 個交易日）
series/tx_settle.csv                    date,contract,scheduled,settle（期交所公布的月契約實際最後結算日；scheduled＝第三個星期三）
series/tx_settle_adjusted.csv           同上，只留 date 和 scheduled 不同的列；只有欄名＝查過、沒有調整
series/fut_flow.csv                     date,buy_lots,buy_k,sell_lots,sell_k,net_oi（外資臺股期貨；首次自動回補約兩年）
series/retail_daily.csv                 date,tx_inst_net,tx_oi,tx_retail_pct,mtx_inst_net,mtx_oi,mtx_retail_pct,tmf_inst_net,tmf_oi,tmf_retail_pct（首次自動回補約一年；tx 為 2026-12-03 新增）
series/fm_mtx_inst.csv                  date,futures_id,institutional_investors,long_open_interest_balance_volume,short_open_interest_balance_volume（FinMind 原樣，Sponsor 權杖鏡像約 800 天，判決層用）
series/fm_mtx_daily.csv                 date,futures_id,contract_date,trading_session,open_interest（同上，只留 position、不含價差）
series/fm_tx_daily.csv                  date,futures_id,contract_date,trading_session,open,close（同上，約 1360 天）
series/fm_tx_daily_hist.csv             同上欄位，2005-01-01～2023-03-21 一次性歷史檔：檔案不存在才抓一次，之後不重抓、不修剪（2026-12-31 右側交易研究階段三用）
logs/fm_mirror.json                     鏡像最近一輪狀態（只記日期、筆數、狀態碼；沒有有效權杖就不抓，不走匿名）
series/opt_pc.csv                       date,pc_oi_pct,pc_vol_pct,put_oi,call_oi
series/vix_daily.csv                    date,close,close_1min_avg
series/margin_daily.csv                 date,balance_bn,short_balance
series/opt_struct.csv                   選擇權籌碼與波動結構每日一列（影子期帳本，欄位見 pool/optstruct.py 的 SERIES_COLS）
series/tw_calendar.csv                  date（交易日；每週更新；12/12 起往前抓 130 個日曆日，池要求最早日早於今天 95 天，供八成圖卡的 61 個交易日檢查）
series/tx_night_close.csv               date（夜盤開始日＝資料日）,trading_date（夜盤歸屬日，必須是資料日的下一個交易日）,contract,day_close,px（05:00 夜盤收盤）,ref；同契約時 day_close＝tx_day 收盤（ref=close）；每月結算日早上契約不同月時 day_close＝夜盤收盤−漲跌，即夜盤契約自己的前一日結算價（ref=settle）。八成圖卡早上版用（2026-12-12 新增）
series/availability.csv                 date,item,rev,seen_at,pub_at,src,value_sha256,backfill,first_ok_at（最近 60 天；只增不改的版本列，見第 8.1 節）
series/availability_YYYY.csv            同上欄位，依資料日年份封存、不刪（約 0.7 MB／年）
logs/backfill.json                      最近一次歷史回補的日期與結果（同一天只試一次）
logs/run_log.csv                        run_at,trigger,scheduled_for,delay_min,filled,pending,missing,conflict,seconds,note
logs/health.json                        每週產生：各項目公布時間分布、排程延遲分布、建議調整
```

## 5. 執行時點（台灣時間）

| 時點 | 星期 | 這時通常補得到 | 趕上哪份報告 |
|---|---|---|---|
| 05:12 | 二～六 | 夜盤收盤；順便重抓前一日的關鍵項目，偵測修訂 | 美台 05:37 |
| 05:12 | 二～六 | （同一時段）美債殖利率（美國財政部） | 朝邸錄 07:50 |
| 06:02、06:32 | 二～六 | 美股 VIX（Cboe；2026-12-04 實測到 07:42 時段才入池） | 朝邸錄 07:50 |
| 07:12、07:42、08:12、08:42 | 二～六 | 美股指數與個股（FinMind 06:32 之後才上線；2026-12-03 新增；2026-12-04 實測 07:42 時段才入池） | 朝邸錄 07:50、盤中簡報 11:12 |
| 14:12 | 一～五 | 加權、櫃買、台指 VIX | — |
| 15:22 | 一～五 | 三大法人現貨、期貨與選擇權法人、台指期日盤 | — |
| 16:17 | 一～五 | 逐履約價未平倉、賣權買權比、大額交易人、匯率 | — |
| 17:32 | 一～五 | 前面漏掉的全部補齊 | 盤後總覽 18:23 |
| 21:22、21:52 | 一～五 | 融資融券 | 紅隊、逐日研判 |

- 各項目的預計公布時間是初估。每次取得的時間寫進 `series/availability.csv`（第一版 rev 0、不含補跑），每週日的維護工作算出各項目第 90 百分位的公布時間與排程延遲，寫進 `logs/health.json` 並列出建議的時點調整。調整由人（或 Claude）改 `catalog.json`，程式不自動改排程。
- 05:12 與 06:02 離報告很近，排程延遲時趕不上屬於預期內；報告端的讀穿機制補這個缺口。
- 交易日判斷用 `series/tw_calendar.csv`（來源 FinMind TaiwanStockTradingDate，每週更新）。非交易日執行時只寫一列紀錄。
- 手動補抓：dispatch `pool.yml`，可帶 `date`、`items`、`force`。

### 5.1 時鐘（2026-11-25 起）

上線後實測 GitHub 的 schedule 在本 repo 延遲 6～12 小時（`logs/run_log.csv` 11/23～11/25 共 18 次，delay_min 387～727），盤後四個時段都拖到隔天凌晨才跑，11/25 盤後總覽 11 個項目全靠讀穿。上表時點因此改由 `clock.yml` 觸發：

- `tools/clock.py` 讀 `pool.yml` 的 cron（時刻表仍只有這一份；非雙引號寫法或欄位不合法會直接報錯），睡到各時段時送出 `workflow_dispatch`（`slot`＝該 cron 字串、`slot_at`＝該時段的精確時間，延遲以它計算）。dispatch 不經排程佇列，一兩分鐘內就開跑。
- 每個時鐘 job 約 5 小時 45 分。一啟動就先 dispatch 下一棒，讓它在 `concurrency: clock` 排隊，本棒不論正常結束、逾時或被取消都有人接；結束時若佇列裡沒有下一棒，再補送一次。同一組同時最多一個在跑、一個排隊，不會分叉。
- 新一棒啟動時，前 20 分鐘內的時段用原時段補送（涵蓋交棒空窗，含 05:12 的修訂重抓）；沒有的話送一次 `slot=catch-up`。重複送出無害（對帳式抓取）。
- `pool.yml` 與 `maintain.yml` 共用 `concurrency: data-branch`，設 `queue: max`（2026-05 起 GitHub 支援）：排隊的執行依序處理，延遲到達的備援 cron 不會取消時鐘送出、正在排隊的時段。
- `clock.yml` 每 3 小時的 cron、`pool.yml` 原有的 cron 都只當斷鏈備援；就算延遲，一啟動也會補跑再接回時刻表。`pool.yml` 的排程觸發先做「備援檢查」（`tools/fallback_gate.py`）：依 cron（含星期）算出原時段，data 分支 `run_log.csv` 已有 trigger＝clock、scheduled_for＝該時段的紀錄就直接結束（05:12 時段另要求該紀錄 note 以 `recheck=ok;` 或 `recheck=skipped;` 開頭，重抓失敗或舊紀錄沒有標記都照常執行）；即使該時段已處理，data 分支 `latest/digest.json` 若還有已過預計公布時間、卻沒有目標日有效值的項目，也照常執行補抓；只看同一時段，別的時段成功不算，查不到或讀不到照常執行。照常執行時以原時段作為 `--scheduled-for`，延遲與修訂重抓目標日不再靠執行時間回推（備援延遲超過 24 小時仍無法分辨原時段，實測延遲最多約 12 小時）。
- 公開 repo 的託管 runner 不計費，時鐘整天占一個 runner 沒有費用。
- 監控兩層：`pool.run` 在時鐘觸發卻晚到 30 分鐘以上時設 `health.alert`；報告端 `pool_read.py` 發現關鍵項目過預計公布時間 60 分鐘仍要讀穿或仍缺，且在「預計公布～預計公布後 60 分鐘」之間沒有任何排程或時鐘執行紀錄（看 `logs/run_log.csv`；手動補抓與期限後才到的備援都不算），也設 `health.alert`；資料雖已由資料池提供、但預計公布在最近 6 小時內且同樣沒有準時執行的關鍵項目，以「排程失靈但已補齊」警示。資料池有準時跑、只是交易所晚公布的情形不算排程失靈；讀不到 run_log 時略過此檢查並在 notes 註明（不拿 digest 的產生時間充當執行證據）。時鐘延遲改由報告端掃 `run_log.csv` 最近 6 小時的事件判斷（digest 另存 `health.bad`、`health.clock_late`，報告只沿用資料健康狀態，不會沿用幾小時前的延遲警示）。05:12 的修訂重抓以「原時段當下的目標日」為準：執行時目標日沒變就照常重抓（不論晚多久），已換（過了下一個收盤）才略過並在 notes 註明，避免把當天資料當成修訂。FinMind 金鑰被拒時，notes 只記 HTTP 碼或 FinMind 狀態碼與資料集（不記訊息文字，避免回顯金鑰進入公開資料分支），方便判斷是失效還是誤判。帶金鑰的 FinMind 請求出錯時，錯誤訊息同樣只留資料集與狀態碼。報告依規定發簡訊，排程失靈當天就會知道。
- 讀穿取得當日加權時，`pool_read.py` 會用讀穿值覆蓋序列裡同日的 K 棒（避免修訂前舊值與新收盤混用）、補進 `taiex_hist`，並用同一支 `derive()` 在本機算衍生值（`derived_via: direct`）。資料池的衍生值只在其 `closes_7` 最後一日與加權資料日相同時才沿用。加權來自資料池、VIX 是讀穿時，`sigma1_vix_pts` 用當日 VIX 重算。

## 6. 報告怎麼讀

每份報告的提示詞把現有的「資料來源規則」「台股資料抓取程式」「FinMind 請求上限」等段落刪掉，換成 `docs/REPORT_SNIPPET.md` 的短段落。核心只有三步：

1. `add_repo` 掛 `hankna/tw-data-pool`（read），淺層複製。
2. `python3 -I tw-data-pool/tools/pool_read.py --profile <代號> --date <報告日> --out pool.json`
3. 讀程式印出的摘要表與 `pool.json`。`ok` 的項目直接用；`missing` 的項目才用 WebSearch 或 web-fetch 子代理，並在資料來源狀態寫一行。

讀取程式的行為：

- 用 `gh api`（raw）讀 data 分支的 `latest/digest.json`；失敗改用 `git fetch --depth 1 origin data`。
- 依 profile 判斷每個項目的 `asof` 是否符合報告需要的日期。不符合、`pending`、`missing`，或整份 digest 的 `generated_at` 超過 26 小時，就對這些項目啟動讀穿：匯入 `pool/` 的來源程式直接抓，結果標 `via: direct`，並以抓完當下的時鐘記 `available_at`（2026-12-29 起），報告端才判斷得出是不是截稿前取得。
- 結束碼：0＝全部來自資料池；1＝部分讀穿補齊；2＝仍有缺項；3＝完全失敗（報告退回現行做法）。
- 報告不寫入資料池，也不重抓 `ok` 的項目。
- 資料年齡為負（`latest` 的產生時間晚於報告時間）的快照拒用，比照過期處理，它的健康狀態也不沿用（2026-12-15 DP-2）。其餘當日行為由 `tests/test_pool_read_sameday_golden.py` 鎖住：七個情境的完整輸出和 DP-2 之前的讀取程式逐字相同。
- 歷史重跑（不帶 `--now`、報告日早於今天；視角時間＝報告日的報告時點）：一律讀 `daily/<資料日>/digest.json`，逐項要求 `available_at` 不晚於視角時間而且不是補跑取得；修訂過的項目依可用時間取當時那一版（digest 項目的 `prior`，最多 5 版）。沒有可用時間、時間太晚或補跑的項目標 `not_available_then`（當時不可得），列進 `read.missing` 與 `read.not_available_then`，**不讀穿**（直抓拿到的是今天的版本）。逐日快照不存在（只留 5 份）時全部標當時不可得、結束碼 2，不退回 3。近 60 日加權序列只留能證明當時版本的日子（`availability` 有 taiex 這一天的版本、最早一版在視角前取得且不是補跑、之後沒有再修訂，而且最新一版的 `series_sha256` 等於序列現值；主檔讀不到全部不留、某年度封存讀不到那一年不留；建置前的舊列不留），資料日當天只取當時入池的值；修訂前版本回放時只用那一版自己的欄位（狀態、對帳結果），沒記狀態的舊版當不可得。快照的衍生值、健康狀態與 vix_check（產生在視角之後）不沿用。交易日曆只讀資料池，涵蓋不足（即使算得出日期）就全部標當時不可得、結束碼 2，不向外補抓；日曆本身沒有版本，事後更正的交易日屬已知限制。

`health.alert` 為 true（關鍵項目在最後一個時點後仍缺、連續兩個交易日同一項目缺、或 digest 過期）時，只有朝邸錄與盤後總覽兩份報告在寄信後各傳一則簡訊，其他報告不傳。

## 7. 品質機制

| 機制 | 做法 |
|---|---|
| 寫入前檢核 | 日期等於目標日；數值在目錄的 `valid` 範圍；三大法人分項加總等於合計；未平倉非負。不過就不寫，該項標 `missing` |
| 雙來源比對 | 標 `key` 的 7 個項目，兩個來源都取得時比對；差異超過容許值標 `conflict`，取官方值並留下另一值 |
| 內部一致 | `txo_oi` 排除當日到期後的加總必須等於 `pc_ratio` 的口數 |
| 修訂偵測 | 隔天 05:12 重抓前一日關鍵項目；有變動就更新、`rev` 加一、寫進 run_log |
| 來源可追 | 每個值帶 `src` 與 `asof`；報告帶 `snapshot_id` |
| 測試 | `tests/fixtures/2026-11-20/` 是當天各來源的真實回應；`tests/golden/digest_2026-11-20.json` 是獨立計算的標準答案。解析、衍生、到期契約排除、單位換算都以它為準 |
| 金鑰 | 選用。以 `Authorization: Bearer` 標頭傳送（FinMind v4 不收網址參數），有效就帶上（額度較高）；失效就當次改免金鑰並把 `health.token` 標 `invalid`。任何輸出不得含金鑰 |
| 連線 | 單一傳輸模組：只允許清單內的網域、逾時 40 秒、重試 2 次、回應上限 8 MB、不跟隨跨網域轉址 |

## 8. 保留與清理

| 對象 | 規則 |
|---|---|
| `daily/` | 留最近 5 份（依份數，長假不會被清空） |
| `series/` | 只追加；每年 1 月把前一年搬到 `series/archive/YYYY/` |
| `availability.csv` | 留 60 天；`availability_YYYY.csv` 年度封存不刪 |
| `run_log.csv` | 留 300 列（約 6 週） |
| data 分支歷史 | 每週日 03:17 壓成單一 commit 後強制推送；平日保留歷史當作一週內的復原點 |
| 分支 | 只留 `main` 與 `data`；功能分支合併後刪除 |
| 一次性檔案 | 實測用的 `probe.yml` 與結果已刪，結論留在本文件第 2 節 |

所有會寫 data 分支的 workflow 共用 `concurrency: data-branch`，不取消進行中的工作。

### 8.0 美股同組日期（2026-12-15，#23 第 2 項 DP-3）

`us_index`（四個指數）與 `us_stock`（五檔個股）各自走同一份交易所日曆，同組日期不一致只可能是來源延遲。比照 `us_yield`：期限（美股資料日隔天台灣 15:00）前只要有代號落後或沒資料，整組等下一個時段；過了期限，日期等於整組最新日的代號照出，落後與沒資料的代號從 `v` 拿掉並列在項目層的 `missing_ids`。每個代號在 `v` 裡記自己的 `date`。

美股換日（DP-6）：規則不改，X 日收盤在台灣 X＋1 日 05:00 起可得。紐約 16:00 收盤是台灣 04:00（夏令）或 05:00（冬令），05:00 兩季都不早於收盤；`tests/test_us_rollover_dp6.py` 用美東時區逐日驗證 2025～2027 年。

### 8.0.1 夜盤未開盤（2026-12-15，#23 第 6 項 DP-4）

夜盤歸屬規則不變（封關日夜盤照常交易到隔天 05:00，歸屬開紅盤日）。歸屬日以來源列的交易日期為準：`tx_night` 只收交易日期等於歸屬日 N 的盤後列。N 沒有盤後列時，期限（預計時間 05:10 加 `timeout_h`，預設 4 小時）前 `pending`，期限後標 `no_session`（`asof`＝N），不沿用前一天的值、不附 `prev`；來源出錯過期限仍是 `missing`。`no_session` 不設 `health.alert`（只寫進 notes），備援檢查不算缺口，時鐘排程每一輪仍會重抓，來源晚到就改回 `ok`。報告端照實交出（`read.no_session`），不讀穿、不算缺項；快照過期但歸屬日相同時照用，資料年齡為負的快照不用。`no_session` 只對夜盤群組有效，其他項目帶這個狀態照一般規則讀穿、算缺口。對應情境：颱風等臨時停止夜盤（當天檔案只有一般時段列），以及日曆列為交易日但實際休市（整份沒有列）。

台指 VIX 的 FinMind 備援（DP-5）：`FinMind:TaiwanOptionVix`（Sponsor 權杖，盤中每 15 秒一筆）取 13:45:00 那一筆當收盤。2026-12-15 先用 `fm_mirror` 暫時鏡像約 40 天，核對 2026-11-05～12-14 共 28 個交易日和官方月檔收盤全部相同，才在 `digest.REG` 註冊（官方月檔失敗才用）；收盤前 1 分鐘平均重算不出官方值，備援時為 null。核對用的鏡像已移除，data 分支留下的 `series/fm_vix.csv` 沒有程式讀取。

### 8.1 逐項可用時間（2026-12-15，#23 第 1 項 DP-1）

回放要回答「當時這套系統讀不讀得到」，所以可用時間取本池第一次成功取得該值的實際時鐘時間，不用該輪開跑時間，也不用 `--date` 的視角時間。

| 欄位 | 內容 |
|---|---|
| `seen_at` | 這一版值抓取完成當下的實際時鐘時間（＝可用時間） |
| `pub_at` | 來源自己標的時間，有才填，只供參考（目前沒有來源提供） |
| `rev`、`value_sha256` | 同一資料日、同一項目的值變了就新增一列版本（rev 加一），不覆蓋舊列；值的雜湊把整數與同值浮點視為相同 |
| `backfill` | 用 `--date` 補跑取得的值標 `true`（證據級別 L1） |
| `hash_v` | `value_sha256` 的編碼版本（新列 `3`；空白是 12/15 當天 v1／v2 編碼或舊列，只有這些列才拿舊編碼比對同值） |
| `series_sha256` | 這一版值寫進序列的欄位雜湊（目前只有 taiex 對 `taiex_daily`），歷史重跑據此核對序列現值 |
| `first_ok_at` | 相容欄：建置前的舊列只有它（沒有真實取得時間，L1）；新列填這個鍵第一次取得的時間，供只認這一欄的讀取端（tw-index-forecast `verdict_compare.load_avail`） |

- `digest.json` 每個完成項目加 `available_at`（首次取得與修訂時更新；值沒變沿用前一版）；`--date` 補跑取得的另加 `backfill: true`。
- 同值重寫、補跑取得同一個值都不新增版本、不改既有列；主檔留 60 天，寫入前先把所有列併進 `availability_YYYY.csv`（以 date＋item＋rev 為鍵聯集）。補跑超過 60 天前的日子時，rev 接在年度封存的最新一版之後。
- 每週維護算公布時間分布時只看第一版、不含補跑。

## 9. 用量

| 項目 | 估算 | 依據與不確定性 |
|---|---|---|
| GitHub Actions | 每月約 200 次、約 200 分鐘 | 每次不滿 1 分鐘以 1 分鐘計。私有 repo 免費額度每月 2,000 分鐘（免費方案），與帳號其他私有 repo 共用；帳號目前的實際用量我查不到 |
| 對外請求 | 每天約 60～90 次，官方為主 | 官方端點無額度；FinMind 免金鑰有每小時請求上限（現行報告常遇到 402），資料池只把它當備援與美股來源 |
| repo 大小 | data 分支壓縮後小於 1 MB | digest 4.5 KB、序列每年約 60 KB |
| 報告端 | 每份報告省去下載抓取程式、逐項查 FinMind、等 402 重試、解析的步驟 | 省多少要量：基準是 11/20 三份報告的執行時間（美台 15.5 分、盤中 13.4 分、盤後 14.5 分），切換後比對 |
| 新增費用 | 無 | 不需要付費資料源或升級方案 |

## 10. 建置工單（建置用 Sonnet 5.5；W7 改提示詞前切 Opus 5.5 審一次）

只用 Python 標準函式庫（測試可用 pytest），不引入 pandas、requests。

| 工單 | 內容 | 驗收 |
|---|---|---|
| W1 核心 | `pool/http.py`、`pool/sources/{finmind,twse,taifex,tpex}.py`（解析與抓取分開）、`pool/calendar.py`、`pool/validate.py`、`pool/derive.py`、`pool/digest.py`、目錄載入 | 以 fixtures 為輸入、假設時間 2026-11-21 06:35，產出與 golden 相同（整數完全相同、小數 ±0.01；`generated_at`、`snapshot_id`、`health` 不比） |
| W2 對帳 | `python -m pool.run [--now] [--date] [--items] [--force] [--data-dir]`：來源鏈、雙來源比對、狀態轉換、序列追加、公布時間紀錄、執行紀錄、清理 | 用假時鐘跑 14:12 只處理到期項目、融資到 21:22 才出現；連跑兩次第二次無差異；竄改 fixture 觸發 conflict；造 8 份 daily 只剩 5 份 |
| W3 排程 | `pool.yml`（第 5 節時點與 dispatch）、`maintain.yml`（週日：交易日曆、健康統計、壓縮歷史）、`test.yml`（main 的 push 與 PR 跑 pytest） | dispatch 一次後 data 分支出現 digest；再 dispatch 無新 commit；壓縮後只剩 1 個 commit 且內容雜湊不變 |
| W4 回補 | `python -m pool.backfill --from 2025-11-01`：用 FinMind 區間查詢與期交所 VIX 月檔補 series | 六個序列各約 250 列，日期連續對得上交易日曆 |
| W5 讀取 | `tools/pool_read.py`：profile、過期判斷、讀穿、摘要表、結束碼 | 四種結束碼各有測試；摘要表在 60 行以內 |
| W6 影子期 | 11/23、11/24 兩個交易日資料池照跑、報告不改。比對 digest 與當天報告實際用的數字，整理排程延遲與各項目首次取得時間 | 差異表；每個差異有解釋；據此校正 `due` 與時點 |
| W7 切換 | 依序改提示詞：美台 → 朝邸錄 → 盤後總覽 → 盤中。每份切換後看第一份報告的資料來源狀態與執行時間 | 四份報告都以資料池為來源；執行時間與基準比較；出問題把提示詞改回前一版 |
| W8 收尾 | Drive 的「戰略情報哨_tw_data.py」停用後移到垃圾桶（刪除前問 Hank）；Notion 建一頁資料池索引（位置、規格連結、決策） | 沒有兩份並存的抓取程式 |

## 11. 已知缺陷與處置

現行報告共用的「戰略情報哨_tw_data.py」計算全部契約的賣權買權未平倉比時，沒有排除當日到期的契約。現在每週三、週五各有一檔週選到期，這兩天算出的比值會偏離期交所公布值（11/20 為 40.38% 對 30.05%），最大未平倉也可能列到已到期的契約。已於 2026-11-22 修正並上傳 Drive（新檔 ID 1a46HGYfJ9QXW73gcodKkBMw5C8eXHlZi）：未平倉排除當日到期契約，並附上期交所公布值供核對；以 11/18（月選結算）、11/19（無到期）、11/20（F 週選到期）三天實測，自算值都與期交所公布值相同。資料池上線後由 `txo_oi` 的規則取代。

## 12. 與 v1.0 的差異

| v1.0 | v2.0 | 原因 |
|---|---|---|
| 以 repo 的 FinMind 金鑰為主來源 | 官方一手優先、金鑰選用 | 金鑰實測失效；官方端點實測可用且較早公布 |
| R1～R4 四個時段各抓固定內容 | 對帳式，每次只補缺項，共 9 個時點 | 排程會延遲或漏跑；公布時間需要實測校正 |
| 報告缺項時退回舊抓法 | 讀取程式讀穿，同一套程式直接抓 | 報告端維持一個指令，舊抓取程式可以退役 |
| 五個資料檔加 manifest | 單一 digest（4.5 KB）加序列 | 報告只需要讀一個小檔 |
| daily 保留原始快照 | daily 只留 digest | 逐履約價明細主機已有，不重複存 |
| 資料集名稱建置時再確認 | 全部實測過，附 fixtures 與標準答案 | 建置者不需要猜 |
| 沒有 P/C 與夜盤的定義 | 明訂排除當日到期契約、夜盤歸屬日 | 實測發現現行算法有誤 |

## 13. 第二期（不在本次範圍）

- 東京主機的日資料改讀資料池，主機只留盤中抓取。
- 紅隊推演（21:40）、逐日研判（22:47）、週報接上資料池；這幾份的提示詞本次沒有逐一檢視。

## 14. 券商社群報告（Threads，已於 2026-12-04 撤案）

**狀態：已撤案，不再執行。** 排程 `trig_01Ezfta6dUzNEe2zTfh5YauG`（券商籌碼圖卡擷取）已於 2026-12-04 停用（`enabled=false`，保留紀錄未刪除）。撤案原因：
- 雲端執行環境沒有能開 Threads 頁面的瀏覽器工具；嘗試過的替代路徑（WebFetch、Exa 抓取）都被硬性擋下——WebFetch 被 Threads 的 `robots.txt` 擋，Exa 抓取被安全分類器判定為未經授權存取個人社群帳號擋下，兩者都不是能重試繞過的限制。
- 2026-12-04 曾一度改成綁定 Hank 的 MSI 電腦（`requires_local_device`）執行，但 Hank 的電腦平常在排程觸發時間並不會是開著的，綁定電腦等於每天都缺漏，不能真的解決問題。
- 使用者 2026-12-04 裁示：與其讓它每天空轉缺漏，不如直接撤掉這兩個來源，不再嘗試擷取。

以下 14.1～14.3 節保留作為歷史紀錄（曾經怎麼設計、為什麼走不通），不代表仍在運作。已寫入的歷史資料仍留在 `data` 分支 `vendor/*.json`（最後一批含 2026-12-04 的全缺漏記錄），不回溯刪除。

使用者 2026-12-03 明確裁示：固定在有開盤日的每天下午 15:40，讀取兩家券商在 Threads 發布的盤後圖卡，「直接當資料來源用」。這兩份是券商自己整理、非期交所或 FinMind 的官方一手數字，性質上屬於本文件第 2、4.1 節講的「媒體／券商數字」，但使用者對這兩個特定來源明確要求例外，所以：

- **這個例外只適用於這兩個來源**，不代表「不用媒體數字」原則整體放寬；之後若有其他媒體或券商數字要併入資料池主線（`pool/catalog.json` 的官方/FinMind 項目），仍要個別徵詢。
- **不進 `pool/catalog.json` 與官方 `digest.json`**。這兩份維持對帳式、雙來源比對等品質機制只服務官方一手與 FinMind 數字；券商社群圖卡另存一條平行路徑，避免把自算、非官方性質的數字混進有雙來源比對保證的主線資料。

### 14.1 兩個來源

| 項目 | 來源 1 | 來源 2 |
|---|---|---|
| 券商／報告名稱 | 華南期貨「期貨選擇權日報」 | 統一期貨「盤後籌碼快報」（2026-12-03 確認取代原先誤認的凱基期貨；凱基期貨在 Threads 查無對應帳號） |
| Threads 帳號 | `@hsu9351`（華南期貨業務本人，貼自家報告，穩定） | `@wang.sisters`（統一期貨業務本人，貼自家報告） |
| 內容性質 | 大盤、三大法人、台指期／選擇權籌碼 | 加權指數、台指期、三大法人現貨與期貨淨額、大台散戶多空比等 |
| 實測發文時間（2026-12-03） | 約 15:44（略晚於 15:40） | 約 15:2x（略早於 15:40） |
| 登入需求 | 不需要（Threads 貼文與個人檔案頁未登入可讀；畫面有「Log in」浮層但不擋內容） | 同左 |

兩個帳號都是券商業務個人帳號，不是券商官方帳號；帳號是否持續、固定地每天發同一份報告，仍要靠排程本身的「找不到就記錄缺漏」機制長期觀察，不是一次性驗證就能保證。

### 14.2 排程與執行方式

- 排程：每週一至週五 15:40（台灣時間）觸發一次；實際是否為交易日，由觸發後的程式用資料池既有的 `series/tw_calendar.csv`／`pool.calendar` 交易日曆判斷，非交易日直接結束、不做任何事（原因：國定假日不一定落在週末，cron 本身無法排除）。
- 因為兩帳號實測發文時間有略早於、略晚於 15:40 的情形，觸發後採短暫重試：15:40 先查一次，查不到就每隔約 10 分鐘再查，最晚到 16:10（共約 3 次嘗試），避免單純因為券商晚發文幾分鐘就整天標記缺漏。
- 用瀏覽器（不登入）開兩個帳號的個人檔案頁，找當天日期的最新貼文（比對貼文時間與今天日期，不是單純抓「最上面那則」，避免抓到舊貼文或非報告性質的閒聊貼文），讀取圖卡內容。
- **2026-12-04 改為「需要電腦」、綁定 MSI**：雲端執行環境沒有能開 Threads 頁面的瀏覽器工具，2026-12-04 15:40 那次執行兩個來源都讀不到（詳見 `data` 分支 `vendor/2026-12-04.json` 的 `missing` 記錄與 note），因此當天把排程（trigger id `trig_01Ezfta6dUzNEe2zTfh5YauG`）改成 `requires_local_device`，綁定 Hank 的 MSI 電腦（由 Hank 本人在 MSI 的 Claude 桌面版開啟「Require this computer」完成，API 無法代為設定）。之後每次執行改用 MSI 上的瀏覽器：優先用 Claude 桌面版內建瀏覽器（`mcp__remote-devices__Claude_Browser__browser_repl` 或桌面版內 `mcp__Claude_Browser__browser_repl`），沒有就用 Chrome 擴充功能（`mcp__claude-in-chrome__*`）。MSI 未開機、Claude 桌面版未開啟、或兩種瀏覽器工具都未啟用時，排程會卡住到觸發超過一小時，由另一個排程「綁定電腦的排程逾時看門狗」（`trig_01BUTsBtUrr8kELqsXqF1pN9`）偵測並傳簡訊提醒 Hank 開機；若當次仍判定為拿不到電腦可用的瀏覽器，兩來源直接記缺漏並附原因，不會乾等。
- 取得的數字一律標示來源（券商名稱＋Threads 帳號）、擷取時間、非官方／券商自算性質，不得在下游報告中寫成期交所或官方統計數字。
- 任一帳號當天重試後仍找不到對應貼文，記一筆缺漏（哪個來源、哪一天），不中斷另一個來源的處理。

### 14.3 存放位置

不寫入 `pool/catalog.json` 管轄的官方 `digest.json` 與 `series/`。另存於 `data` 分支的 `vendor/YYYY-MM-DD.json`，每個來源一個區塊，含 `source`（券商名稱）、`account`（Threads 帳號）、`post_url`、`captured_at`、`fields`（從圖卡讀出的結構化數字）、`note: "非官方，券商自算／整理，不可當官方統計數字引用"`。報告若要引用，需自己讀這個檔案並在文中註明來源，不透過 `pool_read.py` 既有的 profile 機制（那套只服務官方主線）。
- 美股收盤新聞摘要層，供美台與朝邸錄共用。
