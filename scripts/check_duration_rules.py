import json
import os
import sys

sys.path.insert(0, r"D:\Projects\qwen-local-tool-agent\bridge")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import rules

path = os.path.join(os.environ["TEMP"], "plandata", "test.jsonl")
rows = [json.loads(l) for l in open(path, encoding="utf-8")]

# 只看"文本里明说了时长"的事项：规则能不能把这个数字抓对
total = hit = 0
miss_examples = []

for r in rows:
    text = r["messages"][1]["content"]
    gold = json.loads(r["messages"][2]["content"])
    if gold.get("status") != "ok":
        continue

    # 先把约束片段抹掉，和 augment 的做法一致
    _, spans = rules.find_keep_free(text, with_spans=True)
    item_text = rules.blank_spans(text, spans)
    clauses = rules.split_clauses(item_text)

    for it in (gold.get("items") or []):
        title = str(it.get("title") or "")
        want = it.get("duration_min")
        if not title or not isinstance(want, int):
            continue
        scope = rules._scope_for(title, clauses)
        if scope is None:
            continue
        ds = rules.find_durations(scope)
        if not ds:
            continue          # 文本里没有时长，靠默认值，不算规则的问题
        total += 1
        if ds[0] == want:
            hit += 1
        elif len(miss_examples) < 10:
            miss_examples.append((scope[:70], want, ds[0]))

print(f"文本里明说时长的事项: {total}")
print(f"规则抓对: {hit}  ({hit*100//max(total,1)}%)")
print()
if miss_examples:
    print("=== 抓错的例子（文本 / 真值 / 规则抽到）===")
    for t, w, g in miss_examples:
        print(f"  {t}")
        print(f"    真值 {w}  规则 {g}")
