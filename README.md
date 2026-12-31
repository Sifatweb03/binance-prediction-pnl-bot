# Binance Prediction PnL Bot

Telegram bot-এ তোমার Binance Prediction-এর সব profit দেখাবে —
pair অনুযায়ী আলাদা আলাদা (BTC 15m, ETH 15m, NVDA, আর যা যা trade করেছ সব),
**1D / 7D / 30D / All** button সহ। **📸 PnL Card**-এ click করলে Binance
Prediction share card-এর copy look-এর PnL photo তৈরি হবে — সব pair মিলিয়ে
(All Pairs), বেছে নেওয়া সময়ের জন্য, title-এ শুধু তারিখের range
(কোন তারিখ থেকে কোন তারিখ), কোনো pair-এর নাম নয়, QR code নয়, নিচে
বাড়তি লেখা নয় (কালো background, হলুদ BINANCE logo, Won/Loss pill,
বড় সবুজ/লাল total, ROI pill, Total Cost / Total Claim)।

Bot-এর ভেতরে **📊 Open App** button-এ Telegram Mini App (Web App)-ও আছে —
নিচে bottom navigation সহ আসল app-এর মতো premium interface: **Home**
(animated total, ROI, time chart — drag করে কোন ঘণ্টা/দিনে PnL কেমন ছিল দেখা যায়, quick stats), **PnL** (pair
breakdown, pair-এ tap করলে detail), **Bot** (auto trade), **Card**
(range বেছে All Pairs card generate, preview, **Send to chat** দিয়ে bot
chat-এ photo পাঠানো, download/share), **Settings** (dark/light, refresh)।

**Prediction PnL** (Binance account-এর সব settled trade-এর profit) আর
**Bot PnL** (শুধু bot-এর নিজের trade) — দুটো আলাদা হিসাব, কখনো যোগ
করা হয় না। 1D মানে আজকের দিন রাত ১২টা–রাত ১১:৫৯ (Dhaka time)।
উপরে 🌙/☀️ button-এ dark/light mode বদলানো যায় (default Telegram-এর
theme, তোমার পছন্দ মনে থাকে)। PnL card-এর ছবি সবসময় Binance-এর কালো
style-এই হবে।


## Bot errors / health check

Bot errors (feed, API, market matching, quote, order, tick loop,
daily report, Telegram poll) are NOT sent to Telegram. They are
recorded (sanitized, deduped, timestamped) and exposed read-only
at `GET /healthz` with uptime, mode, pairs ON, last tick, feed
source, `last_advance`/`advance_by_pair` (pair, certainty
payout/price, source, decision), `tick_duration_ms`/`tick_max_ms`,
`past_markets` tracked/settled counts and `last_market_debug`
(sanitized structured candidate fields on market no-match) — no
secrets, balances, PnL,
stakes or user ids. Muse's
error-watch cron fetches /healthz and fixes the bot. Trade
entry/result notifications are unchanged. Normal band UNFILLED
is not an error.

## ⚠️ সবচেয়ে জরুরি কথা

**API key, secret, bot token — কখনো chat-এ পাঠাবে না।**
শুধু Railway Variables-এ নিজে বসাবে। কেউ চাইলে দেবে না, আমিও চাইবো না।

## ধাপ ১: Telegram bot বানাও

1. Telegram-এ **@BotFather** খোলো
2. `/newbot` পাঠাও, bot-এর নাম আর username দাও
3. BotFather একটা **token** দেবে — ওটা কপি করে রাখো (chat-এ পাঠিও না)

## ধাপ ২: Binance-এ setup ঠিক আছে কিনা দেখো

API কাজ করতে এই ৪টা লাগবে (Binance-এর নিয়ম):

1. Binance account-এ **KYC / identity verification** করা
2. Binance app-এ **Prediction Account** খোলা
3. Binance app-এ **Prediction SAS authorization** দেওয়া
4. API key-তে **Prediction Trading** permission on

## ধাপ ৩: Binance API key বানাও

1. Binance website/app → Profile → **API Management** → Create API
2. Permission-এ শুধু এগুলো on রাখো:
   - ✅ **Enable Reading**
   - ✅ **Enable Prediction Trading**
   - ❌ **Enable Withdrawals — অবশ্যই OFF**
   - ❌ Spot/Futures trading লাগবে না, OFF রাখো
3. **API Key** আর **Secret Key** কপি করে রাখো (secret একবারই দেখায়)

> Prediction Trading permission থাকলে key দিয়ে trade-ও করা যায়, তাই
> secret কাউকে দেবে না। Key-টা শক্তিশালী — শুধু Railway Variables-এ রাখো।

