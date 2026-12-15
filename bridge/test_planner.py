#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规划求解器的单元测试。

求解器是二阶段"确定性"的那一半, 必须可测、可复现。这里验证的是**性质**而不是具体排布:
同一个输入, 求解器可以给出多种合法计划, 但只要它违反硬约束就必须被抓出来。

跑法:
    .venv-planner\\Scripts\\python.exe bridge\\test_planner.py
"""
from __future__ import annotations

import sys
from datetime import datetime, time, timedelta

from planner import (DEFAULT_WINDOWS, DayWindow, FixedEvent, MIN_PER_DAY, Task,
                     plan)

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

CHECKS = 0
FAILS: list[str] = []


def ok(name: str, cond: bool, detail: str = ""):
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"OK   {name}")
    else:
        print(f"FAIL {name}  {detail}")
        FAILS.append(name)


# 固定基准周, 保证结果可复现（不受"今天"影响）
WS = datetime(2026, 11, 2)   # 周一


def T(day: int, h: int, m: int = 0) -> datetime:
    return WS + timedelta(days=day, hours=h, minutes=m)


def minutes_of_day(dt: datetime, ws=WS) -> int:
    return int((dt - ws).total_seconds() // 60) % MIN_PER_DAY


def overlap(a1, a2, b1, b2) -> bool:
    return a1 < b2 and b1 < a2


# ---------------------------------------------------------------- 1. 基本可行性
r = plan([Task("a", "写报告", 120)], week_start=WS)
ok("单个任务可行", r.feasible and len(r.assignments) == 1)
if r.assignments:
    a = r.assignments[0]
    ok("任务时长正确", (a.end - a.start) == timedelta(minutes=120),
       f"{a.start}~{a.end}")

# ---------------------------------------------------------------- 2. 不重叠 + 不进固定日程
fixed = [FixedEvent("f1", "高数", T(1, 9), T(1, 11))]
tasks = [Task("a", "任务A", 180), Task("b", "任务B", 180), Task("c", "任务C", 180)]
r = plan(tasks, fixed, week_start=WS, buffer_min=10)
ok("多任务可行", r.feasible)
asg = r.assignments
clash = False
for i in range(len(asg)):
    for j in range(i + 1, len(asg)):
        if overlap(asg[i].start, asg[i].end, asg[j].start, asg[j].end):
            clash = True
ok("任务之间不重叠", not clash)

hit_fixed = any(overlap(a.start, a.end, f.start, f.end) for a in asg for f in fixed)
ok("不与固定日程重叠", not hit_fixed)

buffed = any(overlap(a.start, a.end,
                     fixed[0].start - timedelta(minutes=10),
                     fixed[0].end + timedelta(minutes=10)) for a in asg)
ok("固定日程前后留出缓冲", not buffed)

# ---------------------------------------------------------------- 3. 工作时段
in_window = True
for a in asg:
    d = a.start.weekday()
    wins = DEFAULT_WINDOWS[d]
    sod_s, sod_e = minutes_of_day(a.start), minutes_of_day(a.end, WS) + (
        MIN_PER_DAY if a.end.date() != a.start.date() else 0)
    if a.end.date() != a.start.date():
        in_window = False
        break
    if not any(w.start_min <= sod_s and sod_e <= w.end_min for w in wins):
        in_window = False
ok("全部落在可用时段内", in_window)

# ---------------------------------------------------------------- 4. 截止时间
dl = T(1, 18)
r = plan([Task("a", "有截止", 120, deadline=dl)], week_start=WS)
ok("截止时间可满足时会被满足",
   r.feasible and all(a.end <= dl for a in r.assignments))

# 截止时间在可用时段开始之前 -> 不可行, 且解释要点名这个任务
r = plan([Task("a", "来不及的任务", 480, deadline=T(0, 9))],
         week_start=WS, explain=True)
ok("超出容量的截止时间 -> 不可行", not r.feasible)
ok("不可行时给出可读原因",
   any("来不及的任务" in v for v in r.violations),
   f"violations={r.violations}")

# ---------------------------------------------------------------- 5. 每日负荷
r = plan([Task(f"t{i}", f"任务{i}", 120) for i in range(12)],
         week_start=WS, daily_load_cap_min=240)
ok("12×2h 在每天上限 4h 下仍可行", r.feasible)
per_day: dict = {}
for a in r.assignments:
    per_day[a.start.date()] = per_day.get(a.start.date(), 0) + \
        int((a.end - a.start).total_seconds() // 60)
ok("每天不超过负荷上限", all(v <= 240 for v in per_day.values()),
   f"{sorted(per_day.values())}")

# ---------------------------------------------------------------- 6. 拆分
r = plan([Task("a", "大报告", 240, splittable=True, max_chunks=2, min_chunk_min=30)],
         week_start=WS)
ok("可拆分任务产生多块", r.feasible and len(r.assignments) == 2)
total = sum(int((a.end - a.start).total_seconds() // 60) for a in r.assignments)
ok("拆分后总时长不变", total == 240, f"{total}")
ok("块编号按时间递增",
   [a.chunk for a in sorted(r.assignments, key=lambda x: x.start)] == [0, 1])

# ---------------------------------------------------------------- 7. 依赖顺序
r = plan([Task("b", "B", 60, depends_on=("a",)), Task("a", "A", 60)],
         week_start=WS)
ok("依赖关系可行", r.feasible)
if r.feasible:
    a_end = max(x.end for x in r.assignments if x.task_id == "a")
    b_start = min(x.start for x in r.assignments if x.task_id == "b")
    ok("B 排在 A 之后", b_start >= a_end, f"A结束={a_end} B开始={b_start}")

# ---------------------------------------------------------------- 8. 可复现
r1 = plan([Task("a", "任务A", 90), Task("b", "任务B", 90)], week_start=WS)
r2 = plan([Task("a", "任务A", 90), Task("b", "任务B", 90)], week_start=WS)
sig1 = [(a.task_id, a.start) for a in r1.assignments]
sig2 = [(a.task_id, a.start) for a in r2.assignments]
ok("同一输入结果可复现", sig1 == sig2)

# ---------------------------------------------------------------- 9. 优先级
r = plan([Task("hi", "重要的", 60, priority=1),
          Task("lo", "次要的", 60, priority=-1)], week_start=WS)
ok("高优先级任务可行", r.feasible)
if r.feasible:
    hi = [a for a in r.assignments if a.task_id == "hi"][0]
    lo = [a for a in r.assignments if a.task_id == "lo"][0]
    ok("高优先级排得不晚于低优先级", hi.start <= lo.start,
       f"hi={hi.start} lo={lo.start}")

# ---------------------------------------------------------------- 10. 稳定性
pinned = T(3, 15)
r = plan([Task("a", "已确认的", 60, pinned_start=pinned)], week_start=WS)
ok("带既定时间的任务可行", r.feasible)
if r.feasible:
    ok("既定时间被尽量保留",
       r.assignments[0].start == pinned,
       f"实际 {r.assignments[0].start}")

# ---------------------------------------------------------------- 11. 不往过去排
# ★ 这条是实测发现的真 bug: 周三调用时计划把任务排到了本周一、周二（已过去）。
#   修法是把"当前时刻之前"整段封死。
now_midweek = T(2, 15)          # 周三 15:00
r = plan([Task("a", "任务A", 60), Task("b", "任务B", 60)],
         week_start=WS, not_before=now_midweek)
ok("带 not_before 时可行", r.feasible)
if r.feasible:
    earliest = min(a.start for a in r.assignments)
    ok("★ 不会把任务排到过去", earliest >= now_midweek,
       f"最早 {earliest} < now {now_midweek}")

# 不传 not_before 时保持旧行为（可复现，测试用）
r = plan([Task("a", "任务A", 60)], week_start=WS)
ok("不传 not_before 时不截断", r.feasible and r.assignments[0].start >= WS)

# not_before 落在周末深夜 -> 只剩很少时间, 应当仍然可行或明确不可行, 不能排到过去
late = T(6, 22)                 # 周日 22:00
r = plan([Task("a", "小任务", 30)], week_start=WS, not_before=late)
ok("周日深夜仍给出结果", isinstance(r.feasible, bool))
if r.feasible:
    ok("周日深夜排的时间也不在过去", r.assignments[0].start >= late,
       f"{r.assignments[0].start}")

# ---------------------------------------------------------------- 12. 起始日不是周一
# 默认起点改成"今天"之后, 星期窗口必须按真实星期几取, 不能按距起始日的偏移。
# 若错了, 从周日开始排会用到"周一"的窗口规则。
SUNDAY = datetime(2026, 11, 8)   # 周日
r = plan([Task("a", "周日任务", 60)], week_start=SUNDAY)
ok("从周日开始也能排", r.feasible)
if r.feasible:
    a = r.assignments[0]
    ok("周日排出来的确实是周日", a.start.date() == SUNDAY.date(),
       f"{a.start}")
    # 周日窗口是 09:00-12:00 / 14:00-21:00
    sod = a.start.hour * 60 + a.start.minute
    ok("用的是周日的时间窗口（不是周一的 8 点起）",
       sod >= 9 * 60, f"开始于 {a.start:%H:%M}")

# ---------------------------------------------------------------- 13. 默认起点
# ★ 这一条是被线上打脸才补的: 前面所有用例都显式传了 week_start,
#   于是"不传 week_start"的分支（里面用了 date.today()）从没被执行到,
#   直到真跑 /api/plan 才报 NameError: name 'date' is not defined。
r = plan([Task("a", "默认起点任务", 60)], not_before=datetime.now())
ok("不传 week_start 也能跑通", r.feasible)
if r.feasible:
    from datetime import datetime as _dt
    ok("默认起点不排到过去",
       r.assignments[0].start >= _dt.now().replace(second=0, microsecond=0),
       f"{r.assignments[0].start}")

# ---------------------------------------------------------------- 14. 固定时间点（用户报的"上课时间错误"）
# "明早八点上课" 的 08:00 是开始时间，不是"在此前做完"。fixed_start 必须落在 08:00。
FS = datetime(2026, 11, 2, 8, 0)
r = plan([Task("a", "上课", 90, fixed_start=FS, splittable=False)],
         week_start=WS)
ok("固定时间点可解", r.feasible)
if r.feasible:
    a = min(r.assignments, key=lambda x: x.start)
    ok("上课从 08:00 开始（不是在此前结束）",
       a.start == FS, f"{a.start}")

# ---------------------------------------------------------------- 15. 顺序依赖
# "上完课提醒我买菜" -> 买菜 must start after 上课 ends
r = plan([Task("a", "上课", 60, fixed_start=FS, splittable=False),
          Task("b", "买菜", 30, depends_on=("a",), splittable=False)],
         week_start=WS)
ok("带依赖可解", r.feasible)
if r.feasible:
    bk = [x for x in r.assignments if x.title == "买菜"]
    ok("依赖被满足：买菜在上课结束之后",
       bk and all(x.start >= FS + timedelta(minutes=60) for x in bk),
       f"{bk}")

print()
if FAILS:
    print(f"失败 {len(FAILS)}/{CHECKS}: {FAILS}")
    sys.exit(1)
print(f"规划器测试全部通过 ({CHECKS} 项)")
