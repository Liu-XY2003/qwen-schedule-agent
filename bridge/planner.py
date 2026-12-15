#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""日程规划求解器（CP-SAT 最小原型）

为什么要它
----------
二阶段的核心判断是：**规划不是语言问题**。让 LLM 直接排出计划，即使 GPT-4 在
自然语言规划基准（NATURAL PLAN, arXiv:2406.04520）上也只有 31%/35% 的求解率,
复杂度上去后低于 5%。正确做法是 LLM 只把自然语言翻译成约束, 由确定性求解器求解
（LLM+P, arXiv:2304.11477）。

本模块就是那个"确定性求解器"。它不依赖任何模型, 输入约束、输出计划,
所以**可单元测试、可解释、结果可复现**。

设计要点
--------
1. 时间用「距周一 00:00 的分钟数」表示, 全部是整数, 避免浮点与夏令时问题。
2. 不可用时段（夜间、固定日程）建成"阻塞区间", 和任务区间一起放进 NoOverlap。
   这样"任务不能跨出工作时段"是模型的自然结果, 不需要额外约束。
3. 硬约束违反 = 不可行; 此时**软化硬约束重解**, 报告是哪几条在打架
   —— 这比"排不出来"有用得多。
4. 软约束进目标函数（带权重）, 包括"稳定性"：尽量别动用户已确认的安排。

用法
----
    python bridge/planner.py            # 跑内置演示
    from planner import Task, FixedEvent, plan, DayWindow
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Iterable, Sequence

from ortools.sat.python import cp_model

MIN_PER_DAY = 24 * 60
MIN_PER_WEEK = 7 * MIN_PER_DAY

# 星期名（0=周一）
WD_CN = ["一", "二", "三", "四", "五", "六", "日"]


# ---------------------------------------------------------------- 数据结构
@dataclass(frozen=True)
class DayWindow:
    """一天的可用时段（相对当天 00:00 的分钟）。可给多个, 如上午+下午。"""
    start_min: int
    end_min: int

    def __post_init__(self):
        if not (0 <= self.start_min < self.end_min <= MIN_PER_DAY):
            raise ValueError(f"非法时段: {self.start_min}~{self.end_min}")


@dataclass
class Task:
    """一件待办。"""
    id: str
    title: str
    duration_min: int
    deadline: datetime | None = None
    priority: int = 0                  # 1 高 / 0 普通 / -1 低
    preferred: str | None = None       # "am" | "pm" | "eve" | None
    splittable: bool = False
    max_chunks: int = 2
    min_chunk_min: int = 30
    depends_on: tuple[str, ...] = ()
    pinned_start: datetime | None = None   # 上一版计划的时间, 用于稳定性
    # 硬锁定的开始时间。和 pinned_start 的区别:
    #   pinned_start 是**软**约束（稳定性权重，可以为了可行性挪动）
    #   fixed_start  是**硬**约束（用户明确说"放在十点"，就必须十点）
    fixed_start: datetime | None = None


