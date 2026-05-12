# push_pr.ps1
# One-shot: stage, branch, commit, push the latest session's changes.
# If gh CLI is installed, also opens the PR. Otherwise prints the GitHub URL.

# Don't use 'Stop' globally -- it makes native commands (git, gh) abort the
# script the moment they write ANYTHING to stderr, even informational
# "nothing to do" messages. We check $LASTEXITCODE explicitly where it matters.
$ErrorActionPreference = 'Continue'

$branch = 'feat/factory-reset-jf10.11-fixes'
$title  = 'Factory reset pipeline + JF 10.11 compat + docs cleanup'

if (-not (Test-Path 'full_setup.py') -or -not (Test-Path 'tools')) {
    Write-Host 'Run this from the stationmaster project root.' -ForegroundColor Red
    exit 2
}

# Pre-flight: clear stale git index.lock (left over from an interrupted op)
if (Test-Path '.git\index.lock') {
    Write-Host '==> 0. Clearing stale .git/index.lock'
    Remove-Item '.git\index.lock' -Force
}

Write-Host '==> 1. Untrack .env (if it ever got staged)'
$envTracked = git ls-files --error-unmatch .env 2>$null
if ($LASTEXITCODE -eq 0 -and $envTracked) {
    git rm --cached .env | Out-Null
    Write-Host '   .env was tracked, now untracked'
} else {
    Write-Host '   .env not tracked, nothing to do'
}
$global:LASTEXITCODE = 0

Write-Host '==> 2. Stage changes'
git add .gitignore .env.example README.md CHANGELOG.md STEPS.md `
        bootstrap.py full_setup.py `
        tools/ docs/ push_pr.ps1

Write-Host '==> 3. Status'
git status --short

Write-Host '==> 4. Create branch + commit'
$existing = git branch --list $branch
if (-not $existing) {
    git checkout -b $branch
} else {
    git checkout $branch
}

# Commit message body (no backticks, no em-dashes, plain ASCII)
$msgBody = @'
Factory reset pipeline + JF 10.11 compat + docs cleanup

End-to-end recovery tooling and Jellyfin 10.11 compatibility hardening.
Builds on the prior library-reorg work; adds a one-command path from a
half-broken state back to a fully working ETV + JF Live TV stack.

New tools:
- tools/factory_reset.py: 10-stage clean-slate rebuild. Preflight checks
  FFmpeg + NAS + JF. Wipes ETV DB, briefly starts ETV to create empty
  schema, injects Library + LibraryPath rows pointing at the NAS,
  wipes JF Live TV state, restarts ETV, auto-triggers library scans
  via /api/local-libraries/{id}/scan, heartbeats every 10s with
  per-library item counts + live log tail, builds channels, runs
  direct stream byte-count test, wires JF tuner + XMLTV provider,
  triggers Refresh Channels + Refresh Guide tasks, verifies counts.
  Hard fail at any stage; no silent partial successes.

- tools/cleanup_docs.py: per-folder sidecar cleanup. Tucks PDFs/JPGs/
  PNGs into ./_docs/, promotes <foldername>.jpg / Cover.jpg /
  <videostem>.jpg to poster.jpg (canonical JF/ETV poster name),
  deletes Thumbs.db/.DS_Store/desktop.ini. Reads media roots straight
  from ETVs LibraryPath table so it stays in sync with what ETV is
  scanning. --collapse-doc-only merges 100%-non-video sibling folders
  into the parents _docs/. Uses os.scandir for SMB performance
  (~20-30 dirs/sec vs unusable with pathlib.iterdir).

- tools/jf_cleanup_dups.py: prune duplicate ETV tuners + XMLTV
  listing providers from Jellyfin. Reads from
  /System/Configuration/livetv (the correct endpoint for JF 10.11;
  /LiveTv/Info no longer returns configured entries).

- tools/fix_playout_crash.py: recover ETV from a UNIQUE constraint
  failed: ScheduleItemsEnumeratorState.PlayoutAnchorPlayoutId
  crash loop after orphan cleanup. Deletes Playouts pointing at
  empty Collections, clears stale enumerator state, force-rescans.

