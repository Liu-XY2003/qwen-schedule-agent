# 远程 GPU 训练操作器（优云智算 / CompShare / 任意 SSH 可达的 GPU 机器）
#
# 用法：
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action probe
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action start   -Model 4b
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action status
#   .\local\gpu_remote_train.ps1 -HostName <host> -Port <port> -Action fetch
#
# 四个动作：
#   probe   探测环境（GPU / 显存 / 磁盘 / git / tmux / 网络），不改任何东西
#   start   克隆仓库 + 在 tmux 里启动训练（SSH 断了也不会中断）
#   status  看训练进度
#   fetch   把 GGUF + 训练日志拉回本地 bench\
#
# ★ 要点一：远端脚本走 **stdin**（`bash -s`），不拼命令行。
#   PowerShell -> ssh -> 远端 shell 三层解析，任何引号嵌套都会被打散
#   （实测 `tr -d " "` 传过去变成 `tr -d`，报 "tr: missing operand"）。
#   用单引号 here-string 传整段脚本，远端原样执行，零转义问题。
#
# ★ 要点二：训练跑在 **tmux** 里。训练 40-60 分钟，SSH 随时可能断；
#   直接 ssh 跑的话连接一断就被 SIGHUP 杀掉，白烧钱。
param(
    [Parameter(Mandatory = $true)][string]$HostName,
    [Parameter(Mandatory = $true)][int]$Port,
    [string]$User = 'root',
    [string]$Key = "$env:USERPROFILE\.ssh\compshare_ed25519",
    [ValidateSet('probe', 'start', 'status', 'fetch')][string]$Action = 'probe',
    [ValidateSet('4b', '1.7b')][string]$Model = '4b',
    [string]$RemoteRepo = 'qwen-schedule-agent',
    [string]$RemoteWork = 'plan-train',
    [string]$LocalDir = 'D:\Projects\qwen-local-tool-agent\bench',
    [string]$RepoUrl = 'https://github.com/Liu-XY2003/qwen-schedule-agent.git'
)

# ★ 必须用 Continue 而不是 Stop。
#   PowerShell 5.1 里，原生命令（ssh/git/scp）往 stderr 写任何东西 —— 包括
#   "Cloning into 'xxx'..." 这种正常进度 —— 在 ErrorActionPreference=Stop 下
#   都会被当成终止性错误抛出。所以这里用 Continue，靠显式检查 $LASTEXITCODE 判成败。
$ErrorActionPreference = 'Continue'

$sshArg = @(
    '-p', "$Port",
    '-o', 'BatchMode=yes',
    '-o', 'ConnectTimeout=15',
    '-o', 'ServerAliveInterval=30',
    '-o', 'StrictHostKeyChecking=accept-new'
)
if ($Key) { $sshArg += @('-i', $Key) }
$Target = "$User@$HostName"

function Say($t) { Write-Host "`n=== $t ===" -ForegroundColor Cyan }

# 跑一段远端脚本。
#
# ★ 用 base64 折成单行再 `echo <b64> | base64 -d | bash`。
#   踩过两版：
#     第一版直接拼命令行 -> PowerShell/ssh/远端 shell 三层解析，引号全被打散
#       （`tr -d " "` 变成 `tr -d`，报 "tr: missing operand"）
#     第二版走 stdin (`bash -s`) -> 有竞态，bash 偶尔收到不完整的脚本
#       （"line 6: syntax error: unexpected end of file"）
#   base64 之后只有字母数字和 +/=，单行单参数，两层问题一起消失。
function Invoke-RemoteScript([string]$Script) {
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Script))
    & ssh @sshArg -- $Target "echo $b64 | base64 -d | bash" 2>&1 |
        ForEach-Object { Write-Host "  $_" }
    return $LASTEXITCODE
}

Write-Host "目标: $Target : $Port   动作: $Action   模型: $Model" -ForegroundColor Cyan

