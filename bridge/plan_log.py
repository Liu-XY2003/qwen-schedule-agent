#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""规划失败样本收集 —— 把每次 /api/plan 的输入/输出记到本地 jsonl。

## 为什么要有这个

系统已经过了"能用"线（真实场景 91%），下一步不是凭空猜该改哪里，而是：

    用起来 → 把不对的记下来 → 用真实失败做下一轮数据/规则

这个模块就是那个反馈回路的第一环。之前的问题：用户觉得"刚才那条不对"，
转头就忘，没法复盘。

## 设计

- **每次都记**，不只记失败的：reject / clarify 的比例也是信号
  （模型是不是老把任务判成"信息不足"）。
- **只追加，不修改**：标记用单独一条 `type=flag` 记录引用原记录 id。
  改写已有行在并发/崩溃时容易把文件写坏。
- **自己的一份文件**：默认和 SQLite 同目录（local/plan_log.jsonl），
  可用 SCHED_PLAN_LOG 覆盖。
- **体积控制**：超过 MAX_BYTES 轮转成 .1（保留最近的一份）。
- **数据只在本机**：不做任何上报。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path

# 默认和 SQLite 同目录 —— app.py 里 DB_PATH 已经是 local/schedule.db（supervisor 设的）
_DEF_DIR = Path(__file__).resolve().parent.parent / "local"
MAX_BYTES = 8 * 1024 * 1024     # 8MB 轮转

_lock = threading.Lock()


def log_path() -> Path:
    env = os.environ.get("SCHED_PLAN_LOG")
    if env:
        return Path(env)
    db = os.environ.get("SCHED_DB")
    if db:
        return Path(db).resolve().parent / "plan_log.jsonl"
    return _DEF_DIR / "plan_log.jsonl"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _rotate(p: Path) -> None:
    try:
        if p.exists() and p.stat().st_size > MAX_BYTES:
            bak = p.with_name(p.name + ".1")
            if bak.exists():
                bak.unlink()
            p.rename(bak)
    except Exception:
        pass


def _append(rec: dict) -> bool:
    p = log_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            _rotate(p)
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def record(*, text: str, envelope: dict, feasible: bool | None,
           assignments: list | None, elapsed_ms: int,
           session: str = "", kind: str = "plan", base_text: str | None = None,
           adjusted: list | None = None) -> str:
    """记一条规划请求。返回 log_id（给前端"这条不对"用）。

    kind: plan（首次生成）/ adjust（确定性调整）/ append（追加素材后重抽）
    """
    # 时间戳 + 短随机，避免同一秒两条撞 id
    rid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    env = envelope or {}
    rec = {
        "type": "plan",
        "id": rid,
        "at": _now(),
        "session": session,
        "kind": kind,
        "text": text,
        "base_text": base_text,
        "adjusted": adjusted,
        "status": env.get("status"),
        "items": env.get("items"),
        "constraints": env.get("constraints"),
        "question": env.get("question"),
        "feasible": feasible,
        "assignments": assignments,
        "elapsed_ms": elapsed_ms,
    }
    _append(rec)
    return rid


def flag(record_id: str, note: str = "") -> bool:
    """把某条记录标为"这条不对"。"""
    if not record_id:
        return False
    return _append({"type": "flag", "id": record_id, "at": _now(),
                    "note": (note or "")[:500]})


def iter_records(path: Path | None = None, include_rotated: bool = False):
    p = path or log_path()
    paths = [p]
    if include_rotated:
        paths = [p.with_name(p.name + ".1"), p]
    seen = set()
    for pp in paths:
        if not pp.exists():
            continue
        try:
            for line in pp.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("type") == "plan":
                    if r.get("id") in seen:
                        continue
                    seen.add(r.get("id"))
                yield r
        except Exception:
            continue


def read_all() -> list[dict]:
    return list(iter_records())


