#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定性规则抽取: 把"模型不擅长但规则很擅长"的部分从模型手里拿回来。

## 为什么需要这一层

留出测试集上 4B 基座的逐字段表现（见 docs/extraction-benchmark.md）:
    status      95.0%
    item F1      0.926
    duration     87.0%
    deadline     52.6%
    keep_free    30.6%   ← 最差

但问题是: **约束和日期其实高度规则化**。
    "周三上午别给我排东西"  → keep_free WE 08:00-12:00
    "周五 18:00 前交"       → deadline 周五, 18:00
    "大概四小时"            → 240 分钟
这些用正则的准确率远高于 30.6%。让模型去做它本来就不擅长的事，
只会把整体准确率拖下去。

## 与模型的分工

    模型  : 理解语义、判断该不该拒答、抽出"有哪几件事"（这些规则做不了）
    规则  : 补齐/校正 结构化的字段（时长、日期说法、排期约束）

这和一阶段"模型只做语义归一化、绝不计算日期"是同一条原则的延伸。

## 用法

    from rules import augment
    env = augment(model_env, text)     # 返回补全后的信封
"""
from __future__ import annotations

import re

WD = {"一": "MO", "二": "TU", "三": "WE", "四": "TH", "五": "FR",
      "六": "SA", "日": "SU", "天": "SU"}

# 时段 -> (start, end)，与 planner.DEFAULT_WINDOWS 对齐
SLOTS = {
    "上午": ("08:00", "12:00"), "早上": ("08:00", "12:00"), "早晨": ("08:00", "12:00"),
    "中午": ("12:00", "13:30"), "下午": ("13:30", "18:00"),
    "傍晚": ("18:00", "19:00"), "晚上": ("19:00", "22:00"), "夜里": ("19:00", "22:00"),
    "全天": ("00:00", "23:59"), "整天": ("00:00", "23:59"),
}

# ---- 约束: 「周三上午别排东西」/「别在周日下午安排任务」
#
# ★ 中间那段间隙必须**排除逗号、冒号**并限制得很短。
#   早先写成 [^。；;\n]{0,14}?，惰性但能跨过标点 —— 踩过两次：
#   · "下下周四之前弄完，然后周二上午绝对不要排事"：从"周四"吃到后面的
#     "绝对不"，把约束错安到周四头上
#   · 聊天记录 "组长：周三晚上别安排任何事"：从上一个"周三"（"截止这周三"）
#     跨过"组长："吃到这里，认出了约束但**丢了"晚上"这个时段**
#   所以间隙里不允许出现任何分隔标点。
KF_PREFIX = re.compile(
    r"周(?P<wd>[一二三四五六日天])\s*(?P<slot>上午|早上|早晨|中午|下午|傍晚|晚上|夜里|全天|整天)?"
    r"[^。；;，,：:\n]{0,8}?(?P<neg>别|不要|不排|别排|空着|绝对不|留给|不能排)")
KF_SUFFIX = re.compile(
    r"别(?:在|把)?\s*周(?P<wd>[一二三四五六日天])\s*"
    r"(?P<slot>上午|早上|早晨|中午|下午|傍晚|晚上|夜里|全天|整天)?"
    r"[^。；;，,：:\n]{0,6}?(?:排|安排|占)")

HARD_WORDS = ("绝对", "必须", "一定", "别")
SOFT_WORDS = ("尽量", "最好", "能不", "如果可以")

# 句子级约束兜底用：句中含否定（"别…排" / "不要…排" / "空着"）即认为在表达限制。
# 需要和"周X(+时段)"出现在同一句里，所以跨句不会误判。
NEG_CLAUSE = re.compile(
    r"(?:别|不要|不能|绝对不|不许)[^。；;\n]{0,10}?(?:排|安排|占)|空着")

# ---- 时长: 「四小时」「半小时」「一个半小时」「两个半小时」「1.5 小时」「45 分钟」
CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
          "七": 7, "八": 8, "九": 9, "十": 10}
#
# ★ 顺序不能乱：先具体后笼统。
#   踩过的两个坑（离线校验 636 条明说时长的事项，错的 100% 是这两类）：
#     · "2.5 小时"  -> 被抽成 300。因为 \d+ 只吃到 "2"，后面看到 "." 匹配不上，
#                      正则引擎往后挪一格，把 "5 小时" 当成了整体。
#     · "两个半小时" -> 被抽成 30。只认了尾巴上的 "半小时"，前面的"两个"丢了。
#   所以：带小数的写法要排在纯中文数字之前，"X个半小时" 要单独一条。
DUR_RX = re.compile(
    r"(?P<cnhalf>(?P<cnfeat>[一二两三四五六七八九十\d]+)\s*个\s*半\s*(?:个)?\s*小时)"
    r"|(?P<dec>\d+(?:\.\d+)?)\s*(?:个)?\s*(?:小时|钟头)"
    r"|(?P<cn>[一二两三四五六七八九十]+)\s*(?:个)?\s*(?:小时|钟头)"
    r"|(?P<half>半\s*(?:个)?\s*小时)"
    r"|(?P<min>\d+|[一二两三四五六七八九十]+)\s*(?:分钟|分)")
QUARTER_RX = re.compile(r"一刻钟?|一刻")

# ---- 日期说法（只抓"表达"，不解析成绝对日期）
DATE_RX = re.compile(
    r"(?:今早|今晨|今晚|今夜|明早|明晨|明晚|明夜|明儿"
    r"|(?:下下|下|这|本|上)?周[一二三四五六日天]"
    r"|\d{1,2}\s*[-/月]\s*\d{1,2}\s*[日号]?"
    r"|今天|明天|后天|大后天)")
TIME_RX = re.compile(r"(?<!\d)([01]?\d|2[0-3])\s*[:：]\s*([0-5]\d)(?!\d)")

# "明早/今晚" 这类说法统一成 planning.resolve_deadline 认识的词
_DAY_WORD = {
    "今早": "今天", "今晨": "今天", "今晚": "今天", "今夜": "今天",
    "明早": "明天", "明晨": "明天", "明晚": "明天", "明夜": "明天", "明儿": "明天",
}
# 出现在分句里就说明是"截止"而不是"固定时间点"
DEADLINE_MARK = re.compile(r"前|截止|之前|以前")
# 顺序依赖的引导词："上完课…""写完报告…"
DEP_MARK = re.compile(r"(?:上完|做完|写完|开完|吃完|考完|练完|看完|忙完|结束)")


def cn_to_int(s: str) -> int | None:
    """中文数字 -> 整数。要处理 "二十"/"三十"/"十五" 这种带"十"的写法。

    第一版只查 CN_NUM 字典, "二十分钟" 直接返回 None —— 而这是最常见的口语时长之一。
    """
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = CN_NUM.get(head, 1) if head else 1
        ones = CN_NUM.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return CN_NUM.get(s)


def _dur_from_match(m: re.Match) -> int | None:
    """把正则匹配到的一段时长表达换算成分钟。分支顺序与 DUR_RX 一致。"""
    # "两个半小时" / "一个半小时" -> N 小时 + 30 分钟
    if m.group("cnhalf"):
        v = cn_to_int(m.group("cnfeat"))
        return v * 60 + 30 if v else None
    # "1.5 小时" / "2 小时"
    if m.group("dec"):
        try:
            return int(round(float(m.group("dec")) * 60))
        except ValueError:
            return None
    # "两小时" / "四十五分钟" 之类的中文数字
    if m.group("cn"):
        v = cn_to_int(m.group("cn"))
        return v * 60 if v else None
    # 光一个"半小时"
    if m.group("half"):
        return 30
    if m.group("min"):
        return cn_to_int(m.group("min"))
    return None


def find_durations(clause: str) -> list[int]:
    out = []
    for m in DUR_RX.finditer(clause):
        d = _dur_from_match(m)
        if d:
            out.append(d)
    if not out and QUARTER_RX.search(clause):
        out.append(15)
    return out


def split_clauses(text: str) -> list[str]:
    parts = re.split(r"[\n；;。]|。另外，?|，然后|^\s*\d+[\)）]", text, flags=re.M)
    return [p.strip(" ，,：:。") for p in parts if p.strip(" ，,：:。")]


def find_keep_free(text: str, with_spans: bool = False):
    """从文本里抽 keep_free 约束。规则抽取, 不走模型。

    with_spans=True 时同时返回被占用的字符区间 —— 这些区间属于**约束**,
    不能拿来给事项抽日期/时长。否则 "周三上午别排东西，写实验报告四小时"
    会把"周三"错当成实验报告的截止日期。
    """
    out, seen, spans = [], set(), []
    for rx in (KF_PREFIX, KF_SUFFIX):
        for m in rx.finditer(text):
            wd = WD.get(m.group("wd"))
            if not wd:
                continue
            spans.append((m.start(), m.end()))
            slot = m.group("slot") or "全天"
            rng = SLOTS.get(slot, SLOTS["全天"])
            key = (wd, rng)
            if key in seen:
                continue
            seen.add(key)
            tail = text[m.start(): m.start() + 40]
            weight = "hard" if any(w in tail for w in HARD_WORDS) else \
                     ("soft" if any(w in tail for w in SOFT_WORDS) else "hard")
            out.append({"kind": "keep_free", "weight": weight,
                        "day": wd, "start": rng[0], "end": rng[1]})

    # ★ 句子级兜底：日期和"别排"不在同一个分句里。
    #   实测："周三下午要去医院复查，别给我排东西" —— "周三下午" 和 "别给我排东西"
    #   被逗号隔开，上面两个模式（间隙不允许标点）都匹配不到。
    #   做法：按句子（。；换行）切，同句里既有『周X(+时段)』又有否定词，就算一条约束。
    if not out:
        for m in re.finditer(r"[^。；;\n]+", text):
            sent = m.group(0)
            if not NEG_CLAUSE.search(sent):
                continue
            dm = re.search(
                r"周(?P<wd>[一二三四五六日天])\s*(?P<slot>上午|早上|早晨|中午|下午|傍晚|晚上|夜里|全天|整天)?",
                sent)
            if dm:
                wd = WD.get(dm.group("wd"))
                if not wd:
                    continue
                slot = dm.group("slot") or "全天"
                span_start, span_end = dm.start(), dm.end()
            else:
                # 相对日期：今天/明天/后天/大后天（真实口语里很常见）
                rm = re.search(
                    r"(?P<rel>大后天|后天|明天|今天)\s*"
                    r"(?P<slot>上午|早上|早晨|中午|下午|傍晚|晚上|夜里|全天|整天)?",
                    sent)
                if not rm:
                    continue
                off = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}[rm.group("rel")]
                from datetime import date as _date, timedelta as _td
                wd = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"][
                    (_date.today() + _td(days=off)).weekday()]
                slot = rm.group("slot") or "全天"
                span_start, span_end = rm.start(), rm.end()
            if not wd:
                continue
            rng = SLOTS.get(slot, SLOTS["全天"])
            key = (wd, rng)
            if key in seen:
                continue
            seen.add(key)
            base = m.start()
            spans.append((base + span_start, base + span_end))
            weight = "hard" if any(w in sent for w in HARD_WORDS) else \
                     ("soft" if any(w in sent for w in SOFT_WORDS) else "hard")
            out.append({"kind": "keep_free", "weight": weight,
                        "day": wd, "start": rng[0], "end": rng[1]})

    return (out, spans) if with_spans else out


def blank_spans(text: str, spans) -> str:
    """把指定区间替换成等长空格（保持其余文本原样）。"""
    if not spans:
        return text
    buf = list(text)
    for s, e in spans:
        for i in range(max(0, s), min(len(buf), e)):
            buf[i] = " "
    return "".join(buf)


def find_dependencies(text: str, titles: list[str]) -> dict[int, list[int]]:
    """从「上完X 再/提醒我 Y」这类句式抽顺序依赖：Y 必须在 X 之后。

    实测："上完课提醒我买菜" → 买菜 depends_on 上课。
    标题是模型抽的（"上课"），原文说的是"上完课" —— 用**标题后缀**去对
    "标志词后面紧跟的字"，所以 "上课" 的后缀 "课" 能对上 "上完|课"。
    """
    out: dict[int, list[int]] = {}
    if not text or not titles:
        return out
    for sent in re.split(r"[。；;\n]", text):
        for m in DEP_MARK.finditer(sent):
            rest = sent[m.end():]
            src, src_len = None, 0
            for i, t in enumerate(titles):
                if not t:
                    continue
                for n in range(len(t), 0, -1):
                    if rest.startswith(t[-n:]) and n > src_len:
                        src, src_len = i, n
            if src is None:
                continue
            # 依赖对象只看标志词**之后**的文字（"上完课提醒我买菜" -> 买菜）。
            # 原来的写法看整句，结果"今晚回家，…上完课提醒我买菜"整句里所有
            # 事项都被挂上了"上课之后"的依赖 → 回家 既截止今天又要等明天上课 → 不可行。
            for j, t in enumerate(titles):
                if j == src or not t or t not in rest:
                    continue
                out.setdefault(j, [])
                if src not in out[j]:
                    out[j].append(src)
    return out


def find_date_time(clause: str) -> tuple[str | None, str | None]:
    """在一个分句里找日期说法和时刻。

    ★ 时刻不只认 "8:00"，也认中文说法（"明早八点上课"）——
      之前 TIME_RX 只匹配带冒号的 HH:MM，'八点' 直接被漏掉，导致
      "明早八点上课" 的 上课 完全没时间。
    """
    d = None
    m = DATE_RX.search(clause)
    if m:
        d = _DAY_WORD.get(re.sub(r"\s+", "", m.group(0)),
                          re.sub(r"\s+", "", m.group(0)))
    t = None
    mt = TIME_RX.search(clause)
    if mt:
        t = f"{int(mt.group(1)):02d}:{mt.group(2)}"
    if t is None:
        try:
            from adjust import parse_clock        # 中文时刻（八点/下午三点半）
            clock = parse_clock(clause)
            if clock:
                t = f"{clock[0]:02d}:{clock[1]:02d}"
        except Exception:
            pass
    return d, t


def _scope_for(title: str, clauses: list[str]) -> str | None:
    """找到该事项标题所在的分句。

    严格按"分句内查找", 找不到就返回 None（**绝不退化成全文查找**）。
    第一版找不到时用了全文, 结果模型标题与文本略有出入时会抓到别的事项的时长,
    把本来对的答案改错 —— duration 从 87% 掉到 83% 就是这么来的。
    """
    if not title:
        return None
    hits = [c for c in clauses if title in c]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return min(hits, key=len)          # 取最短的, 通常是最贴切的
    # 退一步: 用标题里最长的、能在某个分句里找到的片段（≥2 字）
    best, best_len = None, 0
    for c in clauses:
        for n in range(len(title), 1, -1):
            for i in range(len(title) - n + 1):
                seg = title[i:i + n]
                if seg in c and n > best_len:
                    best, best_len = c, n
    return best if best_len >= 2 else None


def _item_scopes(clause: str, titles: list[str]) -> dict[str, str]:
    """把一个"含多个事项"的 clause 按逗号拆开，给每个事项算自己的 scope。

    背景（实测踩坑）：`split_clauses` 只按 ；。换行 分句，**不按逗号**。
    真实用户常写一整句：
        "周一上午要交周报，周二下午两点和客户开需求评审会，周四前把方案初稿写完，大概三小时"
    整句是一个 clause，`_scope_for` 命中整句，于是第一个日期（周一）和第一个
    时长（三小时）被套到了**所有**事项上 —— 模型原本是对的 30/60/180 被改成
    180/180/180。合成数据用分号分隔，所以之前没暴露。

    拆法：按逗号切成小段；事项取"含自己标题的那段 + 后面不含其它标题的段"
    （这样紧跟的"大概三小时"能归到前一个事项）。
    """
    segs = [s for s in re.split(r"[，,]", clause) if s.strip()]
    scopes: dict[str, str] = {}
    for i, seg in enumerate(segs):
        mine = [t for t in titles if t and t in seg]
        if not mine:
            continue
        buf = [seg]
        for nxt in segs[i + 1:]:
            if any(t and t in nxt for t in titles):
                break
            buf.append(nxt)
        scope = "，".join(buf)
        for t in mine:
            if t not in scopes or len(scope) < len(scopes[t]):
                scopes[t] = scope
    return scopes


def augment(env: dict, text: str) -> dict:
    """用规则补全/校正模型输出。规则优先, 模型结果作为兜底。

    只动三类字段: constraints / duration_min / deadline_*。
    不改 items 的条数和 title —— 那是模型的活, 规则判断不了。
    """
    if env.get("status") != "ok":
        return env

    out = {**env}
    items = [dict(it) for it in (env.get("items") or [])]

    # 先抽约束并拿到它们的字符区间, 再把区间抹掉。
    # 抹掉之后才按分句找事项的日期/时长, 否则约束里的"周三"会被算到事项头上。
    kf, spans = find_keep_free(text, with_spans=True)
    item_text = blank_spans(text, spans)
    clauses = split_clauses(item_text)

    # ★ 同一句里挤了多个事项时按逗号细分归属，否则第一个日期/时长会覆盖所有事项
    titles = [str(it.get("title") or "") for it in items]
    refined: dict[str, str] = {}
    for c in clauses:
        n = sum(1 for t in titles if t and t in c)
        if n >= 2:
            for t, s in _item_scopes(c, titles).items():
                if t not in refined or len(s) < len(refined[t]):
                    refined[t] = s

    for it in items:
        title = str(it.get("title") or "")
        scope = refined.get(title) or _scope_for(title, clauses)
        if scope is None:
            continue                       # 定位不到就保留模型原值, 宁可不改

        ds = find_durations(scope)
        if ds:
            it["duration_min"] = ds[0]

        d, t = find_date_time(scope)
        # ★ 区分「固定时间点」和「截止」：
        #   "明早八点上课" / "周二下午两点开会" 里的时刻是**开始时间**，
        #   不是"必须在这之前做完"。原来一律写成 deadline_time，结果
        #   上课被排在 7:00-8:00（截止 8:00）而不是 8:00 开始 —— 用户报的
        #   "上课时间错误" 就是这个。
        if t and not DEADLINE_MARK.search(scope):
            if d:
                it["fixed_start_date"] = d
                if it.get("deadline_date") == d:
                    it.pop("deadline_date", None)
            it["fixed_start_time"] = t
            # 模型可能把同一时刻也当成了截止，清掉以免 start==deadline 不可行
            it.pop("deadline_time", None)
        else:
            if d:
                it["deadline_date"] = d
            if t:
                it["deadline_time"] = t

    # 顺序依赖："上完课提醒我买菜" -> 买菜 要在 上课 之后
    deps = find_dependencies(item_text, titles)
    for i, srcs in deps.items():
        it = items[i]
        names = [titles[j] for j in srcs if 0 <= j < len(titles)]
        if names:
            it["depends_on"] = names

    out["items"] = items

    # 约束处理:
    #   1. 规则抽到了 -> 用规则的（实测留出集上 0 漏抽 0 误抽，比模型可靠得多）
    #   2. 规则没抽到 -> 才看模型的，但**必须落地校验**：
    #      每个约束的「周X + 时段」得真能在原文里找到对应字样，否则就是模型编的。
    #
    # ★ 第 2 条是关键。早先是"规则没有就直接用模型的"，结果模型凭空编约束
    #   （比如原文根本没提周三早上），错误分析里"约束错 34%"绝大部分就是这么来的。
    #   而规则层本身在有约束的 122 条样本上只错了 2 条 —— 问题出在兜底，不在规则。
    if kf:
        out["constraints"] = kf
    else:
        out["constraints"] = [c for c in (env.get("constraints") or [])
                              if c.get("kind") == "keep_free"
                              and _constraint_grounded(c, text)]
    return out


_WD_CN = {v: k for k, v in WD.items()}          # "MO" -> "一"
_SLOT_WORDS = {}
for _w, _rng in SLOTS.items():
    _SLOT_WORDS.setdefault(_rng, []).append(_w)


def _constraint_grounded(c: dict, text: str) -> bool:
    """模型给的约束是否真在原文里有依据。

    要求「周X」字样出现在原文，且时段词（或该时段对应的区间字样）也出现。
    判断偏保守：宁可丢掉一条模型猜的约束，也不要凭空塞一条进去 ——
    凭空塞会让计划凭空空出一段时间，用户会觉得莫名其妙。
    """
    wd = _WD_CN.get(c.get("day"))
    if not wd:
        return False
    day_txt = f"周{wd}"
    if day_txt not in text:
        return False
    words = _SLOT_WORDS.get((c.get("start"), c.get("end")), [])
    if not words:
        return False
    if words == ["全天"] or words == ["整天"]:
        return True                              # 整天只需要「周X」就够
    return any(w in text for w in words)


if __name__ == "__main__":
    import sys
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    samples = [
        "周三上午别给我排东西，把实验报告写完，四小时。周五 18:00 前交周报。",
        "周五晚上绝对不要排事。白天看看论文，一个半小时。",
        "尽量别在周日下午安排任务。上午写代码两小时。",
        "下周三下午两点开会一小时；别在周四晚上排事。",
    ]
    for s in samples:
        print("输入:", s)
        print("  约束:", find_keep_free(s))
        for cl in split_clauses(s):
            print(f"   分句 {cl!r} -> 时长 {find_durations(cl)} 日期 {find_date_time(cl)}")
        print()
