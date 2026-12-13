# Luxury Deal Finder

Finds luxury menswear deals in your sizes every day: a white dress shirt, black dress shoes, black trousers, a full suit, a black leather belt and a handmade leather bag. The brand list has 165 brands. Each listing is compared with comparable items **in the same condition**, and only listings at least **50% below** them count as deals.

Each morning you get an email with the new deals, and the full report is saved with each run.

**Runs for $0.** No subscriptions and no paid services. The AI that reads listings is Google Gemini's free tier, and the marketplaces are read directly from their public pages.

## How it works

```
 eBay API (free) ──────────────┐
 Etsy API (free) ──────────────┤
 Shopify/WooCommerce feeds ────┤                     ┌─ AI reads title + full description (Gemini free tier)
 Marketplaces, read directly ──┼─► pre-filter ─► DB ─┤    brand · item type · every size · condition · flaws · red flags
   Grailed, Poshmark, Mercari, │   (brand, price,    └─ size check ─► value vs comparables ─► report + email
   Vinted, The RealReal,       │    junk words)
   Vestiaire, ThredUp, Bonanza,│
   Ruby Lane, 1stDibs ─────────┘
```

1. **Collect.** Brand × item searches across the sources. eBay runs two passes: newest listings, and auctions ending soonest. Each marketplace gets a set number of brand or search pages a day and rotates through the brands, then opens each *new* listing it finds.
2. **Pre-filter.** Free checks drop listings with no listed brand, prices outside a sane range, and junk ("box only", "women's", "replica").
3. **AI reading.** Each new listing is read once by Gemini Flash-Lite, 8 listings per request. It pulls sizes, condition and brand out of the description, records sizes in the system the listing uses (UK/EU/IT/US), and flags alterations, missing trousers and authenticity doubts.
4. **Size check.** Your sizes are converted to every system luxury brands use (for example a US 10 shoe is a UK 9 and an EU 43). They are kept private: see "Your sizes" below. "Close" fits, like suit trousers that need taking in, are shown with a flag.
5. **Value.** Each listing is compared with the median price of comparable listings in the same condition. The tightest group with enough data wins: same brand + model line, then same brand, then same brand tier. Sold prices are used when there are enough of them. For new items with a credible original retail price and no comparables yet, retail is the fallback. The basis is labeled in the report.
   Shops selling new items at their own prices (store feeds) count only through their own markdowns. A shop's full price is never called a deal just because it's cheaper than other items.
6. **Report.** 50%+ below goes under Deals and is emailed. 40–50% below goes under Close calls. The Sources table shows each marketplace's status for the day (ok, blocked, or skipped by robots.txt).

> **Learning period.** Comparables come from the program's own price history, so discounts become trustworthy after about 3 weeks of daily runs. The report shows a banner until then.

## The free AI (Gemini)

- One key from Google AI Studio, with no credit card.
- On the free tier, each Flash-Lite model allows about 500 requests a day, and a few a minute. The program sends 8 listings per request, spaces requests 6 seconds apart, and uses two models (`gemini-3.1-flash-lite`, then `gemini-3.5-flash-lite`). That works out to about **900 requests, or roughly 7,000 listings a day**.
- When a reader is rate limited it rests for a few minutes and the next reader in the chain takes over; when every model's daily quota is used up, the run stops reading. Unread listings wait for the next day, and the report shows how many are waiting. Quotas reset at midnight Pacific; the daily run starts at 1:23 am Pacific.
- Model names change over time. Run `python -m dealfinder.probe --ai` to see the exact ids your key can use, and put them in `config/settings.yaml` → `ai.gemini.models`.
- **First backup (optional).** If `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` are both set, Cloudflare Workers AI reads next (`@cf/google/gemma-4-26b-a4b-it`, then `@cf/meta/llama-3.1-8b-instruct-fp8-fast`). Its free allowance is 10,000 "neurons" a day for the whole account, roughly 500 listings with these settings, and Cloudflare keeps no copy of what is sent. Order of use: Gemini, Cloudflare, Mistral, OpenRouter, Groq.
- **Second backup (optional).** If the secret `MISTRAL_API_KEY` is set, Mistral (`mistral-small-latest`) reads next, ahead of Groq. Mistral's current docs say its Free plan covers chat and Vibe, not necessarily the API, and its API limits are only shown in its admin panel (admin.mistral.ai > API > Rate limits). If Mistral refuses the key, it is skipped. Keep pay-as-you-go OFF on that account so nothing can be billed.
- **Third backup (optional).** If `OPENROUTER_API_KEY` is set, OpenRouter's free models read next (one free allowance of 50 requests a day, 20 a minute, shared by all of them). GitHub Models was retired by GitHub on 30 July 2026 and Cerebras has no permanent free tier, so neither is used.
- **Backup reader (optional).** If the repository secret `GROQ_API_KEY` is set (free key from console.groq.com/keys), listings Gemini couldn't read because its daily quota ended go to Groq (`openai/gpt-oss-120b`, then `openai/gpt-oss-20b`). Groq's free tier is small, about 150 listings a day per model, so it is a trickle on top of Gemini, not a second Gemini.
- Use **one** key. Google's limits apply per project; spreading the work over several accounts to get past them breaks Google's terms and risks the accounts.
- On the free tier, Google may use the text it is sent to improve its products. Here that's public listing text only.

## Marketplaces read directly

Setup is in `config/marketplaces.yaml`. On every run, the reader:

- **checks robots.txt for every page** and skips anything it disallows. Wildcard rules like `Disallow: /listings/*/edit` are handled properly.
- waits 6 seconds between pages on each site, opens at most 25 results pages and 150 listings per site per day, and identifies itself honestly as `LuxuryDealFinder/1.0`;
- never logs in, solves CAPTCHAs, or uses proxies. If a site answers with a block (403, rate limit, "verify you are human"), the reader stops on that site for the day and the report shows **blocked**;
- reads the product data each listing page publishes for search engines (schema.org / Open Graph) plus the page text, so the AI sees the full description. Pages built with JavaScript are loaded in a headless browser when needed.

| Site | How | Notes |
|---|---|---|
| Grailed | designer pages | robots.txt disallows `/search`; designer pages are allowed |
| Poshmark | brand + category pages | robots.txt disallows `/search`; brand pages are allowed |
| Vestiaire Collective | brand + category pages | robots.txt disallows `/search/` |
| Mercari | search | allowed |
| Vinted | search | allowed |
| The RealReal | search | allowed |
| ThredUp, Bonanza | search | allowed |
| Ruby Lane | search, bags and belts only | mostly vintage |
| 1stDibs | search, bags only | mostly furniture and art |
| eBay, Etsy | official free APIs | faster and more complete than their pages |

