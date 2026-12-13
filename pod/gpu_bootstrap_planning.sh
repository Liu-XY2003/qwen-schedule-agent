#!/usr/bin/env bash
# 二阶段「规划抽取」微调 —— 在租来的 GPU 机器上一条命令跑完
#
# 目标：从一台刚开的 优云智算/AutoDL 机器，一路做到产出可下载的 GGUF。
#
#   bash gpu_bootstrap_planning.sh              # 默认训 Qwen3-4B
#   bash gpu_bootstrap_planning.sh --model 1.7b # 训 1.7B（显存小的时候用）
#   bash gpu_bootstrap_planning.sh --skip-train # 只准备环境和数据，不训练
#
# 它会自己做的事：
#   1. 看显存，**按显存自动选 batch**（16G 和 24G 用不同参数，避免 OOM）
#   2. 尝试开学术加速（AutoDL/优云 的 /etc/network_turbo）
#   3. 建独立 venv、装依赖（走清华镜像）
#   4. 从 ModelScope 下基座（国内快）
#   5. 生成 4000 条数据集并**校验标签**（不通过直接中止）
#   6. LoRA 微调
#   7. 转 GGUF + 量化，打印 SHA256，告诉你要下载哪几个文件
#
# 预计耗时：4B 约 60–90 分钟（含下载）；1.7B 约 40–60 分钟。
set -u

# ---------------------------------------------------------------- 参数
MODEL_TAG="4b"
SKIP_TRAIN=0
for arg in "$@"; do
  case "$arg" in
    --model) shift; MODEL_TAG="${1:-4b}" ;;
    --model=*) MODEL_TAG="${arg#*=}" ;;
    --skip-train) SKIP_TRAIN=1 ;;
    --help|-h)
      # 打印文件头部的注释块（到 `set -u` 之前为止），去掉开头的 "# "
      awk 'NR>1 && /^set -u/{exit} NR>1{sub(/^# ?/,""); print}' "$0"
      exit 0 ;;
  esac
done

case "$MODEL_TAG" in
  1.7b|1_7b|17b) MODEL_TAG="1.7b"; MS_MODEL="Qwen/Qwen3-1.7B"; BASE_NAME="Qwen3-1.7B" ;;
  4b|4B)         MODEL_TAG="4b";   MS_MODEL="Qwen/Qwen3-4B";   BASE_NAME="Qwen3-4B" ;;
  *) echo "未知模型 $MODEL_TAG，可选 4b / 1.7b"; exit 1 ;;
esac

WORK="$HOME/plan-train"
cd "$(dirname "$0")" || exit 1
POD_DIR="$(pwd)"
VENV="$WORK/venv"
PY="$VENV/bin/python"
LOG_DIR="$WORK/logs"
mkdir -p "$WORK" "$LOG_DIR"

say() { echo; echo "=============================================================="; echo "  $*"; echo "=============================================================="; }
die() { echo; echo "!! $*" >&2; exit 1; }

say "0. 环境检查"
echo "工作目录 : $WORK"
echo "脚本目录 : $POD_DIR"
echo "目标模型 : $BASE_NAME ($MS_MODEL)"
command -v nvidia-smi >/dev/null || die "没有 nvidia-smi，这不是 GPU 机器？"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
VRAM_MB=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -1 | tr -d ' ')
echo "显存     : ${VRAM_MB} MB"
echo "CPU 核数 : $(nproc)"

# ---- 按显存选 batch（OOM 是这里最常见的翻车方式）----
if [ "$MODEL_TAG" = "4b" ]; then
  if [ "$VRAM_MB" -ge 22000 ]; then
    BATCH=4; ACCUM=4
  elif [ "$VRAM_MB" -ge 16000 ]; then
    BATCH=2; ACCUM=8
    echo "  显存偏小，4B 用 batch=2/accum=8（会比 24G 慢一些）"
  else
    die "4B 至少需要约 16GB 显存（当前 ${VRAM_MB}MB）。请改用: --model 1.7b"
  fi
else
  if [ "$VRAM_MB" -ge 14000 ]; then BATCH=8; ACCUM=2
  elif [ "$VRAM_MB" -ge 9000 ]; then BATCH=4; ACCUM=4
  else BATCH=2; ACCUM=8
  fi
fi
echo "训练超参 : batch=$BATCH accum=$ACCUM max_len=640（等效 batch $((BATCH*ACCUM))）"

say "1. 网络 / 学术加速"
if [ -f /etc/network_turbo ]; then
  # shellcheck disable=SC1091
  source /etc/network_turbo && echo "  已开启 /etc/network_turbo" || echo "  开启失败，继续（国内源也能跑）"
else
  echo "  没有 /etc/network_turbo（非 AutoDL 系或已自带网络），跳过"
