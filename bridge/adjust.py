#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把"调整语句"解析成对**已有事项**的操作。

## 为什么需要它

二阶段的 M2 最初是这么做的：把"原始素材 + 追加的一句"拼起来**整体重抽**。
这在"追加一条新限制"时能work，但在最常见的"改某一项"上会翻车：

    原始: 下周一去菜市场买水果，去实验室完成实验，还需要玩游戏
    追加: 游戏时间放在晚上十点吧
    实际: 抽出 4 个事项，多了一个「游戏时间」—— 模型只会"提取任务"，
          没有"修改已有任务"这个概念

正确做法：**不重抽**。把追加文本解析成对已有事项的确定性操作
（改时间 / 删除 / 改时长），直接作用在上一版信封上。

这和一阶段"模型只做语义归一化、绝不计算日期"是同一条原则：
**能确定性处理的结构化指令，就不要交给模型**。
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- 中文时刻
CN_DIGIT = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
            "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

PERIOD = {
    "凌晨": 0, "早上": 0, "早晨": 0, "上午": 0,
    "中午": 1,        # 12 点区间，单独处理
    "下午": 12, "傍晚": 12, "晚上": 12, "夜里": 12, "晚": 12,
}


def cn_num(s: str) -> int | None:
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = CN_DIGIT.get(head, 1) if head else 1
        ones = CN_DIGIT.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return CN_DIGIT.get(s)


CLOCK_RX = re.compile(
    r"(?:(?P<period>凌晨|早上|早晨|上午|中午|下午|傍晚|晚上|夜里|晚)\s*)?"
    r"(?:(?P<h>\d{1,2})\s*[:：]\s*(?P<m>[0-5]\d)"
    r"|(?P<hcn>[零一二两三四五六七八九十\d]{1,3})\s*(?:点|时)"
    r"(?:(?P<half>半)|一刻|(?P<mcn>\d{1,2}|[零一二两三四五六七八九十]{1,3})分?)?)")


def parse_clock(text: str) -> tuple[int, int] | None:
    """从一段文字里解析出 (hour, minute)。解析不到或有多个候选就返回 None。

    支持："晚上十点" / "下午三点半" / "22:00" / "十点一刻" / "晚上10点"
    """
    found = []
    for m in CLOCK_RX.finditer(text):
        period = m.group("period")
        if m.group("h"):
            h = int(m.group("h"))
            mi = int(m.group("m"))
        else:
            h = cn_num(m.group("hcn"))
            if h is None:
                continue
            if m.group("half"):
                mi = 30
            elif m.group("mcn"):
                mi = cn_num(m.group("mcn"))
                if mi is None:
                    mi = 0
            elif "一刻" in m.group(0):
                mi = 15
            else:
                mi = 0

        if period:
            if period == "中午":
                if h < 11:
                    h = 12
            elif PERIOD.get(period, 0) == 12:
                if h < 12:
                    h += 12
        if not (0 <= h < 24 and 0 <= mi < 60):
            continue
        found.append((h, mi))

    if len(found) != 1:
        return None
    return found[0]


def fmt_clock(hm: tuple[int, int]) -> str:
    return f"{hm[0]:02d}:{hm[1]:02d}"


# ---------------------------------------------------------------- 操作模式
# 1) 改时间："游戏时间放在晚上十点" / "把游戏放到 22:00" / "游戏改到下午三点"
#    抓法：把「时间/改/放/安排/挪/调」这类动词前面的部分当目标，后面的时刻当时刻
SET_TIME_RX = re.compile(
    r"(?:把|将)?\s*(?P<target>[^，。；,;:：]{1,12}?)\s*"
    r"(?:的)?(?:时间|时段)?\s*"
    r"(?:改到|改成|改为|改在|放到|放在|放|安排到|安排在|安排|挪到|挪|调到|调在|定在)\s*"
    r"(?P<rest>[^，。；,;]{1,20})")

# 2) 删除："游戏不用了" / "把游戏去掉" / "取消 实验"
REMOVE_RX = re.compile(
    r"(?:把|将)?\s*(?P<target>[^，。；,;:：]{1,12}?)\s*"
    r"(?:就)?(?:不用了|不用做|不做了|不要了|去掉|取消|删掉|删除|砍掉)")

