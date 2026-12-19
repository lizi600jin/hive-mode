#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$SourceDir = '',
    [string]$SkillName = 'hive-mode',
    [string]$BinDir = (Join-Path $env:LOCALAPPDATA 'Programs\hive-mode')
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
# PowerShell 5.1 leaves $PSScriptRoot empty in param() defaults under -File; resolve it here.
if (-not $SourceDir) {
    if ($PSScriptRoot) { $SourceDir = $PSScriptRoot }
    elseif ($MyInvocation.MyCommand.Path) { $SourceDir = Split-Path -Parent $MyInvocation.MyCommand.Path }
}
if (-not $SourceDir) { throw '无法确定插件源码目录，请传入 -SourceDir' }
$SourceDir = (Resolve-Path -LiteralPath $SourceDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $SourceDir 'SKILL.md'))) {
    throw "未在 '$SourceDir' 找到 SKILL.md"
}

function Test-XPy {
    param([string]$exe, [string[]]$prefixArgs = @())
    if (-not (Test-Path -LiteralPath $exe)) { return $false }
    try {
        & $exe @prefixArgs -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

$python = $null
$pythonSource = ''
# 1) System Python on PATH.
foreach ($candidate in @('py', 'python', 'python3')) {
    $cmd = Get-Command "$candidate.exe" -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command $candidate -ErrorAction SilentlyContinue }
    if (-not $cmd) { continue }
    $exe = $cmd.Source
    $opts = @()
    if ($candidate -eq 'py') { $opts = @('-3') }
    if (-not (Test-XPy $exe $opts)) { continue }
    if ($candidate -eq 'py') {
        $python = 'py.exe -3'
    } else {
        $python = '"' + $exe + '"'
    }
    $pythonSource = $exe
    break
}
# 2) Doubao desktop / standalone CLI bundled Python runtime (sandbox_runtime\bases\*\python\python.exe).
if (-not $python) {
    $baseRoots = @()
    foreach ($dataRoot in (@($env:LOCALAPPDATA, $env:APPDATA) | Where-Object { $_ } | Select-Object -Unique)) {
        $baseRoots += (Join-Path $dataRoot 'Doubao\User Data\sandbox_runtime\bases')
        $baseRoots += (Join-Path $dataRoot 'doubao_cli\sandbox_envs_dir\sandbox_runtime\bases')
    }
    foreach ($bases in $baseRoots) {
        if (-not (Test-Path -LiteralPath $bases)) { continue }
        $cands = Get-ChildItem -LiteralPath $bases -Directory -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            ForEach-Object { Join-Path $_.FullName 'python\python.exe' }
        foreach ($pyExe in $cands) {
            if (Test-XPy $pyExe) {
                $python = '"' + $pyExe + '"'
                $pythonSource = $pyExe
                break
            }
        }
        if ($python) { break }
    }
}
if (-not $python) { throw '需要安装 Python 3.10 或更高版本（或安装豆包桌面版以复用其内置 Python 运行时）' }

$roots = [System.Collections.Generic.List[string]]::new()
if ($env:HIVE_SKILL_DIR) {
    $roots.Add([IO.Directory]::CreateDirectory($env:HIVE_SKILL_DIR).FullName)
}
foreach ($dataRoot in (@($env:LOCALAPPDATA, $env:APPDATA) | Where-Object { $_ } | Select-Object -Unique)) {
    # 1) Windows 豆包桌面版（Default 及所有 Profile）
    $desk = Join-Path $dataRoot 'Doubao\User Data'
    if (Test-Path -LiteralPath $desk) {
        Get-ChildItem -LiteralPath $desk -Directory -ErrorAction SilentlyContinue | ForEach-Object {
            $c = Join-Path $_.FullName '.doubao\agent_mode\workspace\.user_skills'
            if (Test-Path -LiteralPath (Split-Path $c -Parent)) {
                New-Item -ItemType Directory -Path $c -Force | Out-Null
                $roots.Add($c)
            }
        }
    }
    # 2) Windows 独立 Doubao CLI
    $cli = Join-Path $dataRoot 'doubao_cli\agent_mode'
    if (Test-Path -LiteralPath $cli) {
        $direct = Join-Path $cli 'workspace'
        if (Test-Path -LiteralPath $direct -PathType Container) {
            $roots.Add([IO.Directory]::CreateDirectory((Join-Path $direct '.user_skills')).FullName)
        }
        Get-ChildItem -LiteralPath $cli -Directory -ErrorAction SilentlyContinue | ForEach-Object {
            $c = Join-Path $_.FullName 'workspace\.user_skills'
            if (Test-Path -LiteralPath (Split-Path $c -Parent)) {
                New-Item -ItemType Directory -Path $c -Force | Out-Null
                $roots.Add($c)
            }
        }
    }
}
foreach ($p in @((Join-Path $env:USERPROFILE 'Doubao\skills'), (Join-Path $env:USERPROFILE '.agents\skills'))) {
    New-Item -ItemType Directory -Path $p -Force | Out-Null
    $roots.Add($p)
}
foreach ($root in ($roots | Select-Object -Unique)) {
    $dest = Join-Path $root $SkillName
    if ($dest -eq $SourceDir) { continue }
    $item = Get-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue
    if ($item) {
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -and $item.LinkType -eq 'Junction') {
            if ($item.Target -contains $SourceDir) { continue }
            [IO.Directory]::Delete($dest, $false)
        } else {
            Write-Warning "保留已有目录或文件，请手动检查：$dest"
            continue
        }
    }
    try {
        New-Item -ItemType Junction -Path $dest -Target $SourceDir | Out-Null
        Write-Host "[链接] $dest -> $SourceDir"
    } catch {
        if (Test-Path -LiteralPath $dest) { throw }
        [IO.Directory]::CreateDirectory($dest) | Out-Null
        Get-ChildItem -LiteralPath $SourceDir -File | Where-Object {
            $_.Extension -in '.py','.md','.html' -or $_.Name -eq 'LICENSE'
        } | Copy-Item -Destination $dest
        $avatars = Join-Path $SourceDir 'assets\avatars'
        if (Test-Path -LiteralPath $avatars -PathType Container) {
            $target = [IO.Directory]::CreateDirectory((Join-Path $dest 'assets\avatars'))
            Get-ChildItem -LiteralPath $avatars -File -Filter '*.png' | Copy-Item -Destination $target.FullName
        }
        Write-Warning "无法建立联接，已复制文件。更新时请手动同步：$dest"
    }
}
$BinDir = [IO.Directory]::CreateDirectory($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BinDir)).FullName
$cliPy = (Join-Path $SourceDir 'hive_cli.py').Replace('%', '%%')
$cmdPath = Join-Path $BinDir 'hive.cmd'
# Resolve the Python interpreter dynamically at launch time instead of pinning a volatile sandbox_runtime\bases\<hash> path.
$cmdTemplate = @'
@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYEXE="
set "PYARGS="
call :try_py py.exe -3
if defined PYEXE goto :run
call :try_py python.exe
if defined PYEXE goto :run
call :try_py python3.exe
if defined PYEXE goto :run
if defined LOCALAPPDATA (
  for %%R in ("%LOCALAPPDATA%\Doubao\User Data\sandbox_runtime\bases" "%LOCALAPPDATA%\doubao_cli\sandbox_envs_dir\sandbox_runtime\bases") do (
    if exist "%%~R" (
      for /f "delims=" %%D in ('dir /b /ad /o-d "%%~R" 2^>nul') do (
        if not defined PYEXE call :try_py "%%~R\%%D\python\python.exe"
      )
    )
  )
)
if defined APPDATA (
  for %%R in ("%APPDATA%\Doubao\User Data\sandbox_runtime\bases") do (
    if exist "%%~R" (
      for /f "delims=" %%D in ('dir /b /ad /o-d "%%~R" 2^>nul') do (
        if not defined PYEXE call :try_py "%%~R\%%D\python\python.exe"
      )
    )
  )
)
if not defined PYEXE (
  echo [hive] Python 3.10+ runtime not found. Re-run install.ps1 or install Doubao Desktop. 1>&2
  exit /b 1
)
:run
if defined PYARGS (
  "%PYEXE%" %PYARGS% -X utf8 "__CLI_PY__" %*
) else (
  "%PYEXE%" -X utf8 "__CLI_PY__" %*
)
exit /b %ERRORLEVEL%
:try_py
set "PY_CAND=%~1"
if "%~2"=="-3" (
  where py.exe >nul 2>nul || exit /b 0
  py.exe -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
  if errorlevel 1 exit /b 0
  set "PYEXE=py.exe"
  set "PYARGS=-3"
  exit /b 0
)
if not exist "%PY_CAND%" (
  where "%PY_CAND%" >nul 2>nul || exit /b 0
)
"%PY_CAND%" -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
if errorlevel 1 exit /b 0
set "PYEXE=%PY_CAND%"
set "PYARGS="
exit /b 0
'@
$cmdBody = ($cmdTemplate -replace "`r`n", "`n").Replace('__CLI_PY__', $cliPy).Replace("`n", "`r`n")
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.UTF8Encoding]::new($false))
Write-Host "[bin] $cmdPath (Python at install time: $pythonSource)"
$uPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$parts = @(); if ($uPath) { $parts = $uPath -split ';' | Where-Object { $_ -ne '' } }
if (-not ($parts | Where-Object { $_.TrimEnd('\').Equals($BinDir.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase) })) {
    [Environment]::SetEnvironmentVariable('Path', ((@($parts) + $BinDir) -join ';'), 'User')
    Write-Host "[path] 已添加 $BinDir 到用户 PATH（重开终端或重启豆包桌面版生效）"
}
Write-Host "安装完成！豆包桌面版已接入本插件。重启终端/豆包后运行 hive doctor -p . 自检；首次使用 CLI 时执行 hive doctor --fix 和 hive login。"