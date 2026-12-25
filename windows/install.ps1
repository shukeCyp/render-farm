<#
.SYNOPSIS
    Blender 渲染农场 · Windows 原生 NVIDIA 节点全自动一键安装与上线脚本
.DESCRIPTION
    从局域网主控机自动下载节点代码、检测 NVIDIA 显卡与 Blender 4.2+、
    按需安装 uv（或复用本机 Python）、向同网段主控机自动注册节点密钥、
    创建桌面快捷方式并立即上线接单；任何步骤失败都会自动上报到主控网页。
    同时兼容 PowerShell 5.1/7 的 irm | iex 与本地 -File 执行。
#>

$ErrorActionPreference = "Stop"
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$Url = "{{BASE}}"
if ($env:FARM_URL) { $Url = $env:FARM_URL }
if ($Url -like "*{{*" -or [string]::IsNullOrWhiteSpace($Url)) { $Url = "" }
$Key = $env:FARM_KEY
$NodeName = $env:FARM_NODE_NAME
$Device = if ($env:FARM_DEVICE) { $env:FARM_DEVICE } else { "0" }
$Blender = $env:FARM_BLENDER
$Label = $env:FARM_LABEL
$Dir = if ($env:FARM_DIR) { $env:FARM_DIR } else { Join-Path $HOME "render-node" }
$NoStart = ($env:FARM_NO_START -eq "1" -or $env:FARM_NO_START -eq "true")

$script:CurrentStep = "初始化"
$script:DetectedGpu = ""
$script:DetectedBlender = ""
$script:BaseUrl = ""
$script:ReportedFailure = $false

function Write-Step([string]$Msg) {
    $script:CurrentStep = $Msg
    Write-Host "`n==> $Msg" -ForegroundColor Cyan
}

function Write-Ok([string]$Msg) {
    Write-Host "  [OK] $Msg" -ForegroundColor Green
}

function Write-Warn([string]$Msg) {
    Write-Host "  [!]  $Msg" -ForegroundColor Yellow
}

function Invoke-LanRequest([scriptblock]$Action) {
    $oldProxy = [System.Net.WebRequest]::DefaultWebProxy
    try {
        [System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy
        & $Action
    } finally {
        [System.Net.WebRequest]::DefaultWebProxy = $oldProxy
    }
}

function Send-SetupReport([string]$Status, [string]$Message, [string]$Detail = "") {
    if (-not $script:BaseUrl) { return }
    try {
        $payload = @{
            hostname = $env:COMPUTERNAME
            step     = $script:CurrentStep
            status   = $Status
            message  = $Message
            detail   = $Detail
            device   = $Device
            blender  = $script:DetectedBlender
            gpu      = $script:DetectedGpu
            source   = "script"
        } | ConvertTo-Json -Compress
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($payload)
        Invoke-LanRequest {
            Invoke-RestMethod -Method Post -Uri "$($script:BaseUrl)/windows/report" `
                -ContentType "application/json; charset=utf-8" -Body $bytes -TimeoutSec 6 | Out-Null
        }
        if ($Status -eq "failed") {
            Write-Host "  [已反馈] 失败原因已自动上报至主控网页：$($script:BaseUrl)/windows" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "  [提示] 未能自动上报至主控机，可打开 $($script:BaseUrl)/windows 手动粘贴下方报错。" -ForegroundColor Gray
    }
}

function Fail-Step([string]$Message, [string]$Detail = "") {
    Write-Host "  [错误] $Message" -ForegroundColor Red
    if ($Detail) {
        Write-Host $Detail -ForegroundColor DarkGray
    }
    Send-SetupReport -Status "failed" -Message $Message -Detail $Detail
    $script:ReportedFailure = $true
    throw $Message
}

function Find-BlenderPath([string]$Explicit) {
    if ($Explicit -and (Test-Path -LiteralPath $Explicit -PathType Leaf)) {
        return (Resolve-Path -LiteralPath $Explicit).Path
    }
    $cmd = Get-Command blender -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) { return $cmd.Source }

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

function Find-RealPython {
    # Skip Microsoft Store WindowsApps stubs and verify the interpreter actually runs Python 3.10+.
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        foreach ($candidate in @("py", "python")) {
            $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
            if (-not $cmd -or -not $cmd.Source) { continue }
            if ($cmd.Source -like "*\WindowsApps\*") { continue }
            $verArgs = if ($candidate -eq "py") { @("-3", "-c", "import sys; print(sys.version_info >= (3, 10))") } else { @("-c", "import sys; print(sys.version_info >= (3, 10))") }
            $out = & $cmd.Source @verArgs 2>$null
            if ($LASTEXITCODE -eq 0 -and ($out -join "").Trim() -eq "True") {
                return @{ Name = $candidate; Path = $cmd.Source }
            }
        }
    } finally {
        $ErrorActionPreference = $oldPref
    }
    return $null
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

try {
    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "  Blender 渲染农场 · Windows NVIDIA 节点全自动上线" -ForegroundColor Cyan
    Write-Host "==================================================" -ForegroundColor Cyan

    # 1. 解析主控机地址
    if ([string]::IsNullOrWhiteSpace($Url)) {
        $Url = Read-Host "请输入主控机地址（例如 http://192.168.10.132:8765）"
    }
    $Url = $Url.Trim().TrimEnd("/")
    if ($Url -notmatch "^https?://") {
        $Url = "http://$Url"
    }
    $script:BaseUrl = $Url
    Write-Ok "主控机地址: $Url"

    # 2. 检查主控机连通性
    Write-Step "1/5 检查局域网主控机连接"
    try {
        $health = Invoke-LanRequest { Invoke-RestMethod -Uri "$Url/healthz" -TimeoutSec 8 -ErrorAction Stop }
        if (-not $health.ok) { throw "主控机返回异常状态" }
        Write-Ok "已连通主控机 ($Url)"
    } catch {
        Fail-Step "无法连接到主控机 $Url/healthz：$($_.Exception.Message)" (
            "请确认：1) 主控机已点击「启动内网接口」；2) 两台电脑在同一局域网；3) 主控机防火墙已放行端口。"
        )
    }

    # 3. 检查 NVIDIA 显卡与 Blender
    Write-Step "2/5 检查本机 NVIDIA 显卡与 Blender"
    $smiExe = ""
    $smiCmd = Get-Command nvidia-smi -ErrorAction SilentlyContinue
    if ($smiCmd -and $smiCmd.Source) {
        $smiExe = $smiCmd.Source
    } else {
        foreach ($p in @("$env:SystemRoot\System32\nvidia-smi.exe", "$env:ProgramFiles\NVIDIA Corporation\NVSMI\nvidia-smi.exe")) {
            if (Test-Path -LiteralPath $p -PathType Leaf) { $smiExe = $p; break }
        }
    }
    if (-not $smiExe) {
        Fail-Step "未找到 nvidia-smi，请先安装或更新 NVIDIA 显卡驱动。"
    }
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $gpuList = @(& $smiExe --query-gpu=index,name --format=csv,noheader 2>$null | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    } finally {
        $ErrorActionPreference = $oldPref
    }
    if ($gpuList.Count -eq 0) {
        Fail-Step "nvidia-smi 未检测到可用 NVIDIA GPU。"
    }
    $script:DetectedGpu = ($gpuList -join "; ")
    foreach ($line in $gpuList) {
        Write-Ok "检测到 GPU: $line"
    }

    $blenderExe = Find-BlenderPath $Blender
    if (-not $blenderExe) {
        Write-Warn "未检测到 Blender。请先安装 Blender 4.2+（建议 5.2.x）：https://www.blender.org/download/"
        $manualBlender = Read-Host "若已安装在自定义目录，请输入 blender.exe 完整路径（留空退出）"
        if (-not $manualBlender -or -not (Test-Path -LiteralPath $manualBlender -PathType Leaf)) {
            Fail-Step "未找到 Blender 4.2+ 可执行文件，请先安装 Blender。"
        }
        $blenderExe = (Resolve-Path -LiteralPath $manualBlender).Path
    }
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $blenderVer = (& $blenderExe --version 2>$null | Select-Object -First 1)
    } finally {
        $ErrorActionPreference = $oldPref
    }
    $script:DetectedBlender = "$blenderVer ($blenderExe)"
    Write-Ok "Blender: $($script:DetectedBlender)"
    if ($blenderVer -match "Blender\s+(\d+)\.(\d+)") {
        $major = [int]$Matches[1]
        $minor = [int]$Matches[2]
        if ($major -lt 4 -or ($major -eq 4 -and $minor -lt 2)) {
            Fail-Step "当前 Blender 版本过低（$blenderVer），节点需要 Blender 4.2 及以上（推荐 5.2.x）。"
        }
    }

    # 4. 下载并解压节点程序
    Write-Step "3/5 从主控机下载渲染节点程序到 $Dir"
    New-Item -ItemType Directory -Path $Dir -Force | Out-Null
    $zipPath = Join-Path $env:TEMP ("render-farm-node-" + [Guid]::NewGuid().ToString("N") + ".zip")
    try {
        Invoke-LanRequest {
            $wc = New-Object System.Net.WebClient
            $wc.Proxy = New-Object System.Net.WebProxy
            $wc.DownloadFile("$Url/windows/bundle.zip", $zipPath)
        }
        Expand-Archive -Path $zipPath -DestinationPath $Dir -Force
        Write-Ok "节点文件已解压至 $Dir"
    } finally {
        Remove-Item -LiteralPath $zipPath -Force -ErrorAction SilentlyContinue
    }

    # 5. 检查 uv / Python 运行环境
    Write-Step "4/5 检查 Python / uv 运行环境"
    Refresh-UserPath
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    $pyInfo = if (-not $uvCmd) { Find-RealPython } else { $null }
    if ($uvCmd -and $uvCmd.Source) {
        Write-Ok "已检测到 uv: $($uvCmd.Source)"
    } elseif ($pyInfo) {
        Write-Ok "已检测到 Python: $($pyInfo.Path)（首次启动会自动安装轻量依赖 httpx）"
    } else {
        Write-Warn "未检测到 uv 或可用的 Python 3.10+，正在自动安装 uv（轻量免配置）..."
        try {
            Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
            Refresh-UserPath
            $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
            if (-not $uvCmd -or -not $uvCmd.Source) {
                throw "安装后未在 PATH 中找到 uv"
            }
            Write-Ok "uv 安装完成: $($uvCmd.Source)"
        } catch {
            Fail-Step "自动安装 uv 失败：$($_.Exception.Message)" (
                "请手动安装 Python 3.10+ (https://www.python.org/downloads/) 或 uv (https://docs.astral.sh/uv/) 后重试。"
            )
        }
    }

    # 创建桌面快捷方式（可选）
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
                Invoke-RestMethod -Method Post -Uri "$Url/windows/enroll" `
                    -ContentType "application/json; charset=utf-8" `
                    -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 10 -ErrorAction Stop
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
        Fail-Step "节点密钥不能为空。"
    }

    $workerArgs = @("--url", $Url, "--key", $Key, "--device", $Device)
    if ($Blender) { $workerArgs += @("--blender", $blenderExe) }
    if ($Label) { $workerArgs += @("--label", $Label) }

    if ($NoStart) {
        Write-Ok "安装完成（已指定 FARM_NO_START）。"
        return
    }

    $script:CurrentStep = "启动渲染节点进程"
    Write-Ok "正在启动渲染节点（GPU 索引 $Device），按 Ctrl+C 可随时停止..."
    Push-Location $Dir
    $oldPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $env:PYTHONUTF8 = "1"
        if ($uvCmd -and $uvCmd.Source) {
            & $uvCmd.Source run --no-project --with httpx python windows\run_worker.py @workerArgs
        } elseif ($pyInfo -and $pyInfo.Name -eq "py") {
            & $pyInfo.Path -3 windows\run_worker.py @workerArgs
        } elseif ($pyInfo) {
            & $pyInfo.Path windows\run_worker.py @workerArgs
        } else {
            & python windows\run_worker.py @workerArgs
        }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $oldPref
        Pop-Location
    }
    if ($code -and $code -ne 0) {
        Fail-Step "渲染节点进程异常退出（退出码 $code）。请检查上方 Blender / CUDA 预检日志。" (
            "PowerShell: $($PSVersionTable.PSVersion) | Dir: $Dir | Device: $Device"
        )
    }
} catch {
    if (-not $script:ReportedFailure) {
        $errMsg = $_.Exception.Message
        $errDetail = ($_ | Out-String)
        Write-Host "  [错误] $errMsg" -ForegroundColor Red
        Send-SetupReport -Status "failed" -Message $errMsg -Detail $errDetail
    }
    if ($env:FARM_SETUP_BAT -eq "1") {
        exit 1
    }
}