## ধাপ ৪: Railway-তে deploy

1. এই folder-এর code GitHub-এ তুলে Railway-তে নতুন service বানাও
   (আগের bot-এর মতোই), অথবা Railway CLI দিয়ে deploy করো
2. Service → **Variables**-এ এই ৪টা বসাও:

| Variable | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | BotFather-এর token |
| `BINANCE_API_KEY` | তোমার API key |
| `BINANCE_API_SECRET` | তোমার secret key |
| `ALLOWED_TELEGRAM_USER_ID` | তোমার Telegram user id (নিচে দেখো) |
| `APP_PASSWORD` | অন্য Telegram id-র জন্য password (owner-এর লাগবে না) |

3. Deploy হলে bot চালু হবে। `Procfile` আর `requirements.txt` দেওয়া আছে।

## ধাপ ৫: নিজের Telegram id বের করো

1. Bot চালু হলে তাকে `/myid` পাঠাও — bot তোমার id বলে দেবে
2. সেই id Railway Variables-এ `ALLOWED_TELEGRAM_USER_ID`-তে বসাও
3. এরপর শুধু তুমিই bot ব্যবহার করতে পারবে, অন্য কেউ না

## ধাপ ৬: Mini App (Web App) চালু করো

1. Railway service → **Settings → Networking → Generate Domain** দিয়ে
   public URL বানাও (যেমন `https://xxxx.up.railway.app`)
2. সেই URL-টা Variables-এ বসাও: `WEBAPP_URL` = ওই URL
3. Redeploy করো — bot-এ **📊 Open App** button আসবে
4. (Optional) BotFather → `/mybots` → bot → **Bot Settings → Menu Button**
   → URL হিসেবে একই `WEBAPP_URL` বসালে chat-এর menu থেকেও app খুলবে

`WEBAPP_URL` না বসালে bot আগের মতোই button দিয়ে চলবে, শুধু Mini App
button-টা দেখাবে না। App-এর data শুধু তুমিই দেখতে পারবে — Telegram-এর
initData যাচাই করে তোমার user id মিললেই data দেয়, অন্য কেউ পাবে না।

## ব্যবহার

- `/profit` — 7 দিনের profit, pair অনুযায়ী আলাদা
- **1D / 7D / 30D / All** button — সময় বদলাও
- **Pair button** (BTC 15m, ETH 15m, NVDA…) — শুধু ওই pair বেছে নাও,
  **All Pairs** দিলে সব একসাথে
- **📸 PnL Card** — বেছে নেওয়া সময়ের All Pairs Binance-style PnL photo (তারিখের range সহ)
- **📊 Open App** — Mini App খোলো (smooth interface, card download সহ)
- **🔄 Refresh** — Binance থেকে নতুন হিসাব আনো


## 🤖 Bot Trade (Auto Trade) — আগে Paper, Live পরে