def stats() -> dict:
    """看一下整体分布 + 被标"不对"的比例。"""
    plans, flags = [], {}
    for r in iter_records():
        if r.get("type") == "flag":
            flags[r.get("id")] = r
        elif r.get("type") == "plan":
            plans.append(r)

    by_status: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    flagged = 0
    for r in plans:
        st = r.get("status") or "?"
        by_status[st] = by_status.get(st, 0) + 1
        k = r.get("kind") or "plan"
        by_kind[k] = by_kind.get(k, 0) + 1
        if r.get("id") in flags:
            flagged += 1

    return {
        "path": str(log_path()),
        "total": len(plans),
        "by_status": by_status,
        "by_kind": by_kind,
        "flagged": flagged,
        "flagged_rate": round(flagged / len(plans), 4) if plans else 0.0,
        "flag_notes": [{"id": k, "note": v.get("note"), "at": v.get("at")}
                       for k, v in flags.items()],
        "days": _days(plans),
    }


def _days(plans: list[dict]) -> dict:
    d: dict[str, int] = {}
    for r in plans:
        day = (r.get("at") or "")[:10]
        if day:
            d[day] = d.get(day, 0) + 1
    return dict(sorted(d.items())[-14:])


def failures() -> list[dict]:
    """被标记为"不对"的记录（带完整输入输出，方便复盘）。"""
    fmap = {}
    plans = {}
    for r in iter_records():
        if r.get("type") == "flag":
            fmap[r.get("id")] = r
        elif r.get("type") == "plan":
            plans[r.get("id")] = r
    out = []
    for rid, f in fmap.items():
        rec = plans.get(rid)
        if rec is None:
            continue
        out.append({**rec, "note": f.get("note"),
                    "flagged_at": f.get("at")})
    out.sort(key=lambda r: r.get("flagged_at") or "", reverse=True)
    return out

# ================================================================ 命令行
# 用法:
#   python bridge/plan_log.py stats         整体统计
#   python bridge/plan_log.py failures      列出被标"不对"的样本（输入+输出）
#   python bridge/plan_log.py export a.jsonl 把失败样本导出成 jsonl（做下一轮数据用）
def _cli(argv: list[str]) -> int:
    import sys
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    cmd = (argv[1] if len(argv) > 1 else "stats").lower()

    if cmd == "stats":
        st = stats()
        print(f"\u65e5\u5fd7: {st['path']}")
        print(f"\u5171 {st['total']} \u6761\u89c4\u5212  |  \u6807\u8bb0\u4e0d\u5bf9 {st['flagged']} "
              f"({st['flagged_rate']*100:.1f}%)")
        print("\u6309\u72b6\u6001:", st["by_status"])
        print("\u6309\u7c7b\u578b:", st["by_kind"])
        print("\u6700\u8fd1\u51e0\u5929:", st["days"])
        for f in st["flag_notes"][-10:]:
            print(f"  [{f['id']}] {f['at']}  {f['note'] or '(无备注)'}")
        return 0

    if cmd == "failures":
        fs = failures()
        if not fs:
            print("\u8fd8\u6ca1\u6709\u88ab\u6807\u8bb0\u4e3a'\u4e0d\u5bf9'\u7684\u6837\u672c\u3002")
            return 0
        for r in fs:
            print("=" * 70)
            print(f"id={r['id']}  {r['at']}  kind={r['kind']}  status={r['status']}")
            print(f"\u8f93\u5165: {r['text']}")
            env = {"status": r.get("status"), "items": r.get("items"),
                   "constraints": r.get("constraints")}
            print("\u62bd\u53d6: " + json.dumps(env, ensure_ascii=False)[:400])
            print("\u65f6\u95f4\u6863: " + json.dumps(r.get("assignments") or [],
                                                  ensure_ascii=False)[:300])
            if r.get("note"):
                print("\u5907\u6ce8: " + r["note"])
        print(f"\n\u5171 {len(fs)} \u6761")
        return 0

    if cmd == "export":
        out = argv[2] if len(argv) > 2 else "failures.jsonl"
        fs = failures()
        with open(out, "w", encoding="utf-8") as f:
            for r in fs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"\u5bfc\u51fa {len(fs)} \u6761 -> {out}")
        return 0

    print("用法: plan_log.py [stats|failures|export <file>]")
    return 1


if __name__ == "__main__":
    import sys
    sys.exit(_cli(sys.argv))
