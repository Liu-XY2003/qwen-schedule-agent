#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实工作生活场景的端到端测试集。

和前面几个评测的区别：
  · eval_extraction.py  21 条手写用例 —— 测的是**抽取**，不排期
  · eval_on_dataset.py  合成留出集 —— 测抽取准确率（模板与训练集同源）
  · 本文件              贴近真实工作/生活口语的 24 条 —— 走**真实 HTTP 服务**，
    从「一段话」一路到「排好的周计划」，并检查计划的结构不变量。

覆盖：
  工作 8 条：周报/评审/方案、季度汇报+彩排、面试准备、回归测试+上线、
            群消息、邮件、口语化、出差
  生活 8 条：超市+电影、看牙医、背单词+读书、聚餐+健身、搬家、缴费、
            带约束（别排东西）、一天多个短事
  负例 4 条：闲聊、致谢、应追问 ×2
  多轮 4 条：改时间、删除、追加新约束、改日期+时间

结构不变量（对每个可行计划都检查）：
  1. 不排到过去
  2. 事项之间不重叠
  3. 落在可用时段内
  4. 有截止的不得晚于截止

用法:
    python bridge/eval_realistic.py                      # 默认打 127.0.0.1:8800
    python bridge/eval_realistic.py --base http://127.0.0.1:8800 --json out.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ================================================================ 测试集
# must_items:  关键词列表，每个都必须匹配到至少一个抽出来的事项（模糊：双向包含）
# keep_free:   [(day, start, end)] 期望的不可用时段
# deadline_items: 期望带截止的事项关键词
SINGLE = [
    # ---------------- 工作 ----------------
    dict(group="工作", name="周报+评审+方案",
         text="{D1}上午要交周报，{D2}下午两点和客户开需求评审会，{D3}前把方案初稿写完，大概三小时",
         status="ok", must_items=["周报", "评审", "方案"],
         deadline_items=["方案"], keep_free=[],
         # "大概三小时"只能属于方案初稿；之前规则层把这个 180 套给了所有事项
         duration_checks=[("方案", 180)]),
    dict(group="工作", name="季度汇报+彩排",
         text="这周要准备季度汇报，{D3}下午三点汇报，提前一天彩排，各一小时",
         status="ok", must_items=["汇报", "彩排"],
         deadline_items=[], keep_free=[]),
    dict(group="工作", name="面试准备",
         text="{D2}有个面试，提前一个小时准备，答题练习两小时",
         status="ok", must_items=["面试", "练习"],
         deadline_items=[], keep_free=[]),
    dict(group="工作", name="回归测试+上线",
         text="项目上线前要回归测试，大概四小时，{D2}前完成，{D3}上午十点上线",
         status="ok", must_items=["测试", "上线"],
         deadline_items=["测试"], keep_free=[]),
    dict(group="工作", name="群消息形态",
         text="小王：{D2}之前把设计文档发我\n我：好的，大概需要三小时\n小王：另外{D1}上午十点开个会，一小时",
         status="ok", must_items=["文档", "会"],
         deadline_items=["文档"], keep_free=[]),
    dict(group="工作", name="邮件编号列表",
         text="主题：下周安排\n1) {D2}前完成竞品分析（约 2 小时）\n2) {D3} 15:00 参加评审会（1 小时）\n3) 有空整理一下会议记录（约 30 分钟）",
         status="ok", must_items=["竞品分析", "评审", "记录"],
         deadline_items=["竞品分析"], keep_free=[]),
    dict(group="工作", name="口语化忙碌",
         text="这两天忙死了，周报还没写，{D2}还得开个会，{D3}要交作业",
         status="ok", must_items=["周报", "会", "作业"],
         deadline_items=[], keep_free=[]),
    dict(group="工作", name="出差安排",
         text="{D1}早上八点出发去上海出差，{D2}下午三点客户拜访，{D3}中午回来",
         status="ok", must_items=["出差", "拜访"],
         deadline_items=[], keep_free=[]),

    # ---------------- 生活 ----------------
    dict(group="生活", name="超市采购+看电影",
         text="这周末想去超市采购，买菜买水果，一小时；{D2} 下午三点约了朋友看电影，两小时",
         status="ok", must_items=["采购|买菜", "电影"],
         deadline_items=[], keep_free=[]),
    dict(group="生活", name="看牙医",
         text="{D2}上午要去看牙医，大概一小时，剩下时间可以整理房间",
         status="ok", must_items=["牙医", "整理"],
         deadline_items=[], keep_free=[]),
    dict(group="生活", name="背单词+读书",
         text="每天早起半小时背单词，这周要读完一本书，大概五小时",
         status="ok", must_items=["背单词", "书"],
         deadline_items=[], keep_free=[]),
    dict(group="生活", name="聚餐+健身",
         text="{D2}晚上七点朋友聚餐，两小时，之后要去健身房练一小时",
         status="ok", must_items=["聚餐", "健身"],
         deadline_items=[], keep_free=[]),
    dict(group="生活", name="搬家打包",
         text="{D1}要搬家，打包行李大概三小时，还得联系搬家公司一小时",
         status="ok", must_items=["搬家", "搬家公司"],
         deadline_items=[], keep_free=[]),
    dict(group="生活", name="缴费（带截止）",
         text="{D2} 18:00 前交物业费，半小时",
         status="ok", must_items=["物业费"],
         deadline_items=["物业费"], keep_free=[]),
    dict(group="生活", name="带约束（别排东西）",
         text="{D2}下午要去医院复查，别给我排东西；{D1}要交材料，大概一小时",
         status="ok", must_items=["医院", "材料"],
         deadline_items=[], keep_free=[("D2", "13:30", "18:00")]),
    dict(group="生活", name="一天多个短事",
         text="明天上午九点体检，十点半取快递，中午十二点跟同事吃饭，下午三点整理桌子",
         status="ok", must_items=["体检", "快递", "吃饭", "整理"],
         deadline_items=[], keep_free=[]),

    # ---------------- 负例 ----------------
    dict(group="负例", name="闲聊天气",
         text="今天天气真好，下午的太阳晒得人想睡觉。",
         status="reject", must_items=[]),
    dict(group="负例", name="致谢",
         text="谢谢，辛苦了，回头请你吃饭。",
         status="reject", must_items=[]),
    dict(group="负例", name="信息不足-帮我安排",
         text="帮我安排一下这周的事情。",
         status="clarify", must_items=[]),
    dict(group="负例", name="信息不足-有些事",
         text="有些事情要做，你看着办吧。",
         status="clarify", must_items=[]),
]

