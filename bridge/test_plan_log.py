#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""失败样本收集（plan_log）的测试。

覆盖两层：
  1. 模块本身：record / flag / stats / failures / 轮转 / 只追加不修改
  2. HTTP 接口：/api/plan/stats、/api/plan/flag、/api/plan/failures

跑法：
    .venv-planner\\Scripts\\python.exe bridge\\test_plan_log.py
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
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


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def req(url: str, payload=None, method="GET"):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"raw": body}


# ================================================================ 模块层
def test_module(tmpdir: str):
    log = os.path.join(tmpdir, "plan_log.jsonl")
    os.environ["SCHED_PLAN_LOG"] = log
    import importlib
    import plan_log as PL
    importlib.reload(PL)

    m = os.environ.get("SCHED_PLAN_LOG")
    ok("log_path 用 SCHED_PLAN_LOG", str(PL.log_path()) == log, f"{PL.log_path()}")

    env_ok = {"status": "ok",
              "items": [{"title": "写周报", "duration_min": 30}],
              "constraints": []}
    rid = PL.record(text="周一交周报", envelope=env_ok, feasible=True,
                    assignments=[{"title": "写周报", "start": "2026-12-15T09:00:00",
                                  "end": "2026-12-15T09:30:00"}],
                    elapsed_ms=123, session="s1", kind="plan")
    ok("record 返回 id", isinstance(rid, str) and len(rid) >= 8, rid)

    # 只追加
    with open(log, encoding="utf-8") as f:
        lines1 = [json.loads(x) for x in f if x.strip()]
    ok("文件里有一条 plan", len(lines1) == 1 and lines1[0]["type"] == "plan")
    ok("记录带有 输入/输出",
       lines1[0]["text"] == "周一交周报"
       and lines1[0]["items"][0]["title"] == "写周报"
       and lines1[0]["feasible"] is True)

    # 记一条 reject
    rid2 = PL.record(text="谢谢", envelope={"status": "reject", "items": [],
                                           "constraints": []},
                     feasible=False, assignments=None, elapsed_ms=50,
                     session="s2")
    rid3 = PL.record(text="周三上午别排", envelope={
        "status": "ok", "items": [{"title": "开会", "duration_min": 60}],
        "constraints": [{"kind": "keep_free", "day": "WE"}]},
        feasible=True, assignments=[], elapsed_ms=80, session="s3",
        kind="adjust")
    with open(log, encoding="utf-8") as f:
        n2 = len([x for x in f if x.strip()])
    ok("追加而非覆盖（3 条）", n2 == 3, n2)

    st = PL.stats()
    ok("stats.total = 3", st["total"] == 3, st)
    ok("stats.by_status 分布", st["by_status"].get("ok") == 2
       and st["by_status"].get("reject") == 1, st["by_status"])
    ok("stats.by_kind 有 adjust", st["by_kind"].get("adjust") == 1, st["by_kind"])
    ok("最初 flagged = 0", st["flagged"] == 0, st)

    ok("flag 返回 True", PL.flag(rid, "时长不对") is True)
    ok("flag 空 id 返回 False", PL.flag("") is False)
    st = PL.stats()
    ok("flag 后 flagged = 1", st["flagged"] == 1, st)
    ok("flag_notes 带备注",
       any(x.get("note") == "时长不对" for x in st.get("flag_notes", [])), st)

    fs = PL.failures()
    ok("failures 返回 1 条", len(fs) == 1, len(fs))
    ok("failure 里带原始输入和输出",
       fs[0]["text"] == "周一交周报" and fs[0]["note"] == "时长不对")
    ok("failure 带 flagged_at", bool(fs[0].get("flagged_at")))

    # 重复 flag 不会重复计数
    PL.flag(rid, "再标一次")
    ok("重复 flag 仍是 1 条", PL.stats()["flagged"] == 1, PL.stats()["flagged"])

    # 轮转：把上限调小，再写入足够多 → 老文件被改名成 .1
    old_max = PL.MAX_BYTES
    PL.MAX_BYTES = 200
    for i in range(10):
        PL.record(text="x" * 100, envelope={"status": "reject", "items": [],
                                           "constraints": []},
                  feasible=False, assignments=None, elapsed_ms=1)
    PL.MAX_BYTES = old_max
    ok("超过上限会轮转成 .1", os.path.exists(log + ".1"), log)

    # 坏行不影响读取
    with open(log, "a", encoding="utf-8") as f:
        f.write("{not json}\n")
    ok("坏行被跳过", PL.stats()["total"] >= 1)


# ================================================================ HTTP 层
def test_http(tmpdir: str):
    db = os.path.join(tmpdir, "t.db")
    log = os.path.join(tmpdir, "api_plan_log.jsonl")
    port = free_port()
    env = dict(os.environ)
    env["SCHED_DB"] = db
    env["SCHED_PLAN_LOG"] = log
    env["SCHED_LLAMA_URL"] = "http://127.0.0.1:1"
    env["SCHED_PLAN_LLAMA_URL"] = "http://127.0.0.1:1"
    errlog = open(os.path.join(tmpdir, "app.log"), "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(HERE),
         "--host", "127.0.0.1", "--port", str(port)],
        stdout=errlog, stderr=subprocess.STDOUT, env=env)
    base = f"http://127.0.0.1:{port}"
    try:
        ready = False
        for _ in range(60):
            time.sleep(0.5)
            try:
                s, _j = req(base + "/api/health")
                if s == 200:
                    ready = True
                    break
            except Exception:
                pass
        ok("服务起来了", ready)
        if not ready:
            return

        # 预置一条 plan 记录（不经过 /api/plan，因为它会去调模型）
        with open(log, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "plan", "id": "T1", "at": "2026-12-15T10:00:00",
                "session": "x", "kind": "plan", "text": "周一交周报",
                "base_text": "周一交周报", "adjusted": None, "status": "ok",
                "items": [{"title": "写周报", "duration_min": 30}],
                "constraints": [], "question": None, "feasible": True,
                "assignments": [], "elapsed_ms": 100}, ensure_ascii=False) + "\n")

        s, j = req(base + "/api/plan/stats")
        ok("GET /api/plan/stats 200", s == 200 and j.get("total") == 1, f"{s} {j}")
        ok("stats 带 path", bool(j.get("path")), j)

        s, j = req(base + "/api/plan/flag", {"id": "T1", "note": "抽错了"}, "POST")
        ok("POST /api/plan/flag 200", s == 200 and j.get("ok") is True, f"{s} {j}")

        s, j = req(base + "/api/plan/stats")
        ok("flag 后 flagged=1", j.get("flagged") == 1, j)

        s, j = req(base + "/api/plan/failures")
        ok("GET /api/plan/failures 返回 1 条",
           s == 200 and j.get("count") == 1
           and j["failures"][0]["id"] == "T1"
           and j["failures"][0]["note"] == "抽错了", f"{s} {j}")

        s, j = req(base + "/api/plan/flag", {"id": "  "}, "POST")
        ok("空 id -> 400", s == 400, f"{s} {j}")
    finally:
        proc.kill()
        errlog.close()


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="planlog_")
    test_module(tmpdir)
    test_http(tmpdir)

    print()
    if FAILS:
        print(f"失败 {len(FAILS)}/{CHECKS}: {FAILS}")
        return 1
    print(f"失败样本收集测试全部通过 ({CHECKS} 项)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
