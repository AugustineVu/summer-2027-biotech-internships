"""Regenerate README.md from data/internships.json.

Run from the repo root:  python scripts/build_readme.py
The GitHub Action in .github/workflows runs this automatically
whenever data/internships.json changes.
"""
import datetime as dt
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
data = json.loads((ROOT / "data" / "internships.json").read_text(encoding="utf-8"))
jobs = data["internships"]
cats = data["categories"]

STATUS = {"open": "Open", "upcoming": "Opens soon", "closed": "Closed"}
NEW_DAYS = 7
TODAY = dt.date.today()


def cell(text: str) -> str:
    return (text or "").replace("|", "/").strip() or " "


def is_new(job: dict) -> bool:
    """True for roles the scraper first saw in the last NEW_DAYS days."""
    seen = job.get("first_seen")
    if not seen:
        return False
    try:
        age = (TODAY - dt.date.fromisoformat(seen)).days
    except ValueError:
        return False
    return 0 <= age < NEW_DAYS


open_count = sum(1 for j in jobs if j["status"] == "open")
ma_count = sum(1 for j in jobs if j["state"] == "MA" and j["status"] != "closed")
new_jobs = [j for j in jobs if is_new(j) and j["status"] != "closed"]

lines = [
    "# Summer 2027 Biotech Internships (Undergrad)",
    "",
    "A curated, filterable list of Summer 2027 internships and research programs open to "
    "undergraduates in biotech, med devices, biomechanics, and bioengineering, with a "
    "focus on Boston.",
    "",
    "**[Open the interactive tracker]"
    "(https://augustinevu.github.io/summer-2027-biotech-internships/)** — filter, search, and "
    "mark each role as saved, applied, interviewing, and so on. Your statuses are stored in "
    "your own browser, not in this repo.",
    "",
    f"**{open_count} open roles**, {ma_count} in Massachusetts"
    + (f", **{len(new_jobs)} new this week**" if new_jobs else "")
    + f". Last checked {data['last_checked']}.",
    "",
    "> Postings close quickly. Always confirm a role is still live on the company's own "
    "careers page before applying. Some links point to an aggregator or guide page where a "
    "direct posting link wasn't available.",
    "",
]

for key, label in cats.items():
    group = [j for j in jobs if j["category"] == key]
    if not group:
        continue
    lines += [f"## {label}", "", "| Company | Role | Location | Pay | Status | Deadline | Notes |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for j in sorted(group, key=lambda x: (x["status"] != "open", not is_new(x), x["company"])):
        role = f"[{cell(j['role'])}]({j['url']})"
        if is_new(j):
            role = "🆕 " + role
        lines.append(
            f"| **{cell(j['company'])}** | {role} | {cell(j['location'])} | {cell(j['pay'])} | "
            f"{STATUS.get(j['status'], j['status'])} | {cell(j['deadline'])} | {cell(j['notes'])} |"
        )
    lines.append("")

lines += [
    "## Keeping it updated",
    "",
    "A GitHub Action (`.github/workflows/scrape.yml`) runs `scripts/scrape.py` every "
    "morning. It searches each company's career site for Summer 2027 roles, keeps the ones "
    "open to undergraduates, adds anything new, and marks roles `closed` once they stop "
    "appearing on the company's site. Nothing is ever deleted, so the statuses you set in "
    "the tracker are never lost. The Action commits only when something actually changed.",
    "",
    "Roles the scraper first saw in the last 7 days are marked 🆕 here and carry a "
    "**New this week** badge in the tracker.",
    "",
    "### Running a thorough sweep yourself",
    "",
    "Workday rate-limits GitHub's shared runner addresses much harder than a home "
    "connection: a single Action run often reaches only a few companies before being "
    "throttled, where the same code run locally gets through nearly all of them. "
    "Nothing is lost when that happens — a throttled company is excluded from the "
    "closing pass, so coverage simply builds up over several days.",
    "",
    "When you want everything checked at once — the week a company posts its summer "
    "roles, say — run it from your own machine:",
    "",
    "```powershell",
    "powershell -ExecutionPolicy Bypass -File scripts\\refresh.ps1",
    "```",
    "",
    "It pulls the latest data, runs the tests, scrapes every company, and pushes the "
    "result. Takes about an hour; leave it in the background. The daily Action keeps "
    "running either way.",
    "",
    "To add a company, edit `config/companies.json` — no code changes needed:",
    "",
    "```json",
    json.dumps({
        "name": "Example Bio",
        "enabled": True,
        "type": "workday",
        "host": "example.wd1.myworkdayjobs.com",
        "tenant": "example",
        "site": "Careers",
    }, indent=2),
    "```",
    "",
    "Find `host`, `tenant` and `site` in the career-page URL "
    "(`https://<tenant>.<wdN>.myworkdayjobs.com/<site>`); "
    "`https://<host>/robots.txt` lists every valid site for that tenant.",
    "",
    "Useful commands:",
    "",
    "```",
    "python scripts/scrape.py --dry-run            # see what it would change",
    "python scripts/scrape.py --only Vertex Amgen  # just these companies",
    "python scripts/scrape.py                      # update data/internships.json",
    "python scripts/build_readme.py                # rebuild this file",
    "```",
    "",
    "You can still edit `data/internships.json` by hand. Entries you add keep "
    "`\"source\": \"manual\"` and the scraper will never close them.",
    "",
    "Each entry looks like this:",
    "",
    "```json",
    json.dumps(jobs[0], indent=2, ensure_ascii=False),
    "```",
    "",
    "Valid `category` values: " + ", ".join(f"`{k}`" for k in cats) + ". "
    "Valid `status` values: `open`, `upcoming`, `closed`. "
    "`deadline` uses `YYYY-MM-DD` or stays empty.",
    "",
    "## More sources",
    "",
    "- [Summer2027-Biotech-Internships](https://github.com/vinaynarahari/Summer2027-Biotech-Internships): "
    "an auto-updating tracker that polls 100+ life-science career pages every 2 hours.",
    "- [NSF ETAP](https://etap.nsf.gov): the common application for most NSF REU programs.",
    "",
]

(ROOT / "README.md").write_text("\n".join(lines), encoding="utf-8")
print(f"README.md rebuilt with {len(jobs)} entries.")