fi
PIP_MIRROR="-i https://pypi.tuna.tsinghua.edu.cn/simple"

say "2. Python 环境"
# ★ 关键: 干净的 venv 里 `pip install torch` 装的是 **CPU 版**（默认 PyPI 源），
#   训练会慢到不可用，白白浪费租卡时间。
#   租来的镜像（AutoDL / 优云）通常**已预装 CUDA 版 torch**，所以优先复用它：
#   用 --system-site-packages 建 venv，直接继承系统里的 torch。
SYS_PY=$(command -v python3 || command -v python)
HAVE_CUDA_TORCH=$("$SYS_PY" -c "import torch,sys;sys.exit(0 if torch.cuda.is_available() else 1)" 2>/dev/null && echo 1 || echo 0)
echo "  系统 python : $SYS_PY"
echo "  预装 CUDA torch: $([ "$HAVE_CUDA_TORCH" = "1" ] && echo 是（会复用） || echo 否（需要自己装）)"

# venv 已存在但 torch 不可用时，重建
if [ -x "$PY" ] && [ "$HAVE_CUDA_TORCH" = "1" ]; then
  if ! "$PY" -c "import torch,sys;sys.exit(0 if torch.cuda.is_available() else 1)" 2>/dev/null; then
    echo "  现有 venv 里 torch 看不到 CUDA，重建（继承系统包）"
    rm -rf "$VENV"
  fi
fi

if [ ! -x "$PY" ]; then
  make_venv() {
    if [ "$HAVE_CUDA_TORCH" = "1" ]; then
      "$SYS_PY" -m venv --system-site-packages "$VENV"
    else
      "$SYS_PY" -m venv "$VENV"
    fi
  }
  if ! make_venv; then
    # 很多精简镜像没装 ensurepip（报 "ensurepip is not available"）。
    # 补上 python3-venv 再建一次。
    echo "  建 venv 失败（多半缺 ensurepip），尝试安装 python3-venv"
    rm -rf "$VENV"
    apt-get update -qq >/dev/null 2>&1 || true
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv >/dev/null 2>&1 || true
    # 有些镜像要装带版本号的包名
    if ! make_venv; then
      PYVER=$(python3 -c 'import sys;print(f"{sys.version_info.major}.{sys.version_info.minor}")')
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "python${PYVER}-venv" >/dev/null 2>&1 || true
      rm -rf "$VENV"
      make_venv || die "建 venv 失败。手动执行: apt install python3-venv"
    fi
  fi
fi
# ★ 有的精简镜像建出来的 venv 是**空的**（没有 pip），
#   直接 `python -m pip` 会报 "No module named pip"。先 ensurepip 补上。
if ! "$PY" -m pip --version >/dev/null 2>&1; then
  echo "  venv 里没有 pip，用 ensurepip 补上"
  "$PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
fi
if ! "$PY" -m pip --version >/dev/null 2>&1; then
  die "venv 里没有 pip 且 ensurepip 也失败了 —— 手动建环境: python3 -m venv \$HOME/plan-train/venv"
fi
"$PY" -m pip install -q -U pip setuptools wheel $PIP_MIRROR || die "升级 pip 失败"
echo "  pip $("$PY" -m pip --version | awk '{print $2}')"

say "3. 装训练依赖"
# 先把"除 torch 以外"的依赖单独列出来（两个分支都要用，所以无条件生成）
grep -viE '^torch|^#' "$POD_DIR/requirements-train.txt" > "$WORK/req-non-torch.txt"

if [ "$HAVE_CUDA_TORCH" = "1" ]; then
  echo "  复用系统预装的 CUDA torch，只装其余依赖"
  "$PY" -m pip install -q $PIP_MIRROR -r "$WORK/req-non-torch.txt" || die "依赖安装失败"
else
  # Linux 的 PyPI torch wheel 本身就带 CUDA runtime，走国内镜像比 pytorch.org 快得多。
  # 先国内镜像，不行再退回官方源。
  echo "  系统没有 CUDA torch，开始安装（约 2-2.5GB，耐心等）"
  "$PY" -m pip install -q $PIP_MIRROR torch || {
      echo "  国内镜像装 torch 失败，改从 pytorch.org 装"
      "$PY" -m pip install -q --index-url https://download.pytorch.org/whl/cu124 \
          torch torchvision || die "装 torch 失败"
  }
  "$PY" -m pip install -q $PIP_MIRROR -r "$WORK/req-non-torch.txt" || die "依赖安装失败"
fi

"$PY" - <<'EOF'
import sys, torch, transformers, peft
print(f"  torch        {torch.__version__}  cuda={torch.cuda.is_available()}")
if not torch.cuda.is_available():
    print("  !! torch 看不到 CUDA —— 训练会慢到不可用，请先解决这个问题", file=sys.stderr)
    sys.exit(3)