# 多轮：先发 base 得到计划，再发 adjust（keep=True）
ADJUST = [
    dict(group="多轮", name="改时间",
         base="{D2}下午三点开会一小时，{D3}要交报告两小时，每天健身一小时",
         adjust="会议改到{D3}上午九点",
         expect=dict(items_unchanged=True, target_kw="会议", start_hm="09:00")),
    dict(group="多轮", name="删除事项",
         base="{D2}下午三点开会一小时，{D3}要交报告两小时，每天健身一小时",
         adjust="健身不用了",
         expect=dict(items_unchanged=False, target_kw="健身", gone=True)),
    dict(group="多轮", name="追加新约束",
         base="{D2}下午三点开会一小时，{D3}要交报告两小时，每天健身一小时",
         adjust="{D3}上午别排东西",
         expect=dict(items_unchanged=True, keep_free=[("D3", "08:00", "12:00")])),
    dict(group="多轮", name="改日期+时间",
         base="{D2}下午三点开会一小时，{D3}要交报告两小时，每天健身一小时",
         adjust="把报告改到{D4}下午三点",
         expect=dict(items_unchanged=True, target_kw="报告", start_hm="15:00", start_day="D4")),
]

# ================================================================ 工具
WD = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_CNWD = "一二三四五六日"


def render_days(text: str, today: date | None = None) -> str:
    """把 {D1}/{D2}/... 换成相对日期（明天/后天/周X），让测试不依赖"今天是星期几"。

    为什么需要：测试集里写死"周三/周五"的话，跑到那个星期的周三晚上之后，
    那些时刻就变成了"过去"，计划会不可行 —— 这不是产品 bug，是测试集的时间敏感。
    用相对日期后，不管哪天跑，日期都在未来、且落在 7 天规划视界内。
    """
    today = today or date.today()

    def sub(m):
        k = int(m.group(1))
        if k == 1:
            return "明天"
        if k == 2:
            return "后天"
        d = today + timedelta(days=k)
        return "周" + _CNWD[d.weekday()]

    return re.sub(r"\{D(\d)\}", sub, text or "")


