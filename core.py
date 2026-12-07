"""Shared plumbing: HTTP, caches, company matching, market data, state, alerts."""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "cache"
STATE_FILE = ROOT / "state" / "seen.json"
REPORTS_DIR = ROOT / "reports"

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"

DEFAULT_CONFIG = {
    "sources": ["fpds", "news", "sec"],
    "min_award_usd": 1_000_000,
    "small_cap_max_usd": 2_000_000_000,
    "small_company_max_revenue_usd": 1_000_000_000,
    "hot_pct_of_market_cap": 2.0,
    "hot_pct_of_revenue": 5.0,
    "large_cap_min_usd": 10_000_000_000,
    "large_cap_hot_pct_of_market_cap": 10.0,
    "include_larger_companies": True,
    "larger_company_min_award_usd": 250_000_000,
    "include_otc": True,
    "min_minutes_between_checks": {"fpds": 30},
    "fpds_lookback_days": 2,
    "fpds_max_signed_age_days": 10,
    "fpds_include_modifications": True,
    "fpds_modification_min_usd": 10_000_000,
    "news_max_age_hours": 36,
    "sec_lookback_days": 1,
    "news_queries": [],
    "usaspending_lookback_days": 14,
    "subject_prefix": "[Gov Contracts]",
}

CORP_FORMS = {"INC", "INCORPORATED", "CORP", "CORPORATION", "LLC", "LLP", "LP", "LTD",
              "LIMITED", "PLC", "PBC", "NV", "SA", "AG", "SE", "GMBH", "THE", "PLLC", "PC"}
TRAILING_FORMS = {"CO", "COMPANY", "COS", "COMPANIES", "HOLDINGS", "HOLDING"}

# Words too common in contractor names to identify a company on their own.
COMMON_WORDS = set("""
GENERAL AMERICAN NATIONAL UNITED INTERNATIONAL GLOBAL ADVANCED FIRST PACIFIC ATLANTIC
SOUTHERN NORTHERN WESTERN EASTERN CENTRAL FEDERAL SYSTEMS TECHNOLOGIES TECHNOLOGY TECH
SOLUTIONS SERVICES ENVIRONMENTAL CONSTRUCTION ENGINEERING MEDICAL HEALTH HEALTHCARE ENERGY
POWER PREMIER STRATEGIC SECURITY DEFENSE DEFENCE APPLIED INTEGRATED NORTH SOUTH EAST WEST US
USA AMERICA CONSOLIDATED STANDARD UNIVERSAL CAPITAL DATA DIGITAL NETWORK SCIENCE SCIENTIFIC
RESEARCH MANAGEMENT CONSULTING GROUP PARTNERS ASSOCIATES ENTERPRISES INDUSTRIES MARINE
AEROSPACE AVIATION LOGISTICS SUPPLY PRECISION DYNAMIC DYNAMICS INNOVATIVE CREATIVE SMART
SUMMIT PINNACLE APEX ALPHA BETA OMEGA DELTA SIGMA ATLAS TITAN EAGLE PATRIOT LIBERTY FREEDOM
FRONTIER HORIZON PHOENIX VECTOR ORION MERIDIAN VANGUARD SENTINEL GUARDIAN CORNERSTONE
KEYSTONE BLUE RED GREEN BLACK WHITE GOLD SILVER STAR NEW GREAT TOTAL PRIME ELITE CORE
ARMY NAVY AIR FORCE SPACE MARINE MARINES PENTAGON NASA GOVERNMENT DEPARTMENT CONTRACT
CONTRACTS COMPANY FIRM STARTUP LOCAL STATE CITY COUNTY REPORT NEWS EXCLUSIVE UPDATE
""".split())

# Words a subsidiary adds to its parent's name ("Amentum Services", "Parsons Government Services").
GENERIC_TAIL = set("""
SERVICES SERVICE FEDERAL GOVERNMENT SOLUTIONS SYSTEMS TECHNOLOGIES TECHNOLOGY DEFENSE DEFENCE
INTERNATIONAL GROUP USA US AMERICA NORTH MISSION SPACE AEROSPACE SECURITY ENGINEERING
""".split())

MATCH_LABELS = {0: "Exact name", 1: "Known subsidiary", 2: "Name prefix", 3: "Probable, verify"}


# --------------------------------------------------------------------------- utils