# 3) 改时长："游戏改成半小时" 这类先不处理，避免和 1) 冲突

# 目标里常见的垃圾词，去掉后再匹配
STOP_WORDS = ("的", "这个", "那个", "任务", "事项", "时间", "时段")


def _clean_target(s: str) -> str:
    s = re.sub(r"^(把|将|那|这|就)\s*", "", s.strip())
    for w in STOP_WORDS:
        if s.endswith(w) and len(s) > len(w):
            s = s[: -len(w)]
    return s.strip()


def _match_target(target: str, titles: list[str]) -> list[int]:
    """把目标词匹配到已有事项。返回命中的下标（可能 0/1/多个）。

    用"互相包含"判断，因为模型抽的标题往往比用户口语更完整：
        用户说"游戏"  <->  模型抽出"玩游戏"
    """
    t = _clean_target(target)
    if not t:
        return []
    hits = []
    for i, title in enumerate(titles):
        if not title:
            continue
        if t in title or title in t:
            hits.append(i)
    if hits:
        return hits

    # 单字唯一命中的兜底：用户说"会议"、模型抽的是"开会" —— 没有公共子串，
    # 但共享"会"。只在"恰好**一条**事项共享字符"时才采用，避免乱配。
    best = [i for i, title in enumerate(titles)
            if title and (set(t) & set(title))]
    if len(best) == 1:
        return best
    return []


# 日期表达（只抓"说法"，真正的解析交给 planning.resolve_deadline）
DATE_EXPR_RX = re.compile(
    r"(?:下下|下|这|本|上)?周[一二三四五六日天]"
    r"|今天|明天|后天|大后天"
    r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}"
    r"|\d{1,2}\s*[-/月]\s*\d{1,2}\s*[日号]?")


def _find_date_expr(text: str) -> str | None:
    m = DATE_EXPR_RX.search(text or "")
    return re.sub(r"\s+", "", m.group(0)) if m else None


def parse_adjustment(text: str, items: list[dict]) -> dict | None:
    """解析调整语句。返回 {"ops": [...]}，解析不了返回 None。

    ops 的元素：
      {"kind": "set_time", "idx": i, "time": "22:00"}           改时刻
      {"kind": "set_time", "idx": i, "date_expr": "周五"}        改日期
      {"kind": "set_time", "idx": i, "time": "15:00", "date_expr": "周五"}  两者都改
      {"kind": "remove",   "idx": i}
    """
    if not text or not items:
        return None
    titles = [str(it.get("title") or "") for it in items]
    ops: list[dict] = []
    used: set[int] = set()

    # 删除优先（"游戏不用了" 里也含"游戏"，先判删除）
    for m in REMOVE_RX.finditer(text):
        hits = _match_target(m.group("target"), titles)
        if len(hits) == 1 and hits[0] not in used:
            used.add(hits[0])
            ops.append({"kind": "remove", "idx": hits[0]})

    for m in SET_TIME_RX.finditer(text):
        target = m.group("target")
        hits = _match_target(target, titles)
        if len(hits) != 1 or hits[0] in used:
            continue
        rest = m.group("rest")
        clock = parse_clock(rest)
        if clock is None:
            # 时刻可能写在目标前面："晚上十点玩游戏" 这种，再试一次
            clock = parse_clock(m.group(0))
        dexpr = _find_date_expr(rest) or _find_date_expr(m.group(0))
        if clock is None and dexpr is None:
            continue
        used.add(hits[0])
        op = {"kind": "set_time", "idx": hits[0]}
        if clock is not None:
            op["time"] = fmt_clock(clock)
        if dexpr is not None:
            op["date_expr"] = dexpr
        ops.append(op)

    if not ops:
        return None
    return {"ops": ops}


def describe(ops: list[dict], items: list[dict]) -> list[str]:
    """给用户看的中文说明。"""
    out = []
    for op in ops:
        i = op.get("idx")
        title = items[i].get("title") if isinstance(i, int) and i < len(items) else "?"
        if op["kind"] == "set_time":
            what = []
            if op.get("time"):
                what.append(op["time"])
            if op.get("date_expr"):
                what.insert(0, op["date_expr"])
            out.append(f"把「{title}」改到 {' '.join(what)}".strip())
        elif op["kind"] == "remove":
            out.append(f"去掉「{title}」")
    return out