def day_code(day: str) -> str:
    """把 Dn 形式的天（相对今天）或原本的星期码统一成 WD 码。"""
    m = re.fullmatch(r"D(\d)", str(day or ""))
    if m:
        return WD[(date.today() + timedelta(days=int(m.group(1)))).weekday()]
    return day
DEFAULT_WINDOWS = {
    0: [(8 * 60, 12 * 60), (13 * 60 + 30, 23 * 60)],
    1: [(8 * 60, 12 * 60), (13 * 60 + 30, 23 * 60)],
    2: [(8 * 60, 12 * 60), (13 * 60 + 30, 23 * 60)],
    3: [(8 * 60, 12 * 60), (13 * 60 + 30, 23 * 60)],
    4: [(8 * 60, 12 * 60), (13 * 60 + 30, 23 * 60)],
    5: [(9 * 60, 12 * 60), (14 * 60, 23 * 60)],
    6: [(9 * 60, 12 * 60), (14 * 60, 23 * 60)],
}


def norm(s: str) -> str:
    return "".join(str(s or "").lower().split())


def match_item(kw: str, items: list[dict]) -> dict | None:
    """在抽取结果里找匹配 kw 的事项（双向包含）。"""
    k = norm(kw)
    if not k:
        return None
    for it in items:
        t = norm(it.get("title"))
        if not t:
            continue
        if k in t or t in k:
            return it
    return None


def match_item_fuzzy(kw: str, items: list[dict]) -> dict | None:
    """验证"调整"时的目标匹配，和 adjust._match_target 的兜底保持一致：
    用户说「会议」、模型抽出「开会」——没有公共子串，但共享「会」。
    """
    it = match_item(kw, items)
    if it is not None:
        return it
    hits = [x for x in items if norm(kw) and (set(norm(kw)) & set(norm(x.get("title"))))]
    return hits[0] if len(hits) == 1 else None


def plan_invariants(plan: dict, envelope: dict, now: datetime) -> list[str]:
    """检查计划的结构不变量。返回问题列表（空 = 全过）。"""
    errs: list[str] = []
    asg = plan.get("assignments") or []

    def parse(s):
        return datetime.fromisoformat(s)

    # 1) 不排到过去
    for a in asg:
        if parse(a["start"]) < now - timedelta(minutes=1):
            errs.append(f"排到了过去: {a['title']} @ {a['start']}")
    # 2) 不重叠
    srt = sorted(asg, key=lambda x: x["start"])
    for i in range(len(srt) - 1):
        if parse(srt[i]["end"]) > parse(srt[i + 1]["start"]):
            errs.append(f"重叠: {srt[i]['title']} 与 {srt[i+1]['title']}")
    # 3) 可用时段
    for a in asg:
        s, e = parse(a["start"]), parse(a["end"])
        if s.date() != e.date():
            errs.append(f"跨天: {a['title']}")
            continue
        wd = s.weekday()
        sm = s.hour * 60 + s.minute
        em = e.hour * 60 + e.minute
        if not any(a0 <= sm and em <= b0 for a0, b0 in DEFAULT_WINDOWS[wd]):
            errs.append(f"超出可用时段: {a['title']} @ {a['start'][11:16]}-{a['end'][11:16]}")
    # 4) 截止（用信封里的 deadline_date/deadline_time 近似校验）
    from planning import resolve_deadline, resolve_time  # 延迟导入
    today = date.today()
    for it in (envelope.get("items") or []):
        if not it.get("deadline_date"):
            continue
        dl_date = resolve_deadline(it.get("deadline_date"), today)
        dl_time = resolve_time(it.get("deadline_time")) or (datetime.strptime("23:59", "%H:%M").time())
        if not dl_date:
            continue
        deadline = datetime.combine(dl_date, dl_time)
        title = norm(it.get("title"))
        for a in asg:
            if norm(a["title"]) == title and parse(a["end"]) > deadline:
                errs.append(f"超截止: {a['title']} 结束 {a['end'][:16]} > {deadline:%m-%d %H:%M}")
    return errs


