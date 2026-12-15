#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日程助手 Web App —— 远程可视化日历

一句话自然语言 -> LoRA 模型 -> 结构化指令 -> 时间解析 -> SQLite -> 日历上看得见
"""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from executor import Store, execute                     # noqa: E402
from schema_models import Envelope, check_drift        # noqa: E402

# 推理后端: llama.cpp 的 OpenAI 兼容接口。
# 用 llama-server 而不是进程内 transformers 的原因:
#   1. 快 ~24 倍 (HF generate 逐 token 有 CPU 同步, 实测 11.5 tok/s -> llama.cpp 272 tok/s)
#   2. 支持 response_format=json_schema 约束解码, 让越界枚举结构上不可能出现
LLAMA_URL = os.environ.get("SCHED_LLAMA_URL", "http://127.0.0.1:8080").rstrip("/")
DB_PATH = os.environ.get("SCHED_DB") or os.path.join(HERE, "schedule.db")

# ---------------------------------------------------------------- 访问控制
# 这是一个"单人日历": 一台后端 + 自己的若干设备(电脑/手机), 大家看同一份数据。
# 所以不需要多用户数据隔离 —— 不同的人各自跑自己的后端和数据库, 天然就隔离了。
#
# 真正要防的是另一件事: 后端默认绑 0.0.0.0(手机要通过 Tailscale 访问), 又完全没有
# 鉴权, 于是同一网段任何人都能读你的日程、甚至 POST /api/reset 清空它。
# 所以这里提供一个共享令牌:
#   * 不设 SCHED_TOKEN -> 行为与以前完全一致(本机/可信内网用, 零门槛)
#   * 设了 SCHED_TOKEN -> 所有 /api/* 都要带 X-Sched-Token 头或 ?token= 参数
TOKEN = os.environ.get("SCHED_TOKEN", "").strip()
TOKEN_HEADER = "x-sched-token"


def _token_of(request: Request) -> str:
    return request.headers.get(TOKEN_HEADER) or request.query_params.get("token") or ""


def _authed(request: Request) -> bool:
    if not TOKEN:
        return True
    # 定时安全比较, 免得用响应时间逐字符猜令牌
    return hmac.compare_digest(_token_of(request), TOKEN)


def _find_schema() -> str:
    """定位 schedule_command.v2.json。

    契约的唯一事实源是仓库根的 schema/ 目录。历史上部署到 pod 时会把一份拷贝
    放进 bridge/ 一起上传, 所以这里两个位置都认。缺文件时给出可执行的提示,
    而不是抛一个裸的 FileNotFoundError —— 新克隆仓库的人会一头雾水。
    """
    env = os.environ.get("SCHED_SCHEMA")
    candidates = [
        env,
        os.path.join(HERE, "..", "schema", "schedule_command.v2.json"),
        os.path.join(HERE, "schedule_command.v2.json"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    raise SystemExit(
        "找不到 schema/schedule_command.v2.json。\n"
        f"  已查找: {[c for c in candidates if c]}\n"
        "  请确认在仓库根目录运行, 或用 SCHED_SCHEMA=<路径> 指定。"
    )


SCHEMA_PATH = _find_schema()
SCHEMA = json.load(open(SCHEMA_PATH, encoding="utf-8"))

# system prompt 必须与训练时逐字节一致 —— 它是模型契约的一部分
SYS = (
    "你是日程助手，把用户的中文请求转换为 JSON，只输出 JSON。"
    "status: ok=可执行, clarify=信息不足要反问, reject=与日程无关。"
    "commands[].module 取 class/exam/meeting/assignment/alarm/reminder/memo；"
    "when 含 date_kind(absolute/offset_day/weekday/month_day/unspecified)、date_value、"
    "week_offset、month_offset、time(HH:MM)、period(am/pm/none)、fuzzy、duration_min。"
    "date_kind=weekday 时要带上 week_offset：不带修饰说\"周二\"是 0，下周是 1，下下周是 2，下下下周是 3，上周是 -1；"
    "date_kind=month_day 时 date_value 只写几号，month_offset 同样用数值(下个月是 1)。"
    "规则：时间只能放进 when，不要放进 location 或 target_ref；不要自己计算绝对日期；"
    "用户没说上午下午时 period 填 none；与日程无关的请求用 reject 且 commands 为空。"
)

STATE: dict = {"ready": False, "err": None}
STORE = Store(DB_PATH)


def _llama_get(path: str, timeout: float = 5.0):
    with urllib.request.urlopen(LLAMA_URL + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def backend_health() -> dict:
    """探测 llama-server 是否可用"""
    try:
        props = _llama_get("/props")
        return {"ok": True, "model": props.get("default_generation_settings", {})
                .get("model", "?"), "n_ctx": props.get("default_generation_settings", {})
                .get("n_ctx")}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def extract_json(text: str):
    t = re.sub(r"^```(?:json)?", "", text.strip(), flags=re.M)
    t = re.sub(r"```\s*$", "", t, flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        raise ValueError("输出里找不到 JSON 对象")
    return json.loads(t[i:j + 1])


def generate(user_text: str, extra: str | None = None) -> tuple[str, float]:
    """调用 llama-server, 带 json_schema 约束解码"""
    msgs = [{"role": "system", "content": SYS}, {"role": "user", "content": user_text}]
    if extra:
        msgs.append({"role": "user", "content": extra})
    body = {
        "messages": msgs,
        "max_tokens": 256,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},
        # ★ 约束解码: 输出必然符合 SCHEMA, 越界枚举不可能出现
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "schedule_command", "schema": SCHEMA}},
    }
    req = urllib.request.Request(LLAMA_URL + "/v1/chat/completions",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            j = json.loads(r.read().decode("utf-8"))
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接推理服务 {LLAMA_URL}: {e}")
    dt = (time.time() - t0) * 1000
    return j["choices"][0]["message"]["content"].strip(), round(dt)


def _validate(obj):
    try:
        return Envelope.model_validate(obj), []
    except ValidationError as e:
        return None, [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
                      for err in e.errors()]


# 契约能表达的偏移范围: week_offset / month_offset 都是 -2..4。
# 超出范围时模型只能压到边界值(实测"下下下下下周二"会被压成 4), 会静默写错日期,
# 所以这里主动反问, 而不是等它写错。
MAX_OFFSET = 4

# 模型不知道"现在是哪一年", 所以"今年/明年/去年"这类相对年份表达它只能猜,
# 实测"今年12月31号"被输出成 01-12。宁可反问, 也不写错。
YEAR_MARKERS = ["今年", "明年", "后年", "去年", "前年", "本年", "次年"]


def consistency_guard(text: str, env: dict) -> str | None:
    """输入与解析结果的一致性检查; 返回需要向用户追问的话, 或 None"""
    m = re.search(r"下{5,}", text)          # 下下下下下...
    if m:
        return (f"「{m.group(0)}」这个跨度的偏移太大（我最多支持 {MAX_OFFSET} 周/月），"
                f"怕算错日期。请直接说具体日期。")

    hit = [y for y in YEAR_MARKERS if y in text]
    if hit:
        cmds = env.get("commands") or []
        w = (cmds[0].get("when") or {}) if cmds else {}
        # 只有模型自己"算"了年份才危险; 明确写了 2026-xx-xx 的放行
        dv = str(w.get("date_value") or "")
        if w.get("date_kind") == "absolute" and not re.match(r"^\d{4}-", dv):
            return (f"这句话里有「{hit[0]}」，但模型无法知道当前年份，它可能会算错。"
                    f"请直接写明年份，例如「{datetime.now().year}年12月31号晚上八点」。")

    cmds = env.get("commands") or []
    # 输入里明确说了"X月Y号", 模型却只回 month_day(丢掉月份) -> 说明它把"十月"当成了"10号"
    if re.search(r"\d{1,2}月", text) or re.search(r"[一二三四五六七八九十]{1,3}月", text):
        for c in cmds:
            w = c.get("when") or {}
            if w.get("date_kind") == "month_day" and w.get("month_offset") is None:
                return ("这句话里有明确的月份，但模型把月份丢了，很可能算错日期。"
                        "请再说一次，例如「10月23号下午三点」。")

    for c in cmds:
        w = c.get("when") or {}
        for k in ("week_offset", "month_offset"):
            v = w.get(k)
            if v is not None and not (-2 <= int(v) <= MAX_OFFSET):
                return f"{k}={v} 超出我能处理的范围（-2 ~ {MAX_OFFSET}），怕算错日期。"
    return None


def run_pipeline(user_text: str) -> dict:
    t0 = time.time()
    res: dict = {"input": user_text, "steps": [], "attempts": []}
    try:
        raw, gen_ms = generate(user_text)
    except Exception as e:
        return {**res, "error": f"模型生成失败: {type(e).__name__}: {e}"}
    res["model_raw"], res["gen_ms"] = raw, gen_ms
    res["attempts"].append(raw)
    res["steps"].append({"name": "模型生成", "ok": True, "ms": gen_ms})

    try:
        obj = extract_json(raw)
        res["steps"].append({"name": "JSON 解析", "ok": True})
    except Exception as e:
        return {**res, "parse_ok": False, "schema_ok": False,
                "steps": res["steps"] + [{"name": "JSON 解析", "ok": False, "detail": str(e)}],
                "error": f"输出不是合法 JSON: {e}"}

    env, errs = _validate(obj)
    if errs:
        res["steps"].append({"name": "Schema 校验", "ok": False, "detail": "; ".join(errs)})
        fix = ("上一次输出违反了 Schema，错误如下：\n" + "\n".join(errs) +
               "\n请重新只输出一个修正后的 JSON 对象，不要解释。")
        try:
            raw2, gen2 = generate(user_text, extra=fix)
            res["attempts"].append(raw2)
            res["model_raw"] = raw2
            res["gen_ms"] += gen2
            obj2 = extract_json(raw2)
            env, errs2 = _validate(obj2)
            res["steps"].append({"name": "错误回灌重试", "ok": not errs2, "ms": gen2,
                                 "detail": None if not errs2 else "; ".join(errs2)})
            if errs2:
                return {**res, "schema_ok": False, "schema_error": errs2}
        except Exception as e:
            return {**res, "schema_ok": False, "schema_error": errs + [f"重试仍失败: {e}"]}
    else:
        res["steps"].append({"name": "Schema 校验", "ok": True})

    res["schema_ok"] = True
    res["envelope"] = env.model_dump(exclude_none=True)

    guard = consistency_guard(user_text, res["envelope"])
    if guard:
        res["steps"].append({"name": "一致性检查", "ok": False, "detail": guard})
        res["execution"] = {"kind": "need_clarify", "detail": guard, "items": []}
        res["total_ms"] = round((time.time() - t0) * 1000)
        return res

    out = execute(env.model_dump(exclude_none=True), STORE, datetime.now())
    res["execution"] = {"kind": out.kind, "detail": out.detail,
                        "items": out.event.get("items", [])}
    res["steps"].append({"name": "写入日程", "ok": out.kind == "executed",
                         "detail": out.detail if out.kind != "executed" else None})
    res["total_ms"] = round((time.time() - t0) * 1000)
    return res


# ------------------------------------------------------------------ HTTP

app = FastAPI(title="日程助手")

# 主题 token 由 theme/gen_theme.py 生成到 static/theme.css; 目录不存在时静默跳过,
# 页面会退回没有变量的默认样式而不是 500。
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_STATIC_DIR):
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


class ChatIn(BaseModel):
    text: str


class PlanIn(BaseModel):
    text: str
    # 会话标识: 同一个 session 的连续规划共享"上一版计划"，用于 stability
    session: str = "default"
    # keep=True 时，能留的任务尽量留在原位（求解器的 pinned_start 稳定性约束）
    keep: bool = False


class PlanFlagIn(BaseModel):
    """前端「这条不对」按钮的请求体：log_id + 可选的一句备注。"""
    id: str
    note: str = ""


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    """设了 SCHED_TOKEN 时, 所有 /api/* 都要带令牌。

    /api/health 例外: 客户端得先能问出"你到底需不需要令牌", 否则只能看到一个
    401 而分不清是令牌错还是地址错。health 在未授权时只返回存活状态。
    """
    path = request.url.path
    if TOKEN and path.startswith("/api/") and path != "/api/health" and not _authed(request):
        return JSONResponse(
            {"error": "需要访问令牌", "auth_required": True,
             "hint": "在请求头加 X-Sched-Token, 或 URL 上加 ?token="},
            status_code=401)
    return await call_next(request)


@app.on_event("startup")
def _startup():
    # 只记一条启动日志, 不把探测结果当成永久状态。
    # 原因: systemd / 计划任务会同时拉起 llama-server 和本 App, App 很可能先就绪,
    # 而 llama-server 加载模型要几秒。若在这里把 ready 定死, App 会永久报"不可用"。
    h = backend_health()
    if h["ok"]:
        STATE.update(ready=True, backend="llama.cpp")
    else:
        STATE["err"] = f"启动时推理服务尚未就绪: {h.get('error')}"
    print(f"[startup] backend_ok={h['ok']} {STATE.get('err') or ''}", flush=True)


@app.get("/api/health")
def health(request: Request):
    h = backend_health()          # ★ 每次实时探测, 不用启动时的缓存
    if not _authed(request):
        # 没带令牌时只回答"进程活着、需要令牌", 不泄露日程条数等数据
        return {"ready": h["ok"], "auth_required": True,
                "error": None if h["ok"] else h.get("error"),
                "backend": "llama.cpp + json_schema 约束解码"}
    # 规划用的模型地址要单独报出来：一阶段 0.6B 和二阶段 4B 是两个端口，
    # 只看 llama_url 会以为规划也走了 4B（踩过：/api/plan 曾一直用 0.6B）。
    try:
        import planning as _planning
        plan_url = _planning.LLAMA_URL
    except Exception:
        plan_url = None
    return {"ready": h["ok"],
            "error": None if h["ok"] else h.get("error"),
            "backend": "llama.cpp + json_schema 约束解码",
            "llama_url": LLAMA_URL, "llama_ok": h["ok"], "llama_err": h.get("error"),
            "plan_llama_url": plan_url,
            "n_ctx": h.get("n_ctx"),
            "schema_drift": check_drift(SCHEMA_PATH), "events": STORE.count(),
            "auth_required": bool(TOKEN),
            "server_date": date.today().isoformat()}


@app.post("/api/chat")
def chat(body: ChatIn):
    # 不做启动期状态门禁: generate() 内部连不上会抛错并返回可读信息,
    # 这样推理服务晚几秒起来也能自动恢复, 不需要重启 App。
    return run_pipeline(body.text.strip())


# ---------------------------------------------------------------- 二阶段: 规划
@app.post("/api/plan")
def plan_endpoint(body: PlanIn):
    """杂乱文本 → 待办+约束 → CP-SAT 计划。

    与 /api/chat 的区别:
      /api/chat  一条命令 -> 一条日程（命令式）
      /api/plan  一段素材 -> 一个可行周计划（规划式）

    分工: 模型只做抽取(planning.extract), 排期由 planner.plan 确定性求解。
    模型绝不算日期、绝不排时间 —— 与一阶段"模型不算日期"是同一条原则。

    多轮（keep=True）: 记住上一版计划, 把仍然存在的任务用 pinned_start 锁在原位,
    只让受影响的任务挪动。这是"改一处不动全局"的实现 —— 不需要模型做 diff,
    稳定性由求解器的稳定性软约束保证。
    """
    t0 = time.perf_counter()
    try:
        from planning import plan_from_envelope, plan_from_text
        import adjust
    except ImportError as e:                     # 没装 ortools 的降级
        return JSONResponse(
            {"error": f"规划求解器不可用（缺依赖）: {e}",
             "hint": "pip install -r bridge/requirements-planner.txt"},
            status_code=503)

    state = LAST_PLANS.get(body.session) if body.keep else None
    prev = (state or {}).get("assignments") or None
    out = {"kept_from_prev": bool(state)}

    # ---- 多轮调整 ----
    # ★ 不能把"原始素材 + 追加的一句"拼起来重抽。
    #   实测：追加"游戏时间放在晚上十点"，模型会把它当成**新任务「游戏时间」**，
    #   因为它只会"从文本里提取任务"，没有"修改已有任务"的概念。
    #   正确做法：用确定性规则把追加文本解析成操作（改时间/删除），直接改上一版信封。
    #   解析不出来（比如追加的是一条新限制"周三上午别排"）才退回整体重抽。
    adjusted_desc = None
    if state:
        parsed = adjust.parse_adjustment(body.text.strip(),
                                         state["envelope"].get("items") or [])
        if parsed:
            env2, fixed, adjusted_desc = adjust.apply_ops(
                state["envelope"], parsed["ops"], prev or [])
            try:
                res = plan_from_envelope(env2, prev=prev, fixed_starts=fixed)
                env = env2
            except Exception as e:
                _record_error(body.text.strip(), body.session, str(e),
                              kind="adjust_error",
                              base_text=(state or {}).get("text"))
                return JSONResponse({"error": f"调整后排期失败: {e}"}, status_code=422)
            # 跳过后面的整体抽取
            return _finish_plan(out, env, res, body.session, prev, t0,
                                adjusted_desc, LAST_PLANS,
                                base_text=(state or {}).get("text"),
                                text=body.text.strip())

    # ★ 兜底：追加的不是"调整语句"（比如一条新限制"周三上午别排东西"）。
    #   此时前端只发了这一句，**不能拿它单独重抽** —— 那样会把原有事项全丢掉。
    #   必须用「原始素材 + 追加」，并且沿用 base_text。
    base_text = (state or {}).get("text")
    if state and base_text:
        text_for_plan = base_text.rstrip("。；; ") + "；" + body.text.strip()
    else:
        text_for_plan = body.text.strip()

    try:
        # ★ 不要传 llama_url=LLAMA_URL（那是**一阶段**的 0.6B 地址）。
        #   plan_from_text 内部会把这个参数写进 planning 模块的全局 LLAMA_URL，
        #   把 SCHED_PLAN_LLAMA_URL（微调后的 4B）覆盖掉 —— 实测导致 /api/plan
        #   一直用 0.6B 抽取，时长/截止全错，而 supervisor 日志看着一切正常。
        #   传 None 让 planning 自己按 SCHED_PLAN_LLAMA_URL -> SCHED_LLAMA_URL 解析。
        env, res = plan_from_text(text_for_plan, prev=prev)
    except Exception as e:
        _record_error(body.text.strip(), body.session, str(e),
                      base_text=text_for_plan)
        return JSONResponse({"error": f"抽取失败: {e}"}, status_code=422)

    return _finish_plan(out, env, res, body.session, prev, t0, None, LAST_PLANS,
                        base_text=text_for_plan, text=body.text.strip())


def _finish_plan(out, env, res, session, prev, t0, adjusted_desc, store,
                 base_text=None, text=None):
    """把计划结果整理成响应，并记住这一版（供下一轮调整用）。

    每次请求都会在最后调用 _record_plan 记一条本地日志（失败样本收集，
    见 plan_log.py），返回里带 log_id 供前端「这条不对」标记。
    """
    out = dict(out)
    out["envelope"] = env
    out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000)
    if adjusted_desc:
        out["adjusted"] = adjusted_desc

    if res is None:                              # clarify / reject
        out["plan"] = None
        out["message"] = env.get("question") or "这段文字里没有可规划的事项"
    else:
        new_asg = [
            {"task_id": a.task_id, "title": a.title,
             "start": a.start.isoformat(), "end": a.end.isoformat(),
             "chunk": a.chunk}
            for a in res.assignments
        ]
        out["plan"] = {
            "feasible": res.feasible,
            "objective": res.objective,
            "solve_ms": res.solve_ms,
            "violations": res.violations,
            "note": res.note or None,
            "assignments": new_asg,
            "diff": _plan_diff(prev or [], new_asg) if prev else None,
            "prev_count": len(prev or []),
        }
        if res.feasible:
            store[session] = {"assignments": new_asg, "envelope": env,
                              # 记住原始素材：兜底重抽时要用「原文 + 追加」，
                              # 只拿追加的那句去重抽会把原有事项全丢掉
                              "text": base_text or "",
                              "at": datetime.now().isoformat(timespec="seconds")}

    out["log_id"] = _record_plan(text, env, out.get("plan"), out["elapsed_ms"],
                                 session, adjusted_desc, base_text)
    return out


def _record_plan(text, env, plan, elapsed_ms, session, adjusted_desc, base_text):
    """失败样本收集：记一条。任何异常都不能影响主流程。"""
    try:
        import plan_log
        if adjusted_desc:
            kind = "adjust"
        elif base_text and text and base_text.strip() != text.strip():
            kind = "append"           # 追加素材后整体重抽
        else:
            kind = "plan"
        feasible = None
        if plan is not None:
            feasible = bool(plan.get("feasible"))
        elif env.get("status") in ("clarify", "reject"):
            feasible = False
        return plan_log.record(
            text=text or "", envelope=env, feasible=feasible,
            assignments=(plan or {}).get("assignments"),
            elapsed_ms=elapsed_ms or 0, session=session, kind=kind,
            base_text=base_text, adjusted=adjusted_desc or None)
    except Exception:
        return None


def _record_error(text, session, err, kind="error", base_text=None):
    """模型/求解失败（422）也要进日志 —— 这些恰恰是最该复盘的失败。"""
    try:
        import plan_log
        return plan_log.record(
            text=text or "", envelope={"status": "error"}, feasible=None,
            assignments=None, elapsed_ms=0, session=session, kind=kind,
            base_text=base_text)
    except Exception:
        return None


@app.post("/api/plan/flag")
def plan_flag(body: PlanFlagIn):
    """把某条规划标成「不对」—— 失败样本收集的入口（前端按钮调这里）。"""
    try:
        import plan_log
    except ImportError:
        return JSONResponse({"error": "plan_log 不可用"}, status_code=503)
    if not plan_log.flag(body.id.strip(), body.note.strip()):
        return JSONResponse({"error": "记录 id 为空或写入失败"}, status_code=400)
    return {"ok": True, "id": body.id}


@app.get("/api/plan/stats")
def plan_stats():
    """看看用过多少、各状态占比、被标不对多少 —— 反馈回路的仪表。"""
    try:
        import plan_log
    except ImportError:
        return JSONResponse({"error": "plan_log 不可用"}, status_code=503)
    return plan_log.stats()


@app.get("/api/plan/failures")
def plan_failures(limit: int = 50):
    """被标记为「不对」的记录（带完整输入输出，供复盘/做下一轮数据）。"""
    try:
        import plan_log
    except ImportError:
        return JSONResponse({"error": "plan_log 不可用"}, status_code=503)
    fs = plan_log.failures()[:max(1, min(limit, 500))]
    return {"count": len(fs), "failures": fs}


# 会话级：记住上一版计划，用于"保持已排好的不动"
LAST_PLANS: dict[str, dict] = {}


def _plan_diff(prev: list[dict], new: list[dict]) -> dict:
    """对比两版计划，标出 新增 / 移动 / 不变 / 消失。

    按 (标题, 块号) 配对 —— 标题是模型抽的，可能变，所以对不上的就算"新增+消失"，
    这本身也是有用的信号（说明抽取结果变了）。
    """
    key = lambda a: (a.get("title", ""), a.get("chunk", 0))
    pmap = {key(a): a for a in prev}

    items = []
    seen = set()
    for a in new:
        k = key(a)
        seen.add(k)
        old = pmap.get(k)
        if old is None:
            st = "new"
        elif old.get("start") == a.get("start"):
            st = "same"
        else:
            st = "moved"
        items.append({"title": a.get("title"), "chunk": a.get("chunk", 0),
                      "start": a.get("start"), "status": st,
                      "old_start": old.get("start") if old else None})
    gone = [{"title": a.get("title"), "chunk": a.get("chunk", 0),
             "start": a.get("start")} for k, a in pmap.items() if k not in seen]
    return {"items": items, "gone": gone,
            "moved": sum(1 for x in items if x["status"] == "moved"),
            "same": sum(1 for x in items if x["status"] == "same"),
            "new": sum(1 for x in items if x["status"] == "new")}


# ---------------------------------------------------------------- 二阶段: 闭环
# 光生成计划没用 —— 用户看完得能"采纳"，把它们真正写进日历，并且能撤销。
# 没有这一步，规划功能就是条死路。
EVENT_MODULES = ("class", "exam", "meeting", "assignment", "alarm", "reminder", "memo")


class PlanItemIn(BaseModel):
    title: str
    start: str            # ISO datetime
    end: str              # ISO datetime
    module: str = "assignment"
    notes: str | None = None


class PlanAcceptIn(BaseModel):
    items: list[PlanItemIn]


class PlanUndoIn(BaseModel):
    ids: list[int]


@app.post("/api/plan/accept")
def plan_accept(body: PlanAcceptIn):
    """把选中的计划条目写进日历。

    撤销信息由前端持有（返回的 ids），服务端不留状态 —— 少一处不一致的来源。
    """
    if not body.items:
        return JSONResponse({"error": "没有选中任何安排"}, status_code=400)
    if len(body.items) > 50:
        return JSONResponse({"error": "一次最多采纳 50 条"}, status_code=400)

    now = datetime.now().isoformat(timespec="seconds")
    ids: list[int] = []
    errors: list[dict] = []
    for it in body.items:
        try:
            s = datetime.fromisoformat(it.start)
            e = datetime.fromisoformat(it.end)
        except ValueError:
            errors.append({"title": it.title, "error": "时间格式不对"})
            continue
        dur = int((e - s).total_seconds() // 60)
        if dur <= 0:
            errors.append({"title": it.title, "error": "结束早于开始"})
            continue
        mod = it.module if it.module in EVENT_MODULES else "assignment"
        ids.append(STORE.insert({
            "module": mod, "action": "add",
            "title": (it.title or "未命名")[:60],
            "start_ts": s.isoformat(timespec="seconds"),
            "duration_min": dur, "remind_before_min": None,
            "location": None, "priority": "normal",
            "notes": it.notes, "ambiguous": 0, "raw_when": None,
            "created_at": now,
        }))
    return {"ok": not errors, "ids": ids, "accepted": len(ids), "errors": errors}


@app.post("/api/plan/undo")
def plan_undo(body: PlanUndoIn):
    """撤销上一次采纳：按 id 删除。只删传进来的 id，绝不碰别的日程。"""
    ids = [i for i in body.ids if isinstance(i, int)]
    if not ids:
        return {"ok": True, "deleted": 0}
    ph = ",".join("?" * len(ids))
    n = STORE.execute(f"DELETE FROM events WHERE id IN ({ph})", tuple(ids))
    return {"ok": True, "deleted": n}


@app.get("/api/events")
def events():
    rows = STORE.fetch(
        "SELECT id,module,title,start_ts,duration_min,remind_before_min,location,priority,"
        "notes,ambiguous,created_at FROM events ORDER BY start_ts IS NULL, start_ts, id")
    cols = ["id", "module", "title", "start", "duration_min", "remind", "location",
            "priority", "notes", "ambiguous", "created_at"]
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        d["ambiguous"] = bool(d["ambiguous"])
        d["end"] = None
        if d["start"] and d["duration_min"]:
            try:
                d["end"] = (datetime.fromisoformat(d["start"])
                            + timedelta(minutes=int(d["duration_min"]))).isoformat()
            except Exception:
                pass
        out.append(d)
    return {"events": out}


@app.delete("/api/events/{eid}")
def delete_event(eid: int):
    STORE.execute("DELETE FROM events WHERE id=?", (eid,))
    return {"ok": True, "events": STORE.count()}


@app.post("/api/reset")
def reset():
    # 这是唯一一个会一次性毁掉全部数据的端点。加了令牌之后已经挡住了外人,
    # 这里再要一个显式确认, 免得前端误调用(或者以后接上模型自主调用)时手滑清空。
    STORE.clear()
    return {"ok": True, "events": 0}


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>我的日程</title>
<link rel="stylesheet" href="/static/theme.css"/>
<script>/* 尽早定主题, 避免刷新时闪一下 */(function(){try{
var q=new URLSearchParams(location.search).get("theme");
var p=(q==="paper"||q==="night")?q:(localStorage.getItem("sched-theme")||"auto");
var d=p==="auto"?(matchMedia("(prefers-color-scheme: dark)").matches?"night":"paper"):p;
document.documentElement.setAttribute("data-theme",d==="paper"?"paper":"night");
}catch(e){}})();</script>
<style>
*{box-sizing:border-box}
body{margin:0;font:15px/1.6 var(--font-body);background:var(--bg);color:var(--fg)}
.wrap{max-width:1240px;margin:0 auto;padding:20px}
.top{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:16px}
h1{font-size:19px;margin:0;font-weight:650;font-family:var(--font-title);letter-spacing:.2px}
.badge{font-size:12px;padding:3px 10px;border-radius:var(--r-chip);background:var(--chip-bg);
       color:var(--muted);border:1px solid var(--line)}