def apply_ops(env: dict, ops: list[dict], prev_assignments: list[dict],
              today=None, now=None) -> tuple[dict, dict, list[str]]:
    """把调整操作作用到信封上。

    返回 (新信封, {新下标: 硬锁定的开始时间}, 中文说明列表)

    "改时间"的日期怎么定：沿用**上一版计划里这一项的日期**（用户说的是改时刻，
    不是改天）。如果那个日期已经过去，就用今天。
    """
    from datetime import date, datetime, time

    today = today or date.today()
    now = now or datetime.now()

    items = [dict(it) for it in (env.get("items") or [])]
    prev_day = {}
    for a in (prev_assignments or []):
        t = str(a.get("title") or "")
        s = str(a.get("start") or "")
        if t and s and t not in prev_day:
            try:
                prev_day[t] = datetime.fromisoformat(s)
            except ValueError:
                pass

    removed: set[int] = set()
    fixed_raw: dict[int, datetime] = {}
    for op in ops:
        i = op.get("idx")
        if not isinstance(i, int) or not (0 <= i < len(items)):
            continue
        if op["kind"] == "remove":
            removed.add(i)
        elif op["kind"] == "set_time":
            title = str(items[i].get("title") or "")
            base = prev_day.get(title)
            # 日期：显式给了就用它；否则沿用上一版那一项的日期
            if op.get("date_expr"):
                from planning import resolve_deadline
                d = resolve_deadline(op["date_expr"], today) or (base.date() if base else today)
            else:
                d = base.date() if base else today
            # 时刻：给了就换；没给（只说改日期）就沿用上一版的时刻
            if op.get("time"):
                hh, mm = (int(x) for x in op["time"].split(":"))
            elif base:
                hh, mm = base.hour, base.minute
            else:
                hh, mm = 9, 0
            dt = datetime.combine(d, time(hh, mm))
            # 没显式给日期时，如果那个时刻已经过了，顺延到下一个可排的时刻
            if dt < now and not op.get("date_expr"):
                dt = datetime.combine(today, time(hh, mm))
                if dt < now:
                    dt = dt + __import__("datetime").timedelta(days=1)
            fixed_raw[i] = dt

            # ★ 用户把事项推迟到自己的截止之后了 —— 旧截止已经作废。
            #   实测："周四要交报告" + "把报告改到周五下午三点" -> 硬指定与
            #   原截止冲突，整个计划不可行（退回软约束后落到"现在"）。
            #   用户既然明确说了新时间，就以新时间为准，清掉过期的截止。
            it = items[i]
            if it.get("deadline_date"):
                from planning import resolve_deadline, resolve_time
                dl = resolve_deadline(it.get("deadline_date"), today)
                if dl is not None:
                    dlt = resolve_time(it.get("deadline_time"))
                    dl_dt = datetime.combine(
                        dl, dlt or time(23, 59))
                    if dt > dl_dt:
                        it.pop("deadline_date", None)
                        it.pop("deadline_time", None)

    # 重建 items，并做旧下标 -> 新下标映射
    new_items, idx_map = [], {}
    for i, it in enumerate(items):
        if i in removed:
            continue
        idx_map[i] = len(new_items)
        new_items.append(it)

    fixed = {idx_map[i]: dt for i, dt in fixed_raw.items() if i in idx_map}
    env2 = dict(env)
    env2["items"] = new_items
    return env2, fixed, describe(ops, items)


if __name__ == "__main__":
    import sys
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    items = [{"title": "去菜市场买水果"}, {"title": "完成实验"}, {"title": "玩游戏"}]
    cases = [
        "游戏时间放在晚上十点吧。",
        "把游戏放到 22:00",
        "游戏改到下午三点",
        "实验不用了",
        "把买水果去掉",
        "周三上午别排东西",          # 不是调整，应返回 None
        "再加一个写周报的任务",       # 不是调整，应返回 None
    ]
    for c in cases:
        r = parse_adjustment(c, items)
        print(f"{c}")
        print(f"  -> {r}")
        if r:
            print(f"     {describe(r['ops'], items)}")
