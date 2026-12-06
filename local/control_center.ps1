# 日程助手 - 控制中心
#
# 一个入口管全部: 看状态、开/关开机自启、启停服务、打开网页、看日志。
#
# 为什么启停自启要单独提权:
#   计划任务 ScheduleAssistant 只有管理员能改（实测 schtasks /change /disable
#   和 Disable-ScheduledTask 都是 Access is denied，哪怕任务是 RunLevel Limited）。
#   所以只在"开/关自启"这一步弹 UAC 自提权，其余操作都不需要管理员。
#
# 用法:
#   control_center.ps1                    交互菜单（桌面脚本调的就是这个）
#   control_center.ps1 -Action status     只打印状态
#   control_center.ps1 -Action enable     开启开机自启（会提权）
#   control_center.ps1 -Action disable    关闭开机自启（会提权）
#   control_center.ps1 -Action start      立即启动服务
#   control_center.ps1 -Action stop       停止服务
#   control_center.ps1 -Action open       打开网页
#   control_center.ps1 -Action log        打开日志目录

param(
    [ValidateSet('menu', 'status', 'enable', 'disable', 'start', 'stop', 'open', 'log')]
    [string]$Action = 'menu',

    # 只报告"会做什么"，不真的执行。用于自测，也方便排查权限问题。
    [switch]$DryRun
)

$ErrorActionPreference = 'Continue'
$Root      = 'D:\Projects\qwen-local-tool-agent'
$TaskName  = 'ScheduleAssistant'
$AppPort   = 8800
$LlamaPort = 18080
$AppUrl    = "http://127.0.0.1:$AppPort"
$LogFile   = Join-Path $Root 'local\supervisor.log'
$LockFile  = Join-Path $Root 'local\.supervisor.lock'

try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}
$Host.UI.RawUI.WindowTitle = '日程助手 - 控制中心'

