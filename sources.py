"""Where contract awards come from. Each source returns a list of signals:

{key, source, kind, company (SEC record), tier, matched_name, amount, amount_note,
 agency, description, date, url}
"""
from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import html
import os
import re
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from core import JsonCache, contract_terms, eastern, http, log, normalize, parse_amount, sec_headers

ATOM = "{http://www.w3.org/2005/Atom}"


def _signal(key, source, kind, hit, **kw) -> dict:
    tier, company, matched_name = hit
    return {"key": key, "source": source, "kind": kind, "company": company, "tier": tier,
            "matched_name": matched_name, **kw}


# ------------------------------------------------------------------------- FPDS
# FPDS is the government's contract reporting system; USAspending copies from it.
# Agencies report within ~3 business days and most civilian awards show up the
# same day. Most Defense awards are held back ~90 days.

FPDS_FEED = "https://www.fpds.gov/ezsearch/FEEDS/ATOM"
FPDS_MAX_PAGES = 80


def _fpds_page(query: str, start: int):
    url = FPDS_FEED + "?" + urllib.parse.urlencode({"FEEDNAME": "PUBLIC", "q": query, "start": start})
    return ET.fromstring(http(url, headers={"Accept": "application/atom+xml"}, timeout=120, raw=True))


def _fpds_entries(query: str) -> list:
    root = _fpds_page(query, 0)
    entries = root.findall(ATOM + "entry")
    last = 0
    for link in root.findall(ATOM + "link"):
        if link.get("rel") == "last":
            m = re.search(r"start=(\d+)", link.get("href", ""))
            last = int(m.group(1)) if m else 0
    starts = list(range(10, min(last, FPDS_MAX_PAGES * 10) + 1, 10))
    if starts:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for page in pool.map(lambda s: _fpds_page(query, s), starts):
                entries.extend(page.findall(ATOM + "entry"))
    return entries


def _flatten(content) -> dict:
    """First occurrence of every element in an FPDS record, keyed by local name."""
    out = {}
    for el in content.iter():
        local = el.tag.split("}")[-1]
        if "_type" not in out and local in ("award", "IDV", "OtherTransactionAward", "OtherTransactionIDV"):
            out["_type"] = local
        if local not in out:
            out[local] = ((el.text or "").strip(), dict(el.attrib))
    return out


def _num(s: str) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


