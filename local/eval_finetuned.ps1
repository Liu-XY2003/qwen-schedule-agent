# 微调后本地验收：把租卡训出来的 GGUF 和未微调基线对比
#
# 用法:
#   .\local\eval_finetuned.ps1 -Gguf "D:\...\sched-plan-4b-Q4_K_M.gguf"
#   .\local\eval_finetuned.ps1 -Gguf "..." -Port 18997 -N 100
#
# 它会:
#   1. 起一个独立的 llama-server（--reasoning off，否则 Qwen3 会把 token 全花在思考上）
#   2. 跑留出集评估：零样本 + few-shot 两档
#   3. 跑错误归因
#   4. 和"未微调 4B + few-shot + 规则层"的基线做对比
#   5. 关掉服务
#
# 基线（2026-12 实测）:
#   整条全对 58% · 约束错 0% · 时长错 31% · 漏项 8% · 状态错 5%
param(
    [Parameter(Mandatory = $true)][string]$Gguf,
    [int]$Port = 18997,
    [int]$N = 100,
    [switch]$KeepServer
)

$ErrorActionPreference = 'Stop'
$Root = 'D:\Projects\qwen-local-tool-agent'
$Py = Join-Path $Root '.venv-planner\Scripts\python.exe'
$Llama = Join-Path $Root 'bench\llama\llama-server.exe'

if (-not (Test-Path $Gguf)) { throw "找不到 GGUF: $Gguf" }
if (-not (Test-Path $Py)) { throw "找不到 venv python: $Py" }
if (-not (Test-Path $Llama)) { throw "找不到 llama-server: $Llama" }

Write-Host "=== 1. 准备留出测试集 ===" -ForegroundColor Cyan
$Data = Join-Path $env:TEMP 'plandata'
$TestJsonl = Join-Path $Data 'test.jsonl'
if (-not (Test-Path $TestJsonl)) {
    # 生成器是纯标准库，用 venv 里的 python 就够（不写死本机用户名路径）
    & $Py (Join-Path $Root 'pod\gen_planning_dataset.py') `
        --train 4000 --test 400 --outdir $Data | Select-Object -First 2
}
Write-Host "  测试集: $TestJsonl"

Write-Host "`n=== 2. 起 llama-server (:$Port) ===" -ForegroundColor Cyan
$old = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($old) {
    Stop-Process -Id ($old | Select-Object -First 1).OwningProcess -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}
$log = Join-Path $env:TEMP "eval_finetuned_$Port.log"
$proc = Start-Process -FilePath $Llama -ArgumentList @(
    '-m', $Gguf, '-ngl', '99', '-c', '8192',
    '--host', '127.0.0.1', '--port', "$Port",
    '--jinja', '-np', '1', '--reasoning', 'off'
) -PassThru -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err"

$ok = $false
for ($i = 0; $i -lt 120; $i++) {
    Start-Sleep -Seconds 1
    try { Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2 | Out-Null; $ok = $true; break } catch {}
}
if (-not $ok) {
    Write-Host "  启动失败，日志:" -ForegroundColor Red
    Get-Content "$log.err" -Tail 10 -ErrorAction SilentlyContinue
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
    throw "llama-server 起不来"
}
Write-Host "  就绪 (pid $($proc.Id))"

try {
    Write-Host "`n=== 3. 留出集评估（微调后通常不再需要 few-shot）===" -ForegroundColor Cyan
    Write-Host "`n---- 零样本 ----"
    & $Py (Join-Path $Root 'bridge\eval_on_dataset.py') `
        --data $TestJsonl --port $Port --n $N --zero-shot --label "微调后" 2>&1 |
        Select-Object -Last 14

    Write-Host "`n---- few-shot×5 ----"
    & $Py (Join-Path $Root 'bridge\eval_on_dataset.py') `
        --data $TestJsonl --port $Port --n $N --fewshot-rich --label "微调后+fewshot" 2>&1 |
        Select-Object -Last 14

    Write-Host "`n=== 4. 错误归因（零样本）===" -ForegroundColor Cyan
    & $Py (Join-Path $Root 'bridge\analyze_errors.py') `
        --data $TestJsonl --port $Port --n $N --zero-shot --label "微调后" 2>&1 |
        Select-String -Pattern '完全正确|错误类别|时长错|漏项|状态判错|约束错|归因|模型能力类|规则解析类|→' |
        ForEach-Object { "  $($_.Line)" }

    Write-Host "`n=== 5. 与基线对比 ===" -ForegroundColor Cyan
    Write-Host @"
  基线（未微调 4B + few-shot + 规则层）:
    整条全对 58%  |  约束错 0%  |  时长错 31%  |  漏项 8%  |  状态错 5%
  目标:
    整条全对 >= 80%（主要是把"时长错"和"漏项"压下去）
"@
}
finally {
    if (-not $KeepServer) {
        Write-Host "`n=== 关闭 llama-server ===" -ForegroundColor Cyan
        Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        if ($c) { Stop-Process -Id ($c | Select-Object -First 1).OwningProcess -Force -ErrorAction SilentlyContinue }
        Write-Host "  已关闭"
    } else {
        Write-Host "`n  保留了服务 (pid $($proc.Id), :$Port)，-KeepServer 指定" -ForegroundColor Yellow
    }
}