def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_dotenv() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = ROOT / "config.json"
    if path.exists():
        cfg.update({k: v for k, v in json.loads(path.read_text()).items() if not k.startswith("_")})
    return cfg


def http(url: str, payload=None, headers=None, timeout=60, retries=3, raw=False):
    hdrs = {"User-Agent": "gov-contract-watcher/1.0", "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=body, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                return data if raw else json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def sec_headers() -> dict:
    # The SEC asks automated clients to identify themselves: "<app or name> <email>".
    return {"User-Agent": os.getenv("SEC_USER_AGENT") or "GovContractWatcher admin@example.com"}


class JsonCache:
    """A JSON file of {key: {"t": iso_time, "v": value}} entries with a max age."""

    def __init__(self, name: str, max_age_days: float):
        self.path = CACHE_DIR / name
        self.max_age = dt.timedelta(days=max_age_days)
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def get(self, key):
        hit = self.data.get(str(key))
        if not hit or dt.datetime.now() - dt.datetime.fromisoformat(hit["t"]) > self.max_age:
            return None
        return hit

    def value(self, key, default=None):
        hit = self.get(key)
        return hit["v"] if hit else default

    def put(self, key, value):
        self.data[str(key)] = {"t": dt.datetime.now().isoformat(timespec="seconds"), "v": value}

    def save(self):
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data))


ET = ZoneInfo("America/New_York")


def eastern(when: dt.datetime) -> str:
    """'2026-11-30 5:30pm ET'"""
    t = when.astimezone(ET)
    return f"{t:%Y-%m-%d} {t.hour % 12 or 12}:{t:%M}{'am' if t.hour < 12 else 'pm'} ET"


def lag_text(published_iso) -> str:
    """How long after publication the watcher found it, e.g. 'found 12 min after publication'."""
    if not published_iso:
        return ""
    mins = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(published_iso)).total_seconds() / 60
    if mins < 0:
        return ""
    if mins < 90:
        return f"found {mins:.0f} min after publication"
    return f"found {mins / 60:.1f} hours after publication"


def money(x) -> str:
    if x is None:
        return "n/a"
    x = float(x)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(x) >= div:
            return f"${x / div:.1f}{suf}"
    return f"${x:,.0f}"


def pct(x) -> str:
    if x is None:
        return "n/a"
    return f"{x:.1f}%" if x >= 0.1 else f"{x:.2f}%"


