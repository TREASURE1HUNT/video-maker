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
function Update-SearchPath {
    $paths = @($env:Path -split ';')
    foreach ($scope in 'Machine','User') {
        $paths += [Environment]::GetEnvironmentVariable('Path',$scope) -split ';'
    }
    $paths += (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links')
    $paths += (Join-Path $env:ProgramFiles 'Git\cmd')
    $paths += (Join-Path $env:LOCALAPPDATA 'Programs\Git\cmd')
    $env:Path = ($paths | Where-Object { $_ } | Select-Object -Unique) -join ';'
}
function Find-SupportedPython {
    $standard = foreach ($v in 'Python312','Python311') {
        Join-Path $env:LOCALAPPDATA "Programs\Python\$v\python.exe"
        Join-Path $env:ProgramFiles "$v\python.exe"
    }
    $commands = @(Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Source })
    foreach ($candidate in @($standard)+$commands | Select-Object -Unique) {
        if ($candidate -like '*\WindowsApps\*' -or !(Test-Path -LiteralPath $candidate)) { continue }
        try {
            & $candidate -c 'import struct,sys; sys.exit(0 if sys.version_info[:2] in ((3,11),(3,12)) and struct.calcsize(chr(80))==8 else 1)' 2>$null
        } catch { continue }
        if ($LASTEXITCODE -eq 0) { return $candidate }
    }
}
function Install-Dependency([string]$Id) {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (!$winget) { throw "Windows Package Manager (App Installer) is required to install $Id." }
    Write-Host "Installing $Id..."
    & $winget.Source install --id $Id --exact --source winget --scope user --silent --accept-source-agreements --accept-package-agreements --disable-interactivity | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "WinGet could not install $Id (exit $LASTEXITCODE)." }
    Update-SearchPath
}
function Initialize-SystemDependencies {
    Update-SearchPath
    if (!(Get-Command git.exe -ErrorAction SilentlyContinue)) { Install-Dependency 'Git.Git' }
    if (!(Get-Command git.exe -ErrorAction SilentlyContinue)) { throw 'Git was not found after installation.' }
    if (!(Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -or !(Get-Command ffprobe.exe -ErrorAction SilentlyContinue)) {
        Install-Dependency 'Gyan.FFmpeg'
    }
    foreach ($name in 'ffmpeg.exe','ffprobe.exe') {
        $tool = Get-Command $name -ErrorAction SilentlyContinue
        if (!$tool) { throw "$name was not found after installation." }
        & $tool.Source -version | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "$name did not start." }
    }
    $systemPython = Find-SupportedPython
    if (!$systemPython) {
        Install-Dependency 'Python.Python.3.12'
        $systemPython = Find-SupportedPython
    }
    if (!$systemPython) { throw 'A 64-bit Python 3.11 or 3.12 installation was not found.' }
    return $systemPython
}
function Test-AppPython([string]$exe) {
    if (!(Test-Path -LiteralPath $exe)) { return $false }
    & $exe -c 'import fastapi, httpx, numpy, sherpa_onnx, soundfile, sqlalchemy, uvicorn, yt_dlp, PIL, multipart, psycopg' 2>$null
    return $LASTEXITCODE -eq 0
}
function Get-PeakCutStatus {
    try {
        $request = [Net.HttpWebRequest]::Create($url)
        $request.Proxy = $null
        $request.Timeout = 2000
        $request.ReadWriteTimeout = 2000
        $r = $request.GetResponse()
        try {
            $reader = [IO.StreamReader]::new($r.GetResponseStream())
            try { $content = $reader.ReadToEnd() } finally { $reader.Dispose() }
            if ([int]$r.StatusCode -eq 200 -and $content -match '<title>\s*(?:PeakCut|video maker)') { return 'ready' }
        } finally { $r.Dispose() }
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
        $env:GIT_TERMINAL_PROMPT = '0'
        $systemPython = Initialize-SystemDependencies
        $git = Get-Command git.exe -ErrorAction SilentlyContinue
        $codeRoot = $root
        $settings = Join-Path $root 'update-repo.txt'
        if ($git -and !(Test-Path -LiteralPath (Join-Path $root '.git')) -and (Test-Path -LiteralPath $settings)) {
            $repo = (Get-Content -LiteralPath $settings -Raw).Trim()
            if ($repo -match '^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*$') {
                $remote = "https://github.com/$repo.git"
                $checkout = Join-Path $root '.vm'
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
        $pythonWorks = $false
        if (Test-Path -LiteralPath $python) {
            & $python -c 'import sys; sys.exit(0 if sys.version_info[:2] in ((3,11),(3,12)) else 1)' 2>$null
            $pythonWorks = $LASTEXITCODE -eq 0
        }
        if (!$pythonWorks) {
            & $systemPython -m venv (Join-Path $root '.venv')
            if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.11 or 3.12 and retry.' }
        }
        $requirements = Join-Path $codeRoot 'requirements.txt'
        $stamp = Join-Path $root '.venv\requirements.sha256'
        $sha = [Security.Cryptography.SHA256]::Create()
        try { $hash = [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($requirements))).Replace('-', '') }
        finally { $sha.Dispose() }
        if (!(Test-Path -LiteralPath $stamp) -or (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $hash -or !(Test-AppPython $python)) {
            & $python -m pip install -r $requirements
            if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
            & $python -m pip check
            if ($LASTEXITCODE -ne 0 -or !(Test-AppPython $python)) { throw 'Python dependency verification failed.' }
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

