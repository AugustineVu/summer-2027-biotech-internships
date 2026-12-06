# Refresh the internship tracker from this machine.
#
# The daily GitHub Action does the same work, but Workday rate-limits
# GitHub's shared runner addresses hard enough that a single run usually
# reaches only a handful of companies. From a home connection it gets
# through nearly all of them, so run this when you want a thorough sweep -
# the week Biogen and Vertex post their summer roles, for example.
#
#   powershell -ExecutionPolicy Bypass -File scripts\refresh.ps1
#
# Takes roughly an hour. Leave it running; it prints what it found at the end
# and pushes the result so the website and README update.

$ErrorActionPreference = "Stop"

$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
Write-Host "Repo: $repo" -ForegroundColor DarkGray

# --- a clean tree, so the scraper's write is the only change we commit ----
$dirty = git status --porcelain -- data/internships.json README.md
if ($dirty) {
    Write-Host ""
    Write-Host "data/internships.json or README.md has uncommitted changes:" -ForegroundColor Yellow
    Write-Host $dirty
    Write-Host ""
    Write-Host "Commit or discard them first, then run this again." -ForegroundColor Yellow
    Write-Host "  To discard:  git checkout -- data/internships.json README.md"
    exit 1
}

# --- take whatever the Action has committed since ------------------------
Write-Host "Fetching the latest from GitHub..." -ForegroundColor Cyan
git pull --ff-only origin main
if ($LASTEXITCODE -ne 0) {
    Write-Host "Could not fast-forward. Resolve that first, then run this again." -ForegroundColor Red
    exit 1
}

# --- the filters and the merge guarantees, before touching the network ---
Write-Host ""
Write-Host "Checking the filter and merge logic..." -ForegroundColor Cyan
python scripts/test_scrape.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "Tests failed - not scraping." -ForegroundColor Red
    exit 1
}

# --- the slow part -------------------------------------------------------
Write-Host ""
Write-Host "Scraping. This takes about an hour; you can leave it." -ForegroundColor Cyan
Write-Host "Nothing is deleted, and a company that gets throttled closes nothing." -ForegroundColor DarkGray
Write-Host ""
$started = Get-Date
python -u scripts/scrape.py
if ($LASTEXITCODE -ne 0) {
    Write-Host "The scrape failed. Nothing was written." -ForegroundColor Red
    exit 1
}
python scripts/build_readme.py
$mins = [math]::Round(((Get-Date) - $started).TotalMinutes)

# --- publish, but only if something actually moved -----------------------
Write-Host ""
git diff --quiet -- data/internships.json README.md
if ($LASTEXITCODE -eq 0) {
    Write-Host "No change after $mins minutes - nothing new, nothing closed." -ForegroundColor Green
    exit 0
}

git add data/internships.json README.md
git commit -m "Update internships from a local scrape ($(Get-Date -Format 'yyyy-MM-dd'))"
git push origin main
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "The scrape is committed locally but the push failed." -ForegroundColor Yellow
    Write-Host "Usually the Action pushed while this was running. Try:" -ForegroundColor Yellow
    Write-Host "  git pull --rebase origin main; git push origin main"
    exit 1
}

Write-Host ""
Write-Host "Done in $mins minutes. The site updates in a minute or two:" -ForegroundColor Green
Write-Host "  https://augustinevu.github.io/summer-2027-biotech-internships/"