.badge.ok{background:color-mix(in srgb,var(--ok) 13%,var(--card));color:var(--ok);
          border-color:color-mix(in srgb,var(--ok) 38%,var(--line))}
.badge.bad{background:color-mix(in srgb,var(--danger) 13%,var(--card));color:var(--danger);
           border-color:color-mix(in srgb,var(--danger) 38%,var(--line))}
.themebtn{margin-left:auto;display:flex;gap:2px;background:var(--chip-bg);
          border:1px solid var(--line);border-radius:var(--r-chip);padding:3px}
.themebtn button{background:transparent;color:var(--muted);padding:5px 13px;font-size:12.5px;
                 border-radius:var(--r-chip);font-weight:600}
.themebtn button.on{background:var(--card);color:var(--fg);box-shadow:var(--shadow)}

.addbar{background:var(--card);border:1px solid var(--line);border-radius:var(--r-card);
        padding:14px;margin-bottom:16px;box-shadow:var(--shadow)}
.addrow{display:flex;gap:10px}
input#q{flex:1;background:var(--bg);border:1px solid var(--line);border-radius:var(--r-btn);
        color:var(--fg);padding:12px 14px;font:15px inherit}
input#q::placeholder{color:var(--muted);opacity:.8}
input#q:focus{outline:none;border-color:var(--accent)}
button{border:0;border-radius:var(--r-btn);cursor:pointer;font-size:14px;font-weight:550;
       padding:11px 22px;font-family:inherit}