print(f"  GPU          {torch.cuda.get_device_name(0)}")
cap = torch.cuda.get_device_capability(0)
print(f"  算力         sm_{cap[0]}{cap[1]}  （>=8 用 bf16，否则 fp16）")
print(f"  transformers {transformers.__version__}")
print(f"  peft         {peft.__version__}")
EOF
[ $? -eq 0 ] || die "torch 不可用，已中止（先解决 CUDA，别急着训）"

say "4. 下基座 $BASE_NAME（ModelScope，国内快）"
BASE_DIR="$WORK/base/$BASE_NAME"
if [ -f "$BASE_DIR/config.json" ]; then
  echo "  已存在，跳过下载: $BASE_DIR"
else
  "$PY" -m pip install -q $PIP_MIRROR modelscope || die "装 modelscope 失败"
  "$PY" - "$MS_MODEL" "$BASE_DIR" <<'EOF' || die "下载基座失败"
import sys
from modelscope import snapshot_download
ms, dst = sys.argv[1], sys.argv[2]
print(f"  下载 {ms} -> {dst}")
snapshot_download(ms, local_dir=dst)
print("  完成")
EOF
fi
du -sh "$BASE_DIR" 2>/dev/null || true

say "5. 生成数据集（4000 条，反向构造）"
DATA="$WORK/data"
rm -rf "$DATA"
"$PY" "$POD_DIR/gen_planning_dataset.py" --train 4000 --test 400 --outdir "$DATA" \
  | tail -8

say "6. 校验标签正确性（不通过就叫停）"
# ★ 这一步是整个方案的地基：反向构造的价值全在"标签一定对"。
#   校验不过就别训，训了也是学错的。
( cd "$POD_DIR" && "$PY" verify_planning_dataset.py "$DATA/train.jsonl" ) || die "训练集标签校验失败，已中止"
( cd "$POD_DIR" && "$PY" verify_planning_dataset.py "$DATA/test.jsonl" )  || die "测试集标签校验失败，已中止"
( cd "$POD_DIR" && "$PY" test_sys_consistency.py ) || die "训练/推理 prompt 不一致，已中止"

if [ "$SKIP_TRAIN" = "1" ]; then
  say "已按要求停在训练前（--skip-train）"
  echo "数据: $DATA"
  echo "手动训练: $PY $POD_DIR/train_lora.py --model $BASE_DIR --train $DATA/train.jsonl --test $DATA/test.jsonl --out $WORK/output --epochs 3 --batch $BATCH --accum $ACCUM --precision auto"
  exit 0
fi

say "7. 微调（这一步最久）"
OUT="$WORK/output"
export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
TRAIN_LOG="$LOG_DIR/train.log"

# ★ --precision 用 auto，不要写死 fp16。
#   实测踩过：写死 fp16 时 train_lora.py 里 load_dtype 取的是 **float32**
#   （`bfloat16 if precision=="bf16" else float32`），4B 权重就是 16GB，
#   24G 的 4090 直接 OOM。auto 会按算力选：sm_80+ 用 bf16（权重 8GB），
#   老卡才退回 fp16。4090 是 sm_89，走 bf16。
#
# ★ 显存不够时自动降 batch 重试。显存估算很难一次准（激活大小和实现细节有关），
#   与其赌，不如让它自己退：OOM 就把 batch 减半、accum 加倍（等效 batch 不变），
#   最多退 3 次。这样半夜跑也不用人盯。
run_train() {
  local b=$1 a=$2
  rm -rf "$OUT"
  echo "  batch=$b accum=$a（等效 $((b * a))）"
  "$PY" "$POD_DIR/train_lora.py" \
    --model "$BASE_DIR" \
    --train "$DATA/train.jsonl" \
    --test  "$DATA/test.jsonl" \
    --out   "$OUT" \
    --epochs 3 --batch "$b" --accum "$a" \
    --precision auto --log-every 50 \
    > "$TRAIN_LOG" 2>&1
  return $?
}

TRAIN_RC=1
for attempt in 1 2 3 4; do
  run_train "$BATCH" "$ACCUM" && { TRAIN_RC=0; break; }
  tail -20 "$TRAIN_LOG"
  if grep -qa "out of memory" "$TRAIN_LOG"; then
    if [ "$BATCH" -le 1 ]; then
      echo "  !! batch 已经降到 1 还是 OOM —— 显存确实不够，换 1.7B 重试吧"
      break
    fi
    echo "  显存不足，降 batch 重试（第 $attempt 次）"
    BATCH=$((BATCH / 2))
    ACCUM=$((ACCUM * 2))
    export PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True
  else
    echo "  !! 训练失败但不是 OOM，不做自动降级"
    break
  fi