তোমার আগের bot-এর একই rules। **Baked default** (2026-12-17 23:53
screenshot অনুযায়ী, restart-এও এটাই): **ON: BTC 5m N=7, ETH 5m N=7,
ETH5 (15m, N=5), ETH (15m, N=2) — stake $1/$2; BTC 1H N=6,
ETH 1H N=6 — stake $2/$4**। **OFF:** **BTC (5m, N=4), BTC15 (15m,
N=2), ETH3 (15m, N=3), NVDA 15m N=5, ETH1H (1h, N=2), BTC1H (1h,
N=2)** — stake $1/$2। Advance 15m/1H ON, 5m OFF। পুরনো saved
toggle/stake একবার এই default-এ reset হবে (defaults version
migration); তারপর তোমার বদলানো setting-ই থাকবে। পরপর Nটা একই
রঙের candle হলে উল্টো দিকে trade।
**Stake edit:** প্রতিটা pair-এর step1/step2 stake Bot tab থেকে বদলানো
যায় (step1 $0.50–$5, step2 $0.50–$10, step2 >= step1; max round
loss = step1+step2 pair-এর নিচেই দেখায়)।
Payout band: **সব timeframe-এ 1.93x–2.50x** (5m/15m/1h, দুই step-ই),
পুরো candle ধরে খোঁজে (Sifat 2026-12-21)। Step 1 advance floor
1.92x, step 2 advance 1.75x (শেষ ~২০ সেকেন্ডে)। NVDA candle Yahoo Finance থেকে আসে
(US market খোলা থাকলেই), live market না মিললে skip + reason।
**⏩ Advance Entry** (Bot tab-এ toggle: 15m/1H default ON, 5m default
OFF): N−1টা closed candle একই রঙের আর চলতি candle-এর একই দিকের
payout **1.00x–1.01x** হলে (market ~99% নিশ্চিত চলতি candle-ও একই
রঙে শেষ হবে; শেষ ৬০ সেকেন্ডে check, 5m শেষ ৩০ সেকেন্ড; red/green
দুই দিকেই) চলতি candle-কে N-তম ধরে পরের candle-এর step 1 trade
আগেই place হয়। Payout 1.01x-এর বেশি হলে advance হবে না।
Certainty check-এ full-stake quote লাগে না: $1 quote-এ Binance
-9000 liquidity error এলে $0.10/$0.01 quote, তারপর market outcome
price দেখা হয়; তাতেও না হলে same-direction market-এ liquidity
না থাকাটাই certainty ধরা হয় (Sifat rule 2026-12-18)। Paper-এ
advance শুধু real quote থাকলে (`PAPER_USE_QUOTES=1`), না হলে normal
paper entry-ই হবে। Advance-এ step 1 payout 1.92x-এর নিচে থাকলে advance হবে না,
normal entry-ই হবে। Advance place হলে normal trigger duplicate
হবে না; step 1 হারলে step 2 normal নিয়মেই হবে। শেষ মুহূর্তে
candle উল্টে গেলে (flip) trade cancel হয় না — ledger/notification-এ
note থাকে, round চলতে থাকে।
**Candle colour / Past Markets:** candle-এর রঙ আসল open price দিয়ে
হিসাব হয়। Binance **Past Markets** result শুধু `market/detail`-এ
আসে (`outcomes[].winner`, resolved-এর পর) — bot চলতি + পরের
candle-এর market topic id আগেই মনে রাখে, candle close-এর পর
detail পড়ে winner নেয়, cache করে, delay হলে retry করে। সেটাই
authoritative (spot-এর রঙ override করে, দেরিতে এলে run counting
re-sync হয়, duplicate signal হয় না); না পেলে spot/Yahoo fallback
— status-এ `feed_source` দেখায় কোনটা চলছে।
**Market matching:** structured field আগে (symbol, outcomes,
start/end epoch, duration, status, topic/market id), title শুধু
fallback। Next-candle market আগেই prefetch/cache হয়, tick 5s
(entry quote check প্রতি 2s (2026-12-21 থেকে, entry pending থাকলেই))।
Restart/Start/pair ON-এর পর history শুধু sync হয়, পুরনো candle
দিয়ে signal fire হয় না — নতুন candle close হলেই কেবল signal।
**Feed resilience (2026-12-18):** candle native interval-এ আসে
(5m/15m/1h, মাত্র ~13 row — আগের 1m grouping-এ 1H-তে 780 row চেয়ে
HTTP 500 হচ্ছিল)। 5xx/429-এ backoff সহ retry, তারপর fallback host
`data-api.binance.vision`; feed down থাকলে last-good candle কিছুক্ষণ
serve হয়, error toast একবারই দেখায় (spam না)।
**Quote sanity:** payout 10x-এর বেশি / 1x-এর কম হলে বা averagePrice-এর সাথে না মিললে quote বাতিল (ভুল/expired market ধরে নিয়ে) — পরের candidate / fresh re-search হয়, order হয় না; UNFILLED reason-এ market title + window + quote detail থাকে। Market window candle-এর সাথে exact মিলতে হয়।

- App-এর **🤖 Bot Trade** tab থেকে **▶ Start Paper / ⏹ Stop**, pair
  on/off (timeframe অনুযায়ী group করা), প্রতিটা pair-এর stake edit,
  Bot PnL (today/yesterday/7d/30d/all, pair অনুযায়ী), recent rounds।
- **Yesterday PnL:** Home-এ Yesterday PnL stat card + 1D-এর পাশে
  **Yday** button (Home/PnL দুটোতেই) — গতকাল রাত ১২টা থেকে রাত
  ১১:৫৯ (Dhaka) পুরো দিনের after-fee PnL, W-L সহ। Bot-এর /profit
  keyboard-এও Yesterday button আছে।
- Bot command: `/autostart` (paper), `/autostop`, `/autostatus`
  (Bot PnL), `/profit` (Prediction PnL — আলাদা হিসাব)।
- **📸 Bot Trade Card:** Bot tab-এ Live/Paper + 1D/7D/30D/All বেছে
  Generate করলেই bot result-এর card (title-এ তারিখের range, pill-এ
  LIVE/PAPER, নিচে Total Staked / Total Return) — preview, Send to
  chat, Download, Share। Bot-এ `/botcard` (আজকের, live round থাকলে
  live), `/botcard 7d`, `/botcard 30d paper` এভাবেও হবে। Paper আর
  live কখনো এক card-এ মেশে না, Prediction PnL-এর সাথেও না।
