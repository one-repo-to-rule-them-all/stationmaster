# push_pr.ps1
# One-shot: stage, branch, commit, push the latest session's changes.
# If gh CLI is installed, also opens the PR. Otherwise prints the GitHub URL.

# Don't use 'Stop' globally -- it makes native commands (git, gh) abort the
# script the moment they write ANYTHING to stderr. We check $LASTEXITCODE
# explicitly where it matters.
$ErrorActionPreference = 'Continue'

$branch = 'feat/diagnose-localhost-cleanup'
$title  = 'diagnose.py + localhost-default + repo cleanup'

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

Write-Host '==> 2. Stage changes (including moves into archive/)'
git add -A .gitignore .env.example README.md CHANGELOG.md STEPS.md `
        bootstrap.py full_setup.py `
        tools/ archive/ docs/ push_pr.ps1

Write-Host '==> 3. Status'
git status --short

Write-Host '==> 4. Create branch + commit'
$existing = git branch --list $branch
if (-not $existing) {
    git checkout -b $branch
} else {
    git checkout $branch
}

$msgBody = @'
diagnose.py + localhost-default + repo cleanup

Single-command diagnostics, defaults that survive DHCP rotation, and
a tidier repo layout. Final pass to make the project genuinely
"clone, run one command, done".

New tools/diagnose.py:
- Comprehensive health check across 9 layers: ENV, NAS, FFMPEG, ETV
  process + API, ETV DB state (libraries/media/channels/playouts),
  JF API, JF tuner+provider config, direct stream byte test, EPG.
- Each failure prints a specific 'try:' fix command (the exact
  shell line to run).
- Fail-soft: keeps going past each failure so one missing layer
  doesn't hide problems in downstream layers.
- --json for machine-readable output, --fix for safe automatic
  remediations (mount NAS, start ETV).
- Designed as THE first thing to run when "something is broken".

full_setup.py + factory_reset.py: localhost defaults
- JF tuner + XMLTV provider URLs now default to http://localhost:8409
  instead of LAN IP. JF and ETV run on the same machine in this stack,
  so localhost insulates the setup from DHCP rotations (the #1 cause
  of "Live TV broke after a reboot" we hit during development).
- New env var JF_ETV_URL overrides this for split-machine setups.
- JF_TUNER_COUNT defaults to 4 (was 1). Prevents the
  "M3U simultaneous stream limit has been reached" error when a
  client disconnects without releasing its slot.
- _is_etv_tuner / _is_etv_guide signature matchers are host-agnostic
  (match by /iptv/channels.m3u and /iptv/xmltv.xml path tails) so
  dedup works regardless of LAN IP variations.

bootstrap.py: true one-command setup
- Auto-creates .env from .env.example on first run if it doesn't
  exist, prompts for NAS_UNC_PATH (writes back), and continues.
- Combined with the existing auto-generated JELLYFIN_ADMIN_PASS,
  a fresh-cloned repo now goes from `python bootstrap.py` to a
  fully-working stack with zero manual file edits.

JF API path corrections:
- All tuner/provider DELETE operations now use the modern JF 10.10+
  query-parameter pattern (?id={id}) with fallback to path-style
  for older builds. Affects full_setup.py, factory_reset.py,
  jf_cleanup_dups.py.
- Tuner/provider DISCOVERY reads from /System/Configuration/livetv
  (not /LiveTv/Info, which 10.11 no longer populates with config
  entries). Affects full_setup.py, jf_cleanup_dups.py, diagnose.py.

Repo cleanup:
- archive/ folder created with README explaining what's in it.
- Moved one-off / superseded scripts out of tools/:
    cleanup_standup_folders.py  (one-off rename, fix now in reorg_standup.py)
    migrate_libraries_to_unc.py  (one-off migration)
    install_ersatztv_service.ps1 + uninstall + .xml  (alternative install
        path not supported in this stack)
- tools/ now contains only the actively-maintained tooling.

README rewrite:
- Single-command "Quick start (fresh clone)" up top is the canonical entry.
- Diagnose-first troubleshooting section: paste diagnose.py output, get a
  ranked list of 'try:' commands.
- "Day-2 operations" table maps every recurring situation to one command.
- Self-healing section explains the logon-task path.
- Schedule + EPG data-flow section preserved for reference.
- Tested-version pin (JF 10.11.8, ETV v26.5.1 legacy) prominent at the top.

PR contents address every major friction point we hit during development:
LAN IP rotation, simultaneous stream limit, EPG mismatch from gap-numbered
channels, JF cached zombie channels, missing libraries after a bad reset,
silent scan stalls, dup tuners, DELETE-endpoint version drift, and the
"where do I even start looking" problem when something breaks.
'@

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
    gh pr create --title $title --base main --head $branch --fill
    Write-Host ''
    Write-Host 'PR created. View with: gh pr view --web' -ForegroundColor Green
} else {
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