def post(base: str, path: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read().decode("utf-8"))


# ================================================================ 运行
def run_single(base: str, c: dict, idx: int) -> dict:
    """返回 {ok, detail, elapsed_ms, envelope, plan}"""
    text = render_days(c["text"])
    out = {"group": c["group"], "name": c["name"], "ok": False, "detail": "",
           "elapsed_ms": 0, "text": text}
    t0 = time.perf_counter()
    try:
        r = post(base, "/api/plan", {"text": text, "session": f"rt{idx}",
                                     "keep": False})
    except Exception as e:
        out["detail"] = f"请求失败: {e}"
        return out
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000)
    out["envelope"] = r.get("envelope") or {}
    out["plan"] = r.get("plan")

    env = out["envelope"]
    status = env.get("status")
    detail = []

    if status != c["status"]:
        detail.append(f"status {status} ≠ 期望 {c['status']}")

    if c["status"] != "ok":
        out["ok"] = status == c["status"]
        out["detail"] = "; ".join(detail)
        return out

    items = env.get("items") or []
    # 期望事项。支持 "A|B" 表示任一即可（同一件事可以被抽成不同说法）
    missing = []
    for kw in c.get("must_items", []):
        alts = kw.split("|")
        if not any(match_item(x, items) for x in alts):
            missing.append(kw)
    if missing:
        detail.append(f"漏项: {missing}")

    # 期望时长（只对原文明确说了时长的项检查）
    for kw, want_min in c.get("duration_checks", []):
        it = match_item(kw, items)
        if it is not None and it.get("duration_min") != want_min:
            detail.append(f"{kw} 时长应为 {want_min}，实际 {it.get('duration_min')}")

    # 期望截止
    for kw in c.get("deadline_items", []):
        it = match_item(kw, items)
        if it is None:
            detail.append(f"截止项不存在: {kw}")
        elif not it.get("deadline_date"):
            detail.append(f"{kw} 缺截止")

    # 期望约束
    want_kf = {(day_code(x[0]), x[1], x[2]) for x in c.get("keep_free", [])}
    got_kf = {(x.get("day"), x.get("start"), x.get("end"))
              for x in (env.get("constraints") or [])}
    if want_kf and want_kf != got_kf:
        detail.append(f"约束 {sorted(got_kf)} ≠ 期望 {sorted(want_kf)}")

    # 计划可行性 + 结构不变量
    plan = out["plan"]
    if not plan:
        detail.append("没有计划")
    elif not plan.get("feasible"):
        detail.append(f"不可行: {plan.get('violations')}")
    else:
        detail += plan_invariants(plan, env, datetime.now())

    out["ok"] = not detail
    out["detail"] = "; ".join(detail)
    return out


