"""Offline tests for scripts/scrape.py. No network, no dependencies.

Run from the repo root:  python scripts/test_scrape.py

These guard the behaviour that matters most: never losing a role you have
already marked in the tracker, and never letting a grad-only posting through.
"""
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scrape as scrape_mod  # noqa: E402

from scrape import (  # noqa: E402
    TODAY, Fetcher, categorise, location_from_path, merge, parse_state,
    passes_filters, req_token, undergrad_status,
)

failures = []


def check(label, got, want):
    if got == want:
        print("  pass  %s" % label)
    else:
        print("  FAIL  %s\n          got  %r\n          want %r" % (label, got, want))
        failures.append(label)


print("filters")
SUMMER = ["summer"]
for title, desc, want in [
    ("Summer Intern 2027, Pathobiology", "Undergraduates welcome.", True),
    ("2027 Intern, Bioanalytical", "", True),
    ("Summer 2027 Co-op, Device R&D", "Rising junior preferred.", True),
    # year / kind
    ("Summer Intern 2026, Bioanalytical", "", False),
    ("Senior Scientist", "Full time", False),
    # grad-only
    ("Summer Intern 2027, Process Chemistry - PhD", "", False),
    ("2027 Summer MBA Internship", "", False),
    ("2027 Graduate Student Intern", "", False),
    ("2027 Summer Intern, Assays", "This role is open to PhD students only.", False),
    # a passing mention of PhD must NOT exclude an undergrad posting
    ("2027 Summer Intern, Assays", "Pursuing a BS, MS or PhD.", True),
    # season
    ("Spring 2027 Co-Op, Cost Accounting", "", False),
    ("Fall 2027 Co-op, Supply Chain", "", False),
    # "Grad Intern" is graduate-only; "Undergrad Intern" must survive it.
    ("Grad Intern - Inflammation (Summer 2027)", "", False),
    ("Graduate Intern - R&D Strategy (Summer 2027)", "", False),
    ("Undergrad Intern - Global Patient Safety (Summer 2027)", "", True),
    ("1-Year Post-PharmD Intern Program (Summer 2027)", "", False),
]:
    got, _ = passes_filters(title, desc, SUMMER)
    check("%-46s -> %s" % (title[:46], want), got, want)

check("spring kept when seasons includes spring",
      passes_filters("Spring 2027 Co-Op, Protein Sciences", "", ["summer", "spring"])[0], True)
check("season filter off keeps everything",
      passes_filters("Spring 2027 Co-Op, Protein Sciences", "", [])[0], True)

print("graduate-only wording in the description")
for desc, want, why in [
    ("Pursuing a BS, MS, or PhD in a life science.", True, "inclusive degree list"),
    # The undergrad override is scoped to the sentence, so a pointer to another
    # programme cannot cancel an explicit restriction.
    ("This internship is for PhD students only. Undergraduate applicants "
     "should see our other programs.", False, "override must not cross sentences"),
    ("Candidates must be enrolled in a Master's program.", False, "masters required"),
    ("A graduate degree is required.", False, "graduate degree required"),
    ("Open only to graduate students.", False, "graduate only"),
    ("Must be currently pursuing a doctorate.", False, "doctorate required"),
    ("Open to undergraduate students pursuing a BS.", True, "explicitly undergrad"),
    ("Rising juniors and seniors encouraged to apply.", True, "rising junior"),
    ("You will work on assay development.", True, "silent: keep, but flagged"),
]:
    check("%-44s" % why, passes_filters("2027 Summer Intern, Assays", desc, SUMMER)[0], want)