#go{background:var(--accent);color:var(--on-accent)}
#go:hover{filter:brightness(1.12)}
#go:disabled{background:var(--chip-bg);color:var(--muted);cursor:not-allowed;filter:none}
.ghost{background:var(--chip-bg);color:var(--muted);padding:11px 16px}
.ghost:hover{color:var(--fg)}
.chips{display:flex;gap:7px;flex-wrap:wrap;margin-top:11px}
.chip{font-size:12.5px;padding:5px 11px;border-radius:var(--r-chip);background:var(--chip-bg);
      border:1px solid var(--line);color:var(--muted);cursor:pointer}
.chip:hover{border-color:var(--accent);color:var(--accent)}

.layout{display:grid;grid-template-columns:1fr 360px;gap:16px}
@media(max-width:1000px){.layout{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r-card);
      padding:16px;box-shadow:var(--shadow)}
.card h2{font-size:13px;margin:0 0 12px;color:var(--muted);font-weight:600;letter-spacing:.4px}

.calhead{display:flex;align-items:center;gap:12px;margin-bottom:12px}
.calhead .m{font-size:17px;font-weight:650;min-width:150px;font-family:var(--font-title)}
.nav{background:var(--chip-bg);color:var(--fg);padding:6px 13px;font-size:15px;
     border-radius:var(--r-btn)}
