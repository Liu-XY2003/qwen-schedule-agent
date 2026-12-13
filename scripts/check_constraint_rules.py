import json
import os
import sys

sys.path.insert(0, r"D:\Projects\qwen-local-tool-agent\bridge")
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import rules

path = os.path.join(os.environ["TEMP"], "plandata", "test.jsonl")
rows = [json.loads(l) for l in open(path, encoding="utf-8")]

gold_set_cnt = 0
fn = []      # 有约束但规则没抽到
fp = []      # 没有约束但规则抽到了
mismatch = []  # 都有但对不上

for r in rows:
    text = r["messages"][1]["content"]
    gold = json.loads(r["messages"][2]["content"])
    if gold.get("status") != "ok":
        continue
    gkf = {(c.get("day"), c.get("start"), c.get("end"))
           for c in (gold.get("constraints") or [])}
    pkf = {(c.get("day"), c.get("start"), c.get("end"))
           for c in rules.find_keep_free(text)}
    if gkf:
        gold_set_cnt += 1
    if gkf and not pkf:
        fn.append((text, gkf))
    elif pkf and not gkf:
        fp.append((text, pkf))
    elif gkf != pkf:
        mismatch.append((text, gkf, pkf))

print(f"总样本（status=ok）: {sum(1 for r in rows if json.loads(r['messages'][2]['content']).get('status')=='ok')}")
print(f"真值有约束的样本: {gold_set_cnt}")
print(f"漏抽(FN): {len(fn)}   误抽(FP): {len(fp)}   对不上: {len(mismatch)}")
print()
print("=== 误抽（文本里没有约束，规则却抽了）前 6 条 ===")
for t, p in fp[:6]:
    print(f"  文本: {t.replace(chr(10),' ')[:95]}")
    print(f"  误抽: {p}")
print()
print("=== 漏抽（文本里有约束，规则没抽到）前 6 条 ===")
for t, g in fn[:6]:
    print(f"  文本: {t.replace(chr(10),' ')[:95]}")
    print(f"  真值: {g}")
print()
print("=== 对不上 前 4 条 ===")
for t, g, p in mismatch[:4]:
    print(f"  文本: {t.replace(chr(10),' ')[:95]}")
    print(f"  真值: {g}   规则: {p}")