- **Paper default।** Paper balance $50 থেকে শুরু, payout simulated
  (label দেওয়া থাকে) — আসল টাকা যায় না।
- **Live সরাসরি app/bot থেকে:** app-এ 🔴 Live চেপে একবার confirm,
  অথবা bot-এ `/autolive` দিয়ে confirm — Railway-তে কোনো switch
  লাগবে না। তবে Binance app-এ Prediction Account + SAS authorization
  আর API key-তে Prediction Trading permission থাকতে হবে, নাহলে
  order fail করবে। ⚠️ Live মানে আসল টাকা যাবে। Restart/redeploy হলে bot
  **stopped** অবস্থায় উঠবে — নিজে থেকে live resume হবে না।
- ⚠️ **Risk:** Live মানে আসল টাকা। Edge পাতলা, losing দিন আসবেই।
  Bot-এর candle হিসাব Binance spot price দিয়ে, কিন্তু Binance
  Prediction settle হয় Chainlink দিয়ে — কাছাকাছি candle-এ দুটো
  আলাদা হতে পারে, তখন bot-এর হিসাব আর আসল result মিলবে না।
- ⚠️ **State reset:** Railway-র filesystem ephemeral — redeploy হলে
  paper balance/round history reset হয়ে যেতে পারে।
- **PnL আলাদা কেন:** Prediction PnL tab account-এর সব settled trade
  দেখায় — live bot-এর trade settle হলে সেখানেও দেখাবে (ওটা
  account-wide)। Bot Trade tab শুধু bot-এর নিজের ledger থেকে হিসাব
  করে, তাই bot আসলে কত profit/loss করলো সেটা ওখানেই ঠিক দেখবে।
  Manual trade আলাদা করে বের করা হয় না (matching নিশ্চিত না বলে
  অনুমান করা হয় না)।
- Optional: `PAPER_USE_QUOTES=1` দিলে paper entry-তে আসল Binance
  quote-এর payout ব্যবহার হবে (order যাবে না, শুধু quote পড়বে)।

- **📅 Daily report:** প্রতিদিন রাত **১২:০০ (Dhaka)**-তে bot নিজে থেকে
  গত দিনের PnL card + summary (total after fees, W-L, win rate, best
  pair, Bot Trade result থাকলে সেটাও) পাঠিয়ে দেবে। Settings tab বা
  `/dailyreport on|off` দিয়ে on/off। Report শুধু 00:00-00:10
  window-তে যাবে, bot midnight-এর আগে থেকে চালু থাকলেই; restart/
  update-এর পর catch-up resend হবে না (duplicate বন্ধ)। Bot
  midnight-এ বন্ধ থাকলে সেদিনের report skip।
- **🧾 Trade Vault sync:** রাত ১২:১০-এ (Dhaka) গত দিনের
  Prediction PnL TOTAL (Home-এর Total Profit, manual trade-সহ,
  after fees; আজকের incomplete কখনো না; আগের ৭ finished দিন
  re-check) Trade Vault-এর Trade Ledger-এ `p.autofun` type-এ
  auto বসে/Update হয়, তারপর Telegram message যায় — এক তারিখে
  একটাই row, duplicate হয় না; ওই তারিখে manual p.autofun থাকলে
  sync skip করে। Bot Trade/Demo PnL যায় না। Key: `SYNC_SECRET`
  বা না থাকলে `APP_PASSWORD` (দুই service-এই আছে)।
- **🔴 Live trade notification:** live trade নিলেই সাথে সাথে message
  (pair, Up/Down, step, $, payout, সময়), result হলেও message
  (WIN/LOSS/STOP, round profit/loss)। Live notification সবসময় on।
  Paper notification default **off** — Settings বা `/papernotify on`
  দিয়ে চালু করা যাবে।
- **🔥 Stats (Home):** win streak (current + best), best day / worst
  day, সবচেয়ে লাভের pair — সব after fees, Dhaka calendar day অনুযায়ী।
- **📋 Trade History tab:** প্রতিটা settled trade এক লাইনে (সময় Dhaka,
  pair, Up/Down, cost → claim, profit/loss after fees)। Filter:
  All / 🤖 Bot / 👤 My trades, range 1D/7D/30D/All,
  50 করে Load more। (Pair chip list সরানো হয়েছে।) Bot live trade ledger-এর সাথে match করে চেনা হয়
  (pair + direction + stake + সময়); paper round PAPER label দিয়ে
  আসে, Prediction PnL-এর সাথে কখনো যোগ হয় না।