full_setup.py changes:
- Path-segment bucketing in discover_media() so Asylum V1 channel
  (whose files dont contain v1 in the filename) picks up media by
  parent folder name.
- Modern JF 10.10+ XMLTV provider body shape (Path field +
  ?validateLogin=false&validateListings=false&pw= query params),
  with fallback to legacy Url-field body on 404.
- JF 10.11 compat: read existing TunerHosts + ListingProviders from
  /System/Configuration/livetv (not /LiveTv/Info, which 10.11 no
  longer populates with config data).
- Auto-prune duplicate ETV-pointing tuners/providers on every run,
  identified by /iptv/channels.m3u or /iptv/xmltv.xml in the URL
  (host-agnostic so LAN IP rotations dont produce dupes).
- DELETE endpoint pattern: tries ?id={id} query param first
  (JF 10.10+), falls back to /{id} path segment on 404.
- Sequential channel renumbering after every build (fixes the
  off-by-one EPG-vs-channel-header symptom from gap-numbered
  channels in JFs internal index).
- _trigger_jf_refresh() invokes JFs Refresh Channels + Refresh Guide
  scheduled tasks after wiring, so cached EPG-to-channel mappings
  get rebuilt.
- Summary line now reports both touched-this-run and total-in-DB
  channel counts, so runs without --auto-shows-min flags dont
  appear to have built only 18 channels when 100+ exist.

tools/full_cleanup.py:
- Renumbered to 7 stages, added cleanup_docs as Stage 3 between
  reorg-standup and empty-folder cleanup.

README.md:
- New "Tested versions" section pinning JF 10.11.8 and ETV
  v26.5.1 (legacy) with download links and rationale for the
  legacy fork.
- New "How the schedule and EPG actually work" section documenting
  Channel -> Schedule -> Collection -> Playout data flow,
  M3U + XMLTV linkage via channel id, and the diagnostic order for
  guide mismatch bugs.
- New troubleshooting entries: duplicate JF tuners/providers,
  ScheduleItemsEnumeratorState crash loop recovery.
- Updated XMLTV 404 entry: already-fixed-in-this-repo with manual
  fallback documented.
- Updated repo layout, tools catalog, quick start to reflect new
  tooling.
'@

# Write the message to a temp file so we don't fight PowerShell quoting
$msgFile = New-TemporaryFile
Set-Content -Path $msgFile.FullName -Value $msgBody -Encoding UTF8

git commit -F $msgFile.FullName
$commitExit = $LASTEXITCODE

Remove-Item $msgFile.FullName -Force

if ($commitExit -ne 0) {
    Write-Host '  (nothing to commit, branch already up to date)'
}

Write-Host '==> 5. Push to origin'
git push -u origin $branch
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Push failed -- check git output above' -ForegroundColor Red
    exit 1
}

Write-Host ''
Write-Host '==> 6. Open PR'
$ghAvailable = Get-Command gh -ErrorAction SilentlyContinue
if ($ghAvailable) {
    # Build a one-shot PR body that pulls from this commit's message
    gh pr create --title $title --base main --head $branch --body-file $PSCommandPath 2>$null
    if ($LASTEXITCODE -ne 0) {
        # Fallback: use commit messages as body
        gh pr create --title $title --base main --head $branch --fill
    }
    Write-Host ''
    Write-Host 'PR created. View with: gh pr view --web' -ForegroundColor Green
} else {
    # Discover the origin URL so we don't hardcode the org/repo
    $origin = git config --get remote.origin.url
    $repoPath = $origin -replace '^.*github\.com[:/](.+?)(\.git)?$', '$1'
    $url = "https://github.com/$repoPath/pull/new/$branch"
    Write-Host ''
    Write-Host '  gh CLI not installed. Open this URL in your browser:'
    Write-Host "  $url" -ForegroundColor Cyan
    Write-Host ''
    Write-Host "  PR title to paste:"
    Write-Host "    $title"
    Write-Host ''
    Write-Host '  PR description: copy the most recent commit message:'
    Write-Host '    git log -1 --pretty=%B'
}