.nav:hover{color:var(--accent)}
.today-btn{background:color-mix(in srgb,var(--accent) 15%,var(--card));color:var(--accent);
           padding:6px 13px;font-size:13px;border-radius:var(--r-btn)}

.grid{display:grid;grid-template-columns:repeat(7,1fr);gap:6px}
.wd{text-align:center;font-size:12px;color:var(--muted);padding:6px 0;font-weight:600}
.cell{min-height:96px;background:var(--card2);border:1px solid transparent;
      border-radius:var(--r-cell);padding:6px;cursor:pointer;overflow:hidden;
      transition:border-color var(--dur) ease-out,background var(--dur) ease-out}
.cell:hover{border-color:color-mix(in srgb,var(--fg) 20%,transparent)}
.cell.out{opacity:.32}
.cell.today{border-color:var(--accent)}
.cell.sel{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 13%,var(--card2))}
.cell .d{font-size:12.5px;color:var(--muted);margin-bottom:4px;font-weight:600;
         font-variant-numeric:var(--num-variant)}
.cell.today .d{color:var(--accent)}

.ev{--mc:var(--m-memo);font-size:11.5px;line-height:1.35;padding:2px 5px;margin-bottom:3px;
    border-radius:5px;border-left:var(--ev-bar) solid var(--mc);
    background:color-mix(in srgb,var(--mc) 14%,var(--card2));color:var(--fg);
    white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ev::before{content:"";display:var(--dot-display);width:var(--marker-size);
            height:var(--marker-size);border-radius:50%;background:var(--mc);
            margin-right:5px;vertical-align:middle}
.ev.class{--mc:var(--m-class)}.ev.exam{--mc:var(--m-exam)}.ev.meeting{--mc:var(--m-meeting)}
.ev.assignment{--mc:var(--m-assignment)}.ev.alarm{--mc:var(--m-alarm)}
.ev.reminder{--mc:var(--m-reminder)}.ev.memo{--mc:var(--m-memo)}
.ev .t{color:var(--muted);margin-right:4px;font-variant-numeric:var(--num-variant)}
.more{font-size:11px;color:var(--muted);padding-left:5px}

.daylist{display:flex;flex-direction:column;gap:9px;max-height:420px;overflow-y:auto}
.item{--mc:var(--m-memo);background:color-mix(in srgb,var(--mc) 8%,var(--card2));
      border-left:var(--ev-bar) solid var(--mc);border-radius:8px;padding:10px 12px}
.item.class{--mc:var(--m-class)}.item.exam{--mc:var(--m-exam)}.item.meeting{--mc:var(--m-meeting)}
.item.assignment{--mc:var(--m-assignment)}.item.alarm{--mc:var(--m-alarm)}
.item.reminder{--mc:var(--m-reminder)}.item.memo{--mc:var(--m-memo)}
.item .h{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.item .ti{font-weight:600;font-size:14.5px}
.item .tm{color:var(--mc);font-size:13px;font-variant-numeric:tabular-nums}
.item .meta{font-size:12px;color:var(--muted);margin-top:3px}
.del{background:transparent;color:var(--muted);padding:2px 7px;font-size:15px;line-height:1;
     border-radius:6px}
.del:hover{background:color-mix(in srgb,var(--danger) 15%,transparent);color:var(--danger)}
.tagline{display:flex;gap:6px;flex-wrap:wrap;margin-top:5px}
.tag{font-size:11px;padding:1px 7px;border-radius:5px;background:var(--chip-bg);color:var(--muted)}
.warn{background:color-mix(in srgb,var(--warn) 18%,var(--card));color:var(--warn)}
.past{background:color-mix(in srgb,var(--danger) 15%,var(--card));color:var(--danger)}
.empty{color:var(--muted);font-size:13.5px;padding:8px 0}

.result{margin-top:14px;font-size:13.5px;border-radius:9px;padding:11px 13px;display:none}
.result.show{display:block}
.result.ok{background:color-mix(in srgb,var(--ok) 12%,var(--card));
           border:1px solid color-mix(in srgb,var(--ok) 35%,var(--line))}
.result.warn{background:color-mix(in srgb,var(--warn) 12%,var(--card));
             border:1px solid color-mix(in srgb,var(--warn) 35%,var(--line))}
.result.err{background:color-mix(in srgb,var(--danger) 12%,var(--card));
            border:1px solid color-mix(in srgb,var(--danger) 35%,var(--line))}
details{margin-top:12px}
summary{cursor:pointer;color:var(--muted);font-size:12.5px;padding:5px 0}
summary:hover{color:var(--fg)}
pre{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:11px;
    overflow-x:auto;font:12.5px/1.55 "Cascadia Code",Consolas,monospace;margin:8px 0 0;
    white-space:pre-wrap;word-break:break-word;color:var(--muted)}
.step{display:flex;gap:8px;padding:4px 0;font-size:12.5px;color:var(--muted)}
.dot{width:7px;height:7px;border-radius:50%;margin-top:7px;flex:none}
.dot.g{background:var(--ok)}.dot.r{background:var(--danger)}
.spin{display:inline-block;width:13px;height:13px;border-radius:50%;vertical-align:-2px;
      border:2px solid color-mix(in srgb,var(--on-accent) 35%,transparent);
      border-top-color:var(--on-accent);animation:s .7s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}
.memo-b{background:var(--card2);border-radius:8px;padding:8px 11px;font-size:13px;margin-bottom:7px}
.memo-b .n{color:var(--muted);font-size:12px}

/* ---- 二阶段: 素材 → 计划 面板 ---- */
.planhead{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.plantitle{font-weight:650;font-size:15px;font-family:var(--font-title)}
.planhint{font-size:12px;color:var(--muted)}
#ptext{width:100%;background:var(--bg);border:1px solid var(--line);border-radius:var(--r-btn);
       color:var(--fg);padding:11px 13px;font:14px/1.6 inherit;resize:vertical;font-family:inherit}
#ptext::placeholder{color:var(--muted);opacity:.8}
#ptext:focus{outline:none;border-color:var(--accent)}
#pgo{background:var(--accent);color:var(--on-accent)}
#pgo:hover{filter:brightness(1.12)}
#pgo:disabled{background:var(--chip-bg);color:var(--muted);cursor:not-allowed;filter:none}
.pday{margin-bottom:14px}
.pday h3{font-size:13px;margin:0 0 7px;color:var(--muted);font-weight:600}
.pitem{display:flex;gap:10px;align-items:baseline;cursor:pointer;
       background:color-mix(in srgb,var(--accent) 7%,var(--card2));
       border-left:var(--ev-bar) solid var(--accent);
       border-radius:8px;padding:8px 11px;margin-bottom:6px;font-size:13.5px}
.pitem:hover{background:color-mix(in srgb,var(--accent) 13%,var(--card2))}
.pitem:has(input.pk:not(:checked)){opacity:.45;border-left-color:var(--line)}
.pitem .pk{accent-color:var(--accent);width:15px;height:15px;flex:none;
           align-self:center;margin:0;cursor:pointer}
.pitem .pt{color:var(--accent);font-variant-numeric:tabular-nums;font-size:12.5px;min-width:100px}
.pitem .pn{flex:1}
.pitem .pc{font-size:11px;color:var(--muted)}
/* 计划工具栏: 全选/全不选/反选 + 采纳 */
.plantools{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
.pcount{font-size:12.5px;color:var(--muted)}
.mini{background:var(--chip-bg);color:var(--fg);border:1px solid var(--line);
      border-radius:var(--r-btn);padding:5px 11px;font:inherit;font-size:12.5px;cursor:pointer}
.mini:hover{border-color:var(--accent);color:var(--accent)}
#paccept{background:var(--accent);color:var(--on-accent);border:none;
         border-radius:var(--r-btn);padding:7px 15px;font:inherit;font-size:13px;
         font-weight:600;cursor:pointer;margin-left:auto}
#paccept:hover{filter:brightness(1.12)}
#paccept:disabled{background:var(--chip-bg);color:var(--muted);cursor:not-allowed;filter:none}
#pundo{margin-left:8px;vertical-align:middle}
/* 多轮调整: 追加限制 / diff 状态 */
.planadjust{display:none;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px;
            padding-top:12px;border-top:1px dashed var(--line)}
.planadjust input{flex:1;min-width:240px;background:var(--bg);border:1px solid var(--line);
                  border-radius:var(--r-btn);color:var(--fg);padding:8px 12px;
                  font:inherit;font-size:13.5px}
.planadjust input:focus{outline:none;border-color:var(--accent)}
.dline{margin-top:6px;font-size:12.5px;color:var(--muted)}
.dstat{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11.5px;margin-right:2px}
.dstat.same{background:color-mix(in srgb,var(--muted) 16%,transparent);color:var(--muted)}
.dstat.moved{background:color-mix(in srgb,var(--warn) 20%,transparent);color:var(--warn)}
.dstat.new{background:color-mix(in srgb,var(--accent) 20%,transparent);color:var(--accent)}
.dstat.gone{background:color-mix(in srgb,var(--danger) 18%,transparent);color:var(--danger)}
.pitem .pbadge{font-size:11px;padding:1px 6px;border-radius:8px;flex:none}
.pitem .pbadge.moved{background:color-mix(in srgb,var(--warn) 22%,transparent);color:var(--warn)}
.pitem .pbadge.new{background:color-mix(in srgb,var(--accent) 22%,transparent);color:var(--accent)}
.planmeta{font-size:12px;color:var(--muted);margin-bottom:10px}
.planwarn{font-size:12.5px;color:var(--warn);
          background:color-mix(in srgb,var(--warn) 10%,var(--card));
          border:1px solid color-mix(in srgb,var(--warn) 30%,var(--line));
          border-radius:8px;padding:9px 11px;margin-bottom:10px}
.envbox{margin-top:10px;font-size:12px}
.envbox pre{max-height:260px;overflow:auto}
/* 新增日程后让卡片闪一下 —— 用 class 而不是内联颜色, 否则换了主题就串色 */
.item,.memo-b{transition:background .4s ease-out}
.flash{background:color-mix(in srgb,var(--ok) 24%,var(--card2)) !important}
</style></head><body><div class="wrap">

<div class="top">
  <h1>我的日程</h1>
  <span class="badge" id="st">连接中…</span>
  <div class="themebtn" id="themebtn" title="切换外观">
    <button data-t="paper">纸感</button>
    <button data-t="night">夜航</button>
    <button data-t="auto">跟随系统</button>
  </div>
</div>
<div class="addbar">
  <div class="addrow">
    <input id="q" placeholder="用一句话添加日程，例如：下周二上午九点加一门计算机原理，在教三201" autocomplete="off"/>
    <button id="go">添加</button>
    <button class="ghost" id="clr">清空</button>
  </div>
  <div class="chips" id="chips"></div>
  <div class="result" id="res"></div>
</div>

<!-- 二阶段: 素材 → 周计划。模型只做抽取, 排期由 CP-SAT 求解 -->
<div class="addbar planner">
  <div class="planhead">
    <span class="plantitle">一句话说不清？直接贴一段</span>
    <span class="planhint">把待办、截止、限制混在一起贴进来，它会先抽成约束再排成周计划</span>
  </div>
  <textarea id="ptext" rows="3"
    placeholder="例如：这周有点乱，周三上午别排东西要陪家人；周五 18:00 前交实习周报，大概 40 分钟；准备下周二的组会汇报，至少两小时。"></textarea>
  <div class="addrow" style="margin-top:9px">
    <button id="pgo">生成计划</button>
    <button class="ghost" id="pclr">清空</button>
  </div>
  <div class="result" id="pres"></div>
  <div id="planout"></div>
  <!-- 多轮调整: 追加一句限制后重排, 已排好的尽量不动 -->
  <div class="planadjust" id="padjust">
    <input id="pmore" autocomplete="off"
      placeholder="再加一句限制，例如：周三下午不行 / 健身不用排了 / 报告可以晚两天"/>
    <button class="mini" id="pmorego">按新限制重排</button>
    <span class="planhint">已排好的尽量不动，只挪受影响的</span>
  </div>
</div>

<div class="layout">
  <div class="card">
    <div class="calhead">
      <button class="nav" id="prev">‹</button>
      <div class="m" id="mtitle">—</div>
      <button class="nav" id="next">›</button>
      <button class="today-btn" id="today">今天</button>
    </div>
    <div class="grid" id="wd"></div>
    <div class="grid" id="cells" style="margin-top:6px"></div>
  </div>

  <div>
    <div class="card" style="margin-bottom:16px">
      <h2 id="daytitle">选择日期</h2>
      <div class="daylist" id="daylist"><div class="empty">点击左侧日历中的日期</div></div>
    </div>
    <div class="card">
      <h2>备忘（无时间）</h2>
      <div id="memos"><div class="empty">暂无</div></div>
    </div>
  </div>
</div>

<div class="card" style="margin-top:16px">
  <details>
    <summary>模型处理详情（点开可以看到模型到底输出了什么）</summary>
    <div id="detail"></div>
  </details>
</div>

</div><script>
const $ = s => document.querySelector(s);

// ---- 访问令牌 (仅当后端设了 SCHED_TOKEN 时才需要) ----
// 401 时弹一次输入框, 存本机; 之后所有 /api 请求自动带上。
const TOKEN_KEY = "sched-token";
// 隐私模式/禁用站点数据时 localStorage 会直接抛异常, 不能让它把整个页面拖垮
function lsGet(k){ try { return localStorage.getItem(k) || ""; } catch(e) { return ""; } }
function lsSet(k, v){ try { localStorage.setItem(k, v); } catch(e) {} }
const getToken = () => lsGet(TOKEN_KEY);
let askingToken = false;
async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({}, opts.headers, {"X-Sched-Token": getToken()});
  const r = await fetch(path, opts);           // ★ 这里必须是 fetch, 不能再包一层 api
  if(r.status === 401 && !askingToken){
    askingToken = true;
    const t = prompt("这个日程服务设置了访问令牌，请输入：");
    askingToken = false;
    if(t && t.trim()){ lsSet(TOKEN_KEY, t.trim()); return api(path, opts); }
  }
  return r;
}

const esc = s => String(s==null?"":s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const WD = ["一","二","三","四","五","六","日"];
const MODCN = {class:"课程",exam:"考试",meeting:"会议",assignment:"作业",
               alarm:"闹钟",reminder:"提醒",memo:"备忘"};
const EXAMPLES = ["下周二上午九点加一门计算机原理，在教三201","明天晚上七点半提醒我给家里打电话",
  "加个明早八点的闹钟","周五之前要交操作系统实验报告","下周三下午三点高数考试，提前15分钟提醒",
  "周四下午两点在教三201开班会","记一下，我的快递取件码是8823"];
$("#chips").innerHTML = EXAMPLES.map(e=>`<span class="chip">${esc(e)}</span>`).join("");
$("#chips").onclick = e => { if(e.target.classList.contains("chip")) $("#q").value = e.target.textContent; };

// ---- 外观: 纸感 / 夜航 / 跟随系统 (偏好存在本机 localStorage) ----
const THEME_KEY = "sched-theme";
const mqDark = matchMedia("(prefers-color-scheme: dark)");
function effectiveTheme(pref){
  if(pref === "paper" || pref === "night") return pref;
  return mqDark.matches ? "night" : "paper";
}
function applyTheme(pref){
  document.documentElement.setAttribute("data-theme", effectiveTheme(pref));
  document.querySelectorAll("#themebtn button").forEach(b =>
    b.classList.toggle("on", b.dataset.t === pref));
}
// ?theme=paper|night 优先于本机偏好: 方便分享固定外观的链接, 也方便在文档里截固定主题的图
const urlTheme = new URLSearchParams(location.search).get("theme");
let themePref = (urlTheme === "paper" || urlTheme === "night")
              ? urlTheme : (lsGet(THEME_KEY) || "auto");
applyTheme(themePref);
mqDark.addEventListener("change", () => { if(themePref === "auto") applyTheme("auto"); });
$("#themebtn").onclick = e => {
  const b = e.target.closest("button"); if(!b) return;
  themePref = b.dataset.t;
  lsSet(THEME_KEY, themePref);
  applyTheme(themePref);
  // 手动切过之后就把 URL 上的临时覆盖去掉, 免得地址栏和实际外观不一致
  if(urlTheme){ history.replaceState(null, "", location.pathname); }
};

let EV = [], Y, M, SEL = null;

const iso = d => d.getFullYear()+"-"+String(d.getMonth()+1).padStart(2,"0")+"-"+String(d.getDate()).padStart(2,"0");

async function loadEvents(){
  try{
    const r = await api("/api/events");
    if(!r.ok) throw new Error("HTTP " + r.status);
    const j = await r.json();
    EV = j.events || [];
    render(); renderMemos();
  }catch(e){
    // 以前这里没有 catch: 一旦请求失败, 日历会静默留空, 看不出是坏了还是真没数据。
    $("#mtitle").textContent = "加载失败";
    $("#cells").innerHTML =
      `<div class="empty" style="grid-column:1/-1">读取日程失败：${esc(e.message||e)}` +
      `<br>请检查服务是否在运行，然后点右上角刷新。</div>`;
  }
}

async function health(){
  try{
    const j = await (await api("/api/health")).json();
    const b = $("#st");
    b.style.cursor = ""; b.onclick = null;
    if(j.auth_required && j.events === undefined){
      // 后端设了令牌, 而本机还没存或存错了 —— 点一下就能补
      b.className="badge bad"; b.textContent="需要访问令牌（点击输入）";
      b.style.cursor="pointer";
      b.onclick = () => {
        const t = prompt("请输入访问令牌：");
        if(t && t.trim()){ localStorage.setItem(TOKEN_KEY, t.trim()); health(); loadEvents(); }
      };
    }
    else if(!j.llama_ok){ b.className="badge bad"; b.textContent="推理服务不可用"; }
    else if(j.ready){ b.className="badge ok";
      b.textContent = `${j.backend} · 共 ${j.events} 条日程` +
                      (j.schema_drift && j.schema_drift.length ? " · ⚠️契约漂移" : " · 契约一致"); }
    else { b.className="badge"; b.textContent="连接中…"; }
  }catch(e){ $("#st").className="badge bad"; $("#st").textContent="无法连接服务"; }
}
health(); setInterval(health, 20000);

function byDay(){
  const m = {};
  for(const e of EV){ if(!e.start) continue; const d = e.start.slice(0,10); (m[d] = m[d]||[]).push(e); }
  return m;
}

function render(){
  $("#wd").innerHTML = WD.map(w=>`<div class="wd">${w}</div>`).join("");
  const first = new Date(Y, M, 1);
  const start = new Date(first); start.setDate(1 - ((first.getDay()+6)%7));
  const map = byDay();
  const todayS = iso(new Date());
  let html = "";
  for(let i=0;i<42;i++){
    const d = new Date(start); d.setDate(start.getDate()+i);
    const key = iso(d);
    const label = key.slice(5,7)+"-"+key.slice(8,10);
    const list = (map[key]||[]).slice().sort((a,b)=>a.start.localeCompare(b.start));
    const cls = ["cell"];
    if(d.getMonth()!==M) cls.push("out");
    if(key===todayS) cls.push("today");
    if(key===SEL) cls.push("sel");
    let inner = `<div class="d">${label}</div>`;
    for(const e of list.slice(0,3)){
      const t = e.start.slice(11,16);
      inner += `<div class="ev ${e.module}" title="${esc(e.title)}">
        <span class="t">${t}</span>${esc(e.title)}${e.ambiguous?" ⚠":""}</div>`;
    }
    if(list.length>3) inner += `<div class="more">+${list.length-3} 更多</div>`;
    html += `<div class="${cls.join(" ")}" data-d="${key}">${inner}</div>`;
  }
  $("#cells").innerHTML = html;
  $("#mtitle").textContent = `${Y} 年 ${M+1} 月`;
  $("#cells").onclick = e => {
    const c = e.target.closest(".cell"); if(!c) return;
    SEL = c.dataset.d; render(); renderDay();
  };
  renderDay();
}

function renderDay(){
  if(!SEL){ $("#daytitle").textContent = "选择日期"; return; }
  const d = new Date(SEL+"T00:00:00");
  $("#daytitle").textContent = `${d.getMonth()+1} 月 ${d.getDate()} 日 星期${WD[(d.getDay()+6)%7]}`;
  const list = EV.filter(e=>e.start && e.start.slice(0,10)===SEL)
                 .sort((a,b)=>a.start.localeCompare(b.start));
  if(!list.length){ $("#daylist").innerHTML = '<div class="empty">这天没有日程</div>'; return; }
  $("#daylist").innerHTML = list.map(e=>{
    const tags = [];
    tags.push(`<span class="tag">${MODCN[e.module]||e.module}</span>`);
    if(e.location) tags.push(`<span class="tag">📍 ${esc(e.location)}</span>`);
    if(e.remind!=null) tags.push(`<span class="tag">提前 ${e.remind} 分钟</span>`);
    if(e.priority==="high") tags.push(`<span class="tag">重要</span>`);
    if(e.ambiguous) tags.push(`<span class="tag warn">时间有歧义</span>`);
    if(e.notes) tags.push(`<span class="tag">${esc(e.notes)}</span>`);
    const time = e.end ? `${e.start.slice(11,16)} – ${e.end.slice(11,16)}` : e.start.slice(11,16);
    return `<div class="item ${e.module}">
      <div class="h"><div>
        <div class="tm">${time}</div>
        <div class="ti">${esc(e.title)}</div>
      </div><button class="del" data-id="${e.id}" title="删除">✕</button></div>
      <div class="tagline">${tags.join("")}</div></div>`;
  }).join("");
  $("#daylist").onclick = async ev => {
    const b = ev.target.closest(".del"); if(!b) return;
    if(!confirm("删除这条日程？")) return;
    await api("/api/events/"+b.dataset.id, {method:"DELETE"});
    loadEvents(); health();
  };
}

function renderMemos(){
  const m = EV.filter(e=>!e.start);
  if(!m.length){ $("#memos").innerHTML = '<div class="empty">暂无</div>'; return; }
  $("#memos").innerHTML = m.map(e=>`<div class="memo-b">
    <div class="h" style="display:flex;justify-content:space-between">
      <b>${esc(e.title)}</b>
      <button class="del" data-id="${e.id}">✕</button></div>
    ${e.notes?`<div class="n">${esc(e.notes)}</div>`:""}</div>`).join("");
  $("#memos").onclick = async ev => {
    const b = ev.target.closest(".del"); if(!b) return;
    if(!confirm("删除这条备忘？")) return;
    await api("/api/events/"+b.dataset.id, {method:"DELETE"});
    loadEvents(); health();
  };
}

$("#prev").onclick = ()=>{ M--; if(M<0){M=11;Y--;} render(); };
$("#next").onclick = ()=>{ M++; if(M>11){M=0;Y++;} render(); };
$("#today").onclick = ()=>{ const n=new Date(); Y=n.getFullYear(); M=n.getMonth(); SEL=iso(n); render(); };
$("#clr").onclick = async ()=>{ if(confirm("清空所有日程？不可恢复")){
  await api("/api/reset",{method:"POST"}); loadEvents(); health(); } };

function showRes(cls, html){ const r=$("#res"); r.className="result show "+cls; r.innerHTML=html; }

async function add(){
  const text = $("#q").value.trim(); if(!text) return;
  $("#go").disabled = true; $("#go").innerHTML = '<span class="spin"></span> 处理中';
  showRes("warn", "模型正在解析…");
  try{
    const j = await (await api("/api/chat",{method:"POST",
      headers:{"Content-Type":"application/json"}, body:JSON.stringify({text})})).json();

    // 详情面板
    $("#detail").innerHTML =
      `<div style="font-size:12.5px;color:#8fa3b8;margin-top:6px">模型输出（原始）</div>
       <pre>${esc(j.model_raw||j.error||"")}</pre>` +
      (j.envelope?`<div style="font-size:12.5px;color:#8fa3b8;margin-top:10px">解析后的结构化指令</div>
                   <pre>${esc(JSON.stringify(j.envelope,null,2))}</pre>`:"") +
      `<div style="margin-top:10px">${(j.steps||[]).map(s=>
         `<div class="step"><span class="dot ${s.ok?'g':'r'}"></span>
          <span><b>${esc(s.name)}</b>${s.ms?` · ${s.ms}ms`:""}
          ${s.detail?` — ${esc(s.detail)}`:""}</span></div>`).join("")}</div>`;

    const ex = j.execution;
    if(!ex){
      showRes("err", `<b>没能理解这句话</b><br>${esc(j.error||"输出不符合 Schema")}
        ${j.schema_error?"<br>"+j.schema_error.map(esc).join("<br>"):""}`);
    } else if(ex.kind === "executed"){
      const it = ex.items[0] || {};
      const extra = [];
      if(it.ambiguous) extra.push("时间有歧义，已按作息规则处理");
      if((it.reasons||[]).length) extra.push(...it.reasons);
      showRes("ok", `已添加 <b>${esc(it.title)}</b> · ${esc(it.start||"无时间")}
        ${extra.length?"<br><span style='opacity:.85'>"+extra.map(esc).join("<br>")+"</span>":""}
        <br><span style="opacity:.75">端到端 ${j.total_ms}ms（模型 ${j.gen_ms}ms）</span>`);
      if(it.start){
        const d = it.start.slice(0,10);
        Y = +d.slice(0,4); M = +d.slice(5,7)-1; SEL = d;
        await loadEvents(); health();
        // 让新日程闪一下
        setTimeout(()=>{ document.querySelectorAll(".item").forEach(x=>{
          x.classList.add("flash");
          setTimeout(()=>x.classList.remove("flash"), 900); }); }, 60);
      } else { await loadEvents(); health(); }
    } else if(ex.kind === "need_clarify"){
      showRes("warn", `<b>需要补充信息：</b>${esc(ex.detail)}`);
    } else if(ex.kind === "rejected"){
      showRes("warn", `这句话看起来不是日程。你可以换个说法，例如「明天下午三点开会」。`);
    } else {
      showRes("err", `<b>执行失败：</b>${esc(ex.detail)}`);
    }
    $("#q").value = "";
  }catch(e){ showRes("err", "请求异常："+esc(e)); }
  $("#go").disabled = false; $("#go").textContent = "添加";
}
$("#go").onclick = add;
$("#q").addEventListener("keydown", e=>{ if(e.key==="Enter") add(); });

// ---- 二阶段: 素材 → 周计划 ----
// 模型只负责把这段文字抽成「待办 + 约束」, 排期由后端的 CP-SAT 求解器完成。
// 所以这里只需要把 assignments 按天渲染出来, 不需要前端做任何日期计算。
function showPlan(cls, html){
  const r = $("#pres"); r.className = "result show " + cls; r.innerHTML = html;
}

// ---- 计划列表（可勾选 + 采纳 + 撤销 + 多轮调整）----
let PLANSEL = null;   // { asg: [...], accepted: [id...], diff: {...} }
let PLANENV = null;
let PLAN_TEXT = "";                                  // 本次规划的原始素材
let PLAN_LOG_ID = null;                              // 本轮请求的日志 id（"这条不对"用）
// 「这条不对」按钮 —— 失败样本收集的入口。点一下就把这一轮的输入+输出标成失败。
function planFlagBtn(){
  return PLAN_LOG_ID
    ? '<button class="mini ghost" data-flag="1" title="把这一轮记下来，作为改进的样本">这条不对</button>'
    : '';
}
async function flagPlan(btn){
  if(!PLAN_LOG_ID) return;
  btn.disabled = true;
  try{
    const note = (window.prompt("哪里不对？（可留空）", "") || "").trim();
    const r = await api("/api/plan/flag", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({id: PLAN_LOG_ID, note: note})
    });
    const j = await r.json();
    if(r.ok){ btn.textContent = "已记下"; }
    else { btn.textContent = "记失败"; btn.disabled = false; }
  }catch(e){ btn.textContent = "记失败"; btn.disabled = false; }
}
// innerHTML 渲染出来的按钮不会自己带事件，得每次渲染后重新绑
function bindFlagBtn(root){
  (root || document).querySelectorAll("[data-flag]").forEach(b => {
    if(b.dataset.bound) return;
    b.dataset.bound = "1";
    b.addEventListener("click", () => flagPlan(b));
  });
}
let PLAN_SESSION = "s" + Math.random().toString(36).slice(2, 10);

async function makePlan(){
  const text = $("#ptext").value.trim();
  if(!text) return;
  PLAN_TEXT = text;
  $("#padjust").style.display = "none";
  await runPlan(text, false, $("#pgo"), "生成计划");
}

// 多轮调整：**只把这一句发给服务端**，不要和原始素材拼接。
// 拼接后整体重抽会让模型把"游戏时间放在十点"当成一个新任务「游戏时间」——
// 因为抽取模型只会"从文本里提取任务"，没有"修改已有任务"的概念。
// 服务端会用确定性规则把它解析成对上一版事项的操作（改时间/删除）。
async function adjustPlan(){
  const more = $("#pmore").value.trim();
  if(!more) return;
  await runPlan(more, true, $("#pmorego"), "按新限制重排");
}

async function runPlan(text, keep, btn, label){
  if(btn){ btn.disabled = true; btn.innerHTML = '<span class="spin"></span> 规划中'; }
  showPlan("warn", keep ? "正在按新限制重排（已排好的尽量不动）…" : "正在抽取待办并求解…");
  $("#planout").innerHTML = "";
  try{
    const r = await api("/api/plan", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({text, session: PLAN_SESSION, keep})
    });
    const j = await r.json();
    PLAN_LOG_ID = j.log_id || null;          // 早于任何 return，失败分支也要能标记
    if(!r.ok){
      showPlan("err", "规划失败：" + esc(j.error || ("HTTP " + r.status)) +
        (j.hint ? "<br><span style='opacity:.8'>" + esc(j.hint) + "</span>" : ""));
      return;
    }
    const env = j.envelope || {};
    if(!j.plan){
      showPlan("warn", "<b>" + esc(j.message || "没有可规划的事项") + "</b>" + planFlagBtn());
      bindFlagBtn();
      return;
    }
    if(!j.plan.feasible){
      const vs = (j.plan.violations || []).map(esc).join("<br>");
      showPlan("err", "<b>排不出来</b>" + (vs ? "<br>" + vs : "") + planFlagBtn());
      bindFlagBtn();
      return;
    }
    const asg = j.plan.assignments || [];
    PLANSEL = { asg: asg, accepted: [], diff: j.plan.diff || null };
    PLANENV = env;
    let msg = "已生成 <b>" + asg.length + "</b> 项安排 · 求解 " +
              j.plan.solve_ms + "ms · 整体 " + j.elapsed_ms + "ms";
    // 服务端如果把它识别成了"调整已有事项"，明确告诉用户改了什么 ——
    // 否则用户不知道为什么这次没多出任务
    if(j.adjusted && j.adjusted.length){
      msg += '<div class="dline">已按你说的调整：' +
             j.adjusted.map(esc).join("；") + '</div>';
    }
    // 指定的时刻排不下时（比如"晚上十点"超出可用时段），明确说明
    if(j.plan.note){
      msg += '<div class="dline" style="color:var(--warn)">' +
             esc(j.plan.note) + '</div>';
    }
    const d = j.plan.diff;
    if(d){
      const parts = [];
      if(d.same)  parts.push('<span class="dstat same">不变 ' + d.same + '</span>');
      if(d.moved) parts.push('<span class="dstat moved">移动 ' + d.moved + '</span>');
      if(d.new)   parts.push('<span class="dstat new">新增 ' + d.new + '</span>');
      if((d.gone||[]).length) parts.push('<span class="dstat gone">消失 ' + d.gone.length + '</span>');
      msg += '<div class="dline">与上一版相比：' + parts.join(" ") + '</div>';
    }
    showPlan("ok", msg);
    $("#padjust").style.display = (PLAN_TEXT ? "flex" : "none");
    renderPlan();
  }catch(e){
    showPlan("err", "请求异常：" + esc(e));
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = label; }
  }
}

