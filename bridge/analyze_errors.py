#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M3: 抽取错误分析 —— 到底是"模型不行"还是"规则没覆盖"？

留出集评估只告诉我们"整条全对 39%"，但不告诉**为什么**是 39%。
要决定"该不该租卡微调"，必须先把失败归类：

    漏项          文本里说了要做，模型没抽出来
    多项          文本里没有的事，模型自己编了一个
    时长错        事项对上了，但时长差太多
    截止错        事项对上了，但日期说法没带出来 / 带错了
    约束错        keep_free 集合和真值不一致
    状态错        ok / clarify / reject 判断错

★ 关键区分:
    - 如果"约束错/截止错"占大头 → 是**规则/解析层**的问题, 不用训练
    - 如果"漏项/多项/时长错"占大头 → 是**模型能力**问题, 才值得微调

用法:
    python analyze_errors.py --data /path/test.jsonl --port 18998 --n 100
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import planning  # noqa: E402
from eval_on_dataset import dur_ok, deadline_eq, match_items, norm  # noqa: E402

CATS_CN = {
    "status": "状态判错",
    "missing": "漏项（该抽没抽）",
    "extra": "多项（凭空多出）",
    "duration": "时长错",
    "deadline": "截止错",
    "keep_free": "约束错",
}


def classify(text: str, gold: dict, pred: dict) -> list[str]:
    """返回这一条样本命中的错误类别（空 = 完全正确）。"""
    errs: list[str] = []

    if pred.get("status") != gold.get("status"):
        errs.append("status")
        return errs                      # 状态都错了，后面的比较没意义

    if gold.get("status") != "ok":
        return errs

    gp = gold.get("items") or []
    gd = pred.get("items") or []
    pairs = match_items(gd, gp)
    matched_gold = {gi for _, gi in pairs}

    if len(matched_gold) < len(gp):
        errs.append("missing")
    if len(pairs) < len(gd):
        errs.append("extra")

    for pi, gi in pairs:
        if not dur_ok(gd[pi].get("duration_min"), gp[gi].get("duration_min")):
            errs.append("duration")
            break
    for pi, gi in pairs:
        g, p = gp[gi], gd[pi]
        if g.get("deadline_date") and not p.get("deadline_date"):
            errs.append("deadline")
            break
        if g.get("deadline_date") and p.get("deadline_date") \
                and not deadline_eq(p.get("deadline_date"), g.get("deadline_date")):
            errs.append("deadline")
            break

    gkf = {(c.get("day"), c.get("start"), c.get("end"))
           for c in (gold.get("constraints") or [])}
    pkf = {(c.get("day"), c.get("start"), c.get("end"))
           for c in (pred.get("constraints") or [])}
    if gkf != pkf:
        errs.append("keep_free")

    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--label", default="基座模型")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--fewshot", dest="fewshot", action="store_const", const="lite")
    g.add_argument("--fewshot-rich", dest="fewshot", action="store_const", const="rich")
    g.add_argument("--zero-shot", dest="fewshot", action="store_const", const=False)
    ap.add_argument("--no-rules", dest="use_rules", action="store_false", default=True)
    ap.set_defaults(fewshot="rich")
    a = ap.parse_args()

    rows = [json.loads(l) for l in open(a.data, encoding="utf-8")]
    rng = random.Random(a.seed)
    if a.n and a.n < len(rows):
        rows = rng.sample(rows, a.n)

    planning.set_llama_url(f"http://127.0.0.1:{a.port}")

    cats = Counter()
    perfect = 0
    examples: dict[str, list] = {}
    total = 0

    for i, r in enumerate(rows, 1):
        text = r["messages"][1]["content"]
        gold = json.loads(r["messages"][2]["content"])
        try:
            pred = planning.extract(text, fewshot=a.fewshot, use_rules=a.use_rules)
        except Exception as e:
            cats["status"] += 1
            examples.setdefault("status", []).append(
                (text, gold, {"error": str(e)[:80]}))
            total += 1
            continue
        total += 1
        errs = classify(text, gold, pred)
        if not errs:
            perfect += 1
        for e in errs:
            cats[e] += 1
        for e in errs:
            if len(examples.get(e, [])) < 4:
                examples.setdefault(e, []).append((text, gold, pred))
        if i % 25 == 0:
            print(f"  ...{i}/{total}", file=sys.stderr)

    print(f"\n{'='*76}")
    print(f"错误分析: {a.label}  {total} 条  规则层={'开' if a.use_rules else '关'}")
    print(f"{'='*76}")
    print(f"\n完全正确: {perfect}/{total} = {perfect*100//max(total,1)}%\n")
    print(f"{'错误类别':<22}{'命中条数':>8}{'占比':>10}")
    print("-" * 76)
    for k, n in cats.most_common():
        print(f"{CATS_CN.get(k,k):<22}{n:>8}{n*100/max(total,1):>9.0f}%")
    print("-" * 76)
    print("（同一条样本可能命中多类，所以列加起来会大于 100%）")

    # 归因
    model_side = cats["missing"] + cats["extra"] + cats["duration"]
    rule_side = cats["deadline"] + cats["keep_free"]
    print(f"\n归因:")
    print(f"  模型能力类（漏项/多项/时长）: {model_side} 次")
    print(f"  规则解析类（截止/约束）    : {rule_side} 次")
    if model_side > rule_side * 2:
        verdict = "→ 主要是模型能力问题，微调值得做"
    elif rule_side > model_side:
        verdict = "→ 主要是规则/解析问题，先把规则补全，不用训练"
    else:
        verdict = "→ 两类都占，建议先补规则再评估是否需要训练"
    print(f"  {verdict}")

    print(f"\n{'='*76}\n各错误类别的具体例子\n{'='*76}")
    for k in [c for c in CATS_CN if c in examples]:
        print(f"\n【{CATS_CN[k]}】")
        for text, gold, pred in examples[k][:2]:
            print(f"  输入: {text.replace(chr(10),' ')[:80]}")
            print(f"  真值: {json.dumps(gold, ensure_ascii=False)[:150]}")
            print(f"  预测: {json.dumps(pred, ensure_ascii=False)[:150]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
