#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多轮"调整语句"解析的测试。

这个模块是 M2 的一个补救：最初把"原始素材 + 追加的一句"拼起来整体重抽，
结果用户说"游戏时间放在晚上十点"，模型把它当成了**新任务「游戏时间」**。
根因是抽取模型只会"从文本里提取任务"，没有"修改已有任务"的概念。

修法：用确定性规则把追加文本解析成对已有事项的操作，不重抽。
这组测试锁住的就是那个用户报告的场景。
"""
from __future__ import annotations

import sys
from datetime import date, datetime

sys.path.insert(0, __file__.rsplit("\\", 1)[0] if "\\" in __file__ else ".")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import adjust  # noqa: E402

CHECKS = 0
FAILS: list[str] = []


def eq(name, got, want):
    global CHECKS
    CHECKS += 1
    if got == want:
        print(f"OK   {name}")
    else:
        print(f"FAIL {name}\n     got={got!r}\n    want={want!r}")
        FAILS.append(name)


ITEMS = [{"title": "去菜市场买水果"}, {"title": "完成实验"}, {"title": "玩游戏"}]

# ---------------------------------------------------------------- 时刻解析
C = adjust.parse_clock
eq("晚上十点", C("晚上十点"), (22, 0))
eq("下午三点", C("下午三点"), (15, 0))
eq("上午九点", C("上午九点"), (9, 0))
eq("中午十二点", C("中午十二点"), (12, 0))
eq("22:00", C("22:00"), (22, 0))
eq("三点半", C("下午三点半"), (15, 30))
eq("十点一刻", C("十点一刻"), (10, 15))
eq("晚上10点", C("晚上10点"), (22, 0))
eq("没有时刻", C("随便吧"), None)
eq("多个时刻 -> 返回 None", C("下午三点到晚上十点"), None)

# ---------------------------------------------------------------- 用户报告的场景
P = adjust.parse_adjustment
eq("★ 游戏时间放在晚上十点（用户报的 bug）",
   P("游戏时间放在晚上十点吧。", ITEMS),
   {"ops": [{"kind": "set_time", "idx": 2, "time": "22:00"}]})

eq("把游戏放到 22:00",
   P("把游戏放到 22:00", ITEMS),
   {"ops": [{"kind": "set_time", "idx": 2, "time": "22:00"}]})

eq("实验改到下午三点",
   P("实验改到下午三点", ITEMS),
   {"ops": [{"kind": "set_time", "idx": 1, "time": "15:00"}]})

eq("★ 实验不用了（删除）",
   P("实验不用了", ITEMS),
   {"ops": [{"kind": "remove", "idx": 1}]})

eq("★ 把买水果去掉（删除，模糊匹配）",
   P("把买水果去掉", ITEMS),
   {"ops": [{"kind": "remove", "idx": 0}]})

# 不是调整语句 -> 必须返回 None，让调用方退回整体重抽
eq("新增限制不是调整", P("周三上午别排东西", ITEMS), None)
eq("新增任务不是调整", P("再加一个写周报的任务", ITEMS), None)
eq("空文本", P("", ITEMS), None)
eq("没有已有事项", P("游戏时间放在晚上十点", []), None)

# 匹配不到任何已有事项 -> None
eq("目标不存在", P("看电影时间放在晚上十点", ITEMS), None)

# 目标同时命中多项 -> 宁可放弃也不猜
AMB = [{"title": "写报告"}, {"title": "报告归档"}]
eq("目标模糊命中多项 -> None", P("报告时间放在晚上十点", AMB), None)

# ---------------------------------------------------------------- 应用操作
TODAY = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 10, 0)
ENV = {"status": "ok", "items": [dict(it) for it in ITEMS], "constraints": []}
PREV = [
    {"title": "去菜市场买水果", "start": "2026-12-14T15:00:00",
     "end": "2026-12-14T17:00:00", "chunk": 0},
    {"title": "完成实验", "start": "2026-12-14T17:00:00",
     "end": "2026-12-14T19:00:00", "chunk": 0},
    {"title": "玩游戏", "start": "2026-12-15T08:00:00",
     "end": "2026-12-15T09:00:00", "chunk": 0},
]

env2, fixed, desc = adjust.apply_ops(
    ENV, [{"kind": "set_time", "idx": 2, "time": "22:00"}], PREV,
    today=TODAY, now=NOW)
eq("apply: 事项数不变", len(env2["items"]), 3)
eq("★ apply: 沿用上一版那一天的日期",
   fixed.get(2), datetime(2026, 12, 15, 22, 0))
eq("apply: 说明文字", desc, ["把「玩游戏」改到 22:00"])
eq("apply: 不修改入参", len(ENV["items"]), 3)

env3, fixed3, desc3 = adjust.apply_ops(
    ENV, [{"kind": "remove", "idx": 1}], PREV, today=TODAY, now=NOW)
eq("apply: 删除后事项数", len(env3["items"]), 2)
eq("apply: 删除后标题", [i["title"] for i in env3["items"]],
   ["去菜市场买水果", "玩游戏"])
eq("apply: 删除项不产生 fixed", fixed3, {})
eq("apply: 删除的说明", desc3, ["去掉「完成实验」"])

# 时刻已过 -> 挪到今天或明天
env4, fixed4, _ = adjust.apply_ops(
    ENV, [{"kind": "set_time", "idx": 2, "time": "08:00"}],
    [{"title": "玩游戏", "start": "2026-12-14T08:00:00"}],
    today=TODAY, now=NOW)
eq("★ 指定时刻已过去 -> 顺延", fixed4.get(2), datetime(2026, 12, 14, 8, 0))

# ---------------------------------------------------------------- 改日期（真实测试发现的缺口）
# 注意：要用含「报告」的事项集（ITEMS2 里有「交报告」）。
# 一开始写成 ITEMS（买菜/实验/游戏）—— 那是测试写错，不是代码问题。
ITEMS2 = [{"title": "开会"}, {"title": "交报告"}, {"title": "健身"}]
eq("★ 改日期+时间: 把报告改到周五下午三点",
   P("把报告改到周五下午三点", ITEMS2),
   {"ops": [{"kind": "set_time", "idx": 1, "time": "15:00", "date_expr": "周五"}]})
eq("★ 只改日期",
   P("报告改到周五", ITEMS2),
   {"ops": [{"kind": "set_time", "idx": 1, "date_expr": "周五"}]})
eq("改成 也要认",
   P("报告改成明天上午十点", ITEMS2),
   {"ops": [{"kind": "set_time", "idx": 1, "time": "10:00", "date_expr": "明天"}]})

# 只有日期没有时刻时，沿用上一版的时刻
env5, fixed5, _ = adjust.apply_ops(
    ENV, [{"kind": "set_time", "idx": 2, "date_expr": "周五"}], PREV,
    today=TODAY, now=NOW)
eq("apply: 只给日期时沿用原时刻",
   fixed5.get(2), datetime(2026, 12, 18, 8, 0))

# 日期+时刻都给了
env6, fixed6, _ = adjust.apply_ops(
    ENV, [{"kind": "set_time", "idx": 2, "time": "15:00", "date_expr": "周五"}],
    PREV, today=TODAY, now=NOW)
eq("apply: 日期+时刻都用新的", fixed6.get(2), datetime(2026, 12, 18, 15, 0))

# ---------------------------------------------------------------- 目标模糊匹配
# 用户说"会议"，模型抽的是"开会" —— 没有公共子串，但共享「会」。
eq("★ 会议 -> 开会（单字唯一命中）",
   P("会议改到周四上午九点", ITEMS2),
   {"ops": [{"kind": "set_time", "idx": 0, "time": "09:00", "date_expr": "周四"}]})
# 目标同时命中多项时必须放弃（不猜）
ITEMS3 = [{"title": "看电影"}, {"title": "看牙医"}]
eq("目标命中多项 -> None", P("看改到九点", ITEMS3), None)

# ---------------------------------------------------------------- 改期撞上旧截止
# 实测："下周四要交报告两小时" + "把报告改到下周五下午三点"：
#   新时间晚于旧截止 -> 硬指定与截止冲突 -> 计划不可行 -> 退回软约束 -> 落到"现在"
#   用户既然明确说了新时间，旧截止就该作废。
ENV_DL = {"status": "ok",
          "items": [{"title": "交报告", "duration_min": 120,
                     "deadline_date": "下周四"}],
          "constraints": []}
PREV_DL = [{"title": "交报告", "start": "2026-12-17T09:00:00",
            "end": "2026-12-17T11:00:00"}]
env7, fixed7, _ = adjust.apply_ops(
    ENV_DL, [{"kind": "set_time", "idx": 0, "time": "15:00",
              "date_expr": "下周五"}], PREV_DL,
    today=date(2026, 12, 15), now=datetime(2026, 12, 15, 18, 0))
eq("★ 改期晚于旧截止 -> 旧截止被清掉",
   env7["items"][0].get("deadline_date"), None)
eq("★ 改期后的时间仍然是 下周五 15:00",
   fixed7.get(0), datetime(2026, 12, 25, 15, 0))
eq("原入参不被修改", ENV_DL["items"][0].get("deadline_date"), "下周四")

# 改期没超过截止时，截止应当保留
ENV_DL2 = {"status": "ok",
           "items": [{"title": "交报告", "duration_min": 120,
                      "deadline_date": "下周五"}],
           "constraints": []}
env8, _, _ = adjust.apply_ops(
    ENV_DL2, [{"kind": "set_time", "idx": 0, "time": "10:00",
               "date_expr": "下周三"}], PREV_DL,
    today=date(2026, 12, 15), now=datetime(2026, 12, 15, 18, 0))
eq("改期未超过截止 -> 截止保留",
   env8["items"][0].get("deadline_date"), "下周五")

print()
if FAILS:
    print(f"失败 {len(FAILS)}/{CHECKS}: {FAILS}")
    sys.exit(1)
print(f"调整解析测试全部通过 ({CHECKS} 项)")