function pChecked(){
  return [...document.querySelectorAll("#planout input.pk")].filter(x => x.checked).length;
}

function pRefreshCount(){
  const el = $("#pkcount");
  if(!el) return;
  const total = PLANSEL ? PLANSEL.asg.length : 0;
  el.textContent = "已选 " + pChecked() + " / " + total + " 条";
  const btn = $("#paccept");
  if(btn){
    btn.disabled = pChecked() === 0;
    btn.textContent = pChecked() ? ("采纳选中的 " + pChecked() + " 条") : "采纳选中的";
  }
}

function renderPlan(){
  if(!PLANSEL) return;
  const by = {};
  PLANSEL.asg.forEach((a, i) => {
    (by[a.start.slice(0,10)] = by[a.start.slice(0,10)] || []).push({a, i});
  });

  let html = '<div class="plantools">' +
    '<button class="mini" data-pk="all">全选</button>' +
    '<button class="mini" data-pk="none">全不选</button>' +
    '<button class="mini" data-pk="inv">反选</button>' +
    '<span class="pcount" id="pkcount"></span>' +
    '<button id="paccept">采纳选中的</button>' +
    planFlagBtn() +
    '</div>';

  // 多轮调整时，把每条的状态（移动/新增）标出来 —— 这就是"改一处不动全局"的可见证据
  const dstat = {};
  if(PLANSEL.diff){
    for(const it of (PLANSEL.diff.items || [])){
      dstat[it.title + "#" + (it.chunk||0)] = it.status;
    }
  }

  for(const d of Object.keys(by).sort()){
    const dt = new Date(d + "T00:00:00");
    html += '<div class="pday"><h3>' + d.slice(5,7) + " 月 " + d.slice(8,10) +
            " 日 星期" + WD[(dt.getDay()+6)%7] + "</h3>";
    for(const x of by[d].sort((p,q)=>p.a.start.localeCompare(q.a.start))){
      const a = x.a;
      const st = dstat[a.title + "#" + (a.chunk||0)];
      const badge = st === "moved" ? '<span class="pbadge moved">移动</span>'
                  : st === "new"   ? '<span class="pbadge new">新增</span>' : "";
      html += '<label class="pitem">' +
        '<input type="checkbox" class="pk" data-idx="' + x.i + '" checked/>' +
        '<span class="pt">' + a.start.slice(11,16) + " – " + a.end.slice(11,16) + '</span>' +
        '<span class="pn">' + esc(a.title) + '</span>' +
        badge +
        (a.chunk ? '<span class="pc">第 ' + (a.chunk+1) + ' 块</span>' : "") +
        '</label>';
    }
    html += "</div>";
  }
  html += '<details class="envbox"><summary>抽取到的约束（点开看模型到底抽了什么）</summary>' +
          "<pre>" + esc(JSON.stringify(PLANENV, null, 2)) + "</pre></details>";
  $("#planout").innerHTML = html;

  $("#planout").querySelectorAll("input.pk")
    .forEach(cb => cb.addEventListener("change", pRefreshCount));
  $("#planout").querySelectorAll("[data-pk]").forEach(b => {
    b.addEventListener("click", () => {
      const mode = b.dataset.pk;
      $("#planout").querySelectorAll("input.pk").forEach(cb => {
        if(mode === "all") cb.checked = true;
        else if(mode === "none") cb.checked = false;
        else cb.checked = !cb.checked;
      });
      pRefreshCount();
    });
  });
  $("#paccept").addEventListener("click", acceptPlan);
  bindFlagBtn($("#planout"));
  pRefreshCount();
}

