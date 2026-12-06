"""Find new Summer 2027 internships open to undergraduates and merge them
into data/internships.json.

Usage
-----
    python scripts/scrape.py                     # scrape everything, write the file
    python scripts/scrape.py --dry-run           # scrape, print a report, write nothing
    python scripts/scrape.py --only Vertex Amgen # just these companies
    python scripts/scrape.py --limit 2           # only the first N enabled companies

Companies live in config/companies.json so the list can grow without touching
this file. Standard library only, so the GitHub Action needs no dependencies.

Politeness: honours robots.txt for every host, sleeps between requests, backs
off on HTTP 429, and identifies itself in the User-Agent.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import html
import json
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "internships.json"
CONFIG_FILE = ROOT / "config" / "companies.json"

USER_AGENT = (
    "Mozilla/5.0 (compatible; summer-2027-internship-tracker/1.0; "
    "+https://github.com/topics/internship-tracker)"
)
TODAY = dt.date.today().isoformat()

# A role has to miss this many consecutive successful scrapes of its company
# before it is marked closed. Guards against a flaky page hiding a live role.
MISSES_BEFORE_CLOSED = 2

# How many requests to a host may exhaust their retries on 429 before the
# scraper stops asking that host anything for the rest of the run.
HOST_STRIKE_LIMIT = 3


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

class Fetcher:
    """Small polite HTTP client: robots.txt aware, rate limited, retries 429."""

    def __init__(self, delay=2.0, verbose=True, budget_seconds=None):
        self.delay = delay
        self.verbose = verbose
        self._robots = {}
        self._last_request_at = 0.0
        # A wall-clock budget. Three runs in a row were killed by the job
        # timeout part-way through the company list, and a killed process
        # writes nothing at all - a whole day's scrape lost. Past the
        # deadline the fetcher stops making requests, so main() still reaches
        # the merge and commits whatever it did collect.
        self._deadline = (
            time.monotonic() + budget_seconds if budget_seconds else None
        )
        self.ran_out_of_time = False
        # Consecutive requests to a host that exhausted their retries on 429.
        # Past the limit we stop asking that host anything for the rest of the
        # run: a host throttling this hard is telling us to go away, and each
        # exhausted chain costs about eight minutes for nothing.
        self._strikes = collections.Counter()
        self._given_up = set()

    @staticmethod
    def _host_of(url):
        return urllib.parse.urlsplit(url).netloc.lower()

    def host_blocked(self, url):
        return self._host_of(url) in self._given_up

    def forgive_hosts(self):
        """Clear the strikes, so the retry pass can try a host again."""
        self._given_up.clear()
        self._strikes.clear()

    def out_of_time(self):
        if self._deadline is None:
            return False
        if time.monotonic() >= self._deadline:
            if not self.ran_out_of_time:
                self._log("    time budget spent - stopping fetches, "
                          "keeping what we have")
                self.ran_out_of_time = True
            return True
        return False

    def _log(self, msg):
        if self.verbose:
            print(msg, flush=True)

    def _wait(self):
        # Jitter stops the request pattern looking metronomic, which is part of
        # what trips Workday's throttle on shared CI addresses.
        target = self.delay * random.uniform(0.85, 1.3)
        gap = time.monotonic() - self._last_request_at
        if gap < target:
            time.sleep(target - gap)
        self._last_request_at = time.monotonic()

    def allowed(self, url):
        """True if robots.txt permits fetching url. Unreadable robots.txt = allowed."""
        parts = urllib.parse.urlsplit(url)
        origin = parts.scheme + "://" + parts.netloc
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(origin + "/robots.txt")
            # Retry a throttled robots.txt rather than treating it as absent:
            # a transient 429 must not quietly turn into "crawl whatever".
            backoff = 5.0
            self._robots[origin] = None
            for attempt in range(3):
                try:
                    self._wait()
                    req = urllib.request.Request(
                        origin + "/robots.txt", headers={"User-Agent": USER_AGENT}
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        rp.parse(resp.read().decode("utf-8", "replace").splitlines())
                    self._robots[origin] = rp
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code in (429, 503) and attempt < 2:
                        self._log("    robots.txt HTTP %s, retrying in %.0fs"
                                  % (exc.code, backoff))
                        time.sleep(backoff)
                        backoff *= 2
                        continue
                    # 404 and friends mean there are no rules to honour.
                    break
                except Exception:
                    break
            if self._robots[origin] is None:
                self._log("    could not read %s/robots.txt; proceeding with the "
                          "normal delay" % origin)
            # Respect a declared crawl-delay if it is slower than ours.
            cached = self._robots[origin]
            if cached is not None:
                try:
                    cd = cached.crawl_delay(USER_AGENT)
                    if cd and float(cd) > self.delay:
                        self.delay = float(cd)
                        self._log("    robots.txt asks for a %ss crawl delay; honouring it" % cd)
                except Exception:
                    pass
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def request(self, url, payload=None, attempts=4):
        """GET, or POST when payload is given. Returns parsed JSON or None."""
        if self.out_of_time():
            return None
        if self.host_blocked(url):
            return None
        if not self.allowed(url):
            self._log("    robots.txt disallows %s - skipping" % url)
            return None

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"

        # Workday's throttle window is far longer than a few seconds, so start
        # the backoff high: 5/10/20s simply ran out the attempts and gave up.
        host = self._host_of(url)
        backoff = 15.0
        for attempt in range(attempts):
            self._wait()
            req = urllib.request.Request(url, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    body = json.loads(resp.read().decode("utf-8", "replace"))
                    self._strikes[host] = 0
                    return body
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 503) and attempt < attempts - 1:
                    wait = min(backoff, 120.0) * random.uniform(0.9, 1.2)
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    if retry_after:
                        try:
                            wait = max(wait, min(float(retry_after), 120.0))
                        except ValueError:
                            pass
                    self._log("    HTTP %s, backing off %.0fs" % (exc.code, wait))
                    time.sleep(wait)
                    backoff *= 2
                    continue
                self._log("    HTTP %s for %s" % (exc.code, url))
                if exc.code in (429, 503):
                    self._strikes[host] += 1
                    if self._strikes[host] >= HOST_STRIKE_LIMIT:
                        self._given_up.add(host)
                        self._log("    %s is throttling hard - leaving it alone "
                                  "for the rest of this run" % host)
                return None
            except Exception as exc:  # noqa: BLE001
                if attempt < attempts - 1:
                    time.sleep(backoff)
                    backoff *= 2
                    continue
                self._log("    %s for %s" % (type(exc).__name__, url))
                return None
        return None


# --------------------------------------------------------------------------
# Filtering
# --------------------------------------------------------------------------

YEAR_RE = re.compile(r"\b2027\b")
KIND_RE = re.compile(
    r"\b(intern|interns|internship|internships|co-?op|co-?ops|summer)\b", re.I
)

# Checked against the TITLE only - a title is a deliberate label.
TITLE_BLOCK = [
    re.compile(r"\bph\.?\s?d\.?\b", re.I),
    re.compile(r"\bmba\b", re.I),
    re.compile(r"\bdoctoral\b", re.I),
    re.compile(r"\bpost-?doc", re.I),
    re.compile(r"\bgrad(uate)?\s+student\b", re.I),
    # "Grad Intern - Inflammation" is a graduate-only posting. The \b stops this
    # matching "Undergrad Intern", which is exactly what we want to keep.
    re.compile(r"\bgrad(uate)?\s+intern", re.I),
    re.compile(r"\bpharm\.?\s?d\.?\b", re.I),
    re.compile(r"\bmasters?[-\s]only\b", re.I),
]

# Checked against the DESCRIPTION. Only explicit "nobody else" phrasing counts,
# because plenty of undergrad postings mention PhDs in passing
# ("pursuing a BS, MS or PhD" must NOT be excluded).
DESC_BLOCK = [
    re.compile(r"\bph\.?d\.?[-\s](student|candidate)s?\s+only\b", re.I),
    re.compile(r"\bonly\s+ph\.?d\.?\b", re.I),
    re.compile(r"\bopen\s+(only\s+)?to\s+ph\.?d\.?\s+(students|candidates)\b", re.I),
    re.compile(r"\bmust\s+be\s+(currently\s+)?(enrolled\s+in|pursuing)\s+a\s+ph\.?d\.?\b", re.I),
    re.compile(r"\brequires?\s+a\s+ph\.?d\.?\b", re.I),
    re.compile(r"\bgraduate\s+students?\s+only\b", re.I),
    re.compile(r"\bmba\s+(students|candidates)\s+only\b", re.I),
    re.compile(r"\brestricted\s+to\s+(graduate|doctoral|ph\.?d)", re.I),
    re.compile(r"\bthis\s+(role|position|internship)\s+is\s+for\s+ph\.?d\.?\b", re.I),
    # Master's / graduate-degree requirements, which the PhD patterns miss.
    re.compile(r"\bmust\s+be\s+(currently\s+)?(enrolled\s+in|pursuing)\s+an?\s+"
               r"(master'?s?|m\.?s\.?|graduate)\b", re.I),
    re.compile(r"\bmaster'?s?\s+(degree\s+)?(students?|candidates?)\s+only\b", re.I),
    re.compile(r"\b(master'?s?|graduate)\s+degree\s+(is\s+)?required\b", re.I),
    re.compile(r"\benrolled\s+in\s+a\s+graduate\s+(degree\s+)?program\b", re.I),
    re.compile(r"\bgraduate[-\s]level\s+(students?|coursework\s+required)\b", re.I),
    re.compile(r"\bopen\s+(only\s+)?to\s+(master'?s?|graduate)\s+(students|candidates)\b", re.I),
    re.compile(r"\bcurrently\s+pursuing\s+a\s+(ph\.?d\.?|doctorate|doctoral)\b", re.I),
]

UNDERGRAD_HINT = re.compile(
    r"\b(undergraduate|undergrad|bachelors?|bachelor's|b\.?s\.?\s+(degree|student)|"
    r"rising\s+(junior|senior|sophomore))\b",
    re.I,
)

SEASON_RE = {
    "summer": re.compile(r"\bsummer\b", re.I),
    "spring": re.compile(r"\bspring\b", re.I),
    "fall": re.compile(r"\b(fall|autumn)\b", re.I),
    "winter": re.compile(r"\bwinter\b", re.I),
}


def season_ok(title, description, wanted):
    """Keep a role unless it names a season we did not ask for and none we did.

    A posting that names no season at all ("2027 Intern, Bioanalytical") is kept:
    plenty of summer roles never say "summer" in the title.
    """
    if not wanted:
        return True, ""
    wanted = [s.lower() for s in wanted]
    # The title is the reliable signal; descriptions mention other seasons in passing.
    hits = {name for name, pat in SEASON_RE.items() if pat.search(title)}
    if not hits:
        return True, ""
    if hits & set(wanted):
        return True, ""
    return False, "%s role, wanted %s" % ("/".join(sorted(hits)), "/".join(wanted))


def strip_html(raw):
    if not raw:
        return ""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def title_only_reject(title, seasons=None):
    """Decide from the title alone, before spending a request on the description.

    Returns a reason string to skip, or "" to keep looking. Only rejects on
    signals a description could not overturn: a title saying PhD/MBA, or a
    season we are not tracking. A title with neither 2027 nor an intern word
    is dropped too - the description is not worth a request.
    """
    if not YEAR_RE.search(title) and not KIND_RE.search(title):
        return "title has neither 2027 nor an intern/co-op/summer word"
    for pat in TITLE_BLOCK:
        if pat.search(title):
            return "title says " + pat.pattern
    ok, why = season_ok(title, "", seasons)
    if not ok:
        return why
    return ""


def passes_filters(title, description, seasons=None):
    """Return (keep?, reason-if-dropped)."""
    blob = title + "\n" + description

    if not YEAR_RE.search(blob):
        return False, "no 2027"
    if not KIND_RE.search(blob):
        return False, "not an intern/co-op/summer role"

    ok, why = season_ok(title, description, seasons)
    if not ok:
        return False, why

    for pat in TITLE_BLOCK:
        if pat.search(title):
            return False, "title says " + pat.pattern

    if description:
        for pat in DESC_BLOCK:
            m = pat.search(description)
            if m:
                # "Pursuing a BS, MS or PhD" is an inclusive list, not a bar. Only
                # treat an undergrad mention as cancelling the restriction when it
                # sits in the SAME sentence - otherwise "PhD students only.
                # Undergraduates should see our other programs" would slip through.
                if UNDERGRAD_HINT.search(sentence_around(description, m.start())):
                    continue
                return False, "description restricts to grad: %r" % (m.group(0),)

    return True, ""


def sentence_around(text, index):
    """The sentence containing text[index], used to scope an override."""
    start = max(text.rfind(".", 0, index), text.rfind(";", 0, index),
                text.rfind("\n", 0, index)) + 1
    end_candidates = [p for p in (text.find(".", index), text.find(";", index),
                                  text.find("\n", index)) if p != -1]
    end = min(end_candidates) if end_candidates else len(text)
    return text[start:end + 1]


def undergrad_status(title, description, description_checked):
    """How confident are we that an undergraduate can apply?

    "stated"      - the posting explicitly mentions undergrads/bachelor's
    "not stated"  - we read the description and it never says
    "unchecked"   - we could not read the description (rate limited or skipped)
    """
    if UNDERGRAD_HINT.search(title):
        return "stated"
    if not description_checked or not description:
        return "unchecked"
    return "stated" if UNDERGRAD_HINT.search(description) else "not stated"


# --------------------------------------------------------------------------
# Categorising
# --------------------------------------------------------------------------

# These are word STEMS, so they carry a leading \b but no trailing one:
# "microfluid" has to match "microfluidics", "mechanobiolog" -> "mechanobiology".
FIT_RE = re.compile(
    r"\b(in[-\s]?vitro|microfluid|organ[-\s]?on[-\s]?(a[-\s]?)?chip|organ[-\s]?chip|organoid|"
    r"spheroid|mechanobiolog|biomechanic|tissue[-\s]engineer|cell\s+culture|3d\s+culture|"
    r"bioreactor|lab[-\s]on[-\s]a[-\s]chip|assay\s+development|microphysiolog)",
    re.I,
)
DEVICE_RE = re.compile(
    r"\b(medical\s+device|device\s+(r&d|engineer|development)|implant|catheter|stent|"
    r"orthopaed?ic|orthopedic|prosthe|endoscop|surgical|instrumentation|biomedical\s+engineer|"
    r"mechanical\s+engineer|design\s+assurance|verification\s+and\s+validation)",
    re.I,
)

DEVICE_COMPANIES = {
    "stryker", "medtronic", "boston scientific", "abbott", "danaher", "thermo fisher",
}


def categorise(company, title, description, state):
    """Pick one of the existing category keys. Interests first, geography second."""
    blob = title + " " + description[:4000]

    if FIT_RE.search(blob):
        return "fit"
    if DEVICE_RE.search(blob) or company.strip().lower() in DEVICE_COMPANIES:
        return "devices"
    if state == "MA":
        return "boston"
    return "industry"


# --------------------------------------------------------------------------
# Location parsing
# --------------------------------------------------------------------------

STATE_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC",
}
VALID_ABBR = set(STATE_ABBR.values())

# Workday often returns a bare city ("TARRYTOWN", "South San Francisco"). Without
# this, a Cambridge role looks stateless and misses the Massachusetts filter.
CITY_STATE = {
    # Massachusetts
    "boston": "MA", "cambridge": "MA", "waltham": "MA", "lexington": "MA",
    "woburn": "MA", "andover": "MA", "devens": "MA", "framingham": "MA",
    "worcester": "MA", "bedford": "MA", "billerica": "MA", "canton": "MA",
    "marlborough": "MA", "norwood": "MA", "watertown": "MA", "somerville": "MA",
    "beverly": "MA", "burlington": "MA", "westborough": "MA", "wilmington": "MA",
    # New York (Regeneron)
    "tarrytown": "NY", "rensselaer": "NY", "sleepy hollow": "NY", "armonk": "NY",
    "new york": "NY", "pearl river": "NY",
    # California
    "south san francisco": "CA", "santa clara": "CA", "thousand oaks": "CA",
    "san diego": "CA", "oceanside": "CA", "vacaville": "CA", "emeryville": "CA",
    "foster city": "CA", "san francisco": "CA", "irvine": "CA", "carlsbad": "CA",
    # New Jersey
    "rahway": "NJ", "summit": "NJ", "princeton": "NJ", "madison": "NJ",
    "bridgewater": "NJ", "raritan": "NJ", "branchburg": "NJ",
    # Illinois / Indiana
    "north chicago": "IL", "lake forest": "IL", "abbott park": "IL",
    "deerfield": "IL", "chicago": "IL", "indianapolis": "IN", "warsaw": "IN",
    # Minnesota / Michigan
    "minneapolis": "MN", "minnetonka": "MN", "plymouth": "MN", "mounds view": "MN",
    "kalamazoo": "MI", "portage": "MI",
    # Mid-Atlantic / South / West
    "gaithersburg": "MD", "rockville": "MD", "bethesda": "MD", "frederick": "MD",
    "research triangle park": "NC", "durham": "NC", "raleigh": "NC",
    "west greenwich": "RI", "salt lake city": "UT", "tucson": "AZ", "tempe": "AZ",
    "seattle": "WA", "bothell": "WA", "philadelphia": "PA", "west point": "PA",
    "horsham": "PA", "saint louis": "MO", "st. louis": "MO", "austin": "TX",
}

# If any of these appear, the role is not in the US and must not get a state.
# "Cambridge" and "Wilmington" exist on both sides of the Atlantic.
NON_US = re.compile(
    r"\b(canada|ontario|quebec|toronto|laval|brampton|mississauga|"
    r"united\s+kingdom|england|scotland|ireland|dublin|london|oxford|macclesfield|"
    r"germany|munich|france|paris|switzerland|basel|netherlands|belgium|spain|"
    r"italy|sweden|denmark|norway|finland|poland|czech|austria|hungary|"
    r"japan|china|india|singapore|australia|brazil|mexico|israel|korea|taiwan|"
    r"turkey|dubai|emirates|\bARE\b|\bGBR\b|\bDEU\b|\bCHE\b|\bIRL\b|\bCAN\b)",
    re.I,
)


def location_from_path(path):
    """Recover a location from a Workday externalPath.

    Paths look like "/job/Cambridge-Massachusetts/XMLNAME-2027-Intern_R20100".
    Worth having: locationsText is sometimes empty, and if the detail request
    is rate-limited we would otherwise file a Cambridge role as out of state.
    """
    m = re.match(r"^/job/([^/]+)/", path or "")
    if not m:
        return ""
    slug = m.group(1).replace("--", ", ").replace("-", " ").strip()
    return re.sub(r"\s+", " ", slug)


def parse_state(location):
    """Pull a US state code out of a Workday location string."""
    if not location:
        return ""
    if NON_US.search(location):
        return ""
    # "Boston, MA"
    m = re.search(r",\s*([A-Z]{2})\b", location)
    if m and m.group(1) in VALID_ABBR:
        return m.group(1)
    # "US - Massachusetts - Cambridge" / "United States of America"
    low = location.lower()
    for name, abbr in STATE_ABBR.items():
        if re.search(r"\b" + re.escape(name) + r"\b", low):
            return abbr
    # "USA-MA-Boston"
    for token in re.findall(r"\b([A-Z]{2})\b", location):
        if token in VALID_ABBR and token not in {"US", "UK"}:
            return token
    # A bare city name, longest match first so "south san francisco" wins
    # over "san francisco".
    for city in sorted(CITY_STATE, key=len, reverse=True):
        if re.search(r"\b" + re.escape(city) + r"\b", low):
            return CITY_STATE[city]
    return ""


# --------------------------------------------------------------------------
# Workday source
# --------------------------------------------------------------------------

def workday_search(fetcher, company, site, defaults):
    """Return (postings, complete) for one Workday site, deduped by externalPath.

    complete is False when any page request failed. A throttled page returns
    nothing, which looks exactly like the end of the results - and a short
    list read as a full one is how a live role gets marked closed.
    """
    host, tenant = company["host"], company["tenant"]
    endpoint = "https://%s/wday/cxs/%s/%s/jobs" % (host, tenant, site)
    page_size = defaults.get("page_size", 20)
    max_pages = defaults.get("max_pages_per_term", 5)

    found = {}
    complete = True
    for term in defaults.get("search_terms", ["intern 2027"]):
        for page in range(max_pages):
            payload = {
                "appliedFacets": {},
                "limit": page_size,
                "offset": page * page_size,
                "searchText": term,
            }
            body = fetcher.request(endpoint, payload=payload)
            if not body:
                complete = False
                break
            postings = body.get("jobPostings") or []
            for p in postings:
                path = p.get("externalPath")
                if path:
                    found.setdefault(path, p)
            total = body.get("total", 0)
            if (page + 1) * page_size >= total or not postings:
                break
    return list(found.values()), complete


def workday_detail(fetcher, company, site, path):
    url = "https://%s/wday/cxs/%s/%s%s" % (company["host"], company["tenant"], site, path)
    body = fetcher.request(url)
    if not body:
        return {}
    return body.get("jobPostingInfo") or {}


def scrape_workday(fetcher, company, defaults, verbose=True, known=None):
    """Return (roles, ok). ok=False means the scrape failed; nothing gets closed.

    'known' maps a requisition id or normalised URL to a role already in the
    data file whose description we read on an earlier run. Those cost no
    detail request: the stored entry is in the file because it already passed
    the grad-only filter, and a posting's requirements do not change under it.
    """
    known = known or {}
    sites = [company["site"]] + list(company.get("extra_sites", []))
    roles = []
    # The same requisition appears on several of a tenant's sites. Its externalPath
    # differs per site (".._REQ-31303-1" vs "..-2"), so dedupe on the requisition id
    # where Workday gives us one and fall back to the path. Doing this before the
    # detail fetch saves a request per duplicate.
    seen = set()
    any_site_ok = False
    want_desc = defaults.get("fetch_descriptions", True)
    desc_budget = defaults.get("max_descriptions_per_company", 40)

    was_out_of_time = fetcher.ran_out_of_time
    all_complete = True

    base = "https://%s/" % company["host"]
    for site in sites:
        if fetcher.out_of_time() or fetcher.host_blocked(base):
            break
        if verbose:
            print("  site %s" % site, flush=True)
        postings, complete = workday_search(fetcher, company, site, defaults)
        if postings:
            any_site_ok = True
        if not complete:
            all_complete = False
            if verbose:
                print("    search was cut short - this site's list is partial",
                      flush=True)
        if verbose:
            print("    %d postings matched the search terms" % len(postings), flush=True)

        for p in postings:
            title = (p.get("title") or "").strip()
            path = p.get("externalPath") or ""
            location = (p.get("locationsText") or "").strip()
            public_url = "https://%s/%s%s" % (company["host"], site, path)
            req_id = (p.get("bulletFields") or [""])[0] or ""
            key = req_id or path
            if key in seen:
                continue
            seen.add(key)

            # Decide from the title where we can, so a posting we are going to
            # drop anyway never costs a description request.
            early = title_only_reject(title, defaults.get("seasons"))
            if early:
                if verbose:
                    print("      skip: %s (%s)" % (title[:62], early), flush=True)
                continue

            # Already vetted on an earlier run? Reuse it. Re-reading a few
            # hundred unchanged descriptions every morning is what pushed the
            # job past its timeout, and it is the request Workday throttles.
            name = company["name"]
            prior = (
                (known.get("%s|%s" % (name, req_id.upper())) if req_id else None)
                or known.get("%s|%s" % (name, req_token(path)))
                or known.get(norm_url(public_url))
            )
            if prior and prior.get("undergrad") in ("stated", "not stated"):
                roles.append({
                    "company": company["name"],
                    "role": title,
                    "location": prior.get("location") or location,
                    "state": prior.get("state") or parse_state(location),
                    "category": prior.get("category")
                    or categorise(company["name"], title, "", parse_state(location)),
                    "pay": "",
                    "notes": "",
                    "url": prior.get("url") or public_url,
                    "status": "open",
                    "req_id": req_id or prior.get("req_id", ""),
                    "undergrad": prior["undergrad"],
                })
                if verbose:
                    print("      known: %s" % title[:62], flush=True)
                continue

            description = ""
            description_checked = False
            if want_desc and desc_budget > 0 and not fetcher.out_of_time():
                info = workday_detail(fetcher, company, site, path)
                description = strip_html(info.get("jobDescription", ""))
                desc_budget -= 1
                # A rate-limited detail request returns {}, which must not be
                # mistaken for "read it, says nothing about undergrads".
                description_checked = bool(description)
                if info.get("location"):
                    location = info["location"]
                if info.get("externalUrl"):
                    public_url = info["externalUrl"]

            keep, reason = passes_filters(title, description, defaults.get("seasons"))
            if not keep:
                if verbose:
                    print("      skip: %s (%s)" % (title[:62], reason), flush=True)
                continue

            state = parse_state(location)
            if not state:
                # Fall back to the location baked into the posting URL.
                from_path = location_from_path(path)
                if parse_state(from_path):
                    state = parse_state(from_path)
                    location = location or from_path
            roles.append({
                "company": company["name"],
                "role": title,
                "location": location,
                "state": state,
                "category": categorise(company["name"], title, description, state),
                "pay": "",
                "notes": "",
                "url": public_url,
                "status": "open",
                "req_id": req_id,
                "undergrad": undergrad_status(title, description, description_checked),
            })
            if verbose:
                flag = " [MA]" if state == "MA" else ""
                ug = roles[-1]["undergrad"]
                mark = "" if ug == "stated" else "  (undergrad %s)" % ug
                print("      keep: %s%s%s" % (title[:62], flag, mark), flush=True)

    # Cut short by the budget? Then this company's list is incomplete, and a
    # role we simply never reached must not be mistaken for one that was
    # taken down. ok=False keeps it out of the closing pass.
    if fetcher.ran_out_of_time and not was_out_of_time:
        if verbose:
            print("  incomplete (out of time) - nothing will be closed for "
                  "this company", flush=True)
        return roles, False

    # Same reasoning for a host we walked away from: the list we got is
    # partial, so it must not be used to decide what has been taken down.
    if fetcher.host_blocked(base):
        if verbose:
            print("  incomplete (host throttled) - nothing will be closed "
                  "for this company", flush=True)
        return roles, False

    # A truncated search is the dangerous case: the roles we did get look like
    # the whole list, so everything missing looks taken down. Moderna's
    # '2027 Intern, Data Management' was closed this way on 5 December while
    # still live on their site.
    if not all_complete:
        if verbose:
            print("  incomplete (search truncated) - nothing will be closed "
                  "for this company", flush=True)
        return roles, False

    return roles, any_site_ok


SCRAPERS = {"workday": scrape_workday}


# --------------------------------------------------------------------------
# Merging into internships.json
# --------------------------------------------------------------------------

def slugify(text, maxlen=28):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:maxlen].strip("-")


def norm_url(url):
    """Normalise for comparison: drop scheme, query, trailing slash, case."""
    if not url:
        return ""
    p = urllib.parse.urlsplit(url)
    return (p.netloc + p.path.rstrip("/")).lower()


def req_token(url_or_path):
    """The requisition id buried in a Workday posting URL, or "".

    A posting listed on two of a tenant's sites gets a per-site suffix, and
    which suffix it carries changes between runs: the same job is
    '..._REQ-31426-1' one morning and '..._REQ-31426-2' the next. Trimming a
    one or two digit tail gives a key that survives that, which is what lets
    a role already in the data file be recognised without a detail request.
    Six-digit ids like 'R-260532' are left alone.
    """
    if not url_or_path:
        return ""
    tail = url_or_path.rstrip("/").rsplit("/", 1)[-1]
    if "_" not in tail:
        return ""
    token = tail.rsplit("_", 1)[-1]
    return re.sub(r"-\d{1,2}$", "", token).upper()


def make_id(role, taken):
    company = slugify(role["company"], 12)
    req = slugify(role.get("req_id") or "", 14)
    tail = req or slugify(role["role"], 22)
    base = (company + "-" + tail).strip("-") or "role"
    candidate, n = base, 2
    while candidate in taken:
        candidate = "%s-%d" % (base, n)
        n += 1
    return candidate


def merge(data, scraped, scraped_ok, verbose=True):
    """Merge scraped roles into data. Returns a summary dict."""
    existing = data["internships"]
    by_url = {norm_url(j["url"]): j for j in existing if j.get("url")}
    by_key = {(j["company"].lower(), j["role"].lower().strip()): j for j in existing}
    taken_ids = {j["id"] for j in existing}

    added, updated, reopened = [], [], []
    matched_ids = set()

    for role in scraped:
        found = by_url.get(norm_url(role["url"])) or by_key.get(
            (role["company"].lower(), role["role"].lower().strip())
        )
        if found:
            matched_ids.add(found["id"])
            found["last_seen"] = TODAY
            found["missed_runs"] = 0
            # Refresh facts that can legitimately change, but never overwrite
            # curation done by hand (notes, pay, deadline, category).
            if found.get("status") == "closed":
                found["status"] = "open"
                found.pop("closed_on", None)
                reopened.append(found)
            elif found.get("status") != "upcoming":
                found["status"] = "open"
            if role["location"] and not found.get("location"):
                found["location"] = role["location"]
            if role["state"] and not found.get("state"):
                found["state"] = role["state"]
            if role["url"] and norm_url(found.get("url", "")) != norm_url(role["url"]):
                found["url"] = role["url"]
            # Upgrade an earlier "unchecked" once we manage to read the description.
            if role.get("undergrad") and role["undergrad"] != "unchecked":
                found["undergrad"] = role["undergrad"]
            if role.get("req_id") and not found.get("req_id"):
                found["req_id"] = role["req_id"]
            found.setdefault("source", "manual")
            updated.append(found)
            continue

        new_id = make_id(role, taken_ids)
        taken_ids.add(new_id)
        entry = {
            "id": new_id,
            "company": role["company"],
            "role": role["role"],
            "location": role["location"],
            "state": role["state"],
            "category": role["category"],
            "pay": role["pay"],
            "notes": role["notes"],
            "url": role["url"],
            "status": "open",
            "deadline": "",
            "source": "scraper",
            # Kept so a dead link is recoverable: the requisition id is what the
            # company's own job search accepts, and it outlives URL changes.
            "req_id": role.get("req_id", ""),
            "undergrad": role.get("undergrad", "unchecked"),
            "first_seen": TODAY,
            "last_seen": TODAY,
            "missed_runs": 0,
        }
        existing.append(entry)
        by_url[norm_url(entry["url"])] = entry
        by_key[(entry["company"].lower(), entry["role"].lower().strip())] = entry
        matched_ids.add(new_id)
        added.append(entry)

    # Close scraper-sourced roles that vanished from a company we scraped cleanly.
    # Manual entries are never auto-closed: the scraper may not cover their source.
    closed = []
    for job in existing:
        if job["id"] in matched_ids:
            continue
        if job.get("source") != "scraper":
            continue
        if job["company"] not in scraped_ok:
            continue
        if job.get("status") == "closed":
            continue
        job["missed_runs"] = int(job.get("missed_runs", 0)) + 1
        if job["missed_runs"] >= MISSES_BEFORE_CLOSED:
            job["status"] = "closed"
            job["closed_on"] = TODAY
            closed.append(job)

    data["last_checked"] = TODAY
    return {"added": added, "updated": updated, "closed": closed, "reopened": reopened}


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Scrape Summer 2027 undergrad internships.")
    ap.add_argument("--dry-run", action="store_true", help="scrape and report, write nothing")
    ap.add_argument("--only", nargs="*", metavar="COMPANY", help="only these companies")
    ap.add_argument("--limit", type=int, help="only the first N enabled companies")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    verbose = not args.quiet

    config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    defaults = config.get("defaults", {})
    companies = [c for c in config["companies"] if c.get("enabled", True)]
    if args.only:
        wanted = {w.lower() for w in args.only}
        companies = [c for c in companies if c["name"].lower() in wanted]
    if args.limit:
        companies = companies[: args.limit]
    if not companies:
        print("No companies selected.", file=sys.stderr)
        return 1

    # Workday throttles GitHub's shared runners hard enough that a run rarely
    # reaches the end of the list. In a fixed order that always starves the
    # same tail - Biogen and Novartis never got a fair look. Shuffling gives
    # every company the front of the queue across a week. --only keeps its
    # order so a targeted run stays predictable.
    if not args.only:
        random.shuffle(companies)

    budget_minutes = float(defaults.get("time_budget_minutes", 0) or 0)
    fetcher = Fetcher(
        delay=float(defaults.get("request_delay_seconds", 2.0)),
        verbose=verbose,
        budget_seconds=budget_minutes * 60 if budget_minutes else None,
    )
    if budget_minutes:
        print("Time budget: %.0f minutes. Whatever is collected by then is "
              "merged and saved." % budget_minutes, flush=True)

    # Descriptions we have already read, keyed by requisition id and by URL.
    existing = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    known = {}
    for role in existing.get("internships", []):
        company = role.get("company", "")
        if role.get("req_id"):
            known["%s|%s" % (company, role["req_id"].upper())] = role
        token = req_token(role.get("url", ""))
        if token:
            known.setdefault("%s|%s" % (company, token), role)
        if role.get("url"):
            known.setdefault(norm_url(role["url"]), role)

    def run_one(company):
        """Scrape one company. Returns (roles, ok)."""
        kind = company.get("type", "workday")
        scraper = SCRAPERS.get(kind)
        if verbose:
            print("\n%s (%s)" % (company["name"], kind), flush=True)
        if not scraper:
            print("  no scraper for type %r - skipping" % kind, flush=True)
            return [], False
        try:
            roles, ok = scraper(fetcher, company, defaults, verbose, known)
        except Exception as exc:  # noqa: BLE001
            print("  FAILED: %s: %s" % (type(exc).__name__, exc), flush=True)
            return [], False
        if verbose:
            print("  -> %d role(s) kept" % len(roles), flush=True)
        return roles, ok

    scraped = []
    scraped_ok = set()
    failed = []
    for company in companies:
        roles, ok = run_one(company)
        scraped.extend(roles)
        (scraped_ok.add(company["name"]) if ok else failed.append(company))

    # A company that returned nothing was almost always throttled, not empty.
    # Leaving it there means half the list goes unchecked, so wait out the
    # throttle window and give those companies one more pass.
    retryable = [c for c in failed if SCRAPERS.get(c.get("type", "workday"))]
    if retryable and fetcher.out_of_time():
        print("\nOut of time - skipping the retry pass for: %s"
              % ", ".join(c["name"] for c in retryable), flush=True)
    elif retryable:
        cooldown = float(defaults.get("retry_cooldown_seconds", 120))
        print("\n%d company(ies) returned nothing: %s"
              % (len(retryable), ", ".join(c["name"] for c in retryable)), flush=True)
        print("Waiting %.0fs for the rate limit to clear, then retrying them."
              % cooldown, flush=True)
        time.sleep(cooldown)
        fetcher.delay = max(fetcher.delay, float(defaults.get("retry_delay_seconds", 10)))
        # The cooldown is the point of the retry pass, so a host we walked
        # away from earlier gets a clean slate here.
        fetcher.forgive_hosts()
        still_failed = []
        for company in retryable:
            roles, ok = run_one(company)
            scraped.extend(roles)
            if ok:
                scraped_ok.add(company["name"])
            else:
                still_failed.append(company)
        failed = still_failed + [c for c in failed if c not in retryable]

    failures = [c["name"] for c in failed if c["name"] not in scraped_ok]

    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    before = len(data["internships"])
    summary = merge(data, scraped, scraped_ok, verbose)

    print("\n" + "=" * 68)
    print("Scraped %d company site(s); %d role(s) passed the filters."
          % (len(companies), len(scraped)))
    if failures:
        print("No usable results from: %s (nothing closed for these)" % ", ".join(failures))
    print("New: %d   Still listed: %d   Newly closed: %d   Reopened: %d"
          % (len(summary["added"]), len(summary["updated"]),
             len(summary["closed"]), len(summary["reopened"])))
    print("Total entries: %d -> %d" % (before, len(data["internships"])))

    if summary["added"]:
        print("\nNEW ROLES")
        for j in summary["added"]:
            ma = " [MA]" if j["state"] == "MA" else ""
            print("  [%-8s] %s: %s" % (j["category"], j["company"], j["role"]))
            print("             %s%s  %s" % (j["location"], ma, j["url"]))
    if summary["closed"]:
        print("\nMARKED CLOSED")
        for j in summary["closed"]:
            print("  %s: %s" % (j["company"], j["role"]))

    if args.dry_run:
        print("\n--dry-run: data/internships.json was not modified.")
        return 0

    DATA_FILE.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print("\nWrote %s" % DATA_FILE.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    raise SystemExit(main())
