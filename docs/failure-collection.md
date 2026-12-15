# 失败样本收集机制（2026-12-15）

> 目的：把"用起来时哪里不对"变成可以复盘、可以拿去做下一轮数据的记录。
> 之前的问题是：用户觉得"刚才那条不对"，转头就忘，没法复盘。

---

## 一、它做了什么

**每次 `/api/plan` 都记一条**（不只是失败的）到本地 jsonl：

```
local/plan_log.jsonl     ← 和 schedule.db 同目录，可用 SCHED_PLAN_LOG 覆盖
```

一条记录（JSON Lines，一行一条）：

```json
{
  "type": "plan",
  "id": "20261215-184530-1e5856",
  "at": "2026-12-15T18:45:30",
  "session": "logtest",
  "kind": "plan",                 // plan / adjust / append / error
  "text": "明天上午要交周报，后天下午两点和客户开需求评审会，周五前把方案初稿写完，大概三小时",
  "status": "ok",                 // ok / clarify / reject / error
  "items": [...],                 // 抽取结果（含时长/截止）
  "constraints": [...],
  "feasible": true,
  "assignments": [...],           // 排出来的时间
  "elapsed_ms": 7209
}
```

**界面上的「这条不对」按钮**（计划面板工具栏，和"采纳选中的"并排）：
点一下 → `POST /api/plan/flag` 写入一条 `{"type":"flag","id":"...","note":"..."}`
（会弹一个输入框让你写备注，可留空）。

为什么**每次都记**而不是只记失败的：
- reject / clarify 的比例也是信号（模型是不是老把任务判成"信息不足"）
- 事后才发现不对的，没有原始记录就没法复盘

## 二、怎么用

```bash
# 整体统计（多少条、各状态占比、被标不对多少）
python bridge\plan_log.py stats

# 看被标不对的样本（原文 + 抽取结果 + 排期 + 你的备注）
python bridge\plan_log.py failures

# 导出成 jsonl，做下一轮数据/规则用
python bridge\plan_log.py export failures.jsonl
```

HTTP 也能看：

| 接口 | 用途 |
|---|---|
| `GET /api/plan/stats` | 同样的统计（total / by_status / by_kind / flagged / days） |
| `GET /api/plan/failures?limit=50` | 被标记的样本（带输入输出） |
| `POST /api/plan/flag` | `{"id": "...", "note": "..."}` 标记 |

## 三、设计上的几个取舍

- **只追加、不修改**：标记用单独一条 `type=flag` 记录引用原 id。
  改写已有行在并发/崩溃时容易把文件写坏。
- **体积控制**：超过 8MB 轮转成 `plan_log.jsonl.1`（保留最近一份）。
- **坏行跳过**：一行坏了不影响读其余记录。
- **记录失败不能影响主流程**：`_record_plan` 里任何异常都吞掉。
- **数据只在本机**：没有任何上报。`local/*.jsonl` 已加进 .gitignore。
- **模型报错（422）也记**（`kind=error`）—— 那些恰恰最该复盘。
- 不在记录里存的东西：数据库里的日程、令牌、模型配置等（只存这一轮的输入+抽取+排期）。

## 四、实测（2026-12-15）

- 真实调 `/api/plan` → 文件里落一条，`log_id` 随响应返回；
- 界面点「这条不对」→ 弹出备注框 → 写入 flag → 按钮变"已记下"；
- `stats` 里 flagged 从 0 变 1，`failures` 能拿到原文与抽取结果；
- 测试 `bridge/test_plan_log.py` **26 项**全过，已接入 CI。

## 五、下一步

用一到两周，把**你真正觉得不对的**都点一下「这条不对」。攒到十几条后：

1. `python bridge\plan_log.py failures` 看分类
2. 能规则补的补规则（比如"某句式总是漏项"）
3. 能数据补的补生成器句式，重训一版
4. 重跑三套评测再上线

这就是「用起来 → 把失败记下来 → 用真实失败做下一轮」的反馈回路。