def fpds_signals(cfg: dict, index) -> list[dict]:
    today = dt.date.today()
    d0 = (today - dt.timedelta(days=cfg["fpds_lookback_days"])).strftime("%Y/%m/%d")
    d1 = (today + dt.timedelta(days=1)).strftime("%Y/%m/%d")
    queries = [f"LAST_MOD_DATE:[{d0},{d1}] MODIFICATION_NUMBER:0 "
               f"ULTIMATE_CONTRACT_VALUE:[{int(cfg['min_award_usd'])},]"]
    if cfg["fpds_include_modifications"]:
        queries.append(f"LAST_MOD_DATE:[{d0},{d1}] OBLIGATED_AMOUNT:[{int(cfg['fpds_modification_min_usd'])},]")
    oldest_signed = (today - dt.timedelta(days=cfg["fpds_max_signed_age_days"])).isoformat()

    seen, signals, total = set(), [], 0
    for q in queries:
        for entry in _fpds_entries(q):
            content = entry.find(ATOM + "content")
            if content is None:
                continue
            total += 1
            f = _flatten(content)

            def g(k):
                return f.get(k, ("", {}))[0]

            def attr(k, a):
                return f.get(k, ("", {}))[1].get(a, "")

            mod = g("modNumber") or "0"
            key = f"fpds:{g('agencyID')}:{g('PIID')}:{mod}"
            if key in seen:
                continue
            seen.add(key)
            signed = g("signedDate")[:10]
            if signed and signed < oldest_signed:
                continue

            names = [g("vendorName"), g("ultimateParentUEIName"), g("UEILegalBusinessName")]
            hit = index.match([n for n in names if n])
            if not hit:
                continue

            obligated = _num(g("obligatedAmount"))
            potential = _num(g("baseAndAllOptionsValue"))
            is_new = mod.strip("0") == ""
            years, ceiling = None, False
            if is_new:
                multiple = "MULTIPLE" in (attr("multipleOrSingleAwardIDC", "description") or "").upper()
                if f.get("_type") == "IDV" and multiple:
                    amount, note = obligated, f"multiple-award vehicle, shared ceiling {potential:,.0f}"
                    kind = "New contract vehicle (multiple-award)"
                else:
                    amount = max(potential, obligated)
                    note = "potential value incl. options" if potential > obligated else "obligated"
                    kind = "New contract vehicle" if f.get("_type") == "IDV" else "New award"
                    ceiling = potential > obligated
                    end = (g("ultimateCompletionDate") or g("lastDateToOrder") or g("currentCompletionDate"))[:10]
                    start = (g("effectiveDate") or g("signedDate"))[:10]
                    try:
                        years = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days / 365.25
                    except ValueError:
                        years = None
            else:
                amount = obligated
                note = "obligated on this modification"
                reason = attr("reasonForModification", "description").title()
                kind = f"Modification ({reason})" if reason else "Modification"
                if amount < cfg["fpds_modification_min_usd"]:
                    continue

            dept = attr("contractingOfficeAgencyID", "departmentName").title()
            sub = attr("contractingOfficeAgencyID", "name").title()
            link = entry.find(ATOM + "link")
            signals.append(_signal(
                key, "FPDS", kind, hit,
                amount=amount, amount_note=note, years=round(years, 1) if years else None,
                ceiling=ceiling, shared=False,
                agency=" / ".join(dict.fromkeys(x for x in (dept, sub) if x)),
                description=g("descriptionOfContractRequirement"),
                date=signed, recipient=g("vendorName"),
                url=link.get("href") if link is not None else "https://www.fpds.gov",
            ))
    log(f"FPDS: {total} contract actions checked, {len(signals)} to public companies")
    return signals


# ------------------------------------------------------------------------- News
# Google News indexes company press releases (GlobeNewswire, PR Newswire, Business
# Wire, Accesswire) and trade press within minutes. This is the fastest source for
# Defense awards, which small caps announce the same day.

GNEWS = "https://news.google.com/rss/search"
BING_NEWS = "https://www.bing.com/news/search"
# Keep queries short: Google News ignores "when:1d" on long OR-chains and returns the most
# relevant stories from the past few months instead, which crowds out new awards.
DEFAULT_NEWS_QUERIES = [
    'awarded contract Army when:1d',
    'awarded contract Navy when:1d',
    'awarded contract "Air Force" when:1d',
    'contract "Space Force" when:1d',
    'awarded contract Pentagon when:1d',
    'awarded "Department of War" contract when:1d',
    'awarded contract (NASA OR "Homeland Security" OR "Veterans Affairs") when:1d',
    'awarded contract (DARPA OR "Missile Defense" OR "Department of Energy" OR BARDA) when:1d',
    '("task order" OR IDIQ) awarded when:1d',
    'contract award billion when:1d',
    'wins contract when:1d',
    'secures contract when:1d',
    'lands contract when:1d',
    'awarded contract when:1d',
]

AWARD_WORDS = r"(?:awarded|awards|wins|won|secures|secured|receives|received|lands|landed|selected|nabs|books|captures|snags|clinches|bags|tapped|announces|gets|inks)"
AWARD_RE = re.compile(rf"\b{AWARD_WORDS}\b", re.I)
CONTRACT_RE = re.compile(r"\b(contracts?|task orders?|delivery orders?|IDIQ|BPA|order|agreement|award)\b", re.I)
LEAD_RE = re.compile(rf"^(?P<co>.+?)\s+(?:stock\s+|shares\s+)?(?:has been |have been |was |is |were )?{AWARD_WORDS}\b", re.I)
AWARDEE_RE = re.compile(r"\b(?:awards|taps|picks|selects|chooses|hands|gives)\s+(?:\$[\d.,]+\s*\w*\s+(?:\w+\s+){0,3}?to\s+)?"
                        r"(?P<co>[A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,4})")