async function acceptPlan(){
  if(!PLANSEL) return;
  const picked = [...document.querySelectorAll("#planout input.pk")]
    .filter(cb => cb.checked)
    .map(cb => PLANSEL.asg[+cb.dataset.idx]);
  if(!picked.length) return;

  const btn = $("#paccept");
  btn.disabled = true; btn.textContent = "写入中…";
  try{
    const items = picked.map(a => ({
      title: a.title,
      start: a.start,
      end:   a.end,
      module: "assignment",
      notes: "由计划生成" + (a.chunk ? "，第 " + (a.chunk+1) + " 块" : "")
    }));
    const r = await api("/api/plan/accept", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({items})
    });
    const j = await r.json();
    if(!r.ok){ showPlan("err", "写入失败：" + esc(j.error || ("HTTP " + r.status))); return; }
    PLANSEL.accepted = j.ids || [];
    const err = (j.errors || []).length;
    showPlan(err ? "warn" : "ok",
      "已采纳 <b>" + j.accepted + "</b> 条到日历" +
      (err ? "（" + err + " 条失败）" : "") +
      ' &nbsp;<button class="mini" id="pundo">撤销</button>');
    $("#pundo").addEventListener("click", undoPlan);
    $("#planout").innerHTML = "";
    loadEvents();
  }catch(e){
    showPlan("err", "请求异常：" + esc(e));
  }
}

async function undoPlan(){
  if(!PLANSEL || !PLANSEL.accepted.length) return;
  try{
    const r = await api("/api/plan/undo", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({ids: PLANSEL.accepted})
    });
    const j = await r.json();
    showPlan("ok", "已撤销，删除了 <b>" + (j.deleted || 0) + "</b> 条");
    PLANSEL.accepted = [];
    loadEvents();
  }catch(e){
    showPlan("err", "撤销失败：" + esc(e));
  }
}
$("#pgo").onclick = makePlan;
$("#pmorego").onclick = adjustPlan;
$("#pmore").addEventListener("keydown", e=>{ if(e.key === "Enter") adjustPlan(); });
$("#pclr").onclick = ()=>{
  $("#ptext").value = ""; $("#planout").innerHTML = "";
  $("#pres").className = "result"; $("#pres").innerHTML = "";
  $("#padjust").style.display = "none";
};

const now = new Date(); Y = now.getFullYear(); M = now.getMonth(); SEL = iso(now);
loadEvents();
</script></body></html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE
