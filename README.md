# Gov Contract Watcher

Alerts you when a publicly traded company wins a U.S. federal contract. Small
companies come first, because a $30M award matters more to a $200M company
than to Lockheed.

## Why it doesn't just watch USAspending.gov

USAspending is a copy of other systems, so it's always behind:

| Source | How fast | Covers |
|---|---|---|
| **News and press releases** (Google News) | Minutes to hours | Everything companies announce, including Defense awards. Small caps announce material wins the same day. |
| **FPDS** (the system USAspending copies from) | Usually the same day | Civilian agencies; most Defense awards are held back about 90 days |
| **SEC 8-K/6-K filings** (live feed) | Minutes after filing | Contract wins a company treats as material |
| USAspending (optional, `--sources usaspending`) | 3 to 5 days for civilian, about 90 for Defense | Official record, useful as a backfill |

Each run also links the Defense Department's daily contract list (5pm ET,
awards of $7.5M or more) once it's posted.

## What an alert contains

Each award is matched to an SEC-listed company and sized against that company:

- **Priority:** the award is material to the company: at least 2% of market cap
  or 5% of annual revenue. Companies over $10B need 10% of market cap, because
  the big primes win billion-dollar awards every month. When the contract
  length is stated ("10-year", "through 2031"), the value is spread per year
  first. Rows are ordered by share of the company, so small caps rise to the
  top. Example: Amentum's $5.24B Air Force task order on Nov 30, 2026 (about
  83% of its market cap) would have been the top alert by about 5:30pm ET,
  before the stock opened 13% higher on Dec 1.
- **Other small-company wins:** market cap under $2B, not material.
- **Unknown size:** a public company with no price or revenue on file.
- **Shared contract vehicles:** a small company named on a multiple-award
  vehicle. The headline value is a ceiling shared with other companies, so it
  isn't counted as material.
- **Larger companies:** awards of $250M or more that aren't material.

Every row shows the dollar value, % of market cap, % of revenue, the agency,
the source and a link. Values marked "ceiling" (IDIQ, "up to") are maximums,
and actual orders may total less. Matches are by company name. Rows marked
"check match" are educated guesses.

## Run it

Python 3.9+ only, no packages to install.

```bash
python3 watch.py --dry-run --open     # check now, open the report, send nothing
python3 watch.py                      # check now and alert on anything new
```

Each item alerts once; history is kept in `state/seen.json`. Reports are saved
in `reports/` (`reports/latest.html` is the newest).

## Set up alerts

Copy `.env.example` to `.env` and fill in at least one channel:

- **Email through Gmail:** create an app password at
  myaccount.google.com/apppasswords, then set `SMTP_USER`, `SMTP_PASSWORD` and
  `ALERT_EMAIL_TO`.
- **Phone push through ntfy:** install the free ntfy app, subscribe to a long
  random topic name, and set `NTFY_TOPIC` to it. No account is needed, but
  anyone who knows the topic name can read the alerts.
- **Email through Resend:** set `RESEND_API_KEY` and `ALERT_EMAIL_TO`.

## Run it every 5 minutes

**In the cloud (always on):** the repo is public, so GitHub Actions minutes are
free. GitHub's own schedule runs late or not at all when GitHub is busy (one
weekday it ran once in 10 hours), so an outside timer starts the workflow
instead:

1. Create a fine-grained GitHub token limited to this repo, with
   **Actions: Read and write** and nothing else.
2. At cron-job.org, add a job that runs every 5 minutes:
   - URL: `https://api.github.com/repos/bayhaynes789/gov-contract-watcher/actions/workflows/watch.yml/dispatches`
   - Method: `POST`
   - Headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`
   - Body: `{"ref":"main"}`
   - Success response: `204`

The workflow's own schedule (twice an hour) stays on as a backup. FPDS is
checked at most every 30 minutes (`min_minutes_between_checks`), since its data
moves slowly. Each alert shows how many minutes after publication the watcher
found it.

**On this Mac** (only while it's awake):

```bash
./scripts/install-mac-schedule.sh
```

## Tune it

Edit `config.json`:

| Setting | Default | Meaning |
|---|---|---|
| `min_award_usd` | 1,000,000 | Ignore smaller awards |
| `small_cap_max_usd` | 2B | Market-cap line for "small" |
| `small_company_max_revenue_usd` | 1B | Revenue line used when there's no price |
| `hot_pct_of_market_cap` / `hot_pct_of_revenue` | 2 / 5 | What counts as material |
| `large_cap_min_usd` / `large_cap_hot_pct_of_market_cap` | 10B / 10 | Higher bar for big companies |
| `larger_company_min_award_usd` | 250M | Show larger companies only above this |
| `include_larger_companies` | true | Set false to see small companies only |
| `include_otc` | true | Include OTC-traded companies |
| `fpds_modification_min_usd` | 10M | Also alert on contract modifications (options exercised, added funding) at least this big |
| `sources` | fpds, news, sec | Add `usaspending` for the slow official backfill |

If a subsidiary's name doesn't look like its parent's, add it to
`aliases.json`, for example `"ELECTRIC BOAT": "GD"`.

To add news searches, set `news_queries` to a list. Keep each query short:
Google News ignores the `when:1d` time limit on long queries and returns
months-old stories instead. The log warns when a query hits Google's
100-result cap.

## Limits

- Google News sometimes turns away GitHub's cloud servers. When it does, that
  run stops asking Google and searches Bing News instead, which finds fewer
  awards. The next run usually gets a different server.
- The Defense Department's daily contract pages block automated readers, so
  the watcher links to them rather than reading them. Defense wins come from
  company announcements and SEC filings.
- Company filings sometimes repeat an award from months earlier. Each alert
  shows the filing sentence so you can tell.
- Market caps use Yahoo prices, which are free but rate-limited. Add a free
  `FINNHUB_API_KEY` for more reliable figures. The Finnhub path hasn't been
  tested with a live key yet.
- This is a research aid, not investment advice.