AMOUNT_RE = re.compile(
    r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*(billion|million|thousand|bn|mn|mm|[bmk])?(?![a-z])", re.I)


def parse_amount(text: str):
    """First dollar figure in text, e.g. '$99.8 million' -> 99_800_000."""
    m = AMOUNT_RE.search(text or "")
    if not m:
        return None
    val = float(m.group(1).replace(",", ""))
    unit = (m.group(2) or "").lower()
    mult = {"billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6, "mn": 1e6, "mm": 1e6, "m": 1e6,
            "thousand": 1e3, "k": 1e3}.get(unit, 1)
    return val * mult


# ------------------------------------------------------------------ contract terms

_NUM = r"\d{1,2}(?:\.\d)?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty"
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
          "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20}
BASE_OPTIONS_RE = re.compile(rf"\bbase (?:period|year)s? (?:and|plus|with) ({_NUM}) (?:one-year )?option", re.I)
YEARS_RE = re.compile(rf"\b({_NUM})[- ]years?\b(?![- ]old)|\bover (?:a |the next )?({_NUM}) years\b", re.I)
MONTHS_RE = re.compile(rf"\b({_NUM})[- ]months?\b", re.I)
THROUGH_RE = re.compile(r"\b(?:through|until|thru|ending in)\s+(?:fiscal\s+(?:year\s+)?|FY\s?)?(20\d\d)\b", re.I)
CEILING_RE = re.compile(r"\b(up to|ceiling|potential(?:ly)? (?:worth|value)|could (?:be worth|reach|total)|"
                        r"if all options|maximum (?:value|potential)|IDIQ|indefinite[- ]delivery|BPA|"
                        r"blanket purchase)\b", re.I)
SHARED_RE = re.compile(r"\b(multiple[- ]award|multi[- ]award|multiple[- ]vendor|shared ceiling|contract vehicle|"
                       r"on-?ramp(?:ed)?|GWAC|CLPS|(?:one of|among) (?:\d+|two|three|four|five|six|seven|eight|"
                       r"nine|ten|several|multiple|\w+ other) (?:companies|firms|vendors|awardees|contractors|"
                       r"teams|winners|businesses))\b", re.I)


def _num_word(x: str) -> float:
    return _WORDS.get(x.lower()) or float(x)


def contract_terms(text: str) -> dict:
    """Length in years and value caveats read from award wording.

    years: contract length when stated ("5-year", "over 10 years", "through 2031").
    ceiling: the value is a maximum (IDIQ, "up to"), so orders may total less.
    shared: the value is a ceiling shared by several companies (multiple-award vehicle).
    """
    text = text or ""
    years = None
    m = BASE_OPTIONS_RE.search(text)
    if m:
        years = 1 + _num_word(m.group(1))
    if years is None:
        found = [_num_word(a or b) for a, b in YEARS_RE.findall(text)]
        if found:
            years = max(found)
    if years is None:
        m = MONTHS_RE.search(text)
        if m:
            years = _num_word(m.group(1)) / 12
    if years is None:
        m = THROUGH_RE.search(text)
        if m:
            years = max(1.0, int(m.group(1)) - dt.date.today().year + 0.5)
    if years is not None and not 0 < years <= 30:
        years = None
    shared = bool(SHARED_RE.search(text)) and not re.search(r"\btask order\b", text, re.I)
    return {"years": years, "ceiling": bool(CEILING_RE.search(text)), "shared": shared}


# ------------------------------------------------------------------- name matching

def normalize(name: str) -> str:
    s = (name or "").upper()
    s = re.sub(r"/[A-Z]{2,3}/", " ", s)        # SEC state tags such as /DE/
    s = s.replace("&", " AND ")
    s = re.sub(r"[’']S\b", "", s)                # possessives
    s = re.sub(r"[^A-Z0-9]+", " ", s)
    merged, buf = [], ""
    for tok in s.split():                        # "L L C" -> "LLC", "U S" -> "US"
        if len(tok) == 1 and tok.isalpha():
            buf += tok
            continue
        if buf:
            merged.append(buf)
            buf = ""
        merged.append(tok)
    if buf:
        merged.append(buf)
    if "DBA" in merged:                          # keep the legal name before "doing business as"
        merged = merged[: merged.index("DBA")]
    toks = [t for t in merged if t not in CORP_FORMS]
    while toks and toks[-1] in TRAILING_FORMS:
        toks.pop()
    return " ".join(toks)


def is_joint_venture(name: str) -> bool:
    up = (name or "").upper()
    return "JOINT VENTURE" in up or re.search(r"\bJV\d*\b", up) is not None


def _load_dictionary() -> set:
    """Ordinary English words, so names like "Summit Construction" aren't read as a company's brand.

    data/dictionary_words.txt ships with the project (dictionary words found in SEC company names),
    so it works on servers without a system word list.
    """
    words = set()
    for path in (ROOT / "data" / "dictionary_words.txt", Path("/usr/share/dict/words"), Path("/usr/dict/words")):
        if path.exists():
            words |= {w.strip().upper() for w in path.read_text(errors="ignore").splitlines() if w.strip()}
    return words


class CompanyIndex:
    """SEC list of public companies, searchable by normalized name, ticker and CIK."""

    def __init__(self, cfg: dict):
        cache = JsonCache("sec_tickers.json", max_age_days=7)
        raw = cache.value("all")
        if raw is None:
            log("Downloading SEC list of public companies...")
            raw = http(SEC_TICKERS_URL, headers=sec_headers())
            cache.put("all", raw)
            cache.save()
        fields = raw["fields"]
        self.by_norm: dict[str, dict] = {}
        self.by_ticker: dict[str, dict] = {}
        self.by_cik: dict[int, dict] = {}
        self.first_word: dict[str, set] = defaultdict(set)
        for row in raw["data"]:
            r = dict(zip(fields, row))
            if not r.get("ticker"):
                continue
            if r.get("exchange") == "OTC" and not cfg["include_otc"]:
                continue
            cik = int(r["cik"])
            rec = self.by_cik.get(cik)
            if rec is None:  # the SEC file lists a company's main ticker first
                rec = {"cik": cik, "name": r["name"], "ticker": r["ticker"],
                       "exchange": r.get("exchange") or "?"}
                self.by_cik[cik] = rec
                norm = normalize(r["name"])
                if norm:
                    self.by_norm.setdefault(norm, rec)
                    self.first_word[norm.split()[0]].add(cik)
            self.by_ticker.setdefault(r["ticker"].upper(), rec)
        self.dictionary = _load_dictionary()
        self.aliases: dict[str, str] = {}
        alias_file = ROOT / "aliases.json"
        if alias_file.exists():
            for name, ticker in json.loads(alias_file.read_text()).items():
                if not name.startswith("_"):
                    self.aliases[normalize(name)] = ticker.upper()
        log(f"Loaded {len(self.by_cik):,} public companies and {len(self.aliases)} subsidiary aliases")

    def distinctive(self, word: str) -> bool:
        return (len(word) >= 4 and not word.isdigit() and word not in COMMON_WORDS
                and word not in self.dictionary)

    def match_one(self, name: str, loose: bool = False):
        """(tier, company) for one name, or None. Lower tier = more certain.

        loose=True also accepts a distinctive first word ("Kratos wins..."), which
        suits short news headlines but not legal names on government records.
        """
        if not name or is_joint_venture(name):
            return None
        norm = normalize(name)
        if not norm:
            return None
        toks = norm.split()
        if norm in self.by_norm and (len(toks) > 1 or len(norm) >= 3):
            return 0, self.by_norm[norm]
        for k in range(len(toks), 0, -1):
            alias = " ".join(toks[:k])
            if alias in self.aliases:
                rec = self.by_ticker.get(self.aliases[alias])
                if rec:
                    return 1, rec
        for k in range(len(toks) - 1, 0, -1):
            head = " ".join(toks[:k])
            if head in self.by_norm and (k > 1 or self.distinctive(head)):
                return 2, self.by_norm[head]
        first = toks[0]
        # "Amentum Services" -> Amentum: a one-word company name plus generic words. Needed because
        # some brand names are also rare dictionary words (amentum, parsons).
        if (loose and len(toks) > 1 and first in self.by_norm and len(first) >= 5
                and first not in COMMON_WORDS and all(t in GENERIC_TAIL for t in toks[1:])):
            return 3, self.by_norm[first]
        if loose and self.distinctive(first) and len(self.first_word.get(first, ())) == 1:
            return 3, self.by_cik[next(iter(self.first_word[first]))]
        return None

    def match(self, names, loose: bool = False):
        """Best (tier, company, matched_name) over several candidate names."""
        best = None
        for name in names:
            hit = self.match_one(name, loose)
            if hit and (best is None or hit[0] < best[0]):
                best = (hit[0], hit[1], name)
                if hit[0] == 0:
                    break
        return best


# ------------------------------------------------------------------ market data

def _annual_values(facts: dict, taxonomy: str, tag: str):
    units = facts.get("facts", {}).get(taxonomy, {}).get(tag, {}).get("units", {})
    for entry in units.get("USD", []):
        if not entry.get("start") or not entry.get("end"):
            continue
        days = (dt.date.fromisoformat(entry["end"]) - dt.date.fromisoformat(entry["start"])).days
        if 340 <= days <= 380:
            yield entry


def company_financials(cik: int, cache: JsonCache) -> dict:
    hit = cache.get(cik)
    if hit:
        return hit["v"]
    out = {"shares": None, "revenue": None, "revenue_year_end": None}
    try:
        facts = http(SEC_FACTS_URL.format(cik=cik), headers=sec_headers(), timeout=90)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            log(f"  SEC financials failed for CIK {cik}: {e}")
            return out
        cache.put(cik, out)
        return out
    except Exception as e:  # noqa: BLE001
        log(f"  SEC financials failed for CIK {cik}: {e}")
        return out

    shares = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {}) \
        .get("units", {}).get("shares", [])
    if shares:
        latest = max(shares, key=lambda e: (e.get("filed", ""), e.get("end", "")))
        # Companies with several share classes report one figure per class.
        out["shares"] = sum(e["val"] for e in shares
                            if e.get("accn") == latest.get("accn") and e.get("end") == latest.get("end"))
        out["shares_as_of"] = latest.get("end")

    best = None
    for taxonomy, tag in (("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                          ("us-gaap", "Revenues"),
                          ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"),
                          ("us-gaap", "SalesRevenueNet"),
                          ("ifrs-full", "Revenue")):
        for entry in _annual_values(facts, taxonomy, tag):
            key = (entry["end"], entry.get("filed", ""))
            if best is None or key > best[0]:
                best = (key, entry)
    if best:
        out["revenue"] = best[1]["val"]
        out["revenue_year_end"] = best[1]["end"]
    cache.put(cik, out)
    return out


_yahoo_limited = False


def market_cap(ticker: str, shares, cache: JsonCache):
    """Market cap in USD, or None. Uses Finnhub if FINNHUB_API_KEY is set, else Yahoo price x SEC shares."""
    hit = cache.get(ticker)
    if hit:
        return hit["v"]
    global _yahoo_limited
    mcap = None
    key = os.getenv("FINNHUB_API_KEY")
    if key:
        try:
            prof = http("https://finnhub.io/api/v1/stock/profile2?" +
                        urllib.parse.urlencode({"symbol": ticker, "token": key}), timeout=30, retries=2)
            if prof.get("marketCapitalization") and prof.get("currency", "USD") == "USD":
                mcap = float(prof["marketCapitalization"]) * 1e6   # Finnhub reports millions
        except Exception as e:  # noqa: BLE001
            log(f"  Finnhub lookup failed for {ticker}: {e}")
    if mcap is None and shares and not _yahoo_limited:
        try:
            data = http(YAHOO_CHART_URL.format(ticker=ticker), timeout=30, retries=1)
            meta = data["chart"]["result"][0]["meta"]
            if meta.get("currency") in (None, "USD") and meta.get("regularMarketPrice"):
                mcap = float(meta["regularMarketPrice"]) * shares
        except urllib.error.HTTPError as e:
            if e.code == 429:
                _yahoo_limited = True   # respect the limit: no more Yahoo calls this run
                log("  Yahoo is rate-limiting price lookups; sizing by revenue for the rest of this run")
            else:
                log(f"  price lookup failed for {ticker}: {e}")
        except Exception as e:  # noqa: BLE001
            log(f"  price lookup failed for {ticker}: {e}")
    if mcap is not None:
        cache.put(ticker, mcap)
    return mcap


def size_label(mcap) -> str:
    if mcap is None:
        return "size unknown"
    if mcap < 300e6:
        return "micro cap"
    if mcap < 2e9:
        return "small cap"
    if mcap < 10e9:
        return "mid cap"
    return "large cap"


def enrich(signals: list[dict], cfg: dict) -> list[dict]:
    """Add market cap / revenue context and an alert bucket; drop what doesn't qualify."""
    fcache = JsonCache("financials.json", max_age_days=7)
    mcache = JsonCache("market_caps.json", max_age_days=0.25)
    for cik in sorted({s["company"]["cik"] for s in signals}):
        if not fcache.get(cik):
            company_financials(cik, fcache)
            time.sleep(0.15)  # SEC fair-access limit is 10 requests/second
    fcache.save()
    for s in signals:
        fin = fcache.value(s["company"]["cik"], {}) or {}
        market_cap(s["company"]["ticker"], fin.get("shares"), mcache)
    mcache.save()

    out = []
    for s in signals:
        c = s["company"]
        fin = fcache.value(c["cik"], {}) or {}
        mcap = mcache.value(c["ticker"])
        rev = fin.get("revenue")
        amount = s.get("amount")
        years = s.get("years")
        # Multi-year awards are compared per year, so a 10-year $1B award counts like $100M.
        annual = amount / years if amount and years and years > 1.5 else None
        basis = annual or amount
        s.update({
            "ticker": c["ticker"], "company_name": c["name"], "exchange": c["exchange"],
            "market_cap": mcap, "revenue": rev, "annual": annual,
            "pct_mcap": basis / mcap * 100 if basis and mcap else None,
            "pct_rev": basis / rev * 100 if basis and rev else None,
        })
        if amount is not None and amount < cfg["min_award_usd"]:
            continue
        # Size by market cap when we have it, otherwise by annual revenue.
        if mcap is not None:
            small = mcap <= cfg["small_cap_max_usd"]
            s["size"] = size_label(mcap)
        elif rev:
            small = rev <= cfg["small_company_max_revenue_usd"]
            s["size"] = f"{'small' if small else 'larger'} by revenue"
        else:
            small = None
            s["size"] = "size unknown"
        if mcap is not None and mcap >= cfg["large_cap_min_usd"]:
            # Big primes win billion-dollar awards every month; only a very large one is news.
            material = (s["pct_mcap"] or 0) >= cfg["large_cap_hot_pct_of_market_cap"]
        else:
            material = ((s["pct_mcap"] or 0) >= cfg["hot_pct_of_market_cap"]
                        or (s["pct_rev"] or 0) >= cfg["hot_pct_of_revenue"])
        if s.get("shared"):
            if small is False:
                continue      # a larger company's slot on a shared vehicle rarely moves anything
            s["bucket"] = "shared"
        elif material:
            s["bucket"] = "hot"   # any size: a $5B award to a $6B company matters as much as a small cap's win
        elif small is None:
            s["bucket"] = "unknown"
        elif small:
            s["bucket"] = "small"
        elif cfg["include_larger_companies"] and (amount or 0) >= cfg["larger_company_min_award_usd"]:
            s["bucket"] = "large"
        else:
            continue
        out.append(s)
    order = {"hot": 0, "small": 1, "unknown": 2, "shared": 3, "large": 4}
    out.sort(key=lambda r: (order[r["bucket"]], -(r["pct_mcap"] or r["pct_rev"] or -1), -(r.get("amount") or 0)))
    return out


# ------------------------------------------------------------------------ state

def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("seen", {})
    cutoff = (dt.date.today() - dt.timedelta(days=120)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= cutoff}
    return state


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))


