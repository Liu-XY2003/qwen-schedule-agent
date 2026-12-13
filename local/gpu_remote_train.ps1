# 远程 GPU 训练操作器（优云智算 / CompShare / 任意 SSH 可达的 GPU 机器）
#
# 用法（在租好机器、拿到 host 和端口之后）：
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action probe
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action start -Model 4b
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action status
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action fetch
#
# 四个动作：
#   probe   探测环境（GPU / 显存 / 磁盘 / git / tmux / 网络），不改任何东西
#   start   克隆仓库 + 在 tmux 里启动训练（SSH 断了也不会中断）
#   status  看训练进度（tail 日志 + 看 tmux 是否还活着）
#   fetch   把产出的 GGUF 拉回本地 bench\
#
# ★ 为什么用 tmux：训练要 40-60 分钟，SSH 连接随时可能断。
#   直接 ssh 跑的话，连接一断训练就被 SIGHUP 杀掉，白烧钱。
param(
    [Parameter(Mandatory = $true)][string]$HostName,
    [Parameter(Mandatory = $true)][int]$Port,
    [string]$User = 'root',
    [string]$Key = '',
    [ValidateSet('probe', 'start', 'status', 'fetch')][string]$Action = 'probe',
    [ValidateSet('4b', '1.7b')][string]$Model = '4b',
    [string]$RemoteRepo = '~/qwen-schedule-agent',
    [string]$RemoteWork = '~/plan-train',
    [string]$LocalDir = 'D:\Projects\qwen-local-tool-agent\bench',
    [string]$RepoUrl = 'https://github.com/Liu-XY2003/qwen-schedule-agent.git'
)

$ErrorActionPreference = 'Stop'

# ---- 组装 ssh / scp 的公共参数 ----
$sshBase = @(
    '-p', "$Port",
    '-o', 'BatchMode=yes',
    '-o', 'ConnectTimeout=15',
    '-o', 'ServerAliveInterval=30',
    '-o', 'StrictHostKeyChecking=accept-new'
)
if ($Key) { $sshBase += @('-i', $Key) }

function Invoke-Ssh([string]$Command) {
    # 用 -- 分隔，避免远端命令被当成 ssh 自己的参数
    & ssh @sshBase "$User@$HostName" -- $Command
    return $LASTEXITCODE
}

function Assert-SshOk([string]$What, [int]$Code) {
    if ($Code -ne 0) { throw "$What 失败（ssh exit=$Code）。先确认 host/端口/密钥对不对。" }
}

Write-Host "目标: $User@${HostName}:$Port   动作: $Action" -ForegroundColor Cyan
Write-Host ""

