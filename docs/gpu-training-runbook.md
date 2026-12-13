# 租卡训练操作手册（M4）

> 照着做即可。全程只有一条主命令，其余是租机器和下载。
> 预计占用你 20 分钟操作 + 60–90 分钟机器自己跑。

---

## 一、租什么

| 项 | 选择 |
|---|---|
| **显卡** | **RTX 4090 / 3090 / A5000（24GB）** |
| 备选 | 16GB（4080 / T4）：只能训 1.7B，4B 会紧 |
| **镜像** | PyTorch 2.x + **CUDA 12.x**（关键：要自带 CUDA 版 torch） |
| **磁盘** | ≥ 50GB |
| **时长** | 先开 **3 小时**，跑完可以提前关 |
| 成本 | 约 ¥10–20 |

> 为什么 24GB：4B 的 fp16 权重 8GB + logits 张量约 1.6GB + 激活，
> 16GB 需要降到 batch 2（脚本会自动降，但会慢）。
> 脚本会读显存自动选超参，**选错了它会告诉你**，不会硬跑 OOM。

---

## 二、把代码弄上去（不用上传）

仓库是公开的，直接 clone 最省事：

```bash
git clone https://github.com/Liu-XY2003/qwen-schedule-agent.git
cd qwen-schedule-agent/pod
```

如果机器访问 GitHub 慢，先开学术加速：

```bash
source /etc/network_turbo     # AutoDL / 优云 都有这个文件
```

> 数据集**不需要上传** —— 生成器是纯标准库，在机器上现生成（30 秒）。

---

## 三、跑

### 主命令（训 4B）

```bash
bash gpu_bootstrap_planning.sh --model 4b
```

### 如果只有 16GB 显存

```bash
bash gpu_bootstrap_planning.sh --model 1.7b
```

### 它自己会做的九步

| 步骤 | 内容 | 大概耗时 |
|---|---|---|
| 0 | 看显存，自动选 batch | 秒 |
| 1 | 开学术加速 | 秒 |
| 2–3 | 建 venv、装依赖（**复用镜像自带的 CUDA torch**） | 3–8 分钟 |
| 4 | 从 ModelScope 下 Qwen3-4B | 3–10 分钟 |
| 5 | 生成 4000 条数据集 | 30 秒 |
| 6 | **校验标签**（不通过直接中止） | 10 秒 |
| 7 | LoRA 微调 | **40–60 分钟** |
| 8 | 转 GGUF + 量化 Q4_K_M / Q8_0 | 5–10 分钟 |
| 9 | 打印文件名 / 大小 / SHA256 | 秒 |

### 跑之前可以先探一下环境（不训练）

```bash
bash gpu_bootstrap_planning.sh --model 4b --skip-train
```

这会把环境、基座、数据集全部准备好，但停在训练前。
适合先确认「torch 能看到 CUDA」这件事 —— 这是最常见的翻车点。

---

## 四、把结果拿回来

训练完成后，脚本最后会打印类似：

```
  /root/plan-train/gguf/sched-plan-4b-Q4_K_M.gguf
     大小 2.5G   SHA256 ab12...
  /root/plan-train/gguf/sched-plan-4b-Q8_0.gguf
     大小 4.3G   SHA256 cd34...
```

**只需要下 Q4_K_M 那一个**（最小、本地跑得最快）。

三种下载方式，任选：

1. **平台文件管理器**（最省事）：优云/AutoDL 控制台一般有 JupyterLab，
   在左侧文件树里找到 `plan-train/gguf/`，右键下载。
2. **scp**（从你本机执行，把 `<host>` `<port>` 换成控制台给的）：
   ```powershell
   scp -P <port> root@<host>:/root/plan-train/gguf/sched-plan-4b-Q4_K_M.gguf D:\Projects\qwen-local-tool-agent\bench\
   ```
3. 平台自带的「网盘转存」，然后从网盘下。

**顺便把训练日志也下了**，排查有用：
`/root/plan-train/logs/train.log`

---

## 五、本地验收（一条命令）

下回来以后：

```powershell
cd D:\Projects\qwen-local-tool-agent
powershell -ExecutionPolicy Bypass -File local\eval_finetuned.ps1 `
  -Gguf "D:\Projects\qwen-local-tool-agent\bench\sched-plan-4b-Q4_K_M.gguf"
```

它会自动：起服务 → 跑留出集（零样本 + few-shot）→ 跑错误归因 → 和基线对比 → 关服务。

### 对比基线

| 指标 | 微调前（4B + few-shot + 规则层） | 目标 |
|---|---|---|
| 整条全对 | **58%** | **≥ 80%** |
| 时长错 | 31% | ↓ 大幅下降 |
| 漏项 | 8% | ↓ |
| 状态错 | 5% | ↓ |
| 约束错 | 0% | 保持 0 |

如果只是时长错降下来了、整体到 70% 左右，也算成功 —— 那正是这次训练的主要目标。

---

## 六、可能踩的坑

| 现象 | 原因 | 怎么办 |
|---|---|---|
| `torch.cuda.is_available() == False` | 镜像自带的 torch 是 CPU 版，或 venv 没继承系统包 | 脚本会尝试从 PyTorch 官方源装 cu124；仍失败就换个镜像（选「PyTorch 2.x + CUDA 12」） |
| `model type qwen3 not recognized` | transformers < 4.51 | requirements 已要求 ≥4.51，重装即可 |
| CUDA out of memory | batch 太大 | 脚本按显存自动降；也可以手动 `--skip-train` 后自己传 `--batch 2` |
| 下基座很慢 | 没开学术加速 | `source /etc/network_turbo` |
| `llama-quantize` 没拿到 | GitHub release 被墙/资产名变了 | 脚本会退化成只出 Q8_0（能跑，就是大一点） |
| 训练 loss 正常但效果不涨 | 大概率是 SYS 不一致 | 脚本第 6 步已包含 `test_sys_consistency.py` 断言 |

---

## 七、如果想跳过训练直接试

也可以先只跑 1.7B 看看流水线通不通（约 40 分钟，更便宜）：

```bash
bash gpu_bootstrap_planning.sh --model 1.7b
```

1.7B 的上限比 4B 低，但训练更快、本地推理也快一倍。
两个都训一遍其实是最省事的做法 —— 一阶段的经验是单次训练十几分钟到一小时，
成本可以忽略，用数据说话比猜强。

---

## 八、我需要你回传什么

跑完把这几样发我，我来做后续的接入和调优：

1. `sched-plan-4b-Q4_K_M.gguf`（或 1.7B 那版）
2. `logs/train.log`
3. 脚本最后打印的 SHA256 那几行
4. 本地验收脚本的输出（第 3、4 步的表格）

拿到之后我会：
- 把新模型接进 `SCHED_PLAN_LLAMA_URL`
- 重新跑一次全链路验收
- 更新 `docs/extraction-error-analysis.md` 的前后对比