**Not included:** Facebook Marketplace, Nextdoor and VarageSale only show listings when you're logged in, and their terms forbid automated access. Craigslist's terms forbid scrapers. OfferUp's robots.txt disallows keyword searches. Depop's robots.txt disallows search and every brand filter (it's in the file but switched off). StockX and GOAT only sell sneakers and streetwear. Whatnot is live video auctions. Reverb, Swappa, Chairish, Kidizen and Curtsy don't sell these items.

**Be realistic about blocking.** Big marketplaces often block automated visitors, especially from data-center addresses like GitHub's. Before you rely on a site, run the checker from where the program will run:

```bash
python -m dealfinder.probe            # every enabled marketplace
python -m dealfinder.probe grailed    # one site
```

For each site it prints whether robots.txt allows the page, whether listings were found or the site blocked it, and a sample listing. If a site works from your home computer but is blocked on GitHub, run the program at home (see step 3 below). If a site has changed its page layout, update its `list_url` or `listing_pattern`. If a site keeps blocking, set `enabled: false`. eBay, Etsy and the store feeds use official channels and are not affected.

## Quick start (about 5 minutes of your time)

1. Unzip the download and move the `luxury-deal-finder` folder into your home folder.
2. Double-click **setup.command** in that folder and paste your keys when asked.

That's it. It installs everything, runs the first search, opens the report, and schedules the daily run at 7:23 am. If macOS blocks the file, right-click it and choose Open.

The detailed steps below are for reference.

## Setup (detailed, for reference)

### 1. Free accounts and keys

| What | Where | Cost |
|---|---|---|
| Gemini API key | aistudio.google.com → Get API key | free, no card |
| eBay developer keys (Production App ID + Cert ID) | developer.ebay.com → Application Keys | free |
| Etsy app keystring + shared secret | etsy.com/developers → Create a new app (approval usually takes a few days) | free |
| Gmail app password *(for email alerts)* | Google Account → Security → App passwords | free |

Any source whose key is missing is skipped and noted in the report. You can start with Gemini + eBay and add Etsy later. The marketplaces and store feeds need no key.

Optional extra sources with free plans (Tavily, SerpApi, Apify) are still in the code but switched off. Turn them on in `config/settings.yaml` if you ever want them.

### 2. Run it on GitHub

The workflow in `.github/workflows/daily.yml` runs the search and emails the result every morning at 4:23 am Eastern.

1. **Settings → Secrets and variables → Actions**, add the secrets `GEMINI_API_KEY`, `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`, `SMTP_USER`, `SMTP_PASSWORD` (a Gmail app password), `ALERT_TO` and `SIZES_YAML` (your sizes, see "Your sizes").
2. **Actions → Deal search → Run workflow** starts a run by hand.
3. The 4:23 am Eastern schedule needs no setting: the workflow is scheduled at both 08:23 and 09:23 UTC (GitHub cron is UTC only) and a small "gate" job lets through only the one that is 4 am in New York, so it stays right in summer and winter. GitHub pauses scheduled workflows after 60 days with no repository activity; if that happens, press **Enable workflow** on the Actions page.
4. Manual runs do **not** get the Gemini key unless you tick `use_gemini` in the Run workflow dialog, so test runs cannot use up the Gemini quota the scheduled run needs. They read with the backup readers instead.

The repository is public, so GitHub Actions minutes are free and unlimited. Never put keys, sizes or personal details in the code: they live in repository secrets.

The email is the result. Nothing generated is committed or published.

### 3. Or run it on your own computer

Marketplaces are less likely to block a home internet connection than GitHub's servers.

```bash
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env   # fill in, then:
set -a; source .env; set +a
python -m dealfinder.probe --ai                     # check the AI key and model names
python -m dealfinder.probe                          # check which marketplaces work from here
python -m dealfinder.main --no-email                # full run
python -m dealfinder.main --sources marketplaces    # just the marketplaces
open docs/index.html
python -m pytest                                    # tests (no keys or network needed)
```

To run it daily, schedule `python -m dealfinder.main` with cron (Mac/Linux) or Task Scheduler (Windows) while the computer is on.

## Your sizes

Your real sizes are not stored in the repository. On GitHub they come from the secret `SIZES_YAML`; on your own computer from `config/sizes.local.yaml` (ignored by git). Both are shaped like `config/sizes.example.yaml`, the sample that ships with the code and tests use. To change your sizes on GitHub: `gh secret set SIZES_YAML < config/sizes.local.yaml`.

## Monthly cost

| Piece | Cost |
|---|---|
| Gemini free tier (AI reading) | $0 |
| eBay, Etsy, store feeds, marketplaces | $0 |
| GitHub Actions (public repo) | $0, unlimited |

## Tuning

Everything lives in `config/`:

- `brands.yaml`: add or remove brands, tiers, aliases and excluded diffusion lines (e.g. Z Zegna, Emporio Armani).
- Your sizes and the "close fit" ranges: see "Your sizes" below.
- `settings.yaml`: what counts for each item (`allowed_item_types`, `allowed_materials`; e.g. bags must be leather briefcases, holdalls, totes, messengers, backpacks or crossbodies, never wash bags or canvas), `require_handmade` for bags, the 50% threshold, minimum condition (default `good`), minimum comparables, price ranges, AI models and pacing, and which sources run.
- `marketplaces.yaml`: per-site addresses, page budgets, delays and link patterns. A site's `brand_slugs` can override a brand's name in its URLs.
- `sites.yaml`: boutique store feeds.

Condition grades: new with tags, new without tags, excellent, very good, good, fair, poor. Listings are only compared within the same grade (new with and without tags count as one group). A listing that says only "pre-owned" is graded `unknown` and left out, so a vague listing never passes as excellent.

## Files

```
config/            brands, sample sizes, settings, marketplaces, store feeds
dealfinder/        the program
  sources/         eBay, Etsy, store feeds, marketplaces (direct), optional Tavily/SerpApi/Apify
  gemini.py        free AI reading (Gemini), batching and quota handling
  extract.py       shared AI instructions + optional Claude reader
  robots.py        robots.txt rules, wildcards included
  probe.py         checks which marketplaces and AI models work from where you run it
  sizes.py         size matching
  comps.py         comparable pricing and the 50% rule
  report.py        HTML report + email
  main.py          the daily pipeline
docs/              the published report (index.html, deals.json)
data/deals.db      price history (kept in the GitHub Actions cache, not in git)
tests/             unit tests and an end-to-end dry run
```