- **📉 Drawdown / Risk (Home):** Max Drawdown ($ + %), current
  drawdown, longest losing streak (trades + days), recovery time
  (trough থেকে peak-এ ফিরতে কতদিন / not recovered yet), drawdown
  chart — সব **শেষ ৭ দিনের** (Dhaka calendar, আজসহ ৭ দিন) settled
  PnL থেকে, আগের history হিসেবে আসে না।
- **🔊 Sound:** অনেক ধরনের আলাদা sound — tap, page switch, range,
  filter, toggle on/off, card generate/send, download/share, refresh,
  win/loss/unfilled, error, calendar, bot start/stop, live alert
  (WebAudio, file লাগে না)। Settings → Sound on/off + Sound style
  (Soft / Arcade / Minimal), choice save থাকে। Default ON, Soft।
- **💹 Profit by pair (PnL tab):** এক pair = এক লাইন, যেমন
  `BTC 15m = +$3.00`, `ETH 1H = -$3.00`, `NVDA 15m = +$5.00` —
  সময় দিয়ে আলাদা market ভাগ হয় না, একই pair/timeframe-এর সব
  trade মিলিয়ে এক হিসাব, profit অনুযায়ী সাজানো, W-L সহ। Football
  match অনুযায়ী group হয়।
- **App খুললেই Home + 1D (Today)** আগে আসবে, প্রতিবার fresh open-এ।
- **🗓 Calendar (PnL tab):** মাসের প্রতিদিনের PnL রঙ দিয়ে (সবুজ/লাল),
  দিনে tap করলে detail + ওই তারিখের card generate/send। আগের/পরের
  মাসে যাওয়া যাবে।

## Demo mode (key ছাড়া test)

Railway Variables-এ `DEMO_MODE=1` বসালে sample data দিয়ে bot চলবে,
Binance key লাগবে না। Card-এর look দেখার জন্য। আসল হিসাবের জন্য
`DEMO_MODE` মুছে দাও।

## হিসাব কীভাবে হয়

- Binance API-র settled position history থেকে প্রতিটা settled trade-এর
  `realizedPnl` যোগ করা হয়, pair অনুযায়ী ভাগ করে।
- 1D মানে শেষ ২৪ ঘণ্টা, 7D/30D মানে শেষ ৭/৩০ দিন (settled হওয়ার সময় ধরে)।

## জানা সীমাবদ্ধতা (প্রথম live run-এ মিলিয়ে দেখতে হবে)

- Settlement-এর **আগে sell** করে profit নিলে, সেটা settled history-তে
  আসে কিনা Binance-এর public docs থেকে নিশ্চিত হওয়া যায়নি।
  প্রথমবার bot-এর All time হিসাব Binance app-এর হিসাবের সাথে মিলিয়ে দেখো।
  মিল না হলে screenshot পাঠিও, ঠিক করে দেবো।
- Wallet address bot নিজে খুঁজে নেয়। না পেলে Railway Variables-এ
  `BINANCE_PREDICTION_WALLET` নামে নিজের prediction wallet address বসাও
  (address গোপন না, কিন্তু তবু chat-এ পাঠানোর দরকার নেই)।

## API তথ্য (developer-এর জন্য)

- Base: `https://api.binance.com`, signed SAPI (HMAC-SHA256, `X-MBX-APIKEY`)
- `GET /sapi/v1/w3w/wallet/prediction/wallet/list`
- `GET /sapi/v1/w3w/wallet/prediction/position/settled-history`
  (`walletAddress`, `offset`, `limit`; response-এ `positions[].realizedPnl`,
  `marketTopicTitle`, `settledDate`, `totalCost`, `claimAmount`)
- Auto trade: `GET .../market/list`, `GET .../market/detail`
  (`markets[].tradingStatus=OPEN` হলেই order), `POST .../trade/get-quote`
  (`quoteId`, `amountIn` wei, `amountOut`, `feeAmount`),
  `POST .../trade/place-order-bundle` (MARKET=FOK, LIMIT=GTC,
  SAS authorization লাগে), `GET .../order/history`
- Security type: `PREDICTION_TRADE`
- Advance next-candle matching (2026-12-18): title windows parse
  ET/UTC/UTC+6/Dhaka, 24h times, bare titles (UTC+ET+Dhaka
  variants, exact-window match decides), midnight rollover and
  ISO epoch fields. Advance/early entry does one fresh market
  re-search if the next-candle market lists late, and advance
  retries every tick (~5s) until candle start with certainty
  cached; no-match reasons in /healthz list sanitized open
  candidate titles.