PAREN_TICKER_RE = re.compile(r"(?P<co>[A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,3})\s*\((?P<tk>[A-Z]{1,5})\)")
TICKER_RE = re.compile(r"\b(?:NASDAQ|NYSE(?:\s+American|\s+MKT|\s+Arca)?|NYSEAMERICAN|OTCQX|OTCQB|OTC|CBOE)"
                       r"\s*:\s*\$?([A-Z][A-Z.\-]{0,5})\b", re.I)
FOREIGN_RE = re.compile(
    r"\b(Royal|Canadian|Canada|Australian|Australia|British|UK|U\.K\.|Ministry|Indian|India|NATO|European|EU|"
    r"German|Germany|Japanese|Japan|Korean|Korea|Taiwan|Israeli|Israel|Polish|Poland|Ukrainian|Ukraine|Saudi|"
    r"Emirati|UAE|Middle East|Gulf|Argentin\w*|Mexic\w*|Brazil\w*|Chile\w*|Colombia\w*|Peru\w*|Philippine\w*|"
    r"Indonesia\w*|Vietnam\w*|Thai|Thailand|Singapore\w*|Malaysia\w*|Qatar\w*|Kuwait\w*|Bahrain\w*|Egypt\w*|"
    r"Morocc\w*|Turk\w*|Türkiye|Greek|Greece|Romania\w*|Czech|Danish|Denmark|Dutch|Netherlands|Norw\w*|Swed\w*|"
    r"Finland|Finnish|Spanish|Spain|Ital\w*|French|France|Belgi\w*|Swiss|Switzerland|Austria\w*|Baltic|Lithuania\w*|"
    r"Latvia\w*|Estonia\w*|New Zealand|African|Africa|Nigeria\w*|Kenya\w*|Pakistan\w*|Bangladesh\w*|Chinese|China)\b")
# Short queries also return commercial deals, so a headline must point at the U.S. government,
# or come from an outlet that only covers government contracting.
GOV_HINT_RE = re.compile(
    r"\b(U\.S\.(?!\$)|US(?!\$)|USA|[Ff]ederal|[Gg]overnment|[Mm]ilitary|[Dd]efen[cs]e|Pentagon|DoD|Department of|"
    r"[Tt]ask [Oo]rder|IDIQ|Army|Navy|Naval|Air Force|Marine Corps|Marines|Coast Guard|Space Force|NASA|DARPA|"
    r"DHS|VA|FBI|CBP|ICE|FEMA|NIH|CDC|BARDA|HHS|USDA|IRS|GSA|FAA|NOAA|Treasury|State Department|SOCOM|DISA|"
    r"DLA|NGA|NRO|DTRA|Missile|missiles?|[Mm]unitions|[Hh]ypersonic|Golden Dome|[Ss]ubmarines?|[Ww]arships?|"
    r"ICBM|Veterans)\b")
GOV_OUTLETS = ("govcon wire", "executivegov", "executivebiz", "washington technology", "defense news",
               "breaking defense", "defence blog", "defense daily", "inside defense", "fedscoop",
               "federal news network", "government executive", "govexec", "military.com", "army recognition",
               "naval news", "air & space forces", "defensescoop", "the war zone", "defense one",
               "national defense", "nextgov", "orangeslices", "spacenews", "war.gov", "defense.gov")
US_RE = re.compile(r"\b(U\.?S\.?(?!\$)|American|Pentagon|federal|Department of)\b")
AGENCY_WORDS = [
    ("Space Force", "Space Force"), ("Air Force", "Air Force"), ("Marine Corps", "Marine Corps"),
    ("Navy", "Navy"), ("Army", "Army"), ("Coast Guard", "Coast Guard"), ("DARPA", "DARPA"),
    ("Missile Defense", "Missile Defense Agency"), ("Space Development Agency", "Space Development Agency"),
    ("Pentagon", "Defense Dept"), ("Department of War", "Defense Dept"), ("Department of Defense", "Defense Dept"),
    ("NASA", "NASA"), ("Homeland Security", "DHS"), ("DHS", "DHS"), ("Veterans Affairs", "VA"),
    ("Department of Energy", "Energy Dept"), ("BARDA", "HHS / BARDA"), ("HHS", "HHS"), ("NIH", "NIH"),
    ("FAA", "FAA"), ("GSA", "GSA"), ("Customs and Border", "CBP"), ("State Department", "State Dept"),
]


def _headline_parts(title: str):
    """Split a Google News title into (headline, explicit tickers, candidate company names)."""
    t = re.sub(r"\s+-\s+[^-]+$", "", title).strip()   # drop " - Outlet"
    if " | " in t:
        t = t.split(" | ")[-1].strip()
    tickers = [(m.group(1).upper().rstrip("."), None) for m in TICKER_RE.finditer(t)]
    bare = re.sub(r"\(\s*\)", "", TICKER_RE.sub("", t))
    # "Amentum (AMTM) wins ...": a bare ticker in brackets, checked against the name before it
    tickers += [(m.group("tk"), m.group("co")) for m in PAREN_TICKER_RE.finditer(bare)]
    bare = re.sub(r"\s*\([A-Z]{1,5}\)", "", bare)
    names = []
    m = LEAD_RE.match(bare)
    if m:
        co = re.sub(r"\b(stock|shares)$", "", m.group("co").strip(" ,:;'\"‘’“”"), flags=re.I).strip()
        names.append(co)
        for part in re.split(r"[’']s\s+", co):
            if part and part != co:
                names.append(part)
    m = AWARDEE_RE.search(bare)
    if m:
        names.append(m.group("co"))
    return t, tickers, names


def _rss(url: str):
    return ET.fromstring(http(url, headers={"Accept": "application/rss+xml"}, raw=True, timeout=45, retries=1))


def _google_news(queries: list[str]):
    """(items, refused). Google turns away some cloud servers; when it does, stop for this run."""
    items, capped = [], []
    for i, q in enumerate(queries):
        if i:
            time.sleep(1)   # be polite: one query a second
        url = GNEWS + "?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        try:
            found = list(_rss(url).iter("item"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                log(f"Google News refused this server ({e.code}); no more Google queries this run")
                return items, True
            log(f"Google News query failed: {e}")
            continue
        except Exception as e:  # noqa: BLE001
            log(f"Google News query failed: {e}")
            continue
        if len(found) >= 100:
            capped.append(q)
        items += [(it.findtext("title"), it.findtext("pubDate"), it.findtext("link"), it.findtext("source"))
                  for it in found]
    if capped:
        log(f"News: {len(capped)} queries hit Google's 100-result cap and may miss stories; split them up: {capped}")
    return items, False


def _bing_news(queries: list[str]):
    """Backup for runs Google turns away. Bing's "past 24 hours" filter stands in for when:1d."""
    items = []
    for i, q in enumerate(queries):
        if i:
            time.sleep(1)
        q = re.sub(r"\s*when:\w+", "", q)
        url = BING_NEWS + "?" + urllib.parse.urlencode({"q": q, "format": "rss", "qft": 'interval="7"'})
        try:
            root = _rss(url)
        except urllib.error.HTTPError as e:
            log(f"Bing News query failed: {e}")
            if e.code in (429, 503):
                break
            continue
        except Exception as e:  # noqa: BLE001
            log(f"Bing News query failed: {e}")
            continue
        for it in root.iter("item"):
            link = it.findtext("link") or ""
            real = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("url", [link])[0]
            outlet = next((el.text for el in it if el.tag.endswith("}Source")), None)
            items.append((it.findtext("title"), it.findtext("pubDate"), real, outlet))
    return items


def news_signals(cfg: dict, index) -> list[dict]:
    queries = cfg.get("news_queries") or DEFAULT_NEWS_QUERIES
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=cfg["news_max_age_hours"])
    raw, refused = _google_news(queries)
    provider = "Google News"
    if refused or os.getenv("NEWS_FORCE_BING"):
        provider = "Google + Bing News" if raw else "Bing News"
        raw += _bing_news(queries)
    items, seen_titles = [], set()
    for title, pub, link, outlet in raw:
        title = html.unescape(title or "")
        if title and title not in seen_titles:
            seen_titles.add(title)
            items.append((title, pub, link, outlet))

    signals, by_key = [], {}
    for title, pub, link, outlet in items:
        try:
            published = email.utils.parsedate_to_datetime(pub or "")
        except (TypeError, ValueError):
            continue
        if published < cutoff:
            continue
        headline, tickers, names = _headline_parts(title)
        amount = parse_amount(headline)
        if not AWARD_RE.search(headline):
            continue
        if not (CONTRACT_RE.search(headline) or (amount and re.search(r"\bawards?\b", headline, re.I))):
            continue
        if FOREIGN_RE.search(headline) and not US_RE.search(headline):
            continue
        outlet = outlet or "news"
        if not GOV_HINT_RE.search(headline) and not any(o in outlet.lower() for o in GOV_OUTLETS):
            continue
        hit = None
        for tk, co in tickers:
            rec = index.by_ticker.get(tk)
            if rec and (co is None or normalize(co).split()[:1] == normalize(rec["name"]).split()[:1]):
                hit = (0, rec, f"{co + ' ' if co else ''}({tk}) ticker in headline")
                break
        if not hit:
            hit = index.match(names, loose=True)
        if not hit:
            continue
        ticker = hit[1]["ticker"]
        if amount:
            key = f"news:{ticker}:{amount:.2g}"
        else:
            words = " ".join(normalize(headline).split()[:8])
            key = f"news:{ticker}:{hashlib.sha1(words.encode()).hexdigest()[:10]}"
        agencies = []
        for word, label in AGENCY_WORDS:
            if re.search(rf"\b{re.escape(word)}\b", headline) and label not in agencies:
                agencies.append(label)
        sig = _signal(key, f"News: {outlet}", "Press release / news", hit, **contract_terms(headline),
                      amount=amount, amount_note="from headline" if amount else "amount not in headline",
                      agency=", ".join(agencies[:2]), description=headline,
                      date=eastern(published), published=published.astimezone(dt.timezone.utc).isoformat(),
                      url=link or "")
        if key not in by_key:  # same story from several outlets: keep the earliest, pool the details
            by_key[key] = sig
            signals.append(sig)
            continue
        first = by_key[key]
        first["years"] = first.get("years") or sig.get("years")
        first["ceiling"] = first.get("ceiling") or sig.get("ceiling")
        first["shared"] = first.get("shared") or sig.get("shared")
        if sig["tier"] < first["tier"]:
            first.update(tier=sig["tier"], matched_name=sig["matched_name"])
        if sig["published"] < first["published"]:
            first.update(date=sig["date"], published=sig["published"], url=sig["url"], source=sig["source"],
                         description=sig["description"])
    log(f"News ({provider}): {len(items)} headlines checked, {len(signals)} contract wins by public companies")
    return signals


# --------------------------------------------------------------------- SEC 8-K
# Small caps often file an 8-K the same day they win a material contract.

EFTS = "https://efts.sec.gov/LATEST/search-index"
GOV_RE = re.compile(
    r"\b(U\.S\. (?:Army|Navy|Air Force|Space Force|Marine Corps|Coast Guard|Department|Government)|"
    r"Department of (?:Defense|War|Homeland Security|Energy|Veterans Affairs|Health and Human Services|"
    r"the (?:Army|Navy|Air Force|Interior|Treasury))|Pentagon|NASA|DARPA|BARDA|Defense Logistics Agency|"
    r"Missile Defense Agency|Space Development Agency|federal government|United States Government|"
    r"General Services Administration|Defense Health Agency)\b", re.I)


AWARDED_RE = re.compile(r"\b(awarded|awards|wins|won|secures|secured|lands|landed|selected|"
                        r"receives? an? (?:[\w$.,-]+ ){0,4}?(?:contract|award|order)|"
                        r"received an? (?:[\w$.,-]+ ){0,4}?(?:contract|award|order))\b", re.I)
CONTRACTISH_RE = re.compile(r"\b(contracts?|task orders?|delivery orders?|IDIQ|award)\b", re.I)
BOILERPLATE_RE = re.compile(r"forward-looking|\brisks?\b|\bcould\b|\bmay not\b|uncertaint|no assurance|\bmeans\b", re.I)


def _html_text(raw: bytes) -> str:
    s = raw.decode("utf-8", errors="ignore")
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s))


EDGAR_CURRENT = "https://www.sec.gov/cgi-bin/browse-edgar"


def _sentence(text: str) -> str:
    """First sentence that reads like a U.S. government award with a dollar amount."""
    for sent in re.split(r"(?<=[.!?])(?<!U\.S\.)\s+(?=[A-Z\"“])", text):
        if (AWARDED_RE.search(sent) and CONTRACTISH_RE.search(sent) and GOV_RE.search(sent)
                and parse_amount(sent) and not BOILERPLATE_RE.search(sent)):
            # drop the exhibit header SEC documents start with ("EX-99.1 2 ex99-1.htm EX-99.1 Exhibit 99.1")
            sent = re.sub(r"^EX-\d+\.\d+\s+\d+\s+\S+\s+(?:EX-\d+\.\d+\s+)?(?:\S+\s+)?(?:Exhibit\s+\d+\.\d+\s+)?", "", sent.strip())
            return sent[:400]
    return ""


def _current_filings(form: str) -> list[dict]:
    """SEC's live list of the latest filings of one form type, updated within a minute of filing."""
    url = EDGAR_CURRENT + "?" + urllib.parse.urlencode(
        {"action": "getcurrent", "type": form, "owner": "include", "count": 100, "output": "atom"})
    root = ET.fromstring(http(url, headers=sec_headers(), raw=True, timeout=30))
    out = []
    for e in root.findall(ATOM + "entry"):
        title = e.findtext(ATOM + "title") or ""
        link = e.find(ATOM + "link")
        m = re.search(r"\((\d{10})\)", title)
        acc = re.search(r"/(\d{10}-\d{2}-\d{6})-index", link.get("href", "") if link is not None else "")
        if not (m and acc) or "(Filer)" not in title:
            continue
        summary = html.unescape(e.findtext(ATOM + "summary") or "")
        out.append({"cik": int(m.group(1)), "adsh": acc.group(1), "form": title.split(" - ")[0].strip(),
                    "items": set(re.findall(r"Item (\d\.\d\d)", summary)),
                    "time": e.findtext(ATOM + "updated") or ""})
    return out


def _filing_docs(cik: int, adsh: str, cache: JsonCache) -> list[str]:
    """The filing's main document and press-release exhibits, press releases first."""
    key = f"idx:{adsh}"
    names = cache.value(key)
    if names is None:
        folder = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh.replace('-', '')}"
        listing = http(folder + "/index.json", headers=sec_headers(), timeout=30)
        names = [i["name"] for i in listing.get("directory", {}).get("item", [])
                 if re.search(r"\.html?$", i["name"], re.I) and "index" not in i["name"].lower()
                 and not re.match(r"R\d+\.htm", i["name"])]
        names.sort(key=lambda n: (not re.search(r"ex[-_]?99|press|pr\d", n, re.I), n))
        names = names[:3]
        cache.put(key, names)
    return names


