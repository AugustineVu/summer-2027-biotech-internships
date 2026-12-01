"""Check every link in data/internships.json and report ones that look broken.

Run from the repo root:  python scripts/check_links.py
Uses only the Python standard library.
"""
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
jobs = json.loads((ROOT / "data" / "internships.json").read_text(encoding="utf-8"))["internships"]
HEADERS = {"User-Agent": "Mozilla/5.0 (internship-link-check)"}

broken = []
for job in jobs:
    if job["status"] == "closed":
        continue
    try:
        req = urllib.request.Request(job["url"], headers=HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            code = resp.status
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", str(exc))
    ok = isinstance(code, int) and code < 400
    print(f"{'OK  ' if ok else 'FAIL'} {code}  {job['company']}: {job['role']}")
    if not ok:
        broken.append(job)

print(f"\n{len(broken)} link(s) need a look.")
for job in broken:
    print(f"  - {job['id']}: {job['url']}")