print("undergrad confidence")
for title, desc, checked, want in [
    ("Undergrad Intern - Safety (Summer 2027)", "", False, "stated"),
    ("2027 Summer Intern", "Open to undergraduate students.", True, "stated"),
    ("2027 Summer Intern", "Pursuing a bachelor's degree.", True, "stated"),
    ("2027 Summer Intern", "You will work on assays.", True, "not stated"),
    # A rate-limited detail request must not look like "read it, says nothing".
    ("2027 Summer Intern", "", True, "unchecked"),
    ("2027 Summer Intern", "", False, "unchecked"),
]:
    check("%-30s checked=%s" % (desc[:30] or "(no description)", checked),
          undergrad_status(title, desc, checked), want)

print("categories")
for company, title, state, want in [
    ("Genentech", "2027 Summer Intern, Complex In Vitro Systems", "CA", "fit"),
    ("Vertex", "Summer Intern 2027, Microfluidics", "MA", "fit"),
    ("Moderna", "2027 Intern, Mechanobiology", "MA", "fit"),
    ("Medtronic", "Summer 2027 Intern, Catheter Prototyping", "MN", "devices"),
    ("Stryker", "Summer 2027 Intern, Manufacturing", "MI", "devices"),
    ("Vertex", "Summer Intern 2027, Bioanalytical", "MA", "boston"),
    ("Merck", "Summer 2027 Intern, Biostatistics", "NJ", "industry"),
]:
    check("%-10s %-44s" % (company, title[:44]), categorise(company, title, "", state), want)

print("locations")
for loc, want in [
    ("Boston, MA", "MA"), ("South San Francisco, CA", "CA"),
    ("US - Massachusetts - Cambridge", "MA"), ("USA-NJ-Rahway", "NJ"),
    ("Cambridge", "MA"), ("London, United Kingdom", ""), ("North Chicago, IL", "IL"),
    # bare city names Workday returns without a state
    ("TARRYTOWN", "NY"), ("RENSSELAER", "NY"), ("SLEEPY HOLLOW", "NY"),
    ("South San Francisco", "CA"), ("Santa Clara", "CA"), ("Tucson", "AZ"),
    # non-US must never be given a state, even for shared city names
    ("Dublin", ""), ("Toronto - Canada", ""), ("Brampton, Ontario, Canada", ""),
    ("Cambridge, United Kingdom", ""), ("ARE - Dubai - Falak Building", ""),
    ("United States - Remote", ""),
]:
    check("%-34s" % loc, parse_state(loc), want)

print("location recovered from the posting URL")
# Workday sometimes returns an empty locationsText; the path still carries it,
# which keeps a Cambridge role from being filed as out of state.
for path, want_state in [
    ("/job/Cambridge-Massachusetts/XMLNAME-2027-Intern--Data-Management_R20100", "MA"),
    ("/job/Bethesda-Maryland/XMLNAME-2027-Co-Op--Safety-Epidemiology_R20143", "MD"),
    ("/job/Boston-MA/Summer-Intern-2027--Pathobiology_REQ-1", "MA"),
    ("/job/Toronto---Canada/Intern--Operational-Excellence_R20124", ""),
    ("", ""),
]:
    check("%-46s" % path[:46], parse_state(location_from_path(path)), want_state)

print("merge")
BASE = {"last_checked": "2026-11-01", "categories": {}, "internships": [
    {"id": "manual-1", "company": "Vertex", "role": "Summer Intern 2027, Bioanalytical",
     "location": "Boston, MA", "state": "MA", "category": "boston", "pay": "", "notes": "my note",
     "url": "https://vrtx.example/job/X_REQ-1", "status": "open", "deadline": "2027-01-15"},
    {"id": "scraped-gone", "company": "Vertex", "role": "Summer Intern 2027, Vanished",
     "location": "Boston, MA", "state": "MA", "category": "boston", "pay": "", "notes": "",
     "url": "https://vrtx.example/job/gone", "status": "open", "deadline": "",
     "source": "scraper", "first_seen": "2026-11-10", "missed_runs": 0},
    {"id": "manual-gone", "company": "Boston University", "role": "REU Program",
     "location": "Boston, MA", "state": "MA", "category": "research", "pay": "", "notes": "",
     "url": "https://bu.example/reu", "status": "open", "deadline": ""},
]}
# Same role as manual-1 but with a trailing slash, plus one genuinely new role.
SCRAPED = [
    {"company": "Vertex", "role": "Summer Intern 2027, Bioanalytical", "location": "Boston, MA",
     "state": "MA", "category": "fit", "pay": "", "notes": "",
     "url": "https://vrtx.example/job/X_REQ-1/", "status": "open", "req_id": "REQ-1"},
    {"company": "Vertex", "role": "Summer Intern 2027, Microfluidics", "location": "Boston, MA",
     "state": "MA", "category": "fit", "pay": "", "notes": "",
     "url": "https://vrtx.example/job/new", "status": "open", "req_id": "REQ-99"},
]