def sec_signals(cfg: dict, index) -> list[dict]:
    today = dt.date.today()
    cache = JsonCache("sec_docs.json", max_age_days=3)
    filings = {}   # adsh -> {cik, form, items, time, docs}

    # 1. Live feed of the latest 8-K and 6-K filings: minutes after a company files.
    for form in ("8-K", "6-K"):
        try:
            for f in _current_filings(form):
                if f["cik"] in index.by_cik:
                    filings.setdefault(f["adsh"], {**f, "docs": None})
        except Exception as e:  # noqa: BLE001
            log(f"SEC live feed ({form}) failed: {e}")
    live = len(filings)

    # 2. Full-text search, which also covers anything filed while the watcher wasn't running.
    params = {"q": '"awarded" "contract"', "forms": "8-K,6-K", "dateRange": "custom",
              "startdt": (today - dt.timedelta(days=cfg["sec_lookback_days"])).isoformat(), "enddt": today.isoformat()}
    try:
        data = http(EFTS + "?" + urllib.parse.urlencode(params), headers=sec_headers(), timeout=60)
        for h in data.get("hits", {}).get("hits", []):
            adsh, _, fname = h["_id"].partition(":")
            src = h["_source"]
            cik = int((src.get("ciks") or ["0"])[0])
            if adsh not in filings:
                filings[adsh] = {"cik": cik, "adsh": adsh, "form": src.get("form") or "",
                                 "items": set(src.get("items") or []), "time": src.get("file_date") or "",
                                 "docs": [fname]}
    except Exception as e:  # noqa: BLE001
        log(f"SEC full-text search failed: {e}")

    signals = []
    for adsh, f in filings.items():
        items, form = f["items"], f["form"]
        if items & {"2.02", "2.03"}:  # earnings releases and loan agreements, not contract wins
            continue
        if form.startswith("8-K") and not items & {"1.01", "7.01", "8.01"}:
            continue
        company = index.by_cik.get(f["cik"])
        if not company:
            continue
        folder = f"https://www.sec.gov/Archives/edgar/data/{f['cik']}/{adsh.replace('-', '')}"
        try:
            docs = f["docs"] or _filing_docs(f["cik"], adsh, cache)
        except Exception as e:  # noqa: BLE001
            log(f"  SEC filing index failed for {adsh}: {e}")
            continue
        sentence, url = "", folder
        for name in docs:
            doc_url = f"{folder}/{name}"
            found = cache.value(doc_url)
            if found is None:
                try:
                    found = _sentence(_html_text(http(doc_url, headers=sec_headers(), raw=True, timeout=60)))
                except Exception as e:  # noqa: BLE001
                    log(f"  SEC document fetch failed: {e}")
                    continue
                cache.put(doc_url, found)
                time.sleep(0.15)   # SEC fair-access limit is 10 requests/second
            if found:
                sentence, url = found, doc_url
                break
        if not sentence:
            continue
        when, published = f["time"], None
        try:
            stamp = dt.datetime.fromisoformat(when)
            if stamp.tzinfo:
                when, published = eastern(stamp), stamp.isoformat()
        except ValueError:
            pass
        signals.append(_signal(
            f"sec:{adsh}", "SEC filing", f"{form} (items {', '.join(sorted(items)) or 'n/a'})",
            (0, company, f"{company['name']} (filer)"), **contract_terms(sentence),
            amount=parse_amount(sentence), amount_note="from filing text",
            agency=(GOV_RE.search(sentence).group(0) if GOV_RE.search(sentence) else ""),
            description=sentence, date=when, published=published, url=url))
    cache.save()
    log(f"SEC: {live} new filings in the live feed, {len(filings)} checked in all, "
        f"{len(signals)} announce a U.S. government award")
    return signals


# ------------------------------------------------------------------ USAspending
# Authoritative but slow (civilian ~3-5 days, Defense ~90 days). Optional backfill.