# ------------------------------------------------------------------------ output

SECTIONS = [
    ("hot", "Priority: the award is material to the company",
     "The award is at least {hp}% of market cap or {hr}% of annual revenue ({lhp}% of market cap for companies "
     "over {lcap}), per year when the contract length is stated. Biggest share of the company first."),
    ("small", "Other small-company wins", "Market cap under {small}, or revenue under {smallrev}."),
    ("unknown", "Public companies of unknown size",
     "No price or revenue on file. Many are small or foreign listings, so check them by hand."),
    ("shared", "Small companies on shared contract vehicles",
     "The value is a ceiling shared with other companies, so this company's share is unknown. "
     "Not counted as material."),
    ("large", "Larger companies, big awards", "Above the small-company line and not material, award at least {big}."),
]


def _value_notes(r) -> list[str]:
    notes = [r.get("amount_note") or ""]
    if r.get("annual"):
        notes.append(f"about {money(r['annual'])}/yr over {r['years']:g} yrs")
    if r.get("shared"):
        notes.append("shared ceiling")
    elif r.get("ceiling"):
        notes.append("ceiling: orders may total less")
    return [n for n in notes if n]


def render(rows: list[dict], cfg: dict, summary: str, extra_links: list[tuple[str, str]]):
    fmt = {"small": money(cfg["small_cap_max_usd"]), "smallrev": money(cfg["small_company_max_revenue_usd"]),
           "hp": cfg["hot_pct_of_market_cap"],
           "hr": cfg["hot_pct_of_revenue"], "big": money(cfg["larger_company_min_award_usd"]),
           "lhp": cfg["large_cap_hot_pct_of_market_cap"], "lcap": money(cfg["large_cap_min_usd"])}
    hot = [r for r in rows if r["bucket"] == "hot"]
    small = [r for r in rows if r["bucket"] in ("hot", "small")]

    def brief(r):
        amt = money(r["amount"]) if r.get("amount") else "amount n/a"
        per = "/yr" if r.get("annual") else ""
        bits = [f"{pct(r[k])} of {label}" for k, label in (("pct_mcap", "mkt cap"), ("pct_rev", "rev")) if r.get(k)]
        extra = f" ({', '.join(bits)}{per})" if bits else ""
        return f"{r['ticker']} {amt}{extra}"

    if hot:
        subject = f"{cfg['subject_prefix']} {len(hot)} material win{'s' * (len(hot) != 1)}: " + \
            ", ".join(brief(r) for r in hot[:3])
    elif small:
        subject = f"{cfg['subject_prefix']} {len(small)} small-cap win{'s' * (len(small) != 1)}: " + \
            ", ".join(brief(r) for r in small[:3])
    elif rows:
        subject = f"{cfg['subject_prefix']} {len(rows)} public-company award{'s' * (len(rows) != 1)}: " + \
            ", ".join(brief(r) for r in rows[:3])
    else:
        subject = f"{cfg['subject_prefix']} No new public-company awards"

    lines = [subject, summary, ""]
    for bucket, title, _ in SECTIONS:
        group = [r for r in rows if r["bucket"] == bucket]
        if not group:
            continue
        lines.append(f"== {title} ==")
        for r in group:
            per = " per year" if r.get("annual") else ""
            lines.append(f"{r['ticker']} ({r['exchange']}, {r['size']}, mkt cap {money(r['market_cap'])}): "
                         f"{money(r.get('amount'))} ({'; '.join(_value_notes(r))}) = "
                         f"{pct(r['pct_mcap'])} of mkt cap, {pct(r['pct_rev'])} of revenue{per}")
            lag = lag_text(r.get("published"))
            lines.append(f"   {r['source']} - {r['kind']} - {r.get('agency') or ''} - {r.get('date') or ''}"
                         + (f" ({lag})" if lag else ""))
            lines.append(f"   {(r.get('description') or '')[:200]}")
            lines.append(f"   Matched '{r['matched_name']}' -> {r['company_name']} [{MATCH_LABELS[r['tier']]}]")
            lines.append(f"   {r['url']}")
        lines.append("")
    for label, url in extra_links:
        lines.append(f"{label}: {url}")
    text_body = "\n".join(lines)

    e = html.escape
    th = 'style="text-align:left;padding:6px 8px;border-bottom:2px solid #d0d5dd;font-size:12px;color:#475467;white-space:nowrap"'
    td = 'style="padding:8px;border-bottom:1px solid #eaecf0;vertical-align:top;font-size:13px;color:#101828"'
    muted = "font-size:12px;color:#667085"

    def per_yr(r, k="pct_mcap"):
        return f" <span style='{muted}'>per yr</span>" if r.get("annual") and r.get(k) is not None else ""
    parts = [f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{e(subject)}</title></head>
<body style="margin:0;padding:24px;background:#f9fafb;font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif">
<div style="max-width:1100px;margin:0 auto;background:#fff;border:1px solid #eaecf0;border-radius:8px;padding:24px">
<h1 style="margin:0 0 4px;font-size:20px;color:#101828">Federal contract wins by public companies</h1>
<p style="margin:0 0 20px;color:#475467;font-size:13px">{e(summary)}</p>"""]
    if not rows:
        parts.append('<p style="font-size:14px">Nothing new matched your filters.</p>')
    for bucket, title, note in SECTIONS:
        group = [r for r in rows if r["bucket"] == bucket]
        if not group:
            continue
        color = "#b42318" if bucket == "hot" else "#101828"
        parts.append(f'<h2 style="margin:24px 0 2px;font-size:16px;color:{color}">{e(title)} ({len(group)})</h2>'
                     f'<p style="margin:0 0 8px;{muted}">{e(note.format(**fmt))}</p>')
        parts.append(f'<table style="border-collapse:collapse;width:100%"><tr>'
                     f'<th {th}>Company</th><th {th}>Value</th><th {th}>% of mkt cap</th>'
                     f'<th {th}>% of revenue</th><th {th}>Source</th><th {th}>What</th></tr>')
        for r in group:
            warn = "" if r["tier"] < 3 else ' <span style="color:#b54708">(check match)</span>'
            parts.append(
                f"<tr><td {td}><b>{e(r['ticker'])}</b> <span style='color:#667085'>{e(r['exchange'])}</span><br>"
                f"<span style='font-size:12px'>{e(r['company_name'])}</span><br>"
                f"<span style='{muted}'>{e(r['size'])}, mkt cap {e(money(r['market_cap']))}</span></td>"
                f"<td {td}><b>{e(money(r.get('amount')) if r.get('amount') else 'not stated')}</b><br>"
                f"<span style='{muted}'>{'<br>'.join(e(n) for n in _value_notes(r))}</span></td>"
                f"<td {td}><b>{e(pct(r['pct_mcap']))}</b>{per_yr(r)}</td>"
                f"<td {td}>{e(pct(r['pct_rev']))}{per_yr(r, 'pct_rev')}<br>"
                f"<span style='{muted}'>rev {e(money(r['revenue']))}</span></td>"
                f"<td {td}><b>{e(r['source'])}</b><br><span style='{muted}'>{e(r['kind'])}<br>"
                f"{e(r.get('agency') or '')}<br>{e(r.get('date') or '')}"
                f"{'<br>' + e(lag_text(r.get('published'))) if r.get('published') else ''}</span></td>"
                f"<td {td}>{e((r.get('description') or '')[:260])}<br><span style='{muted}'>"
                f"Matched: {e(r['matched_name'])}{warn}</span><br>"
                f"<a href='{e(r['url'])}' style='font-size:12px;color:#1570ef'>Open source</a></td></tr>")
        parts.append("</table>")
    if extra_links:
        parts.append('<p style="margin-top:20px;font-size:13px">' + "<br>".join(
            f"{e(label)}: <a href='{e(url)}' style='color:#1570ef'>{e(url)}</a>" for label, url in extra_links) + "</p>")
    parts.append('<p style="margin-top:24px;color:#98a2b3;font-size:11px">Sources: FPDS (the federal contract database '
                 'USAspending copies from; civilian awards usually appear the day they are signed), news and press '
                 'releases via Google News, and SEC 8-K filings. Market cap = latest price x shares outstanding from '
                 'SEC filings. Companies are matched by name, so check rows marked "check match". Not investment advice.'
                 '</p></div></body></html>')
    return subject, "".join(parts), text_body


def notify(subject: str, html_body: str, text_body: str, rows: list) -> bool | None:
    """True if any alert went out, False if all configured channels failed, None if none configured."""
    to = os.getenv("ALERT_EMAIL_TO")
    sent_any = tried_any = False

    if os.getenv("SMTP_USER") and os.getenv("SMTP_PASSWORD") and to:
        tried_any = True
        try:
            host = os.getenv("SMTP_HOST") or "smtp.gmail.com"
            port = int(os.getenv("SMTP_PORT") or "465")
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = os.getenv("ALERT_EMAIL_FROM") or os.getenv("SMTP_USER")
            msg["To"] = to
            msg.set_content(text_body)
            msg.add_alternative(html_body, subtype="html")
            ctx = ssl.create_default_context()
            if port == 465:
                with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
                    s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=60) as s:
                    s.starttls(context=ctx)
                    s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD"))
                    s.send_message(msg)
            log("Email sent via SMTP")
            sent_any = True
        except Exception as e:  # noqa: BLE001
            log(f"SMTP send failed: {e}")

    if os.getenv("RESEND_API_KEY") and to and not sent_any:
        tried_any = True
        try:
            http("https://api.resend.com/emails", {
                "from": os.getenv("ALERT_EMAIL_FROM") or "Contract Watcher <onboarding@resend.dev>",
                "to": [a.strip() for a in to.split(",")],
                "subject": subject, "html": html_body, "text": text_body,
            }, headers={"Authorization": f"Bearer {os.getenv('RESEND_API_KEY')}"}, retries=2)
            log("Email sent via Resend")
            sent_any = True
        except Exception as e:  # noqa: BLE001
            log(f"Resend send failed: {e}")

    topic = os.getenv("NTFY_TOPIC")
    if topic and rows:
        tried_any = True
        lines = []
        for r in rows[:8]:
            amt = money(r["amount"]) if r.get("amount") else "amount n/a"
            share = f" ({pct(r['pct_mcap'])} of mkt cap)" if r.get("pct_mcap") else ""
            lines.append(f"{r['ticker']}: {amt}{share} - {r.get('agency') or r['source']}")
        try:
            req = urllib.request.Request(
                f"https://ntfy.sh/{topic}", data="\n".join(lines).encode("utf-8"),
                headers={"Title": subject.encode("ascii", "ignore").decode()[:200],
                         "Priority": "high" if any(r["bucket"] == "hot" for r in rows) else "default",
                         "Tags": "moneybag"})
            urllib.request.urlopen(req, timeout=30).read()
            log("Push notification sent via ntfy")
            sent_any = True
        except Exception as e:  # noqa: BLE001
            log(f"ntfy send failed: {e}")

    if not tried_any:
        log("No alert channel configured yet (see .env.example). Report saved but not sent.")
        return None
    return sent_any
