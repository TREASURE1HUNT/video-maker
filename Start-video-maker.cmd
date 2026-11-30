@echo off
setlocal
set "PEAKCUT_LAUNCHER=%~f0"
set "PEAKCUT_LAUNCH_ARG=%~1"
powershell.exe -NoLogo -NoProfile -STA -Command "$content=[IO.File]::ReadAllText($env:PEAKCUT_LAUNCHER); & ([scriptblock]::Create(($content -split '(?m)^:POWERSHELL_PAYLOAD\r?$',2)[1]))"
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
function Expand-VideoMakerZip([string]$Archive, [string]$Parent) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archiveFile = [IO.Compression.ZipFile]::OpenRead($Archive)
    try {
        $candidates = @($archiveFile.Entries | Where-Object { $_.FullName -match '^[^/:]+/studio/server\.py$' })
        if ($candidates.Count -ne 1) { throw 'В выбранном ZIP нет папки приложения clip maker.' }
        $prefix = $candidates[0].FullName.Split('/')[0] + '/'
        foreach ($file in 'Start-video-maker.cmd','requirements.txt','web/index.html') {
            if (!$archiveFile.GetEntry($prefix+$file)) { throw "Архив неполный: нет $file." }
        }
        $total = [long]0
        foreach ($entry in $archiveFile.Entries) {
            $total += $entry.Length
            if ($total -gt 300MB -or $archiveFile.Entries.Count -gt 10000) { throw 'Архив слишком большой для этого установщика.' }
            if (!$entry.FullName.StartsWith($prefix,[StringComparison]::Ordinal) -or
                $entry.FullName -match '[:\\]' -or $entry.FullName -match '(^|/)\.\.?(/|$)') {
                throw 'В ZIP обнаружен недопустимый путь.'
            }
        }
        $parentPath = [IO.Path]::GetFullPath($Parent)
        $target = Join-Path $parentPath 'video-maker'
        for ($i=2; Test-Path -LiteralPath $target; $i++) { $target = Join-Path $parentPath "video-maker-$i" }
        $null=[IO.Directory]::CreateDirectory($target)
        foreach ($entry in $archiveFile.Entries) {
            if (!$entry.Name) { continue }
            $rel = $entry.FullName.Substring($prefix.Length)
            $dest = [IO.Path]::GetFullPath((Join-Path $target $rel))
            if (!$dest.StartsWith($target + [IO.Path]::DirectorySeparatorChar,[StringComparison]::OrdinalIgnoreCase)) {
                throw 'Файл архива находится за пределами выбранной папки.'
            }
            $null=[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry,$dest,$false)
        }
        return $target
    } finally { $archiveFile.Dispose() }
}
function Select-VideoMakerZip {
    Add-Type -AssemblyName System.Windows.Forms
    $message = 'Похоже, лаунчер открыт прямо из ZIP. Выберите скачанный ZIP, затем папку для установки. Существующие файлы не будут перезаписаны.'
    $answer = [Windows.Forms.MessageBox]::Show($message,'Распаковка clip maker',
        [Windows.Forms.MessageBoxButtons]::OKCancel,[Windows.Forms.MessageBoxIcon]::Information)
    if ($answer -ne [Windows.Forms.DialogResult]::OK) { return }
    $pick = [Windows.Forms.OpenFileDialog]::new()
    $pick.Title = 'Выберите скачанный ZIP с clip maker'
    $pick.Filter = 'ZIP-архивы (*.zip)|*.zip'
    $pick.InitialDirectory = Join-Path $env:USERPROFILE 'Downloads'
    try {
        if ($pick.ShowDialog() -ne [Windows.Forms.DialogResult]::OK) { return }
        $source = $pick.FileName
    } finally { $pick.Dispose() }
    $folder = [Windows.Forms.FolderBrowserDialog]::new()
    $folder.Description = 'Куда распаковать папку video-maker'
    try {
        if ($folder.ShowDialog() -ne [Windows.Forms.DialogResult]::OK) { return }
        return (Expand-VideoMakerZip $source $folder.SelectedPath)
    } finally { $folder.Dispose() }
}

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
function Save-VerifiedDependency([string]$Uri, [string]$File, [string]$Expected) {
    $ProgressPreference = "SilentlyContinue"
    Invoke-WebRequest -UseBasicParsing -Uri $Uri -OutFile $File -TimeoutSec 240
    $stream = [IO.File]::OpenRead($File)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','') }
    finally { $stream.Dispose(); $sha.Dispose() }
    if ($actual -cne $Expected) { throw "SHA-256 mismatch for $Uri" }
}
function Initialize-FFmpeg {
    $tools = Join-Path $root '.vm-tools'
    $target = Join-Path $tools 'ffmpeg-9.1-essentials_build'
    $bin = Join-Path $target 'bin'
    $names = 'ffmpeg.exe','ffprobe.exe'
    if (@($names | Where-Object { !(Test-Path -LiteralPath (Join-Path $bin $_) -PathType Leaf) }).Count) {
        Write-Host 'Installing portable FFmpeg...'
        New-Item -ItemType Directory -Force -Path $tools | Out-Null
        $stage = Join-Path $tools ([Guid]::NewGuid().ToString('N'))
        $zip = "$stage.zip"
        try {
            Save-VerifiedDependency 'https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip' $zip 'B9BBBB3ACECE000CBEEC994F856649354E52C773807841E78908374B24D658FD'
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [IO.Compression.ZipFile]::ExtractToDirectory($zip, $stage)
            $candidate = Join-Path $stage 'ffmpeg-9.1-essentials_build'
            foreach ($name in $names) {
                $exe = Join-Path $candidate "bin\$name"
                if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { throw "FFmpeg archive is missing $name." }
                & $exe -version | Out-Null
                if ($LASTEXITCODE -ne 0) { throw "$name did not start." }
            }
            if (Test-Path -LiteralPath $target) { throw "Portable FFmpeg directory is incomplete: $target" }
            Move-Item -LiteralPath $candidate -Destination $target
        } finally {
            if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
            if (Test-Path -LiteralPath $stage) {
                $resolved = (Resolve-Path -LiteralPath $stage).Path
                if ($resolved -ceq $stage -and (Split-Path -Parent $resolved) -ceq $tools) {
                    Remove-Item -LiteralPath $resolved -Recurse -Force
                }
            }
        }
    }
    $env:Path = "$bin;$env:Path"
}
function Initialize-UserPython {
    Write-Host 'Installing Python 3.12 for the current user...'
    $installer = Join-Path ([IO.Path]::GetTempPath()) ("video-maker-python-" + [Guid]::NewGuid().ToString('N') + '.exe')
    try {
        Save-VerifiedDependency 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe' $installer '67B5635E80EA51072B87941312D00EC8927C4DB9BA18938F7AD2D27B328B95FB'
        $p = Start-Process -FilePath $installer -ArgumentList '/quiet','InstallAllUsers=0','Include_launcher=0','Include_test=0','Include_pip=1','PrependPath=0' -Wait -PassThru
        if ($p.ExitCode -ne 0) { throw "Python installation failed (exit $($p.ExitCode))." }
    } finally {
        if (Test-Path -LiteralPath $installer) { Remove-Item -LiteralPath $installer -Force }
    }
    Update-SearchPath
}
function Initialize-PortableGit {
    if (Get-Command git.exe -ErrorAction SilentlyContinue) { return }
    $tools = Join-Path $root '.vm-tools'
    $key = 'mingit-2.56.1'
    $target = Join-Path $tools $key
    $git = Join-Path $target 'cmd\git.exe'
    if (!(Test-Path -LiteralPath $git -PathType Leaf)) {
        Write-Host 'Installing portable Git for GitHub updates...'
        New-Item -ItemType Directory -Force -Path $tools | Out-Null
        $stage = Join-Path $tools ([Guid]::NewGuid().ToString('N'))
        $zip = "$stage.zip"
        try {
            $url = 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.1/MinGit-2.56.1-64-bit.zip'
            $previousProgress = $ProgressPreference
            try {
                $ProgressPreference = "SilentlyContinue"
                Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip -TimeoutSec 120
            } finally { $ProgressPreference = $previousProgress }
            $expected = '4A92850B6E917DA4FD010669B614B55DCCF5B0EC333A534CC4BE4700DFEFDAFD'
            $stream = [IO.File]::OpenRead($zip)
            $sha = [Security.Cryptography.SHA256]::Create()
            try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','') }
            finally { $stream.Dispose(); $sha.Dispose() }
            if ($actual -cne $expected) { throw 'Portable Git download did not pass SHA-256 verification.' }
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            [IO.Compression.ZipFile]::ExtractToDirectory($zip, $stage)
            $candidate = Join-Path $stage 'cmd\git.exe'
            if (!(Test-Path -LiteralPath $candidate -PathType Leaf)) { throw 'Portable Git archive does not contain Git.' }
            & $candidate --version | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'Portable Git did not start.' }
            if (Test-Path -LiteralPath $target) { throw "Portable Git directory is incomplete: $target" }
            Move-Item -LiteralPath $stage -Destination $target
        } finally {
            if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip -Force }
            if (Test-Path -LiteralPath $stage) {
                $resolved = (Resolve-Path -LiteralPath $stage).Path
                if ($resolved -ceq $stage -and (Split-Path -Parent $resolved) -ceq $tools) {
                    Remove-Item -LiteralPath $resolved -Recurse -Force
                }
            }
        }
    }
    & $git --version | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Portable Git did not start.' }
    $env:Path = "$(Split-Path -Parent $git);$env:Path"
}
function Initialize-SystemDependencies {
    Update-SearchPath
    try { Initialize-PortableGit }
    catch { Write-Warning "GitHub auto-update unavailable: $($_.Exception.Message). Starting the bundled version." }
    if (!(Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -or !(Get-Command ffprobe.exe -ErrorAction SilentlyContinue)) {
        Initialize-FFmpeg
    }
    foreach ($name in 'ffmpeg.exe','ffprobe.exe') {
        $tool = Get-Command $name -ErrorAction SilentlyContinue
        if (!$tool) { throw "$name was not found after installation." }
        & $tool.Source -version | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "$name did not start." }
    }
    $systemPython = Find-SupportedPython
    if (!$systemPython) {
        Initialize-UserPython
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
            if ([int]$r.StatusCode -eq 200 -and $content -match '<title>\s*(?:PeakCut|video maker|clip maker)') {
                if ($content -match '<meta name="video-maker-build" content="compatible-startup">') { return 'ready' }
                return 'legacy'
            }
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
        if ($check) { throw 'Распакуйте весь ZIP и запускайте лаунчер из распакованной папки.' }
        $root = Select-VideoMakerZip
        if (!$root) { return }
        $python = Join-Path $root '.venv\Scripts\python.exe'
        Write-Host "Приложение распаковано: $root"
    }
    $state = Get-PeakCutStatus
    if ($state -eq 'legacy') {
        if ($check) { throw 'An older clip maker server is running on port 8765. Run the new launcher without --check to replace it.' }
        $listeners = @(Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
        $ids = @($listeners.OwningProcess | Select-Object -Unique)
        if ($ids.Count -ne 1) { throw 'Could not identify the old server on port 8765.' }
        $legacy = Get-CimInstance Win32_Process -Filter "ProcessId=$($ids[0])"
        if (!$legacy -or $legacy.Name -ne 'python.exe' -or $legacy.CommandLine -notmatch '\s-m\s+studio\.server\s*$') {
            throw 'Close the old clip maker server manually, then retry.'
        }
        Write-Host 'An older clip maker server is running. Finish any active jobs before restarting.'
        if ((Read-Host 'Type YES to restart with the updated version').Trim() -ne 'YES') { return }
        $still = Get-CimInstance Win32_Process -Filter "ProcessId=$($ids[0])"
        if (!$still -or $still.CreationDate -ne $legacy.CreationDate) { throw 'Server changed while waiting. Try again.' }
        Stop-Process -Id $ids[0]
        Wait-Process -Id $ids[0] -Timeout 10 -ErrorAction SilentlyContinue
        $state = Get-PeakCutStatus
        if ($state -ne 'offline') { throw 'Port 8765 is still in use. Close the old server and retry.' }
    }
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
                    if ($env:VM_SKIP_UPDATE_FETCH -ne "1" -and $origin -ceq $remote -and !$dirty -and $LASTEXITCODE -eq 0) {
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
        if ($git -and $env:VM_SKIP_UPDATE_FETCH -ne '1' -and (Test-Path -LiteralPath (Join-Path $root '.git'))) {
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
        $log = Join-Path $root '.venv\peakcut-start.log'
        $stderr = Join-Path $root '.venv\peakcut-start-errors.log'
        $p = Start-Process -FilePath $python -WorkingDirectory $codeRoot -ArgumentList '-m','studio.server' -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError $stderr
        $deadline = [DateTime]::UtcNow.AddSeconds(40)
        do {
            Start-Sleep -Milliseconds 400
            $state = Get-PeakCutStatus
        } while ($state -eq 'offline' -and -not $p.HasExited -and [DateTime]::UtcNow -lt $deadline)
        if ($state -ne 'ready') { throw "clip maker did not start. See $stderr" }
        Write-Host 'clip maker server started.'
    } else {
        Write-Host 'clip maker server was already running.'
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