USASPENDING = "https://api.usaspending.gov/api/v2"


def _recipient_names(recipient_id, cache: JsonCache) -> list[str]:
    if not recipient_id:
        return []
    hit = cache.get(recipient_id)
    if hit:
        return hit["v"]
    try:
        prof = http(f"{USASPENDING}/recipient/{recipient_id}/", timeout=45, retries=2)
    except Exception:  # noqa: BLE001
        return []
    names = [p.get("parent_name") for p in prof.get("parents") or []]
    names += [prof.get("parent_name")] + list(prof.get("alternate_names") or [])
    out = list(dict.fromkeys(n for n in names if n))
    cache.put(recipient_id, out)
    return out


def usaspending_signals(cfg: dict, index) -> list[dict]:
    today = dt.date.today()
    start = today - dt.timedelta(days=cfg["usaspending_lookback_days"])
    fields = ["Award ID", "Recipient Name", "Award Amount", "Base Obligation Date", "Awarding Agency",
              "Awarding Sub Agency", "Description", "recipient_id", "generated_internal_id", "Contract Award Type"]
    awards, page = [], 1
    while page <= 50:
        data = http(f"{USASPENDING}/search/spending_by_award/", {
            "filters": {"award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": start.isoformat(), "end_date": today.isoformat(),
                                         "date_type": "new_awards_only"}],
                        "award_amounts": [{"lower_bound": cfg["min_award_usd"]}]},
            "fields": fields, "sort": "Award Amount", "order": "desc", "limit": 100, "page": page})
        awards += data.get("results", [])
        if not data.get("page_metadata", {}).get("hasNext"):
            break
        page += 1

    rcache = JsonCache("recipients.json", max_age_days=30)
    todo = [a for a in awards if (index.match([a.get("Recipient Name") or ""]) or (9,))[0] > 0]
    ids = sorted({a["recipient_id"] for a in todo if a.get("recipient_id") and not rcache.get(a["recipient_id"])})
    if ids:
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda rid: _recipient_names(rid, rcache), ids))
    rcache.save()

    signals = []
    for a in awards:
        names = [a.get("Recipient Name") or ""] + _recipient_names(a.get("recipient_id"), rcache)
        hit = index.match(names)
        if not hit:
            continue
        signals.append(_signal(
            f"usaspending:{a.get('generated_internal_id')}", "USAspending", a.get("Contract Award Type") or "New award",
            hit, amount=float(a.get("Award Amount") or 0), amount_note="obligated",
            agency=f"{a.get('Awarding Agency')} / {a.get('Awarding Sub Agency')}",
            description=(a.get("Description") or "").strip(), date=a.get("Base Obligation Date"),
            url=f"https://www.usaspending.gov/award/{a.get('generated_internal_id')}"))
    log(f"USAspending: {len(awards)} new awards checked, {len(signals)} to public companies")
    return signals


# ------------------------------------------------------------ DoD daily list link

DOD_RSS = "https://www.war.gov/DesktopModules/ArticleCS/RSS.ashx?ContentType=400&Site=945&max=3"


def dod_daily_link() -> list[tuple[str, str]]:
    """Link to today's Defense Department contract list (published ~5pm ET), if it's out."""
    try:
        root = ET.fromstring(http(DOD_RSS, raw=True, headers={"Accept": "application/rss+xml"}, timeout=30))
        item = root.find("channel/item")
        published = email.utils.parsedate_to_datetime(item.findtext("pubDate"))
        if dt.datetime.now(dt.timezone.utc) - published < dt.timedelta(hours=30):
            return [(f"Defense Dept. {item.findtext('title').strip()}", item.findtext("link").strip())]
    except Exception:  # noqa: BLE001
        pass
    return []


SOURCES = {
    "fpds": fpds_signals,
    "news": news_signals,
    "sec": sec_signals,
    "usaspending": usaspending_signals,
}
