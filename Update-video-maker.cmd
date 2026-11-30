@echo off
setlocal
set "VM_UPDATER=%~f0"
set "VM_UPDATE_MODE=%~1"
powershell.exe -NoLogo -NoProfile -Command "$c=[IO.File]::ReadAllText($env:VM_UPDATER); & ([scriptblock]::Create(($c -split '(?m)^:PAYLOAD\r?$',2)[1]))"
set "rc=%errorlevel%"
if /I not "%~1"=="--check" pause
exit /b %rc%
:PAYLOAD
$ErrorActionPreference = 'Stop'
try {
    $root = Split-Path -LiteralPath $env:VM_UPDATER
    Write-Host "Installation: $root"
    $inApp = $env:VM_UPDATE_MODE -eq '--in-app'
    if ($inApp) { $root = $env:VM_UPDATE_ROOT }
    $launcher = Join-Path $root 'Start-video-maker.cmd'
    $checkout = Join-Path $root '.vm'
    if ($inApp -and (Test-Path -LiteralPath (Join-Path $root '.git'))) { $checkout = $root }
    $venv = Join-Path $root '.venv\Scripts\python.exe'
    $settings = Join-Path $root 'update-repo.txt'
    if (!(Test-Path -LiteralPath $settings)) { throw 'Missing update-repo.txt.' }
    $repo = [IO.File]::ReadAllText($settings).Trim()
    if ($repo -notmatch '^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$') { throw 'Set OWNER/REPOSITORY in update-repo.txt.' }
    $remote = "https://github.com/$repo.git"
    if (!(Test-Path -LiteralPath (Join-Path $checkout '.git'))) {
        if ($env:VM_UPDATE_MODE -eq '--check') { throw 'This copy has not been initialized. Run the updater without --check to set it up.' }
        if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
            throw 'Another server is running on port 8765. Stop that server first, then run this updater from the extracted folder.'
        }
        Write-Host 'Preparing updates for this ZIP installation...'
        & $launcher --check
        if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath (Join-Path $checkout '.git'))) {
            throw 'Initial setup could not create .vm. Check the launcher output and your connection to GitHub.'
        }
        Write-Host 'Setup complete. Opening the app.'
        & $launcher
        exit $LASTEXITCODE
    }
    $env:GIT_TERMINAL_PROMPT = '0'
    $git = Get-Command git.exe -ErrorAction SilentlyContinue
    if (!$git) {
        $portable = Join-Path $root '.vm-tools\mingit-2.56.1\cmd\git.exe'
        if (!(Test-Path -LiteralPath $portable -PathType Leaf)) { throw 'Run Start-video-maker.cmd once to set up Git.' }
        $git = Get-Command $portable
    }
    $head = & $git.Source -C $checkout rev-parse HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Run Start-video-maker.cmd once to set up the local checkout.' }
    $origin = & $git.Source -C $checkout remote get-url origin
    if ($LASTEXITCODE -ne 0 -or $origin -cne $remote) { throw 'Unexpected GitHub remote.' }
    $dirty = & $git.Source -C $checkout status --porcelain --untracked-files=no
    if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Local code changes detected; update skipped.' }
    Write-Host "Connecting to GitHub to check for updates..."
    & $git.Source -C $checkout -c credential.interactive=never -c http.lowSpeedLimit=1 -c http.lowSpeedTime=15 fetch --quiet --no-tags origin main
    if ($LASTEXITCODE -ne 0) { throw 'Could not reach GitHub. The installed version was not changed.' }
    $latest = & $git.Source -C $checkout rev-parse FETCH_HEAD
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the fetched version.' }
    Write-Host "Installed: $head"
    Write-Host "GitHub:    $latest"
    $running = ''
    try {
        $probe = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8765/app' -TimeoutSec 4
        $running = [string]$probe.Headers['X-Video-Maker-Commit']
    } catch {}
    if ($head -eq $latest -and $running -eq $latest) {
        Write-Host 'Files and running server are up to date.'
        exit 0
    }
    & $git.Source -C $checkout merge-base --is-ancestor $head $latest
    if ($LASTEXITCODE -ne 0) { throw 'Update is not a fast-forward. Installed version was not changed.' }
    if ($env:VM_UPDATE_MODE -eq '--check') { Write-Host 'Update or restart needed to activate the current version.'; exit 0 }
    $storageBefore = $null
    $listeners = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    if ($inApp -and !$listeners.Count) { throw "The application server disappeared before update." }
    if ($listeners.Count) {
        $ids = @($listeners.OwningProcess | Select-Object -Unique)
        if ($ids.Count -ne 1) { throw 'Port 8765 has multiple listeners. Update skipped.' }
        $server = Get-CimInstance Win32_Process -Filter "ProcessId=$($ids[0])"
        $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($server.ParentProcessId)"
        if ($server.CommandLine -notmatch '\s-m\s+studio\.server\s*$' -or
            ($server.ExecutablePath -ne $venv -and $parent.ExecutablePath -ne $venv)) {
            throw 'Port 8765 is not owned by this installation. Update skipped.'
        }
        try { $storageBefore = (Invoke-RestMethod -UseBasicParsing -Uri 'http://127.0.0.1:8765/api/storage' -TimeoutSec 5).path }
        catch { Write-Warning 'Library status requires a browser session. The installation data will not be moved.' }
        if ($inApp) {
            if ([string]$ids[0] -ne $env:VM_UPDATE_PID) { throw "The application process changed. Update skipped." }
            # Ask the running server again just before stopping it, after the network fetch.
            $gate = $env:VM_UPDATE_GATE
            [IO.File]::WriteAllText("$gate.request", 'ready')
            $deadline = [DateTime]::UtcNow.AddSeconds(12)
            while (!(Test-Path -LiteralPath "$gate.allow") -and !(Test-Path -LiteralPath "$gate.deny") -and [DateTime]::UtcNow -lt $deadline) {
                Start-Sleep -Milliseconds 150
            }
            if (!(Test-Path -LiteralPath "$gate.allow")) { throw 'Active work or update approval expired. Please try again.' }
            Remove-Item -LiteralPath "$gate.request","$gate.allow" -ErrorAction SilentlyContinue
        } else {
            Write-Host 'Finish any active jobs before restarting. Type YES to update and restart.'
            $answer = (Read-Host 'YES / no').Trim()
            if ($answer -notin @('yes','да','y')) {
                Write-Host 'Update cancelled. No files changed. Run the updater and enter YES to apply it.'
                exit 0
            }
        }
        $still = Get-CimInstance Win32_Process -Filter "ProcessId=$($ids[0])"
        if (!$still -or $still.CreationDate -ne $server.CreationDate) { throw 'Server changed while waiting. Run the updater again.' }
        Stop-Process -Id $ids[0]
        Wait-Process -Id $ids[0] -Timeout 10 -ErrorAction SilentlyContinue
    }
    # Only the code checkout and the launcher are changed; data, .env and storage.json stay in $root.
    & $git.Source -C $checkout merge --quiet --ff-only $latest
    if ($LASTEXITCODE -ne 0) { throw 'Could not update the code checkout.' }
    $newLauncher = Join-Path $checkout 'Start-video-maker.cmd'
    if ($newLauncher -ne $launcher -and (Test-Path -LiteralPath $newLauncher -PathType Leaf)) {
        $payload = ([IO.File]::ReadAllText($newLauncher) -split '(?m)^:POWERSHELL_PAYLOAD\r?$',2)
        if ($payload.Count -ne 2) { throw 'Invalid launcher received from GitHub.' }
        [void][scriptblock]::Create($payload[1])
        Copy-Item -LiteralPath $newLauncher -Destination $launcher -Force
    }
    $newUpdater = Join-Path $checkout 'Update-video-maker.cmd'
    $installedUpdater = Join-Path $root 'Update-video-maker.cmd'
    if ($newUpdater -ne $installedUpdater -and (Test-Path -LiteralPath $newUpdater -PathType Leaf)) {
        $parts = ([IO.File]::ReadAllText($newUpdater) -split '(?m)^:PAYLOAD\r?$',2)
        if ($parts.Count -ne 2) { throw 'Invalid updater received from GitHub.' }
        [void][scriptblock]::Create($parts[1])
        Copy-Item -LiteralPath $newUpdater -Destination $installedUpdater -Force
    }
    $env:PEAKCUT_PORT = '8765'
    $env:VM_SKIP_UPDATE_FETCH = "1"
    & $launcher --check
    if ($LASTEXITCODE -ne 0) { throw 'The launcher reported a startup error.' }
    $after = & $git.Source -C $checkout rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $after -ne $latest) { throw 'The launcher did not apply the update.' }
    $url = 'http://127.0.0.1:8765/app'
    $response = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 10
    if ($response.StatusCode -ne 200) { throw 'The updated app did not return HTTP 200.' }
    if ([string]$response.Headers["X-Video-Maker-Commit"] -ne $after) { throw "The server did not start the expected version." }
    if ($storageBefore) {
        $storageAfter = (Invoke-RestMethod -UseBasicParsing -Uri 'http://127.0.0.1:8765/api/storage' -TimeoutSec 5).path
        if ($storageAfter -ne $storageBefore) { throw "The library path changed. Original library: $storageBefore. Restore this path in Settings > Storage." }
        Write-Host "Library preserved: $storageAfter"
    }
    Write-Host "Updated to $after (HTTP 200). Opening $url"
    if ($inApp) { exit 0 }
    & $launcher
    if ($LASTEXITCODE -ne 0) { throw "The app was updated, but the browser did not open. Open $url manually." }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
exit 0
