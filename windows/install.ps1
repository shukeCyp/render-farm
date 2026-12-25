<#
.SYNOPSIS
    Blender 渲染农场 · Windows 原生 NVIDIA 节点全自动一键安装与上线脚本
.DESCRIPTION
    从局域网主控机自动下载节点代码、检测 NVIDIA 显卡与 Blender 4.2+、
    按需安装 uv（或复用本机 Python）、向同网段主控机自动注册节点密钥、
    创建桌面快捷方式并立即上线接单（无需手动复制密钥）。
.EXAMPLE
    irm 'http://192.168.10.132:8765/windows/install.ps1' | iex
#>

[CmdletBinding()]
param(
    [string]$Url = "{{BASE}}",
    [string]$Key = $env:FARM_KEY,
    [string]$NodeName = $env:FARM_NODE_NAME,
    [string]$Device = $(if ($env:FARM_DEVICE) { $env:FARM_DEVICE } else { "0" }),
    [string]$Blender = $env:FARM_BLENDER,
    [string]$Label = $env:FARM_LABEL,
    [string]$Dir = $(if ($env:FARM_DIR) { $env:FARM_DIR } else { Join-Path $HOME "render-node" }),
    [switch]$NoStart
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

function Write-Step([string]$Msg) {
    Write-Host "`n==> $Msg" -ForegroundColor Cyan
}

function Write-Ok([string]$Msg) {
    Write-Host "  [OK] $Msg" -ForegroundColor Green
}

function Write-Warn([string]$Msg) {
    Write-Host "  [!]  $Msg" -ForegroundColor Yellow
}

function Invoke-LanRequest([scriptblock]$Action) {
    # Bypass system HTTP/VPN proxy for direct LAN requests to the coordinator.
    $oldProxy = [System.Net.WebRequest]::DefaultWebProxy
    try {
        [System.Net.WebRequest]::DefaultWebProxy = [System.Net.GlobalProxySelection]::GetEmptyWebProxy()
        & $Action
    } finally {
        [System.Net.WebRequest]::DefaultWebProxy = $oldProxy
    }
}

function Find-BlenderPath([string]$Explicit) {
    if ($Explicit -and (Test-Path -LiteralPath $Explicit -PathType Leaf)) {
        return (Resolve-Path -LiteralPath $Explicit).Path
    }
    $cmd = Get-Command blender -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }

    $roots = @(
        (Join-Path $env:ProgramFiles "Blender Foundation"),
        (Join-Path $env:LOCALAPPDATA "Programs\Blender Foundation")
    )
    $found = @()
    foreach ($root in $roots) {
        if ($root -and (Test-Path -LiteralPath $root -PathType Container)) {
            $found += Get-ChildItem -Path $root -Filter "blender.exe" -Recurse -Depth 2 -ErrorAction SilentlyContinue
        }
    }
    if ($found.Count -gt 0) {
        return ($found | Sort-Object FullName -Descending | Select-Object -First 1).FullName
    }
    return ""
}

function Refresh-UserPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$userPath;$machinePath"
    $localBin = Join-Path $HOME ".local\bin"
    if ((Test-Path -LiteralPath $localBin) -and ($env:Path -notlike "*$localBin*")) {
        $env:Path = "$localBin;$env:Path"
    }
}

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "  Blender 渲染农场 · Windows NVIDIA 节点全自动上线" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

# 1. 解析主控机地址
if ($Url -eq "{{BASE}}" -or [string]::IsNullOrWhiteSpace($Url)) {
    if ($env:FARM_URL) {
        $Url = $env:FARM_URL
    } else {
        $Url = Read-Host "请输入主控机地址（例如 http://192.168.10.132:8765）"
    }
}
$Url = $Url.Trim().TrimEnd("/")
if ($Url -notmatch "^https?://") {
    $Url = "http://$Url"
}
Write-Ok "主控机地址: $Url"

# 2. 检查主控机连通性
Write-Step "1/5 检查局域网主控机连接"
try {
    $health = Invoke-LanRequest { Invoke-RestMethod -Uri "$Url/healthz" -TimeoutSec 8 -ErrorAction Stop }
    if (-not $health.ok) { throw "主控机返回异常状态" }
    Write-Ok "已连通主控机 ($Url)"
} catch {
    Write-Host "  [错误] 无法连接到 $Url/healthz：$($_.Exception.Message)" -ForegroundColor Red
    Write-Host "  请确认：1) 主控机已点击「启动内网接口」；2) 两台电脑在同一局域网；3) 主控机防火墙已放行端口。" -ForegroundColor Yellow
    exit 1
}

# 3. 检查 NVIDIA 显卡与 Blender
Write-Step "2/5 检查本机 NVIDIA 显卡与 Blender"
$smiCmd = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if (-not $smiCmd) {
    foreach ($p in @("$env:SystemRoot\System32\nvidia-smi.exe", "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe")) {
        if (Test-Path -LiteralPath $p) { $smiCmd = Get-Item $p; break }
    }
}
if (-not $smiCmd) {
    Write-Host "  [错误] 未找到 nvidia-smi，请先安装或更新 NVIDIA 显卡驱动。" -ForegroundColor Red
    exit 1
}
$gpuList = & $smiCmd.FullName --query-gpu=index,name --format=csv,noheader 2>$null
if (-not $gpuList) {
    Write-Host "  [错误] nvidia-smi 未检测到可用 NVIDIA GPU。" -ForegroundColor Red
    exit 1
}
foreach ($line in $gpuList) {
    Write-Ok "检测到 GPU: $line"
}