# ---------------------------------------------------------------- 工具
function Test-Admin {
    try {
        $id = [Security.Principal.WindowsIdentity]::GetCurrent()
        return ([Security.Principal.WindowsPrincipal]$id).IsInRole(
            [Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch { return $false }
}

function Get-PortPid([int]$Port) {
    $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if ($c) { return $c.OwningProcess }
    return $null
}

function Get-Health {
    try { return Invoke-RestMethod "$AppUrl/api/health" -TimeoutSec 3 } catch { return $null }
}

function Get-SupervisorPid {
    if (-not (Test-Path $LockFile)) { return $null }
    $raw = Get-Content $LockFile -ErrorAction SilentlyContinue | Select-Object -First 1
    $n = 0
    if ([int]::TryParse("$raw", [ref]$n) -and $n -gt 0) {
        if (Get-Process -Id $n -ErrorAction SilentlyContinue) { return $n }
    }
    return $null
}

function Get-TaskInfo {
    try {
        $t = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
        $i = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
        return [pscustomobject]@{
            Exists  = $true
            State   = "$($t.State)"
            Enabled = ($t.State -ne 'Disabled')
            LastRun = $i.LastRunTime
        }
    } catch {
        return [pscustomobject]@{ Exists = $false; State = '-'; Enabled = $false; LastRun = $null }
    }
}

function Get-ModelName {
    try {
        $m = Get-ChildItem (Join-Path $Root 'backup\sched-backup\model\*.gguf') -ErrorAction SilentlyContinue |
             Select-Object -First 1
        if ($m) { return $m.Name }
    } catch {}
    return '(未知)'
}

function Open-Browser { Start-Process $AppUrl }

# ---------------------------------------------------------------- 状态面板
function Show-Status {
    $h     = Get-Health
    $appPid = Get-PortPid $AppPort
    $lmPid  = Get-PortPid $LlamaPort
    $supPid = Get-SupervisorPid
    $ti     = Get-TaskInfo

    Write-Host ''
    Write-Host ('=' * 62) -ForegroundColor DarkGray
    Write-Host '   日程助手  -  控制中心' -ForegroundColor Cyan
    Write-Host ('=' * 62) -ForegroundColor DarkGray
    Write-Host ''

    # --- 服务 ---
    if ($h -and $h.ready) {
        Write-Host '  服务状态    ' -NoNewline
        Write-Host '运行中' -ForegroundColor Green
    } elseif ($appPid) {
        Write-Host '  服务状态    ' -NoNewline
        Write-Host '启动中（端口已监听但未就绪）' -ForegroundColor Yellow
    } else {
        Write-Host '  服务状态    ' -NoNewline
        Write-Host '未运行' -ForegroundColor Red
    }
    Write-Host ('              网页  {0,-28} {1}' -f $AppUrl,
        $(if ($appPid) { "pid $appPid" } else { '-' }))
    Write-Host ('              模型  http://127.0.0.1:{0,-13} {1}' -f $LlamaPort,
        $(if ($lmPid) { "pid $lmPid" } else { '-' }))

    # 守候进程: 没它的话服务挂了不会自动恢复
    if ($supPid) {
        Write-Host ('              守候  pid {0}' -f $supPid)
    } elseif ($appPid -or $lmPid) {
        Write-Host '              守候  未运行' -NoNewline
        Write-Host '  ← 服务是孤儿进程，崩了不会自动恢复' -ForegroundColor Yellow
    } else {
        Write-Host '              守候  未运行'
    }

    Write-Host ''

    # --- 开机自启 ---
    if (-not $ti.Exists) {
        Write-Host '  开机自启    ' -NoNewline
        Write-Host '未配置（计划任务不存在）' -ForegroundColor Yellow
    } elseif ($ti.Enabled) {
        Write-Host '  开机自启    ' -NoNewline
        Write-Host '已开启' -ForegroundColor Green -NoNewline
        Write-Host '  （登录时自动启动，延迟 20 秒）'
    } else {
        Write-Host '  开机自启    ' -NoNewline
        Write-Host '已关闭' -ForegroundColor Yellow
    }
    if ($ti.Exists) {
        Write-Host ('              计划任务  {0}  [{1}]' -f $TaskName, $ti.State)
        if ($ti.LastRun) {
            Write-Host ('              上次运行  {0}' -f $ti.LastRun)
        }
    }

    Write-Host ''
    Write-Host ('  模型文件    {0}' -f (Get-ModelName))
    if ($h -and $h.ready) {
        Write-Host ('  日程条数    {0}' -f $h.events)
        Write-Host ('  上下文长度  {0} tokens' -f $h.n_ctx)
    }
    Write-Host ''
}

# ---------------------------------------------------------------- 动作
function Invoke-Enable {
    if (-not (Test-Admin)) {
        if ($DryRun) {
            Write-Host '  [DryRun] 当前无管理员权限，会通过 UAC 提权后执行：'
            Write-Host '           Enable-ScheduledTask -TaskName ScheduleAssistant'
            return
        }
        Write-Host ''
        Write-Host '  开启开机自启需要管理员权限，正在请求提权（会弹 UAC）...' -ForegroundColor Yellow
        try {
            Start-Process powershell -Verb RunAs -ArgumentList @(
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', $PSCommandPath, '-Action', 'enable'
            ) -Wait
        } catch {
            Write-Host '  提权被取消或失败，未做任何修改。' -ForegroundColor Red
        }
        return
    }
    $ti = Get-TaskInfo
    if (-not $ti.Exists) {
        Write-Host '  计划任务不存在。请先运行 local\install_autostart.ps1 创建。' -ForegroundColor Red
        return
    }
    if ($DryRun) {
        Write-Host '  [DryRun] 将执行：Enable-ScheduledTask -TaskName ScheduleAssistant'
        return
    }
    Enable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
    $after = Get-TaskInfo
    if ($after.Enabled) {
        Write-Host '  ✓ 已开启开机自启' -ForegroundColor Green
    } else {
        Write-Host '  ✗ 开启失败' -ForegroundColor Red
    }
}

function Invoke-Disable {
    if (-not (Test-Admin)) {
        if ($DryRun) {
            Write-Host '  [DryRun] 当前无管理员权限，会通过 UAC 提权后执行：'
            Write-Host '           Disable-ScheduledTask -TaskName ScheduleAssistant'
            return
        }
        Write-Host ''
        Write-Host '  关闭开机自启需要管理员权限，正在请求提权（会弹 UAC）...' -ForegroundColor Yellow
        try {
            Start-Process powershell -Verb RunAs -ArgumentList @(
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', $PSCommandPath, '-Action', 'disable'
            ) -Wait
        } catch {
            Write-Host '  提权被取消或失败，未做任何修改。' -ForegroundColor Red
        }
        return
    }
    if ($DryRun) {
        Write-Host '  [DryRun] 将执行：Disable-ScheduledTask -TaskName ScheduleAssistant'
        return
    }
    Disable-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | Out-Null
    $after = Get-TaskInfo
    if (-not $after.Enabled) {
        Write-Host '  ✓ 已关闭开机自启（下次登录不会再自动启动）' -ForegroundColor Green
    } else {
        Write-Host '  ✗ 关闭失败' -ForegroundColor Red
    }
}

function Invoke-Start {
    $h = Get-Health
    $supPid = Get-SupervisorPid

    if ($h -and $h.ready) {
        if ($supPid) {
            Write-Host "  服务已经在运行了（守候进程 pid $supPid 也在）。" -ForegroundColor Green
            return
        }
        # 服务在跑但没有守候进程 = 孤儿进程，崩了不会自动恢复。
        # 补一个守候进程上去：它启动时会检查端口，已在跑的不重复拉。
        Write-Host '  服务在运行，但守候进程缺失（崩溃后不会自动恢复）。' -ForegroundColor Yellow
        Write-Host '  正在补上守候进程...'
        Start-Process powershell -WindowStyle Hidden -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass',
            '-File', (Join-Path $Root 'local\supervise.ps1')
        ) | Out-Null
        # 守候进程启动要跑 Resolve-Python + 写日志, 实测约 6 秒才写锁,
        # 固定 sleep 3 秒会误判成"没起来"。改成轮询。
        $newSup = $null
        for ($i = 0; $i -lt 15; $i++) {
            Start-Sleep -Seconds 1
            $newSup = Get-SupervisorPid
            if ($newSup) { break }
        }
        if ($newSup) {
            Write-Host "  ✓ 守候进程已就位 (pid $newSup)" -ForegroundColor Green
        } else {
            Write-Host '  ？守候进程未确认启动，请查看日志。' -ForegroundColor Yellow
        }
        return
    }

    Write-Host '  正在启动...'
    if ($supPid) {
        Write-Host "  守候进程已在运行 (pid $supPid)，等它把服务拉起来即可。"
    } else {
        # 优先走计划任务（不需要管理员也能 run），失败则直接起守候进程
        schtasks /run /tn $TaskName 2>$null | Out-Null
        Start-Sleep -Seconds 2
        if (-not (Get-SupervisorPid)) {
            Start-Process powershell -WindowStyle Hidden -ArgumentList @(
                '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', (Join-Path $Root 'local\supervise.ps1')
            ) | Out-Null
        }
    }
    Write-Host '  等待模型加载...' -NoNewline
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Seconds 2
        $h = Get-Health
        if ($h -and $h.ready) {
            Write-Host ''
            Write-Host ('  ✓ 服务已就绪（{0} 秒）' -f (($i + 1) * 2)) -ForegroundColor Green
            return
        }
        Write-Host '.' -NoNewline
    }
    Write-Host ''
    Write-Host '  ✗ 超时未就绪，请查看日志。' -ForegroundColor Red
}

function Invoke-Stop {
    $script = Join-Path $Root 'local\stop_local.ps1'
    if (Test-Path $script) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $script
    } else {
        Write-Host '  找不到 stop_local.ps1' -ForegroundColor Red
    }
}