switch ($Action) {

    # ---------------------------------------------------------------- 探测
    'probe' {
        Write-Host "=== 1. 连通性 ===" -ForegroundColor Cyan
        $c = Invoke-Ssh "echo CONNECTED; hostname; uname -sr"
        Assert-SshOk "连接" $c

        Write-Host "`n=== 2. GPU ===" -ForegroundColor Cyan
        $c = Invoke-Ssh "nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader || echo NO_GPU"
        if ($c -ne 0) { Write-Host "  !! nvidia-smi 不可用 —— 这不是 GPU 机器，或驱动没装" -ForegroundColor Red }

        Write-Host "`n=== 3. 显存够不够 ===" -ForegroundColor Cyan
        Invoke-Ssh 'VRAM=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d " "); echo "显存: ${VRAM} MB"; if [ -n "$VRAM" ] && [ "$VRAM" -ge 22000 ]; then echo "  -> 24G 级，4B 可以用 batch 4"; elif [ -n "$VRAM" ] && [ "$VRAM" -ge 16000 ]; then echo "  -> 16G 级，4B 会自动降到 batch 2"; else echo "  -> 不足 16G，建议 --Model 1.7b"; fi' | Out-Null

        Write-Host "`n=== 4. 磁盘 / 内存 / CPU ===" -ForegroundColor Cyan
        Invoke-Ssh 'df -h / | tail -1; free -g | head -2; nproc' | Out-Null

        Write-Host "`n=== 5. 工具与网络 ===" -ForegroundColor Cyan
        Invoke-Ssh 'for t in git tmux curl unzip; do printf "  %-6s " $t; command -v $t >/dev/null && echo OK || echo MISSING; done; echo -n "  PyTorch(CUDA): "; python3 -c "import torch;print(torch.__version__, torch.cuda.is_available())" 2>/dev/null || echo "未预装（脚本会自己装）"; echo -n "  network_turbo: "; [ -f /etc/network_turbo ] && echo 有 || echo 无' | Out-Null

        Write-Host "`n探测完成。下一步:" -ForegroundColor Green
        Write-Host "  .\local\gpu_remote_train.ps1 -HostName $HostName -Port $Port -Action start -Model $Model"
    }

    # ---------------------------------------------------------------- 启动
    'start' {
        Write-Host "=== 1. 准备代码 ===" -ForegroundColor Cyan
        $c = Invoke-Ssh "if [ -d $RemoteRepo/.git ]; then cd $RemoteRepo && git pull -q && echo REPO_UPDATED; else git clone --depth 1 $RepoUrl $RemoteRepo && echo REPO_CLONED; fi"
        Assert-SshOk "克隆/更新仓库" $c

        Write-Host "`n=== 2. 装 tmux（没有就装）===" -ForegroundColor Cyan
        Invoke-Ssh 'command -v tmux >/dev/null || (apt-get update -qq && apt-get install -y -qq tmux) >/dev/null 2>&1; command -v tmux >/dev/null && echo TMUX_OK || echo TMUX_MISSING' | Out-Null

        Write-Host "`n=== 3. 在 tmux 里启动训练（SSH 断了也不中断）===" -ForegroundColor Cyan
        # 先杀掉同名旧会话，避免重复跑
        Invoke-Ssh 'tmux kill-session -t plantrain 2>/dev/null; true' | Out-Null
        $cmd = "cd $RemoteRepo/pod && tmux new-session -d -s plantrain 'bash gpu_bootstrap_planning.sh --model $Model 2>&1 | tee $RemoteWork.log' && sleep 2 && tmux has-session -t plantrain && echo STARTED"
        $c = Invoke-Ssh $cmd
        Assert-SshOk "启动训练" $c

        Write-Host "`n已启动。日志: $RemoteWork.log（tmux 会话 plantrain）" -ForegroundColor Green
        Write-Host "查看进度: .\local\gpu_remote_train.ps1 -HostName $HostName -Port $Port -Action status"
        Write-Host "预计 4B 约 60-90 分钟。"
    }

    # ---------------------------------------------------------------- 进度
    'status' {
        Write-Host "=== tmux 会话是否还活着 ===" -ForegroundColor Cyan
        Invoke-Ssh 'tmux has-session -t plantrain 2>/dev/null && echo "RUNNING" || echo "ENDED"' | Out-Null

        Write-Host "`n=== 最近日志（最后 40 行）===" -ForegroundColor Cyan
        Invoke-Ssh "tail -40 $RemoteWork.log 2>/dev/null || echo '(还没有日志，可能刚启动)'" | Out-Null

        Write-Host "`n=== 产物 ===" -ForegroundColor Cyan
        Invoke-Ssh "ls -lh $RemoteWork/gguf/*.gguf 2>/dev/null || echo '(还没产出 GGUF)'" | Out-Null
    }

    # ---------------------------------------------------------------- 下载
    'fetch' {
        if (-not (Test-Path $LocalDir)) { New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null }
        Write-Host "=== 远端产物 ===" -ForegroundColor Cyan
        Invoke-Ssh "ls -lh $RemoteWork/gguf/*.gguf 2>/dev/null || echo '(没有 GGUF)'" | Out-Null

        $scpBase = @('-P', "$Port", '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15')
        if ($Key) { $scpBase += @('-i', $Key) }

        foreach ($f in @("sched-plan-$Model-Q4_K_M.gguf", "sched-plan-$Model-Q8_0.gguf")) {
            Write-Host "`n--- $f ---" -ForegroundColor Cyan
            $remote = "${User}@${HostName}:$RemoteWork/gguf/$f"
            $local = Join-Path $LocalDir $f
            & scp @scpBase $remote $local
            if ($LASTEXITCODE -eq 0 -and (Test-Path $local)) {
                $mb = [math]::Round((Get-Item $local).Length / 1MB, 1)
                $sha = (Get-FileHash $local -Algorithm SHA256).Hash.ToLower()
                Write-Host "  ✓ 已下载 $local  ($mb MB)" -ForegroundColor Green
                Write-Host "    SHA256 $sha"
            } else {
                Write-Host "  跳过（远端可能没有这个文件）" -ForegroundColor Yellow
            }
        }

        # 训练日志也一起拉，排查用
        $logRemote = "${User}@${HostName}:$RemoteWork.log"
        $logLocal = Join-Path $LocalDir "train-plan-$Model.log"
        & scp @scpBase $logRemote $logLocal 2>$null
        if (Test-Path $logLocal) { Write-Host "  ✓ 训练日志: $logLocal" -ForegroundColor Green }

        Write-Host "`n下一步（本地验收）:" -ForegroundColor Green
        Write-Host "  powershell -ExecutionPolicy Bypass -File local\eval_finetuned.ps1 -Gguf `"$LocalDir\sched-plan-$Model-Q4_K_M.gguf`""
        Write-Host "`n⚠ 记得去控制台关机，别让它一直计费。" -ForegroundColor Yellow
    }
}