switch ($Action) {

    'probe' {
        Say "1. 连通性 + 系统"
        $code = Invoke-RemoteScript @'
set -u
echo "hostname : $(hostname)"
echo "kernel   : $(uname -sr)"
echo "cpu      : $(nproc) cores"
'@
        if ($code -ne 0) { throw "连接失败（ssh exit=$code）。检查 host/端口/私钥。" }

        Say "2. GPU"
        Invoke-RemoteScript @'
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
else
  echo "!! 没有 nvidia-smi —— 这不是 GPU 机器？"
fi
'@ | Out-Null

        Say "3. 显存结论"
        Invoke-RemoteScript @'
V=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d " ")
echo "VRAM_MB=$V"
if [ -z "$V" ]; then
  echo "  无法读取显存"
elif [ "$V" -ge 22000 ]; then
  echo "  -> 24G 级：4B 用 batch 4（满速）"
elif [ "$V" -ge 16000 ]; then
  echo "  -> 16G 级：4B 会自动降到 batch 2"
else
  echo "  -> 不足 16G：建议改训 1.7B"
fi
'@ | Out-Null

        Say "4. 磁盘 / 内存"
        Invoke-RemoteScript @'
df -h / | tail -1
free -g | head -2
'@ | Out-Null

        Say "5. 工具"
        Invoke-RemoteScript @'
for t in git tmux curl unzip python3; do
  printf "  %-8s" "$t"
  if command -v "$t" >/dev/null 2>&1; then echo OK; else echo MISSING; fi
done
'@ | Out-Null

        Say "6. PyTorch / 网络"
        Invoke-RemoteScript @'
python3 -c "import torch;print('  torch', torch.__version__, 'cuda=', torch.cuda.is_available())" 2>/dev/null || echo "  torch 未预装（引导脚本会自己装）"
printf "  network_turbo: "
if [ -f /etc/network_turbo ]; then echo 有; else echo 无; fi
printf "  github 可达  : "
curl -s -o /dev/null -w "%{http_code}\n" --max-time 8 https://github.com 2>/dev/null || echo timeout
'@ | Out-Null

        Write-Host "`n探测完成。环境没问题就可以:" -ForegroundColor Green
        Write-Host "  .\local\gpu_remote_train.ps1 -HostName $HostName -Port $Port -Action start -Model $Model"
    }

    'start' {
        Say "1. 检查工具 + 拉代码"
        $code = Invoke-RemoteScript @"
set -u
cd ~
if command -v tmux >/dev/null 2>&1; then
  echo "tmux OK"
else
  echo "tmux 缺失，尝试安装"
  apt-get update -qq >/dev/null 2>&1
  apt-get install -y -qq tmux >/dev/null 2>&1
  command -v tmux >/dev/null && echo "tmux 已装" || echo "!! tmux 装不上，训练断线即中断"
fi
if [ -d "$RemoteRepo/.git" ]; then
  cd "$RemoteRepo" || exit 1
  git fetch --depth 1 origin main -q && git reset --hard FETCH_HEAD -q && echo "REPO_SYNCED $(git log --oneline -1)"
else
  git clone --depth 1 "$RepoUrl" "$RemoteRepo" && echo "REPO_CLONED"
fi
"@
        if ($code -ne 0) { throw "准备代码失败（ssh exit=$code）" }

        Say "2. 在 tmux 里启动训练"
        $launch = @"
set -u
rm -f ~/$RemoteWork.log
tmux kill-session -t plantrain 2>/dev/null || true
cd ~/$RemoteRepo/pod
tmux new-session -d -s plantrain 'bash gpu_bootstrap_planning.sh --model $Model 2>&1 | tee ~/$RemoteWork.log'
sleep 3
if tmux has-session -t plantrain 2>/dev/null; then
  echo "STARTED"
  echo "日志: ~/$RemoteWork.log"
else
  echo "START_FAILED"
  tail -20 ~/$RemoteWork.log 2>/dev/null || true
fi
"@
        $code = Invoke-RemoteScript $launch
        if ($code -ne 0) { throw "启动失败（ssh exit=$code）" }

        Write-Host "`n训练已在 tmux 里跑起来，SSH 断了也不会中断。" -ForegroundColor Green
        Write-Host "看进度：.\local\gpu_remote_train.ps1 -HostName $HostName -Port $Port -Action status"
    }

    'status' {
        Say "1. 训练是否还在跑"
        Invoke-RemoteScript @"
if tmux has-session -t plantrain 2>/dev/null; then echo "RUNNING"; else echo "ENDED"; fi
"@ | Out-Null

        Say "2. 最近日志（最后 45 行）"
        Invoke-RemoteScript @"
tail -45 ~/$RemoteWork.log 2>/dev/null || echo '(还没有日志，可能刚启动)'
"@ | Out-Null

        Say "3. 产物"
        Invoke-RemoteScript @"
ls -lh ~/$RemoteWork/gguf/*.gguf 2>/dev/null || echo '(还没产出 GGUF)'
"@ | Out-Null
    }

    'fetch' {
        if (-not (Test-Path $LocalDir)) { New-Item -ItemType Directory -Path $LocalDir -Force | Out-Null }

        Say "远端产物"
        Invoke-RemoteScript @"
ls -lh ~/$RemoteWork/gguf/*.gguf 2>/dev/null || echo '(没有 GGUF)'
"@ | Out-Null

        $remoteFiles = (& ssh @sshArg -- $Target "ls ~/$RemoteWork/gguf/ 2>/dev/null") 2>&1
        $scpArg = @('-P', "$Port", '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15',
                    '-o', 'StrictHostKeyChecking=accept-new')
        if ($Key) { $scpArg += @('-i', $Key) }

        foreach ($f in @("sched-plan-$Model-Q4_K_M.gguf",
                         "sched-plan-$Model-Q8_0.gguf",
                         "sched-plan-$Model-f16.gguf")) {
            if (-not ($remoteFiles -match [regex]::Escape($f))) {
                Write-Host "`n--- $f : 远端没有，跳过" -ForegroundColor DarkGray
                continue
            }
            Write-Host "`n--- 下载 $f ---" -ForegroundColor Cyan
            $local = Join-Path $LocalDir $f
            & scp @scpArg "${Target}:~/$RemoteWork/gguf/$f" $local
            if ($LASTEXITCODE -eq 0 -and (Test-Path $local)) {
                $mb = [math]::Round((Get-Item $local).Length / 1MB, 1)
                $sha = (Get-FileHash $local -Algorithm SHA256).Hash.ToLower()
                Write-Host "  OK $local  ($mb MB)" -ForegroundColor Green
                Write-Host "     SHA256 $sha"
            }
        }

        Write-Host "`n--- 训练日志 ---" -ForegroundColor Cyan
        $logLocal = Join-Path $LocalDir "train-plan-$Model.log"
        & scp @scpArg "${Target}:~/$RemoteWork.log" $logLocal 2>$null
        if (Test-Path $logLocal) { Write-Host "  OK $logLocal" -ForegroundColor Green }

        Write-Host "`n下一步（本地验收）:" -ForegroundColor Green
        Write-Host "  powershell -ExecutionPolicy Bypass -File local\eval_finetuned.ps1 -Gguf `"$LocalDir\sched-plan-$Model-Q4_K_M.gguf`""
        Write-Host "`n注意：记得去控制台关机，别让它一直计费。" -ForegroundColor Yellow
    }
}