def run_adjust(base: str, c: dict, idx: int) -> dict:
    base_t = render_days(c["base"])
    adj_t = render_days(c["adjust"])
    out = {"group": c["group"], "name": c["name"], "ok": False, "detail": "",
           "elapsed_ms": 0, "text": f"{base_t} → {adj_t}"}
    sess = f"rta{idx}"
    t0 = time.perf_counter()
    try:
        r1 = post(base, "/api/plan", {"text": base_t, "session": sess, "keep": False})
        r2 = post(base, "/api/plan", {"text": adj_t, "session": sess, "keep": True})
    except Exception as e:
        out["detail"] = f"请求失败: {e}"
        return out
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000)

    d1 = (r1.get("envelope") or {}).get("items") or []
    env2 = r2.get("envelope") or {}
    d2 = env2.get("items") or []
    exp = c["expect"]
    detail = []

    if exp.get("items_unchanged"):
        if len(d1) != len(d2):
            detail.append(f"事项数变了: {len(d1)} → {len(d2)}")
    elif exp.get("gone"):
        if len(d2) != len(d1) - 1:
            detail.append(f"删除后事项数应为 {len(d1)-1}，实际 {len(d2)}")

    if exp.get("target_kw"):
        it2 = match_item_fuzzy(exp["target_kw"], d2)
        it1 = match_item_fuzzy(exp["target_kw"], d1)
        if exp.get("gone"):
            if it2 is not None:
                detail.append(f"「{exp['target_kw']}」应已删除，仍存在")
        else:
            if it2 is None and it1 is not None:
                detail.append(f"目标「{exp['target_kw']}」消失")
            elif it2 is None:
                detail.append(f"目标「{exp['target_kw']}」不存在")
            elif exp.get("start_hm"):
                asg = (r2.get("plan") or {}).get("assignments") or []
                hit = [a for a in asg if norm(a["title"]) == norm(it2.get("title"))]
                if not hit:
                    detail.append(f"计划里找不到「{it2.get('title')}」")
                else:
                    if hit[0]["start"][11:16] != exp["start_hm"]:
                        detail.append(f"时间应为 {exp['start_hm']}，实际 {hit[0]['start'][11:16]}")
                    if exp.get("start_day"):
                        want_day = day_code(exp["start_day"])
                        wd = WD[datetime.fromisoformat(hit[0]["start"]).weekday()]
                        if wd != want_day:
                            detail.append(f"日期应为 {exp['start_day']}，实际 {wd}")

    if exp.get("keep_free"):
        want = {(day_code(x[0]), x[1], x[2]) for x in exp["keep_free"]}
        got = {(x.get("day"), x.get("start"), x.get("end"))
               for x in (env2.get("constraints") or [])}
        if want != got:
            detail.append(f"约束 {sorted(got)} ≠ 期望 {sorted(want)}")

    p2 = r2.get("plan")
    if not p2 or not p2.get("feasible"):
        detail.append("调整后不可行")

    out["ok"] = not detail
    out["detail"] = "; ".join(detail)
    out["adjusted"] = r2.get("adjusted")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8800")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    print(f"端到端真实场景测试  →  {a.base}\n")
    results = []
    for i, c in enumerate(SINGLE):
        r = run_single(a.base, c, i)
        results.append(r)
        mark = "OK  " if r["ok"] else "FAIL"
        print(f"{mark} [{c['group']}] {c['name']}  ({r['elapsed_ms']}ms)")
        if not r["ok"]:
            print(f"       {r['detail']}")
    for i, c in enumerate(ADJUST):
        r = run_adjust(a.base, c, i)
        results.append(r)
        mark = "OK  " if r["ok"] else "FAIL"
        print(f"{mark} [{c['group']}] {c['name']}  ({r['elapsed_ms']}ms)")
        if not r["ok"]:
            print(f"       {r['detail']}")

    total = len(results)
    passed = sum(1 for r in results if r["ok"])
    print("\n" + "=" * 70)
    by_group = {}
    for r in results:
        g = by_group.setdefault(r["group"], [0, 0])
        g[1] += 1
        g[0] += 1 if r["ok"] else 0
    for g, (p, t) in by_group.items():
        print(f"  {g}: {p}/{t}")
    print(f"  总计: {passed}/{total} = {passed*100//max(total,1)}%")
    times = [r["elapsed_ms"] for r in results if r["elapsed_ms"]]
    if times:
        times.sort()
        print(f"  中位耗时 {times[len(times)//2]}ms")
    print("=" * 70)

    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        print(f"  详情已写入 {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