data = copy.deepcopy(BASE)
summary = merge(data, SCRAPED, {"Vertex"})
by_id = {j["id"]: j for j in data["internships"]}
check("new role added", [j["id"] for j in summary["added"]], ["vertex-req-99"])
check("new role carries first_seen", by_id["vertex-req-99"]["first_seen"], TODAY)
check("existing role keeps its id (tracker statuses key on it)", "manual-1" in by_id, True)
check("hand-written notes survive", by_id["manual-1"]["notes"], "my note")
check("hand-set deadline survives", by_id["manual-1"]["deadline"], "2027-01-15")
check("hand-set category survives", by_id["manual-1"]["category"], "boston")
check("first miss does not close", by_id["scraped-gone"]["status"], "open")
check("manual entry never auto-closed", by_id["manual-gone"]["status"], "open")

summary = merge(data, SCRAPED, {"Vertex"})
by_id = {j["id"]: j for j in data["internships"]}
check("second miss closes", by_id["scraped-gone"]["status"], "closed")
check("closed role is kept, not deleted", len(data["internships"]), 4)
check("manual entry still open", by_id["manual-gone"]["status"], "open")

summary = merge(data, SCRAPED + [
    {"company": "Vertex", "role": "Summer Intern 2027, Vanished", "location": "Boston, MA",
     "state": "MA", "category": "boston", "pay": "", "notes": "",
     "url": "https://vrtx.example/job/gone", "status": "open", "req_id": "R2"}], {"Vertex"})
by_id = {j["id"]: j for j in data["internships"]}
check("role reopens if it comes back", by_id["scraped-gone"]["status"], "open")
check("closed_on cleared on reopen", "closed_on" in by_id["scraped-gone"], False)

failed = copy.deepcopy(BASE)
merge(failed, [], set())
check("a failed scrape closes nothing",
      [j["status"] for j in failed["internships"]], ["open", "open", "open"])

print("requisition token from a posting URL")
# The per-site suffix moves between runs; the token must not.
for url, want in [
    ("https://vrtx.wd501.myworkdayjobs.com/Vertex_Careers/job/Boston-MA/"
     "Summer-Intern-2027--DMPK_REQ-31426-1", "REQ-31426"),
    ("https://vrtx.wd501.myworkdayjobs.com/Vertex_co-op/job/Boston-MA/"
     "Summer-Intern-2027--DMPK_REQ-31426-2", "REQ-31426"),
    ("/job/Boston-MA/Summer-Intern-2027--Bioanalytical_REQ-31425", "REQ-31425"),
    ("/job/Cambridge-Massachusetts/XMLNAME-2027-Intern--Data-Management_R20100",
     "R20100"),
    ("/job/SLEEPY-HOLLOW/XMLNAME-2027-Summer-Intern-Data-Privacy_R53313", "R53313"),
    # A long numeric id must survive intact: only a 1-2 digit tail is a suffix.
    ("/job/US---California/Translational-Sciences-undergrad-intern_R-260532",
     "R-260532"),
    ("https://www.indeed.com/q-moderna-internship-summer-jobs.html", ""),
    ("", ""),
]:
    check("%-44s" % url[-44:], req_token(url), want)
