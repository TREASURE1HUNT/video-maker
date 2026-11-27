@echo off
setlocal
set "PEAKCUT_LAUNCHER=%~f0"
set "PEAKCUT_LAUNCH_ARG=%~1"
powershell.exe -NoLogo -NoProfile -Command "$content=[IO.File]::ReadAllText($env:PEAKCUT_LAUNCHER); & ([scriptblock]::Create(($content -split '(?m)^:POWERSHELL_PAYLOAD\r?$',2)[1]))"
set "rc=%errorlevel%"
if not "%rc%"=="0" if /I not "%~1"=="--check" pause
exit /b %rc%
:POWERSHELL_PAYLOAD
$ErrorActionPreference = 'Stop'
$root = Split-Path -LiteralPath $env:PEAKCUT_LAUNCHER
$python = Join-Path $root '.venv\Scripts\python.exe'
$url = 'http://127.0.0.1:8765/app'
$check = $env:PEAKCUT_LAUNCH_ARG -eq '--check'
$locked = $false
$mutex = [Threading.Mutex]::new($false, 'Local\PeakCutLauncher8765')
function Get-PeakCutStatus {
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -eq 200 -and $r.Content -match '<title>\s*(?:PeakCut|video maker)') { return 'ready' }
        return 'occupied'
    } catch {
        if ($_.Exception.Response) { return 'occupied' }
        return 'offline'
    }
}
try {
    try { $locked = $mutex.WaitOne(30000) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    if (-not $locked) { throw 'Timed out waiting for another PeakCut launcher.' }
    if (-not (Test-Path -LiteralPath (Join-Path $root 'studio\server.py'))) {
        throw "video maker folder not found: $root"
    }
    $state = Get-PeakCutStatus
    if ($state -eq 'occupied') { throw 'Port 8765 is already serving a different page.' }
    if ($state -eq 'offline') {
        $git = Get-Command git.exe -ErrorAction SilentlyContinue
        $codeRoot = $root
        $settings = Join-Path $root 'update-repo.txt'
        if ($git -and !(Test-Path -LiteralPath (Join-Path $root '.git')) -and (Test-Path -LiteralPath $settings)) {
            $repo = (Get-Content -LiteralPath $settings -Raw).Trim()
            if ($repo -match '^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$') {
                $remote = "https://github.com/$repo.git"
                $checkout = Join-Path $root ('.video-maker-updates/' + $repo)
                if (!(Test-Path -LiteralPath (Join-Path $checkout '.git'))) {
                    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $checkout) | Out-Null
                    & git -c credential.interactive=never clone -c core.longpaths=true --quiet --single-branch --branch main -- $remote $checkout
                    if ($LASTEXITCODE -ne 0) { Write-Warning 'Update unavailable; using bundled version.' }
                } else {
                    $origin = & git -C $checkout remote get-url origin
                    $dirty = & git -C $checkout status --porcelain
                    if ($origin -ceq $remote -and !$dirty -and $LASTEXITCODE -eq 0) {
                        & git -C $checkout -c credential.interactive=never fetch --quiet --no-tags origin main
                        if ($LASTEXITCODE -eq 0) {
                            & git -C $checkout merge --quiet --ff-only FETCH_HEAD
                            if ($LASTEXITCODE -ne 0) { Write-Warning 'Update diverged; keeping cached version.' }
                        } else { Write-Warning 'Offline; keeping cached version.' }
                    }
                }
                if ((Test-Path -LiteralPath (Join-Path $checkout '.git')) -and
                    ((& git -C $checkout remote get-url origin) -ceq $remote) -and
                    (Test-Path -LiteralPath (Join-Path $checkout 'studio\server.py')) -and
                    (Test-Path -LiteralPath (Join-Path $checkout 'requirements.txt')) -and
                    (Select-String -LiteralPath (Join-Path $checkout 'studio\config.py') -Pattern 'PEAKCUT_INSTALL_ROOT' -Quiet -ErrorAction SilentlyContinue)) {
                    $codeRoot = $checkout
                }
            }
        }
        $env:PEAKCUT_INSTALL_ROOT = $root
        $env:PYTHONDONTWRITEBYTECODE = '1'
        if ($git -and (Test-Path -LiteralPath (Join-Path $root '.git'))) {
            $changes = & git -C $root status --porcelain --untracked-files=no
            if ($LASTEXITCODE -eq 0 -and -not $changes) {
                $branch = & git -C $root branch --show-current
                if ($branch -eq 'main') {
                    & git -C $root -c credential.interactive=never fetch --no-tags origin main
                    if ($LASTEXITCODE -eq 0) {
                        & git -C $root merge --ff-only FETCH_HEAD
                        if ($LASTEXITCODE -ne 0) { Write-Warning 'Update skipped: branches diverged.' }
                    } else { Write-Warning 'Update unavailable; starting installed version.' }
                }
            } else { Write-Warning 'Local changes found; update skipped.' }
        }
        if (-not (Test-Path -LiteralPath $python)) {
            & python -m venv (Join-Path $root '.venv')
            if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.11 or 3.12 and retry.' }
        }
        $requirements = Join-Path $codeRoot 'requirements.txt'
        $stamp = Join-Path $root '.venv\requirements.sha256'
        $hash = (Get-FileHash -LiteralPath $requirements -Algorithm SHA256).Hash
        if (!(Test-Path -LiteralPath $stamp) -or (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $hash) {
            & $python -m pip install -r $requirements
            if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
            Set-Content -LiteralPath $stamp -Value $hash -Encoding ascii
        }
        $env:PEAKCUT_UPDATE_CHECK = '0'
        $log = Join-Path $root '.venv\peakcut-start.log'
        $stderr = Join-Path $root '.venv\peakcut-start-errors.log'
        $p = Start-Process -FilePath $python -WorkingDirectory $codeRoot -ArgumentList '-m','studio.server' -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError $stderr
        $deadline = [DateTime]::UtcNow.AddSeconds(40)
        do {
            Start-Sleep -Milliseconds 400
            $state = Get-PeakCutStatus
        } while ($state -eq 'offline' -and -not $p.HasExited -and [DateTime]::UtcNow -lt $deadline)
        if ($state -ne 'ready') { throw "video maker did not start. See $stderr" }
        Write-Host 'video maker server started.'
    } else {
        Write-Host 'video maker server was already running.'
    }
    Write-Host $url
    if (-not $check) { Start-Process $url }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
exit 0