@dataclass
class FixedEvent:
    """不可移动的日程。"""
    id: str
    title: str
    start: datetime
    end: datetime

    @property
    def duration_min(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


@dataclass
class Assignment:
    task_id: str
    title: str
    start: datetime
    end: datetime
    chunk: int = 0
    is_new: bool = True


@dataclass
class PlanResult:
    feasible: bool
    assignments: list[Assignment] = field(default_factory=list)
    objective: int | None = None
    violations: list[str] = field(default_factory=list)
    note: str = ""
    solve_ms: int = 0

    def by_day(self) -> dict[str, list[Assignment]]:
        out: dict[str, list[Assignment]] = {}
        for a in self.assignments:
            out.setdefault(a.start.strftime("%Y-%m-%d"), []).append(a)
        return out


# ---------------------------------------------------------------- 权重
@dataclass(frozen=True)
class Weights:
    """软约束权重。数值是"多少分钟的偏差等价于 1 分惩罚"的倒数关系, 便于调。"""
    preferred_window: int = 40     # 不在偏好时段的每分钟
    daily_load: int = 6            # 每天超出负荷上限的每分钟
    daily_soft: int = 3            # 超出"舒适负荷"的每分钟（引导分散, 别把人排爆）
    stability: int = 3             # 相对上一版计划偏移的每分钟
    priority: int = 2              # 高优先级任务的开始时刻（越早越好）
    chunking: int = 15             # 每多拆一块的固定惩罚（少拆更连贯）
    soft_hard: int = 10_000        # 解释阶段: 软化硬约束的惩罚单价


# 可用时段。晚间放到 23:00 —— 实测用户会说"游戏放在晚上十点"，
# 原来 22:00 截止会导致 22:00 开始 + 1 小时直接出界，整个模型不可行。
# 对个人日程来说 22:00-23:00 也是正常活动时间。
DEFAULT_WINDOWS = {
    0: [DayWindow(8 * 60, 12 * 60), DayWindow(13 * 60 + 30, 23 * 60)],
    1: [DayWindow(8 * 60, 12 * 60), DayWindow(13 * 60 + 30, 23 * 60)],
    2: [DayWindow(8 * 60, 12 * 60), DayWindow(13 * 60 + 30, 23 * 60)],
    3: [DayWindow(8 * 60, 12 * 60), DayWindow(13 * 60 + 30, 23 * 60)],
    4: [DayWindow(8 * 60, 12 * 60), DayWindow(13 * 60 + 30, 23 * 60)],
    5: [DayWindow(9 * 60, 12 * 60), DayWindow(14 * 60, 23 * 60)],
    6: [DayWindow(9 * 60, 12 * 60), DayWindow(14 * 60, 23 * 60)],
}

PREF_WINDOWS = {
    "am": (8 * 60, 12 * 60),
    "pm": (13 * 60 + 30, 18 * 60),
    "eve": (19 * 60, 22 * 60),
}


# ---------------------------------------------------------------- 核心
def plan(
    tasks: Sequence[Task],
    fixed: Sequence[FixedEvent] = (),
    *,
    week_start: datetime | None = None,
    not_before: datetime | None = None,
    windows: dict[int, list[DayWindow]] | None = None,
    daily_load_cap_min: int = 8 * 60,
    daily_comfort_min: int = 4 * 60,
    buffer_min: int = 10,
    weights: Weights = Weights(),
    max_seconds: float = 5.0,
    explain: bool = True,
) -> PlanResult:
    """求解未来 7 天的计划。

    week_start   计划从哪天的 00:00 开始算。不传则取**今天**（不是本周一）。
                 ★ 早先的实现固定从"本周一"起算，导致周三调用时会把任务排到
                 周一、周二 —— 已经过去的日期。所以默认改成今天。
    not_before   这个时刻之前的区间一律不可用。传 datetime.now() 就得到
                 "从现在开始排"。不传则不截断（单元测试用固定日期，需要可复现）。
    buffer_min   固定日程前后预留的缓冲（通勤/准备），任务不得落进这段
    """
    base = week_start or datetime.combine(date.today(), time(0, 0))
    base = datetime.combine(base.date(), time(0, 0))     # 对齐到当天 00:00
    windows = windows or DEFAULT_WINDOWS

    cut = 0
    if not_before is not None:
        cut = max(0, min(MIN_PER_WEEK, _minutes(not_before, base)))

    res = _solve(tasks, fixed, base, cut, windows, daily_load_cap_min,
                 daily_comfort_min, buffer_min, weights, max_seconds, soften=False)
    if res.feasible or not explain:
        return res

    # 不可行 -> 软化硬约束重解, 找出是哪几条在打架
    soft = _solve(tasks, fixed, base, cut, windows, daily_load_cap_min,
                  daily_comfort_min, buffer_min, weights, max_seconds, soften=True)
    res.violations = soft.violations
    res.note = "无可行解；以下是与之冲突的约束"
    return res


def _monday_of(dt: datetime) -> datetime:
    d = dt.date() - timedelta(days=dt.weekday())
    return datetime.combine(d, time(0, 0))


def _minutes(dt: datetime, ws: datetime) -> int:
    return int((dt - ws).total_seconds() // 60)


def _dt_from_min(m: int, ws: datetime) -> datetime:
    return ws + timedelta(minutes=int(m))


def _solve(tasks, fixed, ws, cut, windows, load_cap, comfort, buffer_min, w: Weights,
           max_seconds, *, soften: bool):
    import time as _t
    t0 = _t.perf_counter()

    model = cp_model.CpModel()
    chunks = _expand(tasks)

    # ---- 阻塞区间: 过去时段 + 不可用时段 + 固定日程
    # 先收集成 (start, end, name)，最后统一合并 —— 这三类天然会互相覆盖，
    # 而 NoOverlap 要求区间两两不重叠（详见 _merge_intervals 的说明）。
    raw: list[tuple[int, int, str]] = []

    # 过去的时段一律封死。没有这条, 周三调用会把任务排到本周一、二（已过去）。
    if cut > 0:
        raw.append((0, cut, "past"))

    for day in range(7):
        # ★ 窗口按**真实星期几**取, 不是按"距起始日的第几天"。
        #   起始日可以不是周一（默认就是今天）, 用 day 下标去索引会错位。
        wd = (ws + timedelta(days=day)).weekday()
        avail = sorted(windows.get(wd, []), key=lambda x: x.start_min)
        cursor = 0
        for win in avail:
            if win.start_min > cursor:
                raw.append((day * MIN_PER_DAY + cursor,
                            day * MIN_PER_DAY + win.start_min,
                            f"off_{day}_{cursor}"))
            cursor = max(cursor, win.end_min)
        if cursor < MIN_PER_DAY:
            raw.append((day * MIN_PER_DAY + cursor,
                        (day + 1) * MIN_PER_DAY, f"off_{day}_tail"))
    for ev in fixed:
        s = _minutes(ev.start, ws)
        e = _minutes(ev.end, ws)
        if e <= 0 or s >= MIN_PER_WEEK:
            continue
        # 前后各留 buffer_min 的缓冲（通勤/准备），任务不得落进这段
        s = max(0, s - buffer_min)
        e = min(MIN_PER_WEEK, e + buffer_min)
        if e > s:
            raw.append((s, e, f"fixed_{ev.id}"))

    blocked = [_fixed_interval(model, s, e, n) for s, e, n in _merge_intervals(raw)]

    # ---- 任务区间
    intervals = list(blocked)
    by_id: dict[str, list[dict]] = {}
    penalties = []       # (weight, var) 形式的软约束惩罚
    hard_notes = []      # 软化模式下记录"哪条硬约束被违反"
    vio_vars: dict[str, object] = {}

    for tid, c in chunks.items():
        by_id[tid] = []
        task: Task = c["task"]
        for k, size in enumerate(c["sizes"]):
            lo = 0
            hi = MIN_PER_WEEK - size
            if hi < 0:
                raise ValueError(f"任务 {tid} 时长 {size} 分钟超过一周可用时间")
            st = model.NewIntVar(lo, hi, f"st_{tid}_{k}")
            en = model.NewIntVar(lo + size, MIN_PER_WEEK, f"en_{tid}_{k}")
            iv = model.NewIntervalVar(st, size, en, f"iv_{tid}_{k}")
            intervals.append(iv)
            by_id[tid].append({"start": st, "end": en, "size": size, "k": k})

            # 硬锁定开始时间（用户明确说"放在十点"）。
            # 只有第一块能被锁 —— 拆分的后续块跟着排就行，否则会自相矛盾。
            if k == 0 and task.fixed_start is not None:
                want = _minutes(task.fixed_start, ws)
                if 0 <= want <= hi:
                    model.Add(st == want)
    model.AddNoOverlap(intervals)

    for tid, c in chunks.items():
        task: Task = c["task"]
        starts = [x["start"] for x in by_id[tid]]

        # 硬约束: 截止时间
        if task.deadline is not None:
            dl = _minutes(task.deadline, ws)
            # 只处理落在本计划周内的截止; 更晚的视为"本周不紧急"
            if 0 <= dl <= MIN_PER_WEEK:
                if soften:
                    for x in by_id[tid]:
                        ok = model.NewBoolVar(f"ok_{tid}_{x['k']}")
                        model.Add(x["end"] <= dl).OnlyEnforceIf(ok)
                        model.Add(x["end"] > dl).OnlyEnforceIf(ok.Not())
                        penalties.append((w.soft_hard, ok.Not()))
                    hard_notes.append(
                        (f"任务「{task.title}」的截止时间 "
                         f"{task.deadline:%m-%d %H:%M} 无法满足", None))
                else:
                    for x in by_id[tid]:
                        model.Add(x["end"] <= dl)

        # 硬约束: 依赖顺序
        for dep in task.depends_on:
            if dep in by_id and by_id[dep]:
                dep_end = max(x["end"] for x in by_id[dep])
                for x in by_id[tid]:
                    if soften:
                        ok = model.NewBoolVar(f"dep_{dep}_{tid}_{x['k']}")
                        model.Add(x["start"] >= dep_end).OnlyEnforceIf(ok)
                        model.Add(x["start"] < dep_end).OnlyEnforceIf(ok.Not())
                        penalties.append((w.soft_hard, ok.Not()))
                    else:
                        model.Add(x["start"] >= dep_end)
                if soften:
                    hard_notes.append((f"任务「{task.title}」必须排在「{dep}」之后", None))

        # 软约束: 偏好时段
        if task.preferred in PREF_WINDOWS:
            p_lo, p_hi = PREF_WINDOWS[task.preferred]
            for x in by_id[tid]:
                mod = model.NewIntVar(0, MIN_PER_DAY - 1, f"mod_{tid}_{x['k']}")
                model.AddModuloEquality(mod, x["start"], MIN_PER_DAY)
                before = model.NewBoolVar(f"bef_{tid}_{x['k']}")
                after = model.NewBoolVar(f"aft_{tid}_{x['k']}")
                model.Add(mod < p_lo).OnlyEnforceIf(before)
                model.Add(mod >= p_lo).OnlyEnforceIf(before.Not())
                model.Add(mod >= p_hi).OnlyEnforceIf(after)
                model.Add(mod < p_hi).OnlyEnforceIf(after.Not())
                penalties.append((w.preferred_window, before))
                penalties.append((w.preferred_window, after))

        # 软约束: 稳定性（偏离上一版计划的时间）
        if task.pinned_start is not None:
            pin = _minutes(task.pinned_start, ws)
            for x in by_id[tid]:
                dev = model.NewIntVar(0, MIN_PER_WEEK, f"dev_{tid}_{x['k']}")
                model.AddAbsEquality(dev, x["start"] - pin)
                penalties.append((w.stability, dev))

        # 软约束: 高优先级尽早
        if task.priority > 0:
            for x in by_id[tid]:
                penalties.append((w.priority * task.priority, x["start"]))

        # 软约束: 少拆块
        if len(by_id[tid]) > 1:
            for x in by_id[tid][1:]:
                penalties.append((w.chunking, x["start"]))

    # ---- 软约束: 每日负荷上限
    for day in range(7):
        load_terms = []
        for tid, xs in by_id.items():
            for x in xs:
                day_var = model.NewIntVar(0, 6, f"d_{tid}_{x['k']}")
                model.AddDivisionEquality(day_var, x["start"], MIN_PER_DAY)
                is_d = model.NewBoolVar(f"isd_{tid}_{x['k']}_{day}")
                model.Add(day_var == day).OnlyEnforceIf(is_d)
                model.Add(day_var != day).OnlyEnforceIf(is_d.Not())
                load_terms.append(is_d * x["size"])
        if load_terms:
            load = model.NewIntVar(0, MIN_PER_DAY, f"load_{day}")
            model.Add(load == sum(load_terms))
            # 硬性: 超过 load_cap 重罚（基本等于不允许）
            over = model.NewIntVar(0, MIN_PER_DAY, f"over_{day}")
            model.AddMaxEquality(over, [0, load - load_cap])
            penalties.append((w.daily_load, over))
            # 软性: 超过"舒适负荷"轻罚 —— 引导任务分散到各天,
            # 否则求解器会把所有事都塞进最早的一天（合法但没用）
            if comfort is not None and comfort < load_cap:
                over_c = model.NewIntVar(0, MIN_PER_DAY, f"overc_{day}")
                model.AddMaxEquality(over_c, [0, load - comfort])
                penalties.append((w.daily_soft, over_c))

    model.Minimize(sum(wt * var for wt, var in penalties))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max_seconds
    solver.parameters.num_search_workers = 4
    status = solver.Solve(model)
    elapsed = int((_t.perf_counter() - t0) * 1000)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return PlanResult(feasible=False, note="不可行", solve_ms=elapsed)

    out: list[Assignment] = []
    for tid, xs in by_id.items():
        entry = chunks[tid]["task"]
        parts = []
        for x in xs:
            s = _dt_from_min(solver.Value(x["start"]), ws)
            parts.append(Assignment(
                task_id=tid, title=entry.title,
                start=s, end=s + timedelta(minutes=x["size"]), chunk=0))
        # 按时间重排后重新编号 —— 求解器不保证 k=0 一定排在 k=1 前面,
        # 不重排的话界面上会出现"第 2 块"在"第 1 块"之前
        parts.sort(key=lambda a: a.start)
        for i, a in enumerate(parts):
            a.chunk = i if len(parts) > 1 else 0
        out.extend(parts)
    out.sort(key=lambda a: a.start)

    violations: list[str] = []
    if soften:
        for text, _ in _dedup(hard_notes):
            violations.append(text)

    return PlanResult(feasible=True, assignments=out,
                      objective=int(solver.ObjectiveValue()),
                      violations=violations, solve_ms=elapsed)


def _dedup(items):
    seen = set()
    for it in items:
        if it[0] in seen:
            continue
        seen.add(it[0])
        yield it


def _expand(tasks: Sequence[Task]) -> dict[str, dict]:
    """把任务展开成 1 或多块（可拆分任务）。"""
    out: dict[str, dict] = {}
    for t in tasks:
        # ★ 用户硬指定了开始时间的任务**不拆块**。
        #   实测："把报告改到周六下午三点"（报告 2 小时、可拆分）→ 只有第 0 块
        #   被锁在周六 15:00，第 1 块飘回"现在"，还排在第一块之前 —— 用户看到的
        #   是"报告被移动了"却没真的全过去。硬指定时整件事就该从那个点开始。
        if t.splittable and t.duration_min >= 2 * t.min_chunk_min and t.fixed_start is None:
            k = min(t.max_chunks, max(2, t.duration_min // max(1, t.min_chunk_min)))
            # 均分, 余数补给前面的块
            base = t.duration_min // k
            sizes = [base] * k
            sizes[0] += t.duration_min - base * k
            if min(sizes) < t.min_chunk_min:
                sizes = [t.duration_min]
        else:
            sizes = [t.duration_min]
        out[t.id] = {"task": t, "sizes": sizes,
                     "deadline_min": None}  # 截止时间在 _solve 里按 ws 计算
    return out


def _fixed_interval(model, s: int, e: int, name: str):
    if e <= s:
        e = s + 1
    st = model.NewConstant(s)
    sz = e - s
    en = model.NewConstant(e)
    return model.NewIntervalVar(st, sz, en, name)


def _merge_intervals(items):
    """把 (start, end, name) 合并成两两不重叠的区间。

    ★ 必须合并。NoOverlap 要求**所有**区间两两不重叠，而"过去时段"、"每天的空闲
    时段"、"固定日程"这三类天然会互相覆盖：
      · 过去时段 [0, 周三15:00) 盖住周一、周二整天
      · 一个 07:00-09:00 的固定日程会同时压住"夜间空闲"和"上午之前"两段
    不合并的话模型直接不可行 —— 实测就是这么炸的。
    """
    if not items:
        return []
    items = sorted(items, key=lambda x: (x[0], x[1]))
    out = [list(items[0])]
    for s, e, name in items[1:]:
        if s <= out[-1][1]:                      # 重叠或相接 -> 合并
            if e > out[-1][1]:
                out[-1][1] = e
                out[-1][2] = out[-1][2] + "+" + name
        else:
            out.append([s, e, name])
    return [(s, e, n) for s, e, n in out]


# ---------------------------------------------------------------- 演示
def _demo():
    # Windows 控制台默认 GBK, 下面要打印 ✚ 这类符号, 不改编码会直接崩
    import sys
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    week_start = _monday_of(datetime.now())
    print(f"计划周: {week_start:%Y-%m-%d} (周{WD_CN[week_start.weekday()]}) 起\n")

    fixed = [
        FixedEvent("c1", "高等数学", week_start + timedelta(days=1, hours=9),
                   week_start + timedelta(days=1, hours=11)),
        FixedEvent("c2", "组会", week_start + timedelta(days=3, hours=15),
                   week_start + timedelta(days=3, hours=16)),
    ]
    tasks = [
        Task("t1", "操作系统实验报告", duration_min=240, priority=1,
             deadline=week_start + timedelta(days=4, hours=23, minutes=59),
             splittable=True, max_chunks=2, preferred="am"),
        Task("t2", "复习计算机组成", duration_min=180, priority=1, preferred="eve"),
        Task("t3", "写周报", duration_min=45, priority=0,
             deadline=week_start + timedelta(days=4, hours=18)),
        Task("t4", "健身", duration_min=60, priority=-1, preferred="eve"),
    ]

    r = plan(tasks, fixed, week_start=week_start)
    if not r.feasible:
        print("无可行解")
        for v in r.violations:
            print("  -", v)
        return

    print(f"目标值 {r.objective}   求解耗时 {r.solve_ms} ms\n")
    for day, items in sorted(r.by_day().items()):
        d = datetime.strptime(day, "%Y-%m-%d")
        print(f"{day} 周{WD_CN[d.weekday()]}")
        for a in items:
            tag = "✚" if a.is_new else "="
            print(f"  {tag} {a.start:%H:%M}-{a.end:%H:%M}  {a.title}"
                  + (f"（第 {a.chunk + 1} 块）" if a.chunk else ""))
        print()
    for ev in fixed:
        print(f"  固定: {ev.start:%m-%d %H:%M} {ev.title}")


if __name__ == "__main__":
    _demo()