function Invoke-ShowLog {
    if (Test-Path $LogFile) {
        Start-Process notepad.exe -ArgumentList $LogFile
    } else {
        Write-Host "  日志文件不存在: $LogFile" -ForegroundColor Yellow
    }
}

# ---------------------------------------------------------------- 菜单
function Show-Menu {
    Show-Status
    Write-Host ('-' * 62) -ForegroundColor DarkGray
    $ti = Get-TaskInfo
    if ($ti.Enabled) {
        Write-Host '  [1] 关闭开机自启' -ForegroundColor Yellow
    } else {
        Write-Host '  [1] 开启开机自启' -ForegroundColor Green
    }
    Write-Host '  [2] 立即启动服务'
    Write-Host '  [3] 停止服务'
    Write-Host '  [4] 打开网页界面'
    Write-Host '  [5] 查看运行日志'
    Write-Host '  [6] 刷新状态'
    Write-Host '  [0] 退出'
    Write-Host ('-' * 62) -ForegroundColor DarkGray
    Write-Host '  请选择: ' -NoNewline
}

function Start-Menu {
    while ($true) {
        Clear-Host
        Show-Menu
        $key = Read-Host
        switch ($key.Trim()) {
            '1' {
                $ti = Get-TaskInfo
                if ($ti.Enabled) { Invoke-Disable } else { Invoke-Enable }
                Write-Host ''
                Write-Host '  按回车继续...' -NoNewline
                Read-Host | Out-Null
            }
            '2' { Invoke-Start;      Write-Host ''; Write-Host '  按回车继续...' -NoNewline; Read-Host | Out-Null }
            '3' { Invoke-Stop;       Write-Host ''; Write-Host '  按回车继续...' -NoNewline; Read-Host | Out-Null }
            '4' { Open-Browser }
            '5' { Invoke-ShowLog }
            '6' { }
            '0' { return }
            ''  { }
            default {
                Write-Host '  无效选项。' -ForegroundColor Yellow
                Start-Sleep -Milliseconds 700
            }
        }
    }
}

# ---------------------------------------------------------------- 入口
switch ($Action) {
    'status'  { Show-Status }
    'enable'  { Invoke-Enable;  if ((Test-Admin)) { Write-Host ''; Write-Host '  窗口将在 3 秒后关闭...'; Start-Sleep -Seconds 3 } }
    'disable' { Invoke-Disable; if ((Test-Admin)) { Write-Host ''; Write-Host '  窗口将在 3 秒后关闭...'; Start-Sleep -Seconds 3 } }
    'start'   { Invoke-Start;   Start-Sleep -Seconds 2 }
    'stop'    { Invoke-Stop;    Start-Sleep -Seconds 2 }
    'open'    { Open-Browser }
    'log'     { Invoke-ShowLog }
    default   { Start-Menu }
}
