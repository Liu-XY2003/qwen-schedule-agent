#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定性规则层的单元测试。

规则层是纯函数、不依赖模型, 所以必须严格测透 —— 它是"模型算不准时"的兜底,
一旦它有 bug, 会把模型本来对的答案改错。
"""
from __future__ import annotations

import sys

sys.path.insert(0, __file__.rsplit("\\", 1)[0] if "\\" in __file__ else ".")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import rules  # noqa: E402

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


# ---------------------------------------------------------------- keep_free
KF = lambda s: rules.find_keep_free(s)

eq("周三上午别排", KF("周三上午别给我排东西"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE", "start": "08:00", "end": "12:00"}])
eq("周五晚上绝对不要排", KF("周五晚上绝对不要排事"),
   [{"kind": "keep_free", "weight": "hard", "day": "FR", "start": "19:00", "end": "22:00"}])
eq("尽量别在周日下午（后缀式）",
   KF("尽量别在周日下午安排任务"),
   [{"kind": "keep_free", "weight": "hard", "day": "SU", "start": "13:30", "end": "18:00"}])
eq("不带时段的整天", KF("周日别给我排东西"),
   [{"kind": "keep_free", "weight": "hard", "day": "SU", "start": "00:00", "end": "23:59"}])
eq("下午", KF("周三下午别安排"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE", "start": "13:30", "end": "18:00"}])
eq("没有约束时返回空", KF("这周把实验报告写完"), [])
eq("普通句子不误报", KF("周五要交报告"), [])
# 去重：同一约束说两遍只留一条
eq("重复约束去重", len(KF("周三上午别排东西，周三上午别排。")), 1)

# ---------------------------------------------------------------- 时长
D = rules.find_durations
eq("两小时", D("大概两小时"), [120])
eq("四小时", D("要四小时"), [240])
eq("半小时", D("半小时就行"), [30])
eq("一个半小时", D("一个半小时"), [90])
# ★ 这两个是离线校验 636 条明说时长的事项时暴露的：错的 100% 是这两类
eq("★ 小数写法 1.5 小时", D("要1.5 小时"), [90])
eq("★ 小数写法 2.5 小时", D("大概2.5 小时左右"), [150])
eq("★ 两个半小时", D("要两个半小时"), [150])
eq("★ 三个半小时", D("三个半小时吧"), [210])
eq("45 分钟", D("45 分钟"), [45])
eq("二十分钟", D("二十分钟"), [20])
eq("3 小时", D("3 小时左右"), [180])
eq("5 小时", D("至少五小时"), [300])
eq("一刻钟", D("一刻钟"), [15])
eq("没有时长", D("把报告写完"), [])
eq("0.5 小时", D("0.5 小时"), [30])

# ---------------------------------------------------------------- 日期 / 时刻
DT = rules.find_date_time
eq("周五 + 18:00", DT("周五 18:00 前交"), ("周五", "18:00"))
# 中文时刻现在也认了（用户报的"明早八点上课"）：之前 "下午两点" 会返回 None
eq("下周三 + 中文时刻", DT("下周三下午两点"), ("下周三", "14:00"))
eq("11-07", DT("11-07 之前"), ("11-07", None))
eq("11月7号", DT("11月7号交"), ("11月7号", None))
eq("明天", DT("明天中午前"), ("明天", None))
eq("没有日期", DT("把报告写完"), (None, None))
eq("中文时间（下午两点）", DT("下午两点开会"), (None, "14:00"))
eq("明早八点", DT("明早八点上课"), ("明天", "08:00"))
eq("今晚", DT("今晚回家"), ("今天", None))

# ---------------------------------------------------------------- 区间抹除
eq("抹除区间", rules.blank_spans("abcdef", [(1, 3)]), "a  def")
eq("空区间不炸", rules.blank_spans("abc", []), "abc")

# ---------------------------------------------------------------- augment
TEXT = "周三上午别给我排东西，把实验报告写完，四小时。周五 18:00 前交周报。"
MODEL = {"status": "ok",
         "items": [{"title": "实验报告", "duration_min": 60},
                   {"title": "周报", "duration_min": 30}],
         "constraints": []}
out = rules.augment(MODEL, TEXT)
eq("augment: 时长被规则纠正", out["items"][0]["duration_min"], 240)
eq("augment: 截止被规则补上", out["items"][1].get("deadline_date"), "周五")
eq("augment: 时刻被规则补上", out["items"][1].get("deadline_time"), "18:00")
eq("augment: 约束被规则抽到", out["constraints"],
   [{"kind": "keep_free", "weight": "hard", "day": "WE", "start": "08:00", "end": "12:00"}])
eq("augment: 条数不变", len(out["items"]), 2)
eq("augment: 标题不变", [i["title"] for i in out["items"]], ["实验报告", "周报"])

# ★ 关键回归: 约束里的"周三"不能跑到事项的截止日期上
eq("augment: 约束的星期不污染事项", out["items"][0].get("deadline_date"), None)

# ---- 非 ok 状态原样返回 ----
for st in ("reject", "clarify"):
    e = {"status": st, "items": [], "constraints": []}
    eq(f"augment: {st} 原样返回", rules.augment(e, "随便什么"), e)

# ---- 原始对象不被修改（纯函数）----
MODEL2 = {"status": "ok", "items": [{"title": "实验报告", "duration_min": 60}],
          "constraints": []}
rules.augment(MODEL2, "实验报告要四小时")
eq("augment: 不修改入参", MODEL2["items"][0]["duration_min"], 60)

# ---- 回归: 间隙不能跨标点（会把约束安到无关的星期上 / 丢掉时段）
eq("★ 跨越逗号误匹配（周四 vs 周二）",
   rules.find_keep_free("下下周四之前弄完，然后周二上午绝对不要排事"),
   [{"kind": "keep_free", "weight": "hard", "day": "TU",
     "start": "08:00", "end": "12:00"}])

eq("★ 跨越全角冒号会丢时段（聊天记录）",
   rules.find_keep_free("计算机网络，截止这周三 组长：周三晚上别安排任何事"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE",
     "start": "19:00", "end": "22:00"}])

# ---- 回归: 日期与"别排"被逗号分开（真实场景测试发现的缺口）
eq("★ 日期和否定被逗号隔开",
   rules.find_keep_free("周三下午要去医院复查，别给我排东西；周一要交材料，大概一小时"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE",
     "start": "13:30", "end": "18:00"}])
# 同一句里有"周X"但没有否定词 -> 不该当约束
eq("有周X但没有否定词 -> 不是约束",
   rules.find_keep_free("周五前把报告交上去"),
   [])
eq("有周X也有否定词但在别句 -> 不跨句",
   rules.find_keep_free("周三要去医院。谢谢，别客气。"),
   [])

# ---- 回归: 一句话里用逗号并列多个事项，规则不能把第一个日期/时长套给所有事项
# 真实场景测试发现的：模型原始输出 30/60/180 是对的，规则层却全改成 180、截止全变周一
_multi = {
    "status": "ok",
    "items": [
        {"title": "周报", "duration_min": 30, "deadline_date": "周一上午"},
        {"title": "需求评审会", "duration_min": 60, "deadline_date": "周二下午",
         "deadline_time": "14:00"},
        {"title": "方案初稿", "duration_min": 180, "deadline_date": "周四前"},
    ],
    "constraints": [],
}
_mo = rules.augment(
    _multi,
    "周一上午要交周报，周二下午两点和客户开需求评审会，周四前把方案初稿写完，大概三小时")
eq("逗号并列多事项: 周报时长保持 30", _mo["items"][0]["duration_min"], 30)
eq("逗号并列多事项: 需求评审会时长保持 60", _mo["items"][1]["duration_min"], 60)
eq("逗号并列多事项: 方案初稿时长 180", _mo["items"][2]["duration_min"], 180)
eq("逗号并列多事项: 方案初稿日期 周四", _mo["items"][2]["deadline_date"], "周四")
# "周二下午两点开会" 的 14:00 是**开始时间**，不是截止 —— 应进 fixed_start_*
eq("需求评审会 14:00 是固定开始（不是截止）",
   (_mo["items"][1].get("fixed_start_date"),
    _mo["items"][1].get("fixed_start_time")), ("周二", "14:00"))
eq("需求评审会不再有 deadline_time",
   _mo["items"][1].get("deadline_time"), None)

# ---- 用户报的场景：明早八点上课（中文时刻 + 明早） / 上完课提醒我买菜（依赖）
_lesson = rules.augment(
    {"status": "ok",
     "items": [
         {"title": "买菜", "duration_min": 30},
         {"title": "晚饭", "duration_min": 30},
         {"title": "回家", "duration_min": 30},
         {"title": "上课", "duration_min": 60},
     ],
     "constraints": []},
    "近两日计划如下：今晚回家，明天晚饭做鱼肉，明早八点上课，上完课提醒我买菜。")
_lesson_items = {it["title"]: it for it in _lesson["items"]}
eq("★ 明早八点上课 -> 明天 08:00 固定开始",
   (_lesson_items["上课"].get("fixed_start_date"),
    _lesson_items["上课"].get("fixed_start_time")), ("明天", "08:00"))
eq("★ 上完课提醒我买菜 -> 买菜依赖上课",
   _lesson_items["买菜"].get("depends_on"), ["上课"])
eq("回家不被误加依赖", _lesson_items["回家"].get("depends_on"), None)
eq("晚饭不被误加依赖", _lesson_items["晚饭"].get("depends_on"), None)


# ---- 回归: 模型给的约束必须能落地, 否则是编的
def _aug(cons, text):
    e = {"status": "ok",
         "items": [{"title": "读论文", "duration_min": 60}],
         "constraints": cons}
    return rules.augment(e, text)["constraints"]


eq("★ 凭空编的约束会被丢掉",
   _aug([{"kind": "keep_free", "weight": "hard", "day": "WE",
          "start": "08:00", "end": "12:00"}],
        "读论文一小时"),
   [])
eq("原文里有依据的模型约束会保留",
   _aug([{"kind": "keep_free", "weight": "hard", "day": "WE",
          "start": "08:00", "end": "12:00"}],
        "周三上午别排东西，读论文一小时"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE",
     "start": "08:00", "end": "12:00"}])
eq("规则抽到约束时以规则为准",
   _aug([{"kind": "keep_free", "weight": "soft", "day": "MO",
          "start": "00:00", "end": "23:59"}],
        "周三上午别排东西"),
   [{"kind": "keep_free", "weight": "hard", "day": "WE",
     "start": "08:00", "end": "12:00"}])

print()
if FAILS:
    print(f"失败 {len(FAILS)}/{CHECKS}: {FAILS}")
    sys.exit(1)
print(f"规则层测试全部通过 ({CHECKS} 项)")