$blenderExe = Find-BlenderPath $Blender
if (-not $blenderExe) {
    Write-Warn "未检测到 Blender。请先安装 Blender 4.2+（建议 5.2.x）：https://www.blender.org/download/"
    $manualBlender = Read-Host "若已安装在自定义目录，请输入 blender.exe 完整路径（留空退出）"
    if (-not $manualBlender -or -not (Test-Path -LiteralPath $manualBlender -PathType Leaf)) {
        Write-Host "请安装 Blender 后重新运行本脚本。" -ForegroundColor Yellow
        exit 1
    }
    $blenderExe = (Resolve-Path -LiteralPath $manualBlender).Path
}
$blenderVer = (& $blenderExe --version 2>$null | Select-Object -First 1)
Write-Ok "Blender: $blenderVer ($blenderExe)"

# 4. 下载并解压节点程序
Write-Step "3/5 从主控机下载渲染节点程序到 $Dir"
New-Item -ItemType Directory -Path $Dir -Force | Out-Null
$zipPath = Join-Path $env:TEMP ("render-farm-node-" + [Guid]::NewGuid().ToString("N") + ".zip")
try {
    Invoke-LanRequest {
        Invoke-WebRequest -Uri "$Url/windows/bundle.zip" -OutFile $zipPath -UseBasicParsing -TimeoutSec 30
    }
    Expand-Archive -Path $zipPath -DestinationPath $Dir -Force
    Write-Ok "节点文件已解压至 $Dir"
} finally {
    Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
}

# 5. 检查 uv / Python 运行环境
Write-Step "4/5 检查 Python / uv 运行环境"
Refresh-UserPath
$hasUv = [bool](Get-Command uv -ErrorAction SilentlyContinue)
$hasPy = [bool](Get-Command py -ErrorAction SilentlyContinue) -or [bool](Get-Command python -ErrorAction SilentlyContinue)
if ($hasUv) {
    Write-Ok "已检测到 uv: $((Get-Command uv).Source)"
} elseif ($hasPy) {
    Write-Ok "已检测到 Python，将在首次启动时自动安装轻量依赖 httpx"
} else {
    Write-Warn "未检测到 uv 或 Python，正在自动安装 uv（轻量免配置）..."
    try {
        Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
        Refresh-UserPath
        if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
            throw "安装后未在 PATH 中找到 uv"
        }
        Write-Ok "uv 安装完成"
    } catch {
        Write-Host "  [错误] 自动安装 uv 失败：$($_.Exception.Message)" -ForegroundColor Red
        Write-Host "  请手动安装 Python 3.10+ (https://www.python.org/downloads/) 或 uv (https://docs.astral.sh/uv/) 后重试。" -ForegroundColor Yellow
        exit 1
    }
}

# 创建桌面快捷方式（可选，不影响核心流程）
try {
    $batPath = Join-Path $Dir "windows\启动渲染节点.bat"
    $desktop = [Environment]::GetFolderPath("Desktop")
    if ($desktop -and (Test-Path -LiteralPath $batPath)) {
        $shell = New-Object -ComObject WScript.Shell
        $lnk = $shell.CreateShortcut((Join-Path $desktop "启动Blender渲染节点.lnk"))
        $lnk.TargetPath = $batPath
        $lnk.WorkingDirectory = $Dir
        $lnk.Description = "连接局域网 Blender 渲染农场 ($Url)"
        $lnk.Save()
        Write-Ok "已创建桌面快捷方式：启动Blender渲染节点.lnk"
    }
} catch {
    Write-Warn "跳过创建桌面快捷方式（可随时双击 $Dir\windows\启动渲染节点.bat 启动）"
}

# 6. 自动向同网段主控机注册节点密钥并上线
Write-Step "5/5 自动注册节点并上线接单"
if ([string]::IsNullOrWhiteSpace($Key)) {
    if ([string]::IsNullOrWhiteSpace($NodeName)) {
        $safeHost = ($env:COMPUTERNAME -replace '[^A-Za-z0-9_-]', '-').Trim('-')
        if (-not $safeHost) { $safeHost = "pc" }
        $NodeName = "win-$safeHost-gpu$Device"
        if ($NodeName.Length -gt 48) { $NodeName = $NodeName.Substring(0, 48).TrimEnd('-') }
    }
    try {
        $body = (@{ name = $NodeName } | ConvertTo-Json -Compress)
        $enrolled = Invoke-LanRequest {
            Invoke-RestMethod -Method Post -Uri "$Url/windows/enroll" -ContentType "application/json" -Body $body -TimeoutSec 10 -ErrorAction Stop
        }
        if (-not $enrolled.token) { throw "未返回节点密钥" }
        $Key = $enrolled.token
        Write-Ok "已向主控机自动注册节点：$($enrolled.name)（无需手动复制密钥）"
    } catch {
        Write-Warn "自动注册未启用或失败（$($_.Exception.Message)），切换为手动输入密钥。"
        $Key = Read-Host "请粘贴主控管理端生成的节点密钥（rf_...）"
    }
}

$Key = $Key.Trim()
if ([string]::IsNullOrWhiteSpace($Key)) {
    Write-Host "  [错误] 节点密钥不能为空。" -ForegroundColor Red
    exit 1
}

$workerArgs = @("--url", $Url, "--key", $Key, "--device", $Device)
if ($Blender) { $workerArgs += @("--blender", $blenderExe) }
if ($Label) { $workerArgs += @("--label", $Label) }

if ($NoStart) {
    Write-Ok "安装完成（已指定 -NoStart）。下次双击桌面快捷方式或运行："
    Write-Host "  cd `"$Dir`" && windows\启动渲染节点.bat $($workerArgs -join ' ')" -ForegroundColor White
    exit 0
}

$bat = Join-Path $Dir "windows\启动渲染节点.bat"
Write-Ok "正在启动渲染节点（GPU 索引 $Device），按 Ctrl+C 可随时停止..."
& $bat @workerArgs