done

tail -25 "$TRAIN_LOG"
[ "$TRAIN_RC" -eq 0 ] || die "训练失败，完整日志: $TRAIN_LOG"

say "8. 转 GGUF + 量化"
GGUF_DIR="$WORK/gguf"
mkdir -p "$GGUF_DIR"
TAG=b11109

# 转换脚本在 llama.cpp 源码里
SRC_DIR="$GGUF_DIR/llama.cpp-$TAG"
if [ ! -f "$SRC_DIR/convert_hf_to_gguf.py" ]; then
  echo "  下载 llama.cpp 源码（只要转换脚本）..."
  curl -sL --retry 3 --max-time 900 -o "$GGUF_DIR/src.tar.gz" \
    "https://github.com/ggml-org/llama.cpp/archive/refs/tags/$TAG.tar.gz" \
    || die "下载 llama.cpp 源码失败"
  tar xzf "$GGUF_DIR/src.tar.gz" -C "$GGUF_DIR" || die "解压失败"
fi
"$PY" -m pip install -q $PIP_MIRROR gguf

F16="$GGUF_DIR/sched-plan-$MODEL_TAG-f16.gguf"
echo "  转换 f16（约 5-10 分钟）..."
( cd "$SRC_DIR" && "$PY" convert_hf_to_gguf.py "$OUT/merged" \
    --outfile "$F16" --outtype f16 ) 2>&1 | tail -3
[ -f "$F16" ] || die "转 GGUF 失败"

# llama-quantize：CPU 版预编译包就够（量化不需要 CUDA）
LLAMA_BIN=""
for asset in llama-$TAG-bin-ubuntu-x64.zip llama-$TAG-bin-ubuntu-x64.tar.gz; do
  [ -n "$LLAMA_BIN" ] && break
  url="https://github.com/ggml-org/llama.cpp/releases/download/$TAG/$asset"
  echo "  尝试 llama-quantize: $asset"
  if curl -sfL --max-time 600 -o "$GGUF_DIR/bin.pkg" "$url"; then
    if [ "${asset##*.}" = "zip" ]; then
      unzip -q -o "$GGUF_DIR/bin.pkg" -d "$GGUF_DIR/bin" 2>/dev/null
    else
      mkdir -p "$GGUF_DIR/bin" && tar xzf "$GGUF_DIR/bin.pkg" -C "$GGUF_DIR/bin"
    fi
    LLAMA_BIN=$(find "$GGUF_DIR/bin" -name llama-quantize -type f 2>/dev/null | head -1)
  fi
done

Q8="$GGUF_DIR/sched-plan-$MODEL_TAG-Q8_0.gguf"
Q4="$GGUF_DIR/sched-plan-$MODEL_TAG-Q4_K_M.gguf"
if [ -n "$LLAMA_BIN" ]; then
  chmod +x "$LLAMA_BIN" 2>/dev/null
  echo "  量化 Q8_0 ..."
  "$LLAMA_BIN" "$F16" "$Q8" Q8_0 2>&1 | tail -2
  echo "  量化 Q4_K_M ..."
  "$LLAMA_BIN" "$F16" "$Q4" Q4_K_M 2>&1 | tail -2
else
  echo "  !! 没拿到 llama-quantize，改用 convert 脚本直接出 Q8_0（Q4 需要那个二进制）"
  ( cd "$SRC_DIR" && "$PY" convert_hf_to_gguf.py "$OUT/merged" \
      --outfile "$Q8" --outtype q8_0 ) 2>&1 | tail -3
  Q4=""
fi

say "9. 完成 —— 要下载的文件"
echo "训练日志: $TRAIN_LOG"
echo
for f in "$Q8" "$Q4" "$F16"; do
  [ -n "$f" ] && [ -f "$f" ] || continue
  sz=$(du -h "$f" | cut -f1)
  sha=$(sha256sum "$f" | cut -d' ' -f1)
  echo "  $f"
  echo "     大小 $sz   SHA256 $sha"
done
echo
echo "★ 建议只下 Q4_K_M（最小、本地最快）；想保精度就下 Q8_0。"
echo
echo "回到本机后:"
echo "  1) 放到 bench/ 目录"
echo "  2) llama-server -m <gguf> -ngl 99 -c 8192 --port 18998 --jinja -np 1 --reasoning off"
echo "  3) .venv-planner\\\\Scripts\\\\python.exe bridge\\\\eval_on_dataset.py \\\\"
echo "       --data <test.jsonl> --port 18998 --n 100 --zero-shot --label \"微调后\""
echo "     基线（未微调 4B + few-shot + 规则层）: 整条全对 58%"