check("the same job on two sites gives one token",
      req_token("/a/X_REQ-31426-1") == req_token("/b/X_REQ-31426-2"), True)

print("a truncated search must not close anything")
# workday_search reports completeness separately from emptiness: a throttled
# page returns nothing, which otherwise looks like the end of the results.
class _StubFetcher:
    """Serves one good page, then fails - exactly what throttling looks like."""
    def __init__(self, pages):
        self.pages = list(pages)
    def request(self, url, payload=None, attempts=4):
        return self.pages.pop(0) if self.pages else None
    def out_of_time(self):
        return False
    def host_blocked(self, url):
        return False

COMPANY = {"name": "Moderna", "host": "modernatx.wd1.myworkdayjobs.com",
           "tenant": "modernatx", "site": "M_tx"}
DEFAULTS = {"search_terms": ["intern 2027"], "page_size": 2, "max_pages_per_term": 5}
full = {"total": 2, "jobPostings": [{"externalPath": "/job/a_R1", "title": "A"},
                                    {"externalPath": "/job/b_R2", "title": "B"}]}
part = {"total": 99, "jobPostings": [{"externalPath": "/job/a_R1", "title": "A"}]}

posts, complete = scrape_mod.workday_search(_StubFetcher([full]), COMPANY, "M_tx", DEFAULTS)
check("a full search reports complete", (len(posts), complete), (2, True))
posts, complete = scrape_mod.workday_search(_StubFetcher([part]), COMPANY, "M_tx", DEFAULTS)
check("a cut-short search reports incomplete", (len(posts), complete), (1, False))
posts, complete = scrape_mod.workday_search(_StubFetcher([]), COMPANY, "M_tx", DEFAULTS)
check("a wholly failed search reports incomplete", (len(posts), complete), (0, False))

print("giving up on a host that is throttling hard")
# Eight minutes of retries for one request is what stalled the 5 Dec runs.
f = Fetcher(delay=0, verbose=False)
URL = "https://sanofi.wd3.myworkdayjobs.com/wday/cxs/sanofi/SanofiCareers/jobs"
check("a fresh host is not blocked", f.host_blocked(URL), False)
for _ in range(scrape_mod.HOST_STRIKE_LIMIT):
    f._strikes[f._host_of(URL)] += 1
f._given_up.add(f._host_of(URL))
check("blocked after the strike limit", f.host_blocked(URL), True)
check("blocked host short-circuits request()", f.request(URL), None)
check("another host is unaffected",
      f.host_blocked("https://vrtx.wd501.myworkdayjobs.com/x"), False)
f.forgive_hosts()
check("the retry pass forgives it", f.host_blocked(URL), False)

print("time budget")
# A run killed by the job timeout writes nothing, so the scraper has to stop
# itself with time to spare and still reach the merge.
roomy = Fetcher(delay=0, budget_seconds=600, verbose=False)
check("budget not yet spent", roomy.out_of_time(), False)
check("no budget means no deadline",
      Fetcher(delay=0, verbose=False).out_of_time(), False)

spent = Fetcher(delay=0, budget_seconds=-1, verbose=False)
check("spent budget stops fetching", spent.out_of_time(), True)
check("spent budget is remembered", spent.ran_out_of_time, True)
check("request() refuses once the budget is spent",
      spent.request("https://example.invalid/jobs"), None)

# The company the clock ran out on has an incomplete role list, so it must not
# be allowed to close anything.
cut_short = copy.deepcopy(BASE)
merge(cut_short, [], set())  # scraped_ok empty: nothing was fully checked
check("a company cut short by the budget closes nothing",
      [j["status"] for j in cut_short["internships"]], ["open", "open", "open"])

print()
if failures:
    print("%d FAILURE(S)" % len(failures))
    raise SystemExit(1)
print("all tests passed")
