#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$SourceDir = $PSScriptRoot,
    [string]$SkillName = 'hive-mode',
    [string]$BinDir = (Join-Path $env:LOCALAPPDATA 'Programs\hive-mode')
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$SourceDir = (Resolve-Path -LiteralPath $SourceDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $SourceDir 'SKILL.md'))) {
    throw "未在 '$SourceDir' 找到 SKILL.md"
}

$python = $null
foreach ($candidate in @('py','python','python3')) {
    if (Get-Command "$candidate.exe" -ErrorAction SilentlyContinue) {
        $opts = @()
        if ($candidate -eq 'py') { $opts = @('-3') }
        & "$candidate.exe" @opts -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>$null
        if ($LASTEXITCODE -eq 0) {
            $python = (@("$candidate.exe") + $opts) -join ' '
            break
        }
    }
}
if (-not $python) { throw '需要安装 Python 3.10 或更高版本并加入 PATH' }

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
        Write-Warning "无法建立联接，已复制文件。更新时请手动同步：$dest"
    }
}

$BinDir = [IO.Directory]::CreateDirectory($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BinDir)).FullName
$cliPy = Join-Path $SourceDir 'hive_cli.py'
$cmdPath = Join-Path $BinDir 'hive.cmd'
$cliPy = $cliPy.Replace('%', '%%')
$cmdBody = "@echo off`r`nsetlocal DisableDelayedExpansion`r`nchcp 65001 >nul`r`nset `"PYTHONUTF8=1`"`r`nset `"PYTHONIOENCODING=utf-8`"`r`n$python -X utf8 `"$cliPy`" %*`r`n"
[IO.File]::WriteAllText($cmdPath, $cmdBody, [Text.UTF8Encoding]::new($false))
Write-Host "[bin] $cmdPath"

$uPath = [Environment]::GetEnvironmentVariable('Path', 'User')
$parts = @(); if ($uPath) { $parts = $uPath -split ';' | Where-Object { $_ -ne '' } }
if (-not ($parts | Where-Object { $_.TrimEnd('\').Equals($BinDir.TrimEnd('\'), [StringComparison]::OrdinalIgnoreCase) })) {
    [Environment]::SetEnvironmentVariable('Path', ((@($parts) + $BinDir) -join ';'), 'User')
    Write-Host "[path] 已添加 $BinDir 到用户 PATH（重开终端或重启豆包桌面版生效）"
}
Write-Host "安装完成！重启终端后运行 hive doctor，或在豆包对话中输入 hive mode 加任务描述。"
