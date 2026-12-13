#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1 闭环的自动化测试: 计划采纳 / 撤销。

为什么单独一个文件:
    这是二阶段唯一"会改动用户真实数据"的入口。计划再好, 采纳这一步写错了
    就是往日历里塞脏数据、或者撤销时误删别人的日程。所以必须能回归。

覆盖:
    accept      正常写入、返回 id、条数正确
    accept      空列表 / 时间非法 / 结束早于开始 -> 报错且不写脏数据
    accept      超过 50 条 -> 429? 不, 400
    undo        只删传进来的 id, 不碰已有日程
    undo        空列表是 no-op

跑法:
    .venv-planner\\Scripts\\python.exe bridge\\test_plan_accept.py

不需要 ortools（accept/undo 不碰求解器），但需要 fastapi/uvicorn。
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


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="planacc_")
    db = os.path.join(tmpdir, "t.db")
    port = free_port()
    env = dict(os.environ)
    env["SCHED_DB"] = db
    env["SCHED_LLAMA_URL"] = "http://127.0.0.1:1"      # accept/undo 用不到模型
    log = open(os.path.join(tmpdir, "app.log"), "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(HERE),
         "--host", "127.0.0.1", "--port", str(port)],
        stdout=log, stderr=subprocess.STDOUT, env=env)

    base = f"http://127.0.0.1:{port}"
    ready = False
    for _ in range(60):
        time.sleep(0.5)
        try:
            s, j = req(base + "/api/health")
            if s == 200:
                ready = True
                break
        except Exception:
            pass
    if not ready:
        proc.kill()
        print("服务起不来，日志:")
        print(Path(tmpdir, "app.log").read_text(encoding="utf-8", errors="replace")[-2000:])
        return 2

    try:
        # ---- 先塞一条"已有日程"，用来验证撤销不会误删 ----
        s, j = req(base + "/api/plan/accept", {"items": [{
            "title": "手动加的老日程", "start": "2026-12-01T09:00:00",
            "end": "2026-12-01T10:00:00", "module": "meeting"}]}, "POST")
        keep_id = (j.get("ids") or [None])[0]
        ok("预置一条已有日程", s == 200 and keep_id, f"{s} {j}")

        # ---- 正常采纳 ----
        items = [
            {"title": "写报告", "start": "2026-12-02T09:00:00",
             "end": "2026-12-02T11:00:00"},
            {"title": "读论文", "start": "2026-12-03T14:00:00",
             "end": "2026-12-03T15:00:00"},
        ]
        s, j = req(base + "/api/plan/accept", {"items": items}, "POST")
        ok("采纳 2 条成功", s == 200 and j.get("accepted") == 2, f"{s} {j}")
        ids = j.get("ids") or []
        ok("返回了 2 个 id", len(ids) == 2 and all(isinstance(i, int) for i in ids))

        s, j = req(base + "/api/events")
        titles = [e["title"] for e in (j.get("events") or [])]
        ok("日历里真的出现了这几条",
           "写报告" in titles and "读论文" in titles, f"{titles}")

        ev = [e for e in (j.get("events") or []) if e["title"] == "写报告"]
        ok("时长为 120 分钟", len(ev) == 1 and ev[0].get("duration_min") == 120,
           f"{ev}")

        # ---- 边界: 空列表 ----
        s, j = req(base + "/api/plan/accept", {"items": []}, "POST")
        ok("空列表 -> 400", s == 400, f"{s} {j}")

        # ---- 边界: 时间非法 / 结束早于开始 ----
        bad = [{"title": "坏数据1", "start": "not-a-time", "end": "2026-12-04T10:00:00"},
               {"title": "坏数据2", "start": "2026-12-04T12:00:00",
                "end": "2026-12-04T11:00:00"}]
        s, j = req(base + "/api/plan/accept", {"items": bad}, "POST")
        ok("非法时间被拒绝且不写库",
           s == 200 and j.get("accepted") == 0 and len(j.get("errors") or []) == 2,
           f"{s} {j}")
        s, j = req(base + "/api/events")
        titles = [e["title"] for e in (j.get("events") or [])]
        ok("脏数据没进日历", "坏数据1" not in titles and "坏数据2" not in titles,
           f"{titles}")

        # ---- 超过 50 条 ----
        many = [{"title": f"x{i}", "start": "2026-12-05T09:00:00",
                 "end": "2026-12-05T10:00:00"} for i in range(51)]
        s, j = req(base + "/api/plan/accept", {"items": many}, "POST")
        ok("超过 50 条 -> 400", s == 400, f"{s}")

        # ---- 撤销 ----
        s, j = req(base + "/api/plan/undo", {"ids": ids}, "POST")
        ok("撤销删除了 2 条", s == 200 and j.get("deleted") == 2, f"{s} {j}")

        s, j = req(base + "/api/events")
        titles = [e["title"] for e in (j.get("events") or [])]
        ok("被撤销的条目没了", "写报告" not in titles and "读论文" not in titles,
           f"{titles}")
        ok("★ 撤销没有误删已有日程", "手动加的老日程" in titles, f"{titles}")

        # ---- 撤销空列表 ----
        s, j = req(base + "/api/plan/undo", {"ids": []}, "POST")
        ok("撤销空列表是 no-op", s == 200 and j.get("deleted") == 0, f"{s} {j}")

        # ---- 撤销不存在的 id ----
        s, j = req(base + "/api/plan/undo", {"ids": [999999]}, "POST")
        ok("撤销不存在的 id 不报错", s == 200 and j.get("deleted") == 0, f"{s} {j}")

        # ---- 非法 module 会退化成 assignment ----
        s, j = req(base + "/api/plan/accept", {"items": [{
            "title": "奇怪模块", "start": "2026-12-06T09:00:00",
            "end": "2026-12-06T10:00:00", "module": "../../etc/passwd"}]}, "POST")
        ok("非法 module 不报错", s == 200 and j.get("accepted") == 1, f"{s} {j}")
        s, j = req(base + "/api/events")
        ev = [e for e in (j.get("events") or []) if e["title"] == "奇怪模块"]
        ok("非法 module 退化成 assignment",
           len(ev) == 1 and ev[0].get("module") == "assignment", f"{ev}")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        log.close()

    print()
    if FAILS:
        print(f"失败 {len(FAILS)}/{CHECKS}: {FAILS}")
        return 1
    print(f"计划采纳/撤销测试全部通过 ({CHECKS} 项)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
