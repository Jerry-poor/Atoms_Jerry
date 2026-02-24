from __future__ import annotations

import json
import re
from typing import TypedDict
from uuid import UUID

from sqlalchemy import select

from langgraph.graph import END, StateGraph

from app.db.models.run import Run
from app.db.models.run_artifact import RunArtifact
from app.db.session import SessionLocal
from app.llm.client import ChatMessage, chat
from app.services.sandbox import run_code_sandboxed_files
from app.services.run_service import RunService


class RunState(TypedDict, total=False):
    run_id: str
    input: str
    mode: str
    roles: list[str]
    role_order: list[str]
    role_index: int
    outputs: dict[str, str]
    files: list[dict]
    user_rules: list[str]
    project_rules: dict
    architecture: dict
    task_view: dict
    task_anchors: list[dict]
    engineer_anchor_batches: list[list[dict]]
    engineer_anchor_outputs: list[dict]
    final: dict | None
    errors: list[str]
    # Reviewer module (runs after engineer emits files).
    needs_review: bool
    review_done: bool
    review: dict | None
    review_needs_rework: bool
    review_cycles: int
    review_max_cycles: int
    # Optional human plan review gate (before engineer writes code).
    plan_review_required: bool
    plan_review_done: bool
    plan_review_approved: bool
    plan_feedback: str
    plan: dict

def _extract_json_obj(text: str) -> dict | None:
    """Best-effort JSON object extraction.

    Some models may wrap JSON with prose or accidentally emit multiple JSON-looking blocks.
    We scan for the first balanced {...} region that parses as JSON.
    """

    t = (text or "").strip()
    if not t:
        return None

    start = t.find("{")
    if start < 0:
        return None

    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(t)):
        ch = t[i]
        if in_str:
            if esc:
                esc = False
                continue
            if ch == "\\":
                esc = True
                continue
            if ch == '"':
                in_str = False
            continue

        if ch == '"':
            in_str = True
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                candidate = t[start : i + 1]
                try:
                    obj = json.loads(candidate)
                except Exception:
                    # Continue searching: there might be another JSON object later.
                    nxt = t.find("{", i + 1)
                    if nxt < 0:
                        return None
                    start = nxt
                    depth = 0
                    in_str = False
                    esc = False
                    continue
                return obj if isinstance(obj, dict) else None

    return None


def _normalize_files(obj: dict) -> tuple[str, list[dict]]:
    summary = str(obj.get("summary") or "").strip()
    files_in = obj.get("files")
    out: list[dict] = []
    if isinstance(files_in, list):
        for f in files_in:
            if not isinstance(f, dict):
                continue
            path = str(f.get("path") or "").strip()
            content = str(f.get("content") or "")
            if not path:
                continue
            out.append({"path": path, "content": content})
    return summary, out


def _is_snake_request(text: str) -> bool:
    t = (text or "").lower()
    return ("snake" in t) or ("贪吃蛇" in text)


def _is_stock_premium_request(text: str) -> bool:
    t = (text or "").lower()
    return (
        ("股票" in text and "溢价" in text)
        or ("premium" in t and ("stock" in t or "equity" in t))
        or ("监控" in text and ("溢价" in text or "价差" in text))
    )


def _is_stock_analysis_request(text: str) -> bool:
    t = (text or "").lower()
    return ("股票" in text) and (
        "k线" in text or "k 線" in text or "kline" in t or "图" in text or "分析" in text
    )


def _is_project_request(text: str) -> bool:
    t = (text or "").lower()
    keys = [
        "app",
        "web",
        "dashboard",
        "system",
        "platform",
        "demo",
        "网站",
        "项目",
        "系统",
        "平台",
        "界面",
        "监控",
    ]
    return any(k in t or k in text for k in keys)


def _has_required_files(files: list[dict], required_paths: set[str]) -> bool:
    required = {p.strip().lower().replace("\\", "/") for p in required_paths if p and p.strip()}
    if not required:
        return True
    paths = set()
    for f in files or []:
        if not isinstance(f, dict):
            continue
        p = str(f.get("path") or "").strip().lower().replace("\\", "/")
        if p:
            paths.add(p)
    return required.issubset(paths)


def _merge_files(primary: list[dict], secondary: list[dict]) -> list[dict]:
    """Merge file lists by path; primary wins on conflicts."""
    out: list[dict] = []
    seen: set[str] = set()
    for src in (primary or [], secondary or []):
        for f in src:
            if not isinstance(f, dict):
                continue
            p = str(f.get("path") or "").strip()
            if not p:
                continue
            key = p.lower().replace("\\", "/")
            if key in seen:
                continue
            seen.add(key)
            out.append({"path": p, "content": str(f.get("content") or "")})
    return out


def _merge_files_with_override(existing: list[dict], updates: list[dict]) -> list[dict]:
    """Merge file lists by path; updates override existing content."""
    ordered: list[str] = []
    by_key: dict[str, dict] = {}

    def _push(src: list[dict], *, overwrite: bool) -> None:
        for f in src or []:
            if not isinstance(f, dict):
                continue
            path = str(f.get("path") or "").strip()
            if not path:
                continue
            key = path.lower().replace("\\", "/")
            item = {"path": path, "content": str(f.get("content") or "")}
            if key not in by_key:
                ordered.append(key)
                by_key[key] = item
                continue
            if overwrite:
                keep_path = str(by_key[key].get("path") or path)
                by_key[key] = {"path": keep_path, "content": item["content"]}

    _push(existing or [], overwrite=False)
    _push(updates or [], overwrite=True)
    return [by_key[k] for k in ordered if k in by_key]


_WEB_REQUIRED_FILES = {"index.html", "app.js", "style.css"}


def _apply_domain_demo_fallbacks(task_text: str, files: list[dict]) -> list[dict]:
    """Ensure known request types always get runnable web artifacts."""
    out = list(files or [])
    if _is_snake_request(task_text) and not _has_required_files(out, _WEB_REQUIRED_FILES):
        out = _merge_files(_snake_web_files(), out)
    if _is_stock_premium_request(task_text) and not _has_required_files(out, _WEB_REQUIRED_FILES):
        out = _merge_files(_stock_premium_web_files(), out)
    if (
        (_is_stock_analysis_request(task_text) or _is_project_request(task_text))
        and not _has_required_files(out, _WEB_REQUIRED_FILES)
    ):
        out = _merge_files(_web_app_fallback_files(), out)
    return out


def _finalize_generated_files(
    task_text: str,
    files: list[dict],
    *,
    summary: str = "",
    ensure_non_empty: bool = False,
) -> list[dict]:
    """Normalize generated files and apply deterministic fallbacks."""
    out = _apply_domain_demo_fallbacks(task_text, files)
    if not out and _is_project_request(task_text):
        out = _web_app_fallback_files()
    if ensure_non_empty and not out:
        out = [{"path": "output.md", "content": summary or "Run completed"}]
    return out


def _as_dict(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _as_uuid(value: str) -> UUID | None:
    try:
        return UUID(str(value or "").strip())
    except Exception:
        return None


def _default_execution_plan(goal: str) -> dict:
    return {
        "goal": goal or "完成用户需求",
        "assumptions": [],
        "steps": [{"id": "S1", "description": "实现核心功能", "done_definition": "可运行且满足验收"}],
        "acceptance_criteria": [],
        "expected_files": [],
        "risks": [],
    }


def _default_architecture_plan(task: str) -> dict:
    return {
        "goals": {"project_goals": [task or "实现用户需求"], "non_goals": []},
        "tech": {"languages": ["TypeScript", "Python"], "stack": [], "runtime_constraints": []},
        "modules": [],
        "capabilities": [],
        "contracts": [],
        "tasks": [],
    }


def _build_anchor_batch_plan(anchor_batches: list[list[dict]], batch_nodes: list[str]) -> list[dict]:
    batch_plan: list[dict] = []
    for i, node in enumerate(batch_nodes):
        batch = anchor_batches[i] if i < len(anchor_batches) and isinstance(anchor_batches[i], list) else []
        ids = [
            str(a.get("id") or "").strip()
            for a in batch
            if isinstance(a, dict) and str(a.get("id") or "").strip()
        ]
        batch_plan.append({"node": node, "anchor_ids": ids})
    return batch_plan


def _summarize_generated_files(files: list[dict], reviewer_output: str) -> str:
    paths = [str(f.get("path") or "") for f in files if isinstance(f, dict) and str(f.get("path") or "")]
    summary = "已生成代码文件：\n" + "\n".join(f"- {p}" for p in paths[:50])
    if any((p or "").lower().endswith("index.html") for p in paths):
        summary += "\n\n运行方式：直接用浏览器打开 `index.html`。"
    review_text = str(reviewer_output or "").strip()
    if review_text:
        summary += "\n\n[Reviewer]\n" + review_text
    return summary


def _coerce_str_list(raw: object, *, limit: int = 20) -> list[str]:
    out: list[str] = []
    if not isinstance(raw, list):
        return out
    for v in raw:
        s = str(v or "").strip()
        if not s:
            continue
        out.append(s)
        if len(out) >= max(1, limit):
            break
    return out


def _derive_task_anchors(state: RunState) -> list[dict]:
    """Build anchored tasks from architecture/tasks + optional planner steps."""
    input_text = str(state.get("input") or "").strip()
    arch_obj = _as_dict(state.get("architecture"))
    plan_obj = _as_dict(state.get("plan"))

    expected_files = _coerce_str_list(plan_obj.get("expected_files"), limit=30)
    steps_in = plan_obj.get("steps")
    step_items: list[dict] = []
    step_by_id: dict[str, dict] = {}
    if isinstance(steps_in, list):
        for i, st in enumerate(steps_in[:30], start=1):
            if isinstance(st, dict):
                sid = str(st.get("id") or f"S{i}").strip() or f"S{i}"
                desc = str(st.get("description") or "").strip()
                done = str(st.get("done_definition") or "").strip()
            else:
                sid = f"S{i}"
                desc = str(st or "").strip()
                done = ""
            if not desc and not done:
                continue
            it = {"id": sid, "description": desc, "done_definition": done}
            step_items.append(it)
            step_by_id[sid.casefold()] = it

    modules_in = arch_obj.get("modules")
    module_by_name: dict[str, dict] = {}
    if isinstance(modules_in, list):
        for m in modules_in[:40]:
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or "").strip()
            if not name:
                continue
            module_by_name[name.casefold()] = m

    used_anchor_ids: set[str] = set()
    used_step_ids: set[str] = set()
    anchors: list[dict] = []

    def _push_anchor(aid: str, module: str, objective: str, *, depends_on: list[str] | None = None, acceptance: list[str] | None = None, files_hint: list[str] | None = None) -> None:
        anchor_id = (aid or "").strip()
        if not anchor_id:
            anchor_id = f"A{len(anchors) + 1}"
        key = anchor_id.casefold()
        if key in used_anchor_ids:
            anchor_id = f"{anchor_id}_{len(anchors) + 1}"
            key = anchor_id.casefold()
        used_anchor_ids.add(key)
        obj = (objective or "").strip() or f"完成锚点 {anchor_id}"
        anchors.append(
            {
                "id": anchor_id,
                "module": (module or "").strip() or "core",
                "objective": obj,
                "depends_on": _coerce_str_list(depends_on or [], limit=10),
                "acceptance": _coerce_str_list(acceptance or [], limit=8),
                "files_hint": _coerce_str_list(files_hint or [], limit=10),
            }
        )

    tasks_in = arch_obj.get("tasks")
    if isinstance(tasks_in, list):
        for i, t in enumerate(tasks_in[:18], start=1):
            if not isinstance(t, dict):
                continue
            anchor_id = str(t.get("id") or f"A{i}").strip() or f"A{i}"
            module = str(t.get("module") or "").strip()
            description = str(t.get("description") or "").strip()
            depends_on = _coerce_str_list(t.get("depends_on"), limit=10)
            module_resp = ""
            if module:
                module_meta = module_by_name.get(module.casefold())
                if isinstance(module_meta, dict):
                    module_resp = str(module_meta.get("responsibility") or "").strip()

            matched_step = step_by_id.get(anchor_id.casefold())
            acceptance: list[str] = []
            if isinstance(matched_step, dict):
                used_step_ids.add(str(matched_step.get("id") or "").casefold())
                if str(matched_step.get("done_definition") or "").strip():
                    acceptance.append(str(matched_step.get("done_definition")))
            if module_resp:
                acceptance.append(f"模块职责达成：{module_resp}")

            files_hint: list[str] = []
            module_key = module.casefold()
            if module_key and expected_files:
                m1 = module_key.replace("_", "-")
                m2 = module_key.replace("-", "_")
                for p in expected_files:
                    lp = p.casefold()
                    if module_key in lp or m1 in lp or m2 in lp:
                        files_hint.append(p)
            if not files_hint and i == 1 and expected_files:
                files_hint = expected_files[:5]

            _push_anchor(
                anchor_id,
                module or "core",
                description or (f"实现模块 {module}" if module else f"完成任务 {anchor_id}"),
                depends_on=depends_on,
                acceptance=acceptance,
                files_hint=files_hint,
            )

    # Add unmatched planner steps as additional anchors.
    for st in step_items[:18]:
        sid = str(st.get("id") or "").strip()
        if not sid:
            continue
        if sid.casefold() in used_step_ids or sid.casefold() in used_anchor_ids:
            continue
        _push_anchor(
            sid,
            "plan",
            str(st.get("description") or "").strip() or f"执行步骤 {sid}",
            depends_on=[],
            acceptance=[str(st.get("done_definition") or "").strip()] if str(st.get("done_definition") or "").strip() else [],
            files_hint=expected_files[:4] if expected_files else [],
        )

    # Last fallback: synthesize anchors so team engineer works in phases.
    if not anchors:
        if _is_project_request(input_text):
            _push_anchor("A1", "foundation", "搭建项目骨架与基础依赖")
            _push_anchor("A2", "feature", "实现核心业务功能与主要交互")
            _push_anchor("A3", "integration", "联调、完善边界处理并补充说明文档")
        else:
            _push_anchor("A1", "core", input_text or "完成用户请求")

    return anchors[:12]


def _split_anchor_batches(anchors: list[dict], *, bucket_count: int = 3) -> list[list[dict]]:
    clean = [a for a in (anchors or []) if isinstance(a, dict)]
    buckets = max(1, min(4, int(bucket_count or 3)))
    if not clean:
        return [[] for _ in range(buckets)]
    chunk = max(1, (len(clean) + buckets - 1) // buckets)
    out: list[list[dict]] = []
    for i in range(buckets):
        start = i * chunk
        end = min((i + 1) * chunk, len(clean))
        out.append(clean[start:end] if start < len(clean) else [])
    return out


def _render_anchor_brief(anchors: list[dict]) -> list[str]:
    brief: list[str] = []
    for a in anchors or []:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("id") or "").strip() or "-"
        obj = str(a.get("objective") or "").strip() or "未命名目标"
        module = str(a.get("module") or "").strip() or "core"
        brief.append(f"[{aid}] ({module}) {obj}")
    return brief[:40]


def _snake_web_files() -> list[dict]:
    # Minimal runnable Snake (canvas) demo.
    return [
        {
            "path": "index.html",
            "content": """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Snake Demo</title>
    <link rel="stylesheet" href="./style.css" />
  </head>
  <body>
    <main class="wrap">
      <header class="top">
        <h1>贪吃蛇</h1>
        <div class="meta">
          <span id="score">Score: 0</span>
          <button id="btnRestart" type="button">Restart</button>
        </div>
      </header>
      <canvas id="c" width="560" height="560" aria-label="Snake game canvas"></canvas>
      <p class="hint">
        方向键/WASD 控制。空格暂停。触屏可用屏幕按钮。
      </p>
      <div class="pad" aria-hidden="true">
        <button data-dir="up">▲</button>
        <div class="row">
          <button data-dir="left">◀</button>
          <button data-dir="down">▼</button>
          <button data-dir="right">▶</button>
        </div>
      </div>
    </main>
    <script src="./app.js"></script>
  </body>
</html>
""",
        },
        {
            "path": "style.css",
            "content": """:root{--bg:#0b1020;--fg:#e8ecff;--muted:#9aa3c7;--card:#111a33;--grid:#1b2650;--snake:#7cf7b4;--food:#ff7aa2;--btn:#1d2a58}
*{box-sizing:border-box}
body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial; background:radial-gradient(1000px 600px at 20% 10%, #1a2a66 0%, transparent 55%),var(--bg); color:var(--fg); min-height:100vh; display:flex; align-items:center; justify-content:center; padding:24px}
.wrap{width:min(900px,100%); background:linear-gradient(180deg, rgba(255,255,255,0.06), rgba(255,255,255,0.02)); border:1px solid rgba(255,255,255,.10); border-radius:20px; padding:18px 18px 22px; box-shadow:0 24px 80px rgba(0,0,0,.35)}
.top{display:flex; align-items:center; justify-content:space-between; gap:12px; padding:8px 6px 16px}
h1{margin:0; font-size:20px; letter-spacing:.04em}
.meta{display:flex; align-items:center; gap:10px; color:var(--muted); font-size:13px}
button{cursor:pointer; border-radius:10px; border:1px solid rgba(255,255,255,.14); background:var(--btn); color:var(--fg); padding:8px 10px; font-size:12px}
button:hover{filter:brightness(1.06)}
canvas{width:min(560px,100%); aspect-ratio:1/1; display:block; margin:0 auto; border-radius:16px; background:linear-gradient(180deg, rgba(255,255,255,.05), rgba(255,255,255,.02)); border:1px solid rgba(255,255,255,.12)}
.hint{margin:14px 6px 0; text-align:center; color:var(--muted); font-size:12px}
.pad{display:none; margin:14px auto 0; width:min(280px, 100%); gap:10px; justify-content:center; align-items:center}
.pad .row{display:flex; gap:10px; justify-content:center}
.pad button{width:64px; height:48px}
@media (max-width: 560px){.pad{display:flex; flex-direction:column}}
""",
        },
        {
            "path": "app.js",
            "content": """(() => {
  const canvas = document.getElementById('c');
  const ctx = canvas.getContext('2d');
  const scoreEl = document.getElementById('score');
  const btnRestart = document.getElementById('btnRestart');

  const SIZE = 28; // 28x28 grid
  const CELL = canvas.width / SIZE;

  function randCell() {
    return { x: Math.floor(Math.random() * SIZE), y: Math.floor(Math.random() * SIZE) };
  }

  function same(a, b) { return a.x === b.x && a.y === b.y; }

  let snake, dir, nextDir, food, score, tickMs, paused, timer;

  function reset() {
    snake = [{ x: 8, y: 14 }, { x: 7, y: 14 }, { x: 6, y: 14 }];
    dir = { x: 1, y: 0 };
    nextDir = dir;
    score = 0;
    tickMs = 110;
    paused = false;
    spawnFood();
    updateScore();
    startLoop();
  }

  function spawnFood() {
    let f = randCell();
    while (snake.some(s => same(s, f))) f = randCell();
    food = f;
  }

  function updateScore() {
    scoreEl.textContent = `Score: ${score}`;
  }

  function startLoop() {
    if (timer) clearInterval(timer);
    timer = setInterval(step, tickMs);
  }

  function step() {
    if (paused) return draw();

    dir = nextDir;
    const head = snake[0];
    const nh = { x: head.x + dir.x, y: head.y + dir.y };

    // wrap
    nh.x = (nh.x + SIZE) % SIZE;
    nh.y = (nh.y + SIZE) % SIZE;

    // collision with body
    if (snake.some((s, i) => i !== 0 && same(s, nh))) {
      flash('Game Over');
      return reset();
    }

    snake.unshift(nh);
    if (same(nh, food)) {
      score += 1;
      if (score % 5 === 0) {
        tickMs = Math.max(60, tickMs - 10);
        startLoop();
      }
      spawnFood();
      updateScore();
    } else {
      snake.pop();
    }

    draw();
  }

  function drawGrid() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.save();
    ctx.globalAlpha = 0.35;
    ctx.strokeStyle = '#1b2650';
    ctx.lineWidth = 1;
    for (let i = 1; i < SIZE; i++) {
      ctx.beginPath();
      ctx.moveTo(i * CELL, 0);
      ctx.lineTo(i * CELL, canvas.height);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(0, i * CELL);
      ctx.lineTo(canvas.width, i * CELL);
      ctx.stroke();
    }
    ctx.restore();
  }

  function roundRect(x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }

  function draw() {
    drawGrid();

    // food
    ctx.save();
    ctx.fillStyle = '#ff7aa2';
    const fx = food.x * CELL + 3, fy = food.y * CELL + 3;
    roundRect(fx, fy, CELL - 6, CELL - 6, 10);
    ctx.fill();
    ctx.restore();

    // snake
    for (let i = snake.length - 1; i >= 0; i--) {
      const s = snake[i];
      const x = s.x * CELL + 2, y = s.y * CELL + 2;
      ctx.save();
      ctx.fillStyle = i === 0 ? '#7cf7b4' : 'rgba(124,247,180,.78)';
      roundRect(x, y, CELL - 4, CELL - 4, 10);
      ctx.fill();
      ctx.restore();
    }

    if (paused) {
      ctx.save();
      ctx.fillStyle = 'rgba(0,0,0,.35)';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = '#e8ecff';
      ctx.font = 'bold 28px ui-sans-serif, system-ui';
      ctx.textAlign = 'center';
      ctx.fillText('Paused', canvas.width / 2, canvas.height / 2);
      ctx.restore();
    }
  }

  function setDir(dx, dy) {
    // prevent reverse
    if (dx === -dir.x && dy === -dir.y) return;
    nextDir = { x: dx, y: dy };
  }

  function flash(text) {
    // lightweight feedback using document title
    const old = document.title;
    document.title = text;
    setTimeout(() => (document.title = old), 600);
  }

  window.addEventListener('keydown', (e) => {
    const k = e.key.toLowerCase();
    if (k === 'arrowup' || k === 'w') setDir(0, -1);
    else if (k === 'arrowdown' || k === 's') setDir(0, 1);
    else if (k === 'arrowleft' || k === 'a') setDir(-1, 0);
    else if (k === 'arrowright' || k === 'd') setDir(1, 0);
    else if (k === ' ') paused = !paused;
  });

  document.querySelectorAll('[data-dir]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const d = btn.getAttribute('data-dir');
      if (d === 'up') setDir(0, -1);
      if (d === 'down') setDir(0, 1);
      if (d === 'left') setDir(-1, 0);
      if (d === 'right') setDir(1, 0);
    });
  });

  btnRestart.addEventListener('click', reset);
  reset();
})(); 
""",
        },
    ]

def _web_app_fallback_files() -> list[dict]:
    return [
        {
            "path": "index.html",
            "content": """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>App Demo</title>
    <link rel="stylesheet" href="./style.css" />
  </head>
  <body>
    <main class="container">
      <h1>Demo App</h1>
      <p id="status">Loading...</p>
      <section id="content"></section>
    </main>
    <script src="./app.js"></script>
  </body>
</html>
""",
        },
        {
            "path": "style.css",
            "content": """body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial;background:#0f172a;color:#e2e8f0}
.container{max-width:960px;margin:40px auto;padding:24px;border:1px solid #334155;border-radius:14px;background:#111827}
h1{margin:0 0 8px;font-size:28px}
p{margin:0 0 16px;color:#94a3b8}
#content{display:grid;gap:12px}
.card{padding:12px;border:1px solid #334155;border-radius:10px;background:#0b1220}
""",
        },
        {
            "path": "app.js",
            "content": """(() => {
  const statusEl = document.getElementById("status");
  const contentEl = document.getElementById("content");
  statusEl.textContent = "Project generated. You can start implementing business logic in app.js.";
  const items = [
    "Integrate real API data",
    "Build chart component",
    "Add analysis panel",
    "Add alert and settings",
  ];
  contentEl.innerHTML = items.map((x) => `<div class="card">${x}</div>`).join("");
})();
""",
        },
        {
            "path": "README.md",
            "content": """# Generated App

## Run
- Open `index.html` in a browser.

## Structure
- `index.html`: app shell
- `style.css`: UI styles
- `app.js`: client logic entry
""",
        },
    ]

def _stock_premium_web_files() -> list[dict]:
    # Minimal runnable "stock premium monitor" demo (mock data, client-side).
    return [
        {
            "path": "index.html",
            "content": """<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>股票溢价监控 Demo</title>
    <link rel="stylesheet" href="./style.css" />
  </head>
  <body>
    <main class="app">
      <header class="top">
        <div>
          <h1>股票溢价监控</h1>
          <p class="sub">本 Demo 使用模拟数据展示溢价监控的完整交互与输出结构。</p>
        </div>
        <div class="controls">
          <label class="field">
            <span>标的</span>
            <input id="symbol" value="AAPL" />
          </label>
          <label class="field">
            <span>阈值(%)</span>
            <input id="threshold" type="number" value="2" step="0.1" />
          </label>
          <button id="btnToggle">Start</button>
        </div>
      </header>

      <section class="grid">
        <div class="card">
          <div class="card-hd">
            <div class="title">实时溢价</div>
            <div class="pill" id="statusPill">idle</div>
          </div>
          <div class="kpis">
            <div class="kpi">
              <div class="k">现货价</div>
              <div class="v" id="spot">--</div>
            </div>
            <div class="kpi">
              <div class="k">参考价</div>
              <div class="v" id="ref">--</div>
            </div>
            <div class="kpi">
              <div class="k">溢价(%)</div>
              <div class="v" id="premium">--</div>
            </div>
          </div>
          <canvas id="chart" width="900" height="280" aria-label="premium chart"></canvas>
          <div class="note">提示：超过阈值会触发告警并写入事件列表。</div>
        </div>

        <div class="card">
          <div class="card-hd">
            <div class="title">事件</div>
            <div class="muted" id="evtMeta">0 events</div>
          </div>
          <div id="events" class="events"></div>
        </div>
      </section>
    </main>
    <script src="./app.js"></script>
  </body>
</html>
""",
        },
        {
            "path": "style.css",
            "content": """:root{--bg:#0b1020;--fg:#e8ecff;--muted:#9aa3c7;--card:#0f1834;--bd:rgba(255,255,255,.10);--ok:#34d399;--warn:#fb7185;--accent:#60a5fa}
*{box-sizing:border-box}
body{margin:0;font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial; background:radial-gradient(1000px 600px at 18% 8%, rgba(96,165,250,.35) 0%, transparent 55%),radial-gradient(800px 480px at 78% 10%, rgba(52,211,153,.22) 0%, transparent 55%),var(--bg); color:var(--fg)}
.app{max-width:1100px;margin:0 auto;padding:26px}
.top{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;margin-bottom:18px}
h1{margin:0;font-size:22px;letter-spacing:.04em}
.sub{margin:6px 0 0;color:var(--muted);font-size:12px}
.controls{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}
.field{display:flex;flex-direction:column;gap:6px;font-size:11px;color:var(--muted)}
input{height:36px;width:140px;border-radius:12px;border:1px solid var(--bd);background:rgba(255,255,255,.03);color:var(--fg);padding:0 10px;outline:none}
button{height:36px;border-radius:12px;border:1px solid var(--bd);background:rgba(96,165,250,.18);color:var(--fg);padding:0 14px;font-weight:600;cursor:pointer}
button:hover{filter:brightness(1.06)}
.grid{display:grid;grid-template-columns: 1.3fr .9fr;gap:14px}
@media (max-width: 980px){.grid{grid-template-columns:1fr}}
.card{background:linear-gradient(180deg, rgba(255,255,255,.06), rgba(255,255,255,.02)); border:1px solid var(--bd); border-radius:18px; padding:14px; box-shadow:0 24px 80px rgba(0,0,0,.35)}
.card-hd{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.title{font-size:13px;font-weight:700}
.muted{color:var(--muted);font-size:11px}
.pill{font-size:11px;border:1px solid var(--bd);padding:4px 10px;border-radius:999px;background:rgba(255,255,255,.03)}
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:10px}
.kpi{border:1px solid var(--bd);border-radius:14px;padding:10px;background:rgba(0,0,0,.12)}
.k{font-size:11px;color:var(--muted)}
.v{margin-top:6px;font-size:18px;font-weight:800}
canvas{width:100%;height:auto;border-radius:14px;border:1px solid var(--bd);background:rgba(0,0,0,.12)}
.note{margin-top:10px;color:var(--muted);font-size:11px}
.events{display:flex;flex-direction:column;gap:8px;max-height:430px;overflow:auto;padding-right:2px}
.evt{border:1px solid var(--bd);border-radius:14px;padding:10px;background:rgba(0,0,0,.12)}
.evt .t{display:flex;align-items:center;justify-content:space-between;gap:10px}
.evt .tag{font-size:10px;border-radius:999px;padding:3px 10px;border:1px solid var(--bd)}
.evt .msg{margin-top:6px;font-size:12px;line-height:1.6;color:rgba(232,236,255,.92)}
.tag.ok{background:rgba(52,211,153,.12)}
.tag.warn{background:rgba(251,113,133,.12)}
""",
        },
        {
            "path": "app.js",
            "content": """(() => {
  const elSymbol = document.getElementById('symbol');
  const elThreshold = document.getElementById('threshold');
  const btn = document.getElementById('btnToggle');
  const pill = document.getElementById('statusPill');

  const elSpot = document.getElementById('spot');
  const elRef = document.getElementById('ref');
  const elPremium = document.getElementById('premium');
  const elEvents = document.getElementById('events');
  const elEvtMeta = document.getElementById('evtMeta');

  const canvas = document.getElementById('chart');
  const ctx = canvas.getContext('2d');

  let running = false;
  let timer = null;
  const series = [];
  const events = [];

  function now() {
    const d = new Date();
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function setPill(text) {
    pill.textContent = text;
  }

  function pushEvent(level, msg) {
    const e = { t: now(), level, msg };
    events.unshift(e);
    if (events.length > 60) events.pop();
    renderEvents();
  }

  function renderEvents() {
    elEvtMeta.textContent = `${events.length} events`;
    elEvents.innerHTML = '';
    for (const e of events) {
      const div = document.createElement('div');
      div.className = 'evt';
      div.innerHTML = `
        <div class="t">
          <div class="muted">${e.t}</div>
          <div class="tag ${e.level === 'warn' ? 'warn' : 'ok'}">${e.level}</div>
        </div>
        <div class="msg">${e.msg}</div>
      `;
      elEvents.appendChild(div);
    }
  }

  function draw() {
    const w = canvas.width;
    const h = canvas.height;
    ctx.clearRect(0, 0, w, h);

    // grid
    ctx.save();
    ctx.globalAlpha = 0.35;
    ctx.strokeStyle = '#1b2650';
    for (let i = 1; i < 6; i++) {
      const y = (h * i) / 6;
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    ctx.restore();

    if (series.length < 2) return;
    const maxN = 80;
    const shown = series.slice(-maxN);
    const min = Math.min(...shown.map(x => x.p));
    const max = Math.max(...shown.map(x => x.p));
    const pad = Math.max(0.4, (max - min) * 0.15);
    const lo = min - pad, hi = max + pad;

    function xy(i, p) {
      const x = (w * i) / (shown.length - 1);
      const y = h - ((p - lo) / (hi - lo)) * h;
      return [x, y];
    }

    ctx.save();
    ctx.lineWidth = 3;
    ctx.strokeStyle = '#60a5fa';
    ctx.beginPath();
    for (let i = 0; i < shown.length; i++) {
      const [x, y] = xy(i, shown[i].p);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.stroke();
    ctx.restore();

    // latest point
    const last = shown[shown.length - 1];
    const [lx, ly] = xy(shown.length - 1, last.p);
    ctx.save();
    ctx.fillStyle = last.p >= Number(elThreshold.value || 0) ? '#fb7185' : '#34d399';
    ctx.beginPath();
    ctx.arc(lx, ly, 6, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();
  }

  function tick() {
    const symbol = String(elSymbol.value || 'AAPL').toUpperCase();
    const base = 100 + (symbol.charCodeAt(0) % 10) * 7;
    const spot = base + (Math.random() - 0.5) * 2.8;
    const ref = base + (Math.random() - 0.5) * 2.8;
    const premium = ((spot - ref) / ref) * 100;

    elSpot.textContent = spot.toFixed(2);
    elRef.textContent = ref.toFixed(2);
    elPremium.textContent = premium.toFixed(2);

    series.push({ t: Date.now(), p: premium });
    if (series.length > 500) series.shift();

    const th = Number(elThreshold.value || 0);
    if (Math.abs(premium) >= th) {
      pushEvent('warn', `${symbol} 溢价触发阈值：${premium.toFixed(2)}% (阈值 ${th}%)`);
    } else {
      pushEvent('ok', `${symbol} 更新：溢价 ${premium.toFixed(2)}%`);
    }
    draw();
  }

  function start() {
    running = true;
    btn.textContent = 'Stop';
    setPill('running');
    pushEvent('ok', '开始监控（模拟数据）');
    tick();
    timer = setInterval(tick, 1200);
  }

  function stop() {
    running = false;
    btn.textContent = 'Start';
    setPill('idle');
    if (timer) clearInterval(timer);
    timer = null;
    pushEvent('ok', '停止监控');
  }

  btn.addEventListener('click', () => (running ? stop() : start()));
  setPill('idle');
  renderEvents();
  draw();
})(); 
""",
        },
        {
            "path": "README.md",
            "content": """# 股票溢价监控 Demo\n\n这是一个纯前端的可运行 Demo（使用模拟数据），用于展示：\n- 输入标的/阈值\n- 定时刷新并计算溢价\n- 触发阈值告警\n- 绘制溢价曲线\n\n## 运行\n直接用浏览器打开 `index.html` 即可。\n""",
        },
    ]


def build_workflow():
    graph: StateGraph = StateGraph(RunState)

    def _has_option(state: RunState, name: str) -> bool:
        key = f"option:{(name or '').strip().lower()}"
        for x in state.get("user_rules") or []:
            if not isinstance(x, str):
                continue
            if x.strip().lower() == key:
                return True
        return False

    def _extract_plan_requirements(state: RunState) -> list[str]:
        reqs: list[str] = []
        seen: set[str] = set()

        def _push(v: str) -> None:
            s = (v or "").strip()
            if not s:
                return
            k = s.casefold()
            if k in seen:
                return
            seen.add(k)
            reqs.append(s)

        input_text = str(state.get("input") or "")
        for line in input_text.splitlines():
            s = line.strip()
            if not s:
                continue
            # Heuristic: user-provided plan/checklist markers.
            if re.match(r"^(\d+[\.\)]|[-*•])\s+\S+", s):
                _push(re.sub(r"^(\d+[\.\)]|[-*•])\s+", "", s).strip())

        feedback = str(state.get("plan_feedback") or "")
        for line in feedback.splitlines():
            s = line.strip()
            if not s:
                continue
            # Treat human plan review feedback bullets/checklists as additional requirements.
            if re.match(r"^(\d+[\.\)]|[-*•])\s+\S+", s):
                _push(re.sub(r"^(\d+[\.\)]|[-*•])\s+", "", s).strip())

        plan = state.get("plan")
        if isinstance(plan, dict):
            steps = plan.get("steps")
            if isinstance(steps, list):
                for st in steps[:30]:
                    if isinstance(st, dict):
                        _push(str(st.get("description") or ""))
                        _push(str(st.get("done_definition") or ""))
                    elif isinstance(st, str):
                        _push(st)
            acc = plan.get("acceptance_criteria")
            if isinstance(acc, list):
                for it in acc[:20]:
                    if isinstance(it, str):
                        _push(it)
            expected_files = plan.get("expected_files")
            if isinstance(expected_files, list):
                for it in expected_files[:20]:
                    if isinstance(it, str) and it.strip():
                        _push(f"输出文件：{it.strip()}")

        arch = state.get("architecture")
        if isinstance(arch, dict):
            tasks = arch.get("tasks")
            if isinstance(tasks, list):
                for t in tasks[:30]:
                    if not isinstance(t, dict):
                        continue
                    _push(str(t.get("description") or ""))
                    _push(str(t.get("id") or ""))

        task_view = state.get("task_view")
        if isinstance(task_view, dict):
            outs = task_view.get("outputs_required")
            if isinstance(outs, list):
                for item in outs[:20]:
                    if isinstance(item, str):
                        _push(item)
            anchors = task_view.get("task_anchors")
            if isinstance(anchors, list):
                for a in anchors[:30]:
                    if not isinstance(a, dict):
                        continue
                    _push(str(a.get("id") or ""))
                    _push(str(a.get("objective") or ""))
                    acc = a.get("acceptance")
                    if isinstance(acc, list):
                        for x in acc[:8]:
                            if isinstance(x, str):
                                _push(x)

        return reqs[:40]

    def _build_review_payload(state: RunState) -> dict:
        files_in = state.get("files") or []
        files: list[dict] = []
        if isinstance(files_in, list):
            for f in files_in[:30]:
                if not isinstance(f, dict):
                    continue
                path = str(f.get("path") or "").strip()
                content = str(f.get("content") or "")
                if not path:
                    continue
                # Keep prompts bounded; reviewers can still reason over representative slices.
                files.append({"path": path, "content": content[:12_000]})
        return {
            "task": (state.get("input") or "").strip(),
            "mode": (state.get("mode") or "").strip(),
            "plan_requirements": _extract_plan_requirements(state),
            "project_rules": state.get("project_rules") or {},
            "architecture_view": state.get("architecture") or {},
            "task_view": state.get("task_view") or {},
            "task_anchors": state.get("task_anchors") or [],
            "engineer_anchor_outputs": state.get("engineer_anchor_outputs") or [],
            "engineer_summary": (state.get("outputs") or {}).get("engineer") or "",
            "files": files,
        }

    def _choose_smoke_entry(files: list[dict]) -> tuple[str, str] | None:
        if not isinstance(files, list):
            return None
        cand: tuple[str, str] | None = None
        for f in files:
            if not isinstance(f, dict):
                continue
            path = str(f.get("path") or "").strip()
            content = str(f.get("content") or "")
            lp = path.lower()
            if lp.endswith(".py"):
                return ("python", path)
            if cand is None and (lp.endswith(".js") or lp.endswith(".mjs") or lp.endswith(".cjs")):
                cand = ("javascript", path)
            if cand is None and (lp.endswith(".sh") or lp.endswith(".bash")):
                cand = ("bash", path)
            _ = content
        return cand

    def _run_smoke_test(state: RunState) -> tuple[dict | None, str]:
        files_in = state.get("files") or []
        files: list[dict] = []
        if isinstance(files_in, list):
            for f in files_in[:40]:
                if not isinstance(f, dict):
                    continue
                path = str(f.get("path") or "").strip()
                if not path:
                    continue
                files.append({"path": path, "content_text": str(f.get("content") or "")})
        choice = _choose_smoke_entry(files_in if isinstance(files_in, list) else [])
        if not choice:
            return (
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "No executable entry file (.py/.js/.sh) found",
                },
                "[SMOKE] skipped: no executable entry file (.py/.js/.sh) found",
            )
        lang, entry = choice
        entry_content = ""
        for f in files:
            if str(f.get("path") or "").strip() == entry:
                entry_content = str(f.get("content_text") or "")
                break
        try:
            res = run_code_sandboxed_files(
                language=lang,
                entry_filename=entry,
                entry_content=entry_content,
                workspace_files=files,
                timeout_sec=8,
            )
        except Exception as ex:
            return (
                {
                    "ok": False,
                    "skipped": False,
                    "entry": entry,
                    "language": lang,
                    "error": str(ex),
                },
                f"[SMOKE] error ({lang} {entry}): {ex}",
            )
        out_preview = (res.stdout or "").strip().splitlines()
        out1 = out_preview[0][:220] if out_preview else ""
        text = (
            f"[SMOKE] {'PASS' if res.ok else 'FAIL'} "
            f"lang={res.language} entry={entry} exit={res.exit_code} timeout={res.timed_out}"
        )
        if out1:
            text += f" | stdout: {out1}"
        if res.stderr.strip():
            text += f" | stderr: {(res.stderr.strip().splitlines()[0])[:220]}"
        return (
            {
                "ok": res.ok,
                "skipped": False,
                "entry": entry,
                "language": res.language,
                "exit_code": res.exit_code,
                "timed_out": res.timed_out,
                "stdout": res.stdout,
                "stderr": res.stderr,
                "duration_ms": res.duration_ms,
                "command": res.command,
            },
            text,
        )

    def _review_impl(state: RunState) -> tuple[dict, str]:
        payload = _build_review_payload(state)
        user_content = json.dumps(payload, ensure_ascii=False, indent=2)[:40_000]
        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a strict senior code reviewer.\n"
                        "Review the engineer's output for: correctness, security, maintainability, and rule compliance.\n"
                        "The input includes `plan_requirements`; treat them as mandatory acceptance criteria.\n"
                        "If any plan requirement is not clearly implemented, approval MUST be false.\n"
                        "If there is a security/correctness concern with severity blocker/major, approval MUST be false.\n"
                        "Return ONLY valid JSON (no markdown, no backticks) with this schema:\n"
                        "{\n"
                        '  "approved": boolean,\n'
                        '  "summary": string,\n'
                        '  "issues": [ { "severity": "blocker"|"major"|"minor"|"nit", "file": string, "line_hint": string, "message": string, "suggestion": string } ],\n'
                        '  "plan_checks": [ { "requirement": string, "status": "met"|"partial"|"missing", "evidence": string, "gap": string } ]\n'
                        "}\n"
                        "Be concise. Prefer actionable, file-specific feedback."
                    ),
                ),
                ChatMessage(role="user", content=user_content),
            ],
            fallback=json.dumps(
                {"approved": False, "summary": "[fallback] reviewer: insufficient review confidence", "issues": [], "plan_checks": []},
                ensure_ascii=False,
            ),
            stream=True,
            event_role="reviewer",
        )
        obj = _extract_json_obj(raw) or {"approved": False, "summary": raw.strip(), "issues": [], "plan_checks": []}
        approved = bool(obj.get("approved")) if isinstance(obj, dict) else False
        summary = ""
        issues = []
        plan_checks = []
        if isinstance(obj, dict):
            summary = str(obj.get("summary") or "").strip()
            issues = obj.get("issues") if isinstance(obj.get("issues"), list) else []
            plan_checks = obj.get("plan_checks") if isinstance(obj.get("plan_checks"), list) else []
        if not summary:
            summary = "Approved" if approved else "Changes requested"

        # Hard guardrail: escalate to non-approved if severe issues or plan gaps exist.
        severe = False
        normalized_issues: list[dict] = []
        if isinstance(issues, list):
            for it in issues:
                if not isinstance(it, dict):
                    continue
                sev = str(it.get("severity") or "").strip().lower() or "minor"
                if sev in {"blocker", "major"}:
                    severe = True
                normalized_issues.append(it)
        has_plan_gap = False
        normalized_checks: list[dict] = []
        if isinstance(plan_checks, list):
            for c in plan_checks:
                if not isinstance(c, dict):
                    continue
                status = str(c.get("status") or "").strip().lower()
                if status in {"missing", "partial"}:
                    has_plan_gap = True
                normalized_checks.append(c)
        approved = bool(approved) and (not severe) and (not has_plan_gap)
        todo_items: list[dict] = []
        for it in normalized_issues:
            sev = str(it.get("severity") or "").strip().lower() or "minor"
            if sev not in {"blocker", "major", "minor"}:
                continue
            task = str(it.get("suggestion") or "").strip() or str(it.get("message") or "").strip()
            if not task:
                continue
            todo_items.append(
                {
                    "type": "issue",
                    "priority": sev,
                    "file": str(it.get("file") or "").strip() or "-",
                    "line_hint": str(it.get("line_hint") or "").strip(),
                    "task": task,
                }
            )
        for c in normalized_checks:
            status = str(c.get("status") or "").strip().lower()
            if status not in {"missing", "partial"}:
                continue
            requirement = str(c.get("requirement") or "").strip() or "-"
            gap = str(c.get("gap") or "").strip()
            todo_items.append(
                {
                    "type": "plan",
                    "priority": "major" if status == "missing" else "minor",
                    "requirement": requirement,
                    "task": gap or f"Implement plan requirement: {requirement}",
                    "status": status,
                }
            )
        smoke_obj = None
        smoke_text = ""
        if not approved:
            smoke_obj, smoke_text = _run_smoke_test(state)
        obj = {
            "approved": approved,
            "summary": summary,
            "issues": normalized_issues,
            "plan_checks": normalized_checks,
            "todo_items": todo_items[:50],
            "strict_gate": {"has_severe_issue": severe, "has_plan_gap": has_plan_gap},
            "smoke_test": smoke_obj,
        }

        lines = [("[PASS]" if approved else "[FAIL]") + f" {summary}"]
        if isinstance(issues, list) and issues:
            for it in issues[:20]:
                if not isinstance(it, dict):
                    continue
                sev = str(it.get("severity") or "").strip() or "minor"
                file = str(it.get("file") or "").strip() or "-"
                hint = str(it.get("line_hint") or "").strip()
                msg = str(it.get("message") or "").strip()
                sug = str(it.get("suggestion") or "").strip()
                seg = f"[{sev}] {file}"
                if hint:
                    seg += f" ({hint})"
                if msg:
                    seg += f": {msg}"
                if sug:
                    seg += f" -> {sug}"
                lines.append(f"- {seg}")
        if isinstance(plan_checks, list) and plan_checks:
            lines.append("- Plan coverage:")
            for c in plan_checks[:30]:
                if not isinstance(c, dict):
                    continue
                requirement = str(c.get("requirement") or "").strip() or "-"
                status = str(c.get("status") or "").strip().lower() or "missing"
                evidence = str(c.get("evidence") or "").strip()
                gap = str(c.get("gap") or "").strip()
                seg = f"[{status}] {requirement}"
                if evidence:
                    seg += f" | evidence: {evidence}"
                if gap:
                    seg += f" | gap: {gap}"
                lines.append(f"- {seg}")
        if smoke_text:
            lines.append(f"- {smoke_text}")
        return obj, "\n".join(lines)

    def init(state: RunState) -> RunState:
        mode = (state.get("mode") or "engineer").strip().lower()
        if mode not in {"engineer", "team"}:
            mode = "engineer"

        roles_in = state.get("roles") or []
        default_team_roles = [
            "team_lead",
            "seo_expert",
            "product_manager",
            "architect",
            "engineer",
            "data_analyst",
            "deep_researcher",
        ]
        allowed = set(default_team_roles)

        if mode == "team":
            roles = [r for r in roles_in if isinstance(r, str) and r in allowed]
            if not roles:
                roles = list(default_team_roles)
            # Ensure a leader exists and goes first.
            if "team_lead" not in roles:
                roles = ["team_lead", *roles]
            else:
                roles = ["team_lead", *[r for r in roles if r != "team_lead"]]
            # Team mode must include architect + engineer so planning and code output always happen.
            if "architect" not in roles:
                roles.append("architect")
            if "engineer" not in roles:
                roles.append("engineer")
        else:
            roles = ["engineer"]

        return {
            **state,
            "mode": mode,
            "roles": roles,
            "role_order": roles if mode == "team" else [],
            "role_index": 0,
            "outputs": {},
            "errors": [],
            "needs_review": False,
            "review_done": False,
            "review": None,
            "review_needs_rework": False,
            "review_cycles": 0,
            "review_max_cycles": 1,
            "plan_review_required": _has_option(state, "plan_review"),
            "plan_review_done": False,
            "plan_review_approved": True,
            "plan_feedback": "",
            "plan": {},
            "task_anchors": [],
            "engineer_anchor_batches": [],
            "engineer_anchor_outputs": [],
        }

    def route_from_init(state: RunState) -> str:
        if state.get("mode") == "team":
            return "team_router"
        if bool(state.get("plan_review_required")) and not bool(state.get("plan_review_done")):
            return "plan_planner"
        return "engineer_solo"

    def rule_node(state: RunState) -> RunState:
        """Adjudicate Global/User rules into a final ProjectRuleSet.

        For now, user rules are accepted as free-form strings and mapped into `UserRule` objects.
        This node is the single place where user rules are turned into an executable rule set.
        """
        from app.rules.engine import decide_project_rules
        from app.rules.global_rules import GLOBAL_RULES
        from app.rules.types import Scope, UserRule

        raw_in = state.get("user_rules") or []
        raw = [str(x).strip() for x in raw_in if isinstance(x, str) and str(x).strip()]
        # Strip non-rule options (e.g., option:plan_review).
        raw = [x for x in raw if not x.lower().startswith("option:")]

        user_rules: list[UserRule] = []
        for i, line in enumerate(raw, start=1):
            # Minimal module rule syntax: "module:<name>: <rule>"
            title = line
            scope = Scope.PROJECT
            module = None
            lower = line.lower()
            if lower.startswith("module:") and ":" in line[len("module:") :]:
                rest = line[len("module:") :]
                mod, _, r = rest.partition(":")
                if mod.strip() and r.strip():
                    scope = Scope.MODULE
                    module = mod.strip()
                    title = r.strip()

            user_rules.append(
                UserRule(
                    id=f"U-{i:03d}",
                    title=title,
                    description="",
                    scope=scope,
                    module=module,
                )
            )

        pr = decide_project_rules(GLOBAL_RULES, user_rules)
        outputs = dict(state.get("outputs") or {})
        if raw:
            msg = f"Rules adjudicated: accepted={len(pr.accepted_user_rules)}, rejected={len(pr.rejected_user_rules)}"
        else:
            msg = "Rules adjudicated: no user rules provided."
        # Use the node name as the output key so UIs can map node -> output reliably.
        outputs["rule_node"] = msg
        return {**state, "outputs": outputs, "project_rules": pr.model_dump()}

    def plan_planner(state: RunState) -> RunState:
        """Solo-mode planner: produce a structured plan (JSON-only)."""
        input_text = (state.get("input") or "").strip()
        rules_obj = state.get("project_rules") or {}
        rules_json = json.dumps(rules_obj, ensure_ascii=False, indent=2)[:20_000]
        prev_plan = _as_dict(state.get("plan"))
        prev_plan_json = json.dumps(prev_plan, ensure_ascii=False, indent=2)[:20_000] if prev_plan else ""
        plan_feedback = str(state.get("plan_feedback") or "").strip()[:20_000]
        default_plan = _default_execution_plan(input_text)
        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a software architect (planner).\n"
                        "You do NOT write code.\n"
                        "If a previous plan and human feedback are provided, you MUST revise the plan to address the feedback.\n"
                        "Return ONLY valid JSON (no markdown, no prose) with this schema:\n"
                        "{\n"
                        '  "goal": string,\n'
                        '  "assumptions": string[],\n'
                        '  "steps": [ { "id": string, "description": string, "done_definition": string } ],\n'
                        '  "acceptance_criteria": string[],\n'
                        '  "expected_files": string[],\n'
                        '  "risks": string[]\n'
                        "}\n"
                        "Chinese values are preferred."
                    ),
                ),
                ChatMessage(
                    role="user",
                    content=(
                        "Project Rules (read-only):\n"
                        f"{rules_json}\n\n"
                        + (f"Previous Plan (read-only):\n{prev_plan_json}\n\n" if prev_plan_json else "")
                        + (f"Human plan review feedback (must address):\n{plan_feedback}\n\n" if plan_feedback else "")
                        + "Task:\n"
                        + f"{input_text}"
                    ),
                ),
            ],
            fallback=json.dumps(default_plan, ensure_ascii=False),
            stream=True,
            event_role="planner",
        )
        obj = _extract_json_obj(raw)
        if not isinstance(obj, dict):
            obj = default_plan
        outputs = dict(state.get("outputs") or {})
        outputs["plan_planner"] = str(obj.get("goal") or "Plan prepared").strip() or "Plan prepared"
        return {**state, "outputs": outputs, "plan": obj}

    def plan_gate(state: RunState) -> RunState:
        """Pause the run for human plan review; store a plan artifact for UI consumption."""
        run_uuid = _as_uuid(str(state.get("run_id") or ""))
        payload = {
            "task": (state.get("input") or "").strip(),
            "mode": (state.get("mode") or "").strip(),
            "project_rules": state.get("project_rules") or {},
            "plan": _as_dict(state.get("plan")),
            "architecture": _as_dict(state.get("architecture")),
            "task_view": _as_dict(state.get("task_view")),
        }
        plan_json = json.dumps(payload, ensure_ascii=False, indent=2)[:40_000]
        outputs = dict(state.get("outputs") or {})
        outputs["plan_gate"] = (
            "Plan ready for review. Submit feedback via UI to continue.\n\n" + plan_json
        )

        if not run_uuid:
            return {**state, "outputs": outputs}

        try:
            svc = RunService()
            with SessionLocal() as db:
                svc.add_artifact(
                    db,
                    run_uuid,
                    name="plan_review.json",
                    mime_type="application/json",
                    content_json=payload,
                )
                run = db.get(Run, run_uuid)
                if run and run.status != "paused":
                    run.status = "paused"
                    svc.add_event(
                        db,
                        run_uuid,
                        type="plan.review.required",
                        message="Plan review required",
                        data={"mode": payload.get("mode")},
                    )
                    db.add(run)
                db.commit()
        except Exception:
            # Never block the workflow on best-effort plan artifact persistence.
            pass

        return {**state, "outputs": outputs}

    def plan_apply(state: RunState) -> RunState:
        """Load latest human plan feedback (if any) and inject it for engineers."""
        run_uuid = _as_uuid(str(state.get("run_id") or ""))
        feedback = ""
        approved = True

        if run_uuid:
            try:
                with SessionLocal() as db:
                    stmt = (
                        select(RunArtifact)
                        .where(
                            RunArtifact.run_id == run_uuid,
                            RunArtifact.name == "plan_review_action.json",
                        )
                        .order_by(RunArtifact.created_at.desc())
                    )
                    art = db.execute(stmt).scalars().first()
                    obj = _as_dict(art.content_json if art else None)
                    approved = bool(obj.get("approved")) if obj else True
                    feedback = str(obj.get("feedback") or "").strip() if obj else ""
            except Exception:
                feedback = ""
                approved = True

        outputs = dict(state.get("outputs") or {})
        if approved:
            outputs["plan_apply"] = "计划已通过。" if not feedback else "计划已通过（已记录反馈）。"
        else:
            outputs["plan_apply"] = "计划需要修改：将重新规划后再次进入计划审核。"
        tv = _as_dict(state.get("task_view"))
        if feedback:
            tv["human_plan_feedback"] = feedback
        tv["human_plan_review_approved"] = bool(approved)
        return {
            **state,
            "outputs": outputs,
            "task_view": tv,
            "plan_review_done": bool(approved),
            "plan_review_approved": bool(approved),
            "plan_feedback": feedback,
        }

    def plan_revise_team(state: RunState) -> RunState:
        """Team-mode replanner: revise architecture plan based on human feedback (JSON-only)."""
        input_text = (state.get("input") or "").strip()
        feedback = str(state.get("plan_feedback") or "").strip()[:20_000]
        arch_obj = _as_dict(state.get("architecture"))
        rules_obj = state.get("project_rules") or {}
        rules_json = json.dumps(rules_obj, ensure_ascii=False, indent=2)[:20_000]
        arch_json = json.dumps(arch_obj, ensure_ascii=False, indent=2)[:40_000]
        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a software architect (planner).\n"
                        "You do NOT write code and you do NOT define any rules.\n"
                        "Revise the existing architecture plan to address the human plan review feedback.\n"
                        "Return ONLY valid JSON (no markdown, no prose) with this schema:\n"
                        "{\n"
                        '  "goals": { "project_goals": string[], "non_goals": string[] },\n'
                        '  "tech": { "languages": string[], "stack": string[], "runtime_constraints": string[] },\n'
                        '  "modules": [ { "name": string, "responsibility": string, "depends_on": string[] } ],\n'
                        '  "capabilities": [ { "module": string, "provides": string[], "not_provide": string[] } ],\n'
                        '  "contracts": [ { "name": string, "purpose": string, "inputs": string[], "outputs": string[], "guarantees": string[], "failure_modes": string[] } ],\n'
                        '  "tasks": [ { "id": string, "module": string, "description": string, "depends_on": string[] } ]\n'
                        "}\n"
                        "Chinese values are preferred."
                    ),
                ),
                ChatMessage(
                    role="user",
                    content=(
                        "Project Rules (read-only):\n"
                        f"{rules_json}\n\n"
                        "Task:\n"
                        f"{input_text}\n\n"
                        "Existing Architecture (read-only):\n"
                        f"{arch_json}\n\n"
                        "Human plan review feedback (must address):\n"
                        f"{feedback}"
                    ),
                ),
            ],
            fallback=arch_json or "{}",
            stream=True,
            event_role="plan_revise_team",
        )
        obj = _extract_json_obj(raw)
        if not isinstance(obj, dict):
            obj = arch_obj
        try:
            from app.langgraph.arch_schema import ArchitectPlan

            plan = ArchitectPlan.model_validate(obj)
            obj = plan.model_dump()
        except Exception:
            obj = arch_obj

        outputs = dict(state.get("outputs") or {})
        outputs["plan_revise_team"] = "已根据人工计划审核反馈更新架构规划。"
        # Force regeneration of task_view from the updated architecture.
        return {**state, "outputs": outputs, "architecture": obj, "task_view": None}

    def engineer_solo(state: RunState) -> RunState:
        input_text = (state.get("input") or "").strip()
        rules_obj = state.get("project_rules") or {}
        rules_json = json.dumps(rules_obj, ensure_ascii=False, indent=2)[:20_000]
        plan_obj = state.get("plan") if isinstance(state.get("plan"), dict) else {}
        plan_json = json.dumps(plan_obj, ensure_ascii=False, indent=2)[:20_000] if plan_obj else ""
        plan_feedback = str(state.get("plan_feedback") or "").strip()
        reviewer_feedback = str((state.get("outputs") or {}).get("reviewer") or "").strip()
        is_rework = bool(state.get("review_needs_rework"))
        task_text = input_text
        if is_rework and reviewer_feedback:
            task_text = (
                f"{input_text}\n\n"
                "Reviewer requested changes. Fix all blocker/major issues and unmet plan requirements:\n"
                f"{reviewer_feedback}"
            )
        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a senior software engineer.\n"
                        "Return ONLY valid JSON with this schema:\n"
                        '{ "summary": string, "files": [ { "path": string, "content": string } ] }\n'
                        "If generating a runnable demo, ALWAYS produce real code files.\n"
                        "For web demos, prefer these files:\n"
                        '- "index.html"\n'
                        '- "app.js"\n'
                        '- "style.css"\n'
                        "If the user asks for a Snake game (贪吃蛇), implement it with canvas and basic controls.\n"
                        "No markdown. No backticks. JSON only."
                    ),
                ),
                ChatMessage(
                    role="user",
                    content=(
                        "Project Rules (read-only):\n"
                        f"{rules_json}\n\n"
                        + (f"Plan (read-only):\n{plan_json}\n\n" if plan_json else "")
                        + (f"Human plan review feedback:\n{plan_feedback}\n\n" if plan_feedback else "")
                        + "Task:\n"
                        + f"{task_text}"
                    ),
                ),
            ],
            fallback=json.dumps(
                {
                    "summary": f"[fallback] engineer: {input_text}",
                    "files": [{"path": "README.md", "content": f"[fallback]\n\n{input_text}\n"}],
                },
                ensure_ascii=False,
            ),
            stream=True,
            event_role="engineer",
        )
        obj = _extract_json_obj(raw) or {"summary": raw, "files": []}
        summary, files = _normalize_files(obj)
        if not summary:
            summary = raw.strip() or "Run completed"
        files = _finalize_generated_files(
            input_text,
            files,
            summary=summary,
            ensure_non_empty=True,
        )
        outputs = dict(state.get("outputs") or {})
        outputs["engineer"] = summary
        final = {
            "summary": summary,
            "mode": "engineer",
            "roles": ["engineer"],
            "outputs": outputs,
            "files": files,
        }
        return {
            **state,
            "outputs": outputs,
            "files": files,
            "final": final,
            "needs_review": True,
            "review_done": False,
            "review": None,
            "review_needs_rework": False,
        }

    def reviewer_solo(state: RunState) -> RunState:
        review_obj, review_text = _review_impl(state)
        outputs = dict(state.get("outputs") or {})
        outputs["reviewer"] = review_text
        approved = bool(review_obj.get("approved")) if isinstance(review_obj, dict) else False
        cycles = int(state.get("review_cycles") or 0)
        max_cycles = int(state.get("review_max_cycles") or 1)
        needs_rework = (not approved) and cycles < max_cycles
        final = state.get("final") if isinstance(state.get("final"), dict) else {}
        if isinstance(final, dict):
            base = str(final.get("summary") or "").strip() or "Run completed"
            final = {**final, "summary": f"{base}\n\n[Reviewer]\n{review_text}", "outputs": outputs, "review": review_obj}
        return {
            **state,
            "outputs": outputs,
            "final": final,
            "needs_review": False,
            "review_done": True,
            "review": review_obj,
            "review_needs_rework": needs_rework,
            "review_cycles": cycles + (1 if needs_rework else 0),
        }

    def _team_role_node(role: str, system: str, *, emits_files: bool = False) -> callable:
        def _fn(state: RunState) -> RunState:
            input_text = (state.get("input") or "").strip()
            outputs = dict(state.get("outputs") or {})
            user_content = input_text
            # Team-mode "engineer" must not see raw cross-role context. Provide only
            # a structured view that is safe to consume.
            if role == "engineer":
                safe_view = {
                    "project_rules": state.get("project_rules") or {},
                    "architecture_view": state.get("architecture") or {},
                    "task_view": state.get("task_view") or {},
                    "dependency_contracts": (state.get("architecture") or {}).get("contracts") or [],
                }
                pf = str(state.get("plan_feedback") or "").strip()
                if pf:
                    safe_view["human_plan_feedback"] = pf
                if bool(state.get("review_needs_rework")):
                    safe_view["reviewer_feedback"] = (state.get("outputs") or {}).get("reviewer") or ""
                    safe_view["revision_required"] = True
                user_content = json.dumps(safe_view, ensure_ascii=False, indent=2)[:40_000]
            else:
                context_lines = []
                for k, v in outputs.items():
                    if not isinstance(v, str) or not v.strip():
                        continue
                    context_lines.append(f"{k}: {v.strip()}")
                context = "\n\n".join(context_lines).strip()
                if context:
                    user_content = f"{input_text}\n\nContext so far:\n{context}"

            if emits_files:
                raw = chat(
                    messages=[
                        ChatMessage(
                            role="system",
                            content=(
                                f"{system}\n\n"
                                "Return ONLY valid JSON with this schema:\n"
                                '{ "summary": string, "files": [ { "path": string, "content": string } ] }\n'
                                "Put code into files. Prefer index.html/app.js/style.css for web demos.\n"
                                "In team mode, do NOT assume access to the full codebase unless the user explicitly provided it.\n"
                                "No markdown. No backticks. JSON only."
                            ),
                        ),
                        ChatMessage(role="user", content=user_content),
                    ],
                    fallback=json.dumps(
                        {
                            "summary": f"[fallback] {role}: {input_text}",
                            "files": [{"path": "output.md", "content": f"[fallback]\n\n{input_text}\n"}],
                        },
                        ensure_ascii=False,
                    ),
                    stream=True,
                    event_role=role,
                )
                obj = _extract_json_obj(raw) or {"summary": raw, "files": []}
                summary, files = _normalize_files(obj)
                if not summary:
                    summary = raw.strip() or "Run completed"
                files = _finalize_generated_files(input_text, files)
                outputs[role] = summary
                needs_review = bool(files) and role == "engineer"
            else:
                out = chat(
                    messages=[
                        ChatMessage(role="system", content=system),
                        ChatMessage(role="user", content=user_content),
                    ],
                    fallback=f"[fallback] {role}: {input_text}",
                )
                outputs[role] = out
                needs_review = False
                files = [f for f in (state.get("files") or []) if isinstance(f, dict)]
            return {
                **state,
                "outputs": outputs,
                "files": files,
                "role_index": int(state.get("role_index") or 0) + 1,
                "needs_review": needs_review or bool(state.get("needs_review")),
                "review_done": False if needs_review else bool(state.get("review_done")),
                "review": None if needs_review else state.get("review"),
                "review_needs_rework": False if role == "engineer" else bool(state.get("review_needs_rework")),
            }

        return _fn

    team_lead = _team_role_node(
        "team_lead",
        "You are the team lead. Create a clear plan and delegate tasks to the team. Respond in Chinese.",
    )
    seo_expert = _team_role_node(
        "seo_expert",
        "You are an SEO expert. Provide SEO strategy, keywords, and on-page recommendations. Respond in Chinese.",
    )
    product_manager = _team_role_node(
        "product_manager",
        "You are a product manager. Clarify requirements, scope, and MVP. Respond in Chinese.",
    )
    def architect(state: RunState) -> RunState:
        """Planner/Architect role: JSON-only, planning facts only (no rules, no code)."""
        input_text = (state.get("input") or "").strip()
        outputs = dict(state.get("outputs") or {})
        default_arch = _default_architecture_plan(input_text)
        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a software architect (planner).\n"
                        "You do NOT write code and you do NOT define any rules.\n"
                        "Return ONLY valid JSON (no markdown, no prose) with this schema:\n"
                        "{\n"
                        '  "goals": { "project_goals": string[], "non_goals": string[] },\n'
                        '  "tech": { "languages": string[], "stack": string[], "runtime_constraints": string[] },\n'
                        '  "modules": [ { "name": string, "responsibility": string, "depends_on": string[] } ],\n'
                        '  "capabilities": [ { "module": string, "provides": string[], "not_provide": string[] } ],\n'
                        '  "contracts": [ { "name": string, "purpose": string, "inputs": string[], "outputs": string[], "guarantees": string[], "failure_modes": string[] } ],\n'
                        '  "tasks": [ { "id": string, "module": string, "description": string, "depends_on": string[] } ]\n'
                        "}\n"
                        "Chinese values are preferred."
                    ),
                ),
                ChatMessage(role="user", content=input_text),
            ],
            fallback=json.dumps(default_arch, ensure_ascii=False),
            stream=True,
            event_role="architect",
        )
        obj = _extract_json_obj(raw)
        if not isinstance(obj, dict):
            # One retry asking for strict JSON only.
            raw2 = chat(
                messages=[
                    ChatMessage(
                        role="system",
                        content=(
                            "Return ONLY valid JSON object with keys: goals, tech, modules, capabilities, contracts, tasks.\n"
                            "No markdown, no prose."
                        ),
                    ),
                    ChatMessage(role="user", content=input_text),
                ],
                fallback="{}",
                stream=True,
                event_role="architect",
            )
            obj = _extract_json_obj(raw2)

        if not isinstance(obj, dict):
            obj = {}

        # Validate against a stable schema so downstream nodes can rely on shape.
        try:
            from app.langgraph.arch_schema import ArchitectPlan

            plan = ArchitectPlan.model_validate(obj)
            obj = plan.model_dump()
        except Exception:
            obj = default_arch
        # Lightweight summary for UI.
        goals = obj.get("goals") if isinstance(obj.get("goals"), dict) else {}
        pg = goals.get("project_goals") if isinstance(goals, dict) else []
        headline = pg[0] if isinstance(pg, list) and pg else "架构规划完成"
        outputs["architect"] = str(headline)
        return {
            **state,
            "outputs": outputs,
            "architecture": obj,
            "role_index": int(state.get("role_index") or 0) + 1,
        }
    team_engineer = _team_role_node(
        "engineer",
        (
            "You are a software engineer.\n"
            "You will receive a JSON 'Task View' plus read-only project rules and architecture/contracts.\n"
            "Implement the task by producing REAL code files in the JSON output schema.\n"
            "Do not include markdown or explanations outside JSON."
        ),
        emits_files=True,
    )

    def _run_engineer_anchor_node(state: RunState, node_name: str, batch_index: int, *, finalize: bool) -> RunState:
        input_text = (state.get("input") or "").strip()
        outputs = dict(state.get("outputs") or {})
        existing_files = [f for f in (state.get("files") or []) if isinstance(f, dict)]

        anchors = state.get("task_anchors")
        anchor_list = anchors if isinstance(anchors, list) else _derive_task_anchors(state)
        batches_in = state.get("engineer_anchor_batches")
        batches = batches_in if isinstance(batches_in, list) else _split_anchor_batches(anchor_list, bucket_count=3)
        if not isinstance(batches, list) or not batches:
            batches = _split_anchor_batches(anchor_list, bucket_count=3)
        while len(batches) < 3:
            batches.append([])
        batch = batches[batch_index] if batch_index < len(batches) and isinstance(batches[batch_index], list) else []

        anchor_outputs = state.get("engineer_anchor_outputs")
        history = list(anchor_outputs) if isinstance(anchor_outputs, list) else []
        prior = [h for h in history if isinstance(h, dict)]
        prior_brief = [
            {
                "node": str(x.get("node") or ""),
                "anchors": _coerce_str_list(x.get("anchors"), limit=8),
                "summary": str(x.get("summary") or ""),
                "file_count": int(x.get("file_count") or 0),
            }
            for x in prior[-8:]
        ]

        hint_paths: set[str] = set()
        for a in batch:
            if not isinstance(a, dict):
                continue
            for p in _coerce_str_list(a.get("files_hint"), limit=20):
                hint_paths.add(p.lower().replace("\\", "/"))

        file_context: list[dict] = []
        for f in existing_files:
            path = str(f.get("path") or "").strip()
            if not path:
                continue
            key = path.lower().replace("\\", "/")
            include = (not hint_paths) or (key in hint_paths)
            if include:
                file_context.append({"path": path, "content": str(f.get("content") or "")[:10_000]})
            if len(file_context) >= 12:
                break
        if not file_context and existing_files:
            for f in existing_files[:6]:
                path = str(f.get("path") or "").strip()
                if not path:
                    continue
                file_context.append({"path": path, "content": str(f.get("content") or "")[:10_000]})

        safe_view = {
            "task": input_text,
            "node": node_name,
            "anchor_stage": {
                "index": batch_index + 1,
                "total": 3,
                "final_stage": bool(finalize),
            },
            "anchor_batch": batch,
            "anchor_batch_brief": _render_anchor_brief(batch),
            "project_rules": state.get("project_rules") or {},
            "architecture_view": state.get("architecture") or {},
            "task_view": state.get("task_view") or {},
            "history": prior_brief,
            "existing_files": file_context,
            "existing_file_paths": [str(f.get("path") or "") for f in existing_files[:60]],
            "dependency_contracts": (state.get("architecture") or {}).get("contracts") or [],
        }
        pf = str(state.get("plan_feedback") or "").strip()
        if pf:
            safe_view["human_plan_feedback"] = pf
        if bool(state.get("review_needs_rework")):
            safe_view["reviewer_feedback"] = (state.get("outputs") or {}).get("reviewer") or ""
            safe_view["revision_required"] = True

        # If this batch has no anchors, fast-forward while keeping state consistent.
        if not batch:
            outputs[node_name] = "No anchor assigned for this stage."
            return {
                **state,
                "outputs": outputs,
                "engineer_anchor_batches": batches,
                "task_anchors": anchor_list,
                "engineer_anchor_outputs": prior,
                "role_index": int(state.get("role_index") or 0) + (1 if finalize else 0),
                "needs_review": bool(state.get("needs_review")) if not finalize else bool(existing_files),
                "review_done": bool(state.get("review_done")) if not finalize else False,
                "review": state.get("review") if not finalize else None,
                "review_needs_rework": False,
            }

        raw = chat(
            messages=[
                ChatMessage(
                    role="system",
                    content=(
                        "You are a senior software engineer in team mode.\n"
                        "You only implement the provided anchor batch for this stage.\n"
                        "Respect plan anchors and project rules; do not invent unrelated scope.\n"
                        "If `existing_files` are provided, update/extend them as needed for this anchor batch.\n"
                        "Return ONLY valid JSON with this schema:\n"
                        '{ "summary": string, "files": [ { "path": string, "content": string } ] }\n'
                        "Include ONLY files changed/added by this stage.\n"
                        "No markdown. No backticks. JSON only."
                    ),
                ),
                ChatMessage(role="user", content=json.dumps(safe_view, ensure_ascii=False, indent=2)[:45_000]),
            ],
            fallback=json.dumps(
                {
                    "summary": f"[fallback] {node_name}: anchor stage execution",
                    "files": [],
                },
                ensure_ascii=False,
            ),
            stream=True,
            event_role=node_name,
        )

        obj = _extract_json_obj(raw) or {"summary": raw, "files": []}
        summary, delta_files = _normalize_files(obj)
        if not summary:
            summary = raw.strip() or f"{node_name} completed"

        merged_files = _merge_files_with_override(existing_files, delta_files)
        if finalize:
            merged_files = _finalize_generated_files(input_text, merged_files)

        batch_anchor_ids: list[str] = []
        for a in batch:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "").strip()
            if aid:
                batch_anchor_ids.append(aid)
        new_record = {
            "node": node_name,
            "anchors": batch_anchor_ids,
            "summary": summary,
            "file_count": len(delta_files),
        }
        next_history = [*prior, new_record]

        outputs[node_name] = summary
        engineer_summary_lines = []
        for item in next_history[-12:]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("node") or "").strip() or "engineer"
            txt = str(item.get("summary") or "").strip()
            anchor_ids = _coerce_str_list(item.get("anchors"), limit=8)
            if anchor_ids:
                engineer_summary_lines.append(f"[{title}] ({', '.join(anchor_ids)}) {txt}")
            else:
                engineer_summary_lines.append(f"[{title}] {txt}")
        outputs["engineer"] = "\n".join(engineer_summary_lines).strip() or summary

        return {
            **state,
            "outputs": outputs,
            "files": merged_files,
            "task_anchors": anchor_list,
            "engineer_anchor_batches": batches,
            "engineer_anchor_outputs": next_history,
            "role_index": int(state.get("role_index") or 0) + (1 if finalize else 0),
            "needs_review": bool(merged_files) if finalize else bool(state.get("needs_review")),
            "review_done": False if finalize else bool(state.get("review_done")),
            "review": None if finalize else state.get("review"),
            "review_needs_rework": False,
        }

    def engineer_anchor_core(state: RunState) -> RunState:
        return _run_engineer_anchor_node(state, "engineer_anchor_core", 0, finalize=False)

    def engineer_anchor_feature(state: RunState) -> RunState:
        return _run_engineer_anchor_node(state, "engineer_anchor_feature", 1, finalize=False)

    def engineer_anchor_integrate(state: RunState) -> RunState:
        return _run_engineer_anchor_node(state, "engineer_anchor_integrate", 2, finalize=True)

    data_analyst = _team_role_node(
        "data_analyst",
        "You are a data analyst. Define metrics, events, and validation plan. Respond in Chinese.",
    )
    deep_researcher = _team_role_node(
        "deep_researcher",
        (
            "You are a deep researcher. Identify unknowns, risks, and research plan with sources to consult. "
            "Respond in Chinese."
        ),
    )

    def route_team_next(state: RunState) -> str:
        if bool(state.get("review_needs_rework")):
            if not isinstance(state.get("task_view"), dict):
                return "task_view"
            return "engineer_anchor_core"
        if bool(state.get("needs_review")) and not bool(state.get("review_done")):
            return "reviewer"
        idx = int(state.get("role_index") or 0)
        order = state.get("role_order") or []
        nxt = order[idx] if idx < len(order) else "team_finalize"
        # Inject a system node right before the team engineer so the engineer only
        # receives structured views (rules/plan/contracts/task view).
        if nxt == "engineer" and not isinstance(state.get("task_view"), dict):
            return "task_view"
        if (
            nxt == "engineer"
            and bool(state.get("plan_review_required"))
            and not bool(state.get("plan_review_done"))
        ):
            return "plan_gate"
        if nxt == "engineer":
            return "engineer_anchor_core"
        return nxt

    def team_router(state: RunState) -> RunState:
        return state

    def task_view(state: RunState) -> RunState:
        """Derive a strict Task View for engineers from user input + architect plan + project rules.

        Keep it JSON-only and small; engineers in team mode will receive only this view.
        Includes anchor decomposition so coding can run in multiple engineer nodes.
        """
        input_text = (state.get("input") or "").strip()
        outputs = dict(state.get("outputs") or {})
        arch = state.get("architecture") or {}
        rules_obj = state.get("project_rules") or {}
        anchors = _derive_task_anchors(state)
        anchor_batches = _split_anchor_batches(anchors, bucket_count=3)
        batch_nodes = ["engineer_anchor_core", "engineer_anchor_feature", "engineer_anchor_integrate"]
        batch_plan = _build_anchor_batch_plan(anchor_batches, batch_nodes)
        view = {
            "task_goal": input_text,
            "module": "web",
            "inputs": ["user_query", "project_rules", "architecture_view", "dependency_contracts"],
            "outputs_required": [
                "A JSON object with summary + files (path/content)",
                "Prefer runnable web demo files when applicable",
            ],
            "forbidden": [
                "Assuming access to full repository unless explicitly provided",
                "Introducing new dependencies unless rules allow",
            ],
            "architecture_hint": arch.get("modules") if isinstance(arch, dict) else [],
            "rules_hint": rules_obj,
            "task_anchor_count": len(anchors),
            "task_anchors": anchors,
            "engineer_batch_plan": batch_plan,
            "anchor_execution_policy": {
                "rule": "Each engineer node implements only its anchor batch.",
                "handoff": "Later nodes may modify existing files to complete integration.",
                "required_order": batch_nodes,
            },
        }
        outputs["task_view"] = f"Task view prepared with {len(anchors)} anchors and 3 engineer stages."

        run_uuid = _as_uuid(str(state.get("run_id") or ""))

        if run_uuid:
            try:
                svc = RunService()
                with SessionLocal() as db:
                    svc.add_artifact(
                        db,
                        run_uuid,
                        name="task_anchor_plan.json",
                        mime_type="application/json",
                        content_json={
                            "task": input_text,
                            "anchor_count": len(anchors),
                            "anchors": anchors,
                            "batch_plan": batch_plan,
                            "task_view": view,
                        },
                    )
                    svc.add_event(
                        db,
                        run_uuid,
                        type="task.anchors.ready",
                        message="Task anchors prepared",
                        data={"count": len(anchors), "batch_plan": batch_plan},
                    )
                    db.commit()
            except Exception:
                pass

        return {
            **state,
            "outputs": outputs,
            "task_view": view,
            "task_anchors": anchors,
            "engineer_anchor_batches": anchor_batches,
            "engineer_anchor_outputs": [],
        }

    def team_finalize(state: RunState) -> RunState:
        input_text = (state.get("input") or "").strip()
        outputs = dict(state.get("outputs") or {})
        files = list(state.get("files") or [])
        if files:
            summary = _summarize_generated_files(files, str(outputs.get("reviewer") or ""))
        else:
            summary = chat(
                messages=[
                    ChatMessage(
                        role="system",
                        content=(
                            "You are the team lead. Synthesize the team's outputs into a final, actionable answer. "
                            "Respond in Chinese."
                        ),
                    ),
                    ChatMessage(
                        role="user",
                        content=f"User request:\n{input_text}\n\nTeam outputs:\n{outputs}\n\nFiles:\n{files}",
                    ),
                ],
                fallback=outputs.get("team_lead") or "[fallback] team_lead: Run completed",
            )
        final = {
            "summary": summary,
            "mode": "team",
            "roles": list(state.get("roles") or []),
            "outputs": outputs,
            "files": files,
        }
        return {**state, "final": final}

    def reviewer(state: RunState) -> RunState:
        review_obj, review_text = _review_impl(state)
        outputs = dict(state.get("outputs") or {})
        outputs["reviewer"] = review_text
        approved = bool(review_obj.get("approved")) if isinstance(review_obj, dict) else False
        cycles = int(state.get("review_cycles") or 0)
        max_cycles = int(state.get("review_max_cycles") or 1)
        needs_rework = (not approved) and cycles < max_cycles
        role_index = int(state.get("role_index") or 0)
        if needs_rework:
            role_index = max(0, role_index - 1)
        return {
            **state,
            "outputs": outputs,
            "needs_review": False,
            "review_done": True,
            "review": review_obj,
            "review_needs_rework": needs_rework,
            "review_cycles": cycles + (1 if needs_rework else 0),
            "role_index": role_index,
        }

    def route_after_reviewer_solo(state: RunState) -> str:
        return "engineer_solo" if bool(state.get("review_needs_rework")) else "end"

    def route_after_plan_apply(state: RunState) -> str:
        if bool(state.get("plan_review_required")) and not bool(state.get("plan_review_approved", True)):
            return "plan_revise_team" if state.get("mode") == "team" else "plan_planner"
        return route_team_next(state) if state.get("mode") == "team" else "engineer_solo"

    team_route_targets = {
        "team_lead": "team_lead",
        "seo_expert": "seo_expert",
        "product_manager": "product_manager",
        "architect": "architect",
        "task_view": "task_view",
        "plan_gate": "plan_gate",
        "engineer": "engineer",
        "engineer_anchor_core": "engineer_anchor_core",
        "reviewer": "reviewer",
        "data_analyst": "data_analyst",
        "deep_researcher": "deep_researcher",
        "team_finalize": "team_finalize",
    }
    plan_apply_targets = {
        "plan_planner": "plan_planner",
        "plan_revise_team": "plan_revise_team",
        "engineer_solo": "engineer_solo",
        **team_route_targets,
    }
    team_routed_nodes = [
        "team_lead",
        "seo_expert",
        "product_manager",
        "architect",
        "plan_revise_team",
        "task_view",
        "engineer",
        "reviewer",
        "data_analyst",
        "deep_researcher",
    ]

    graph.add_node("init", init)
    graph.add_node("rule_node", rule_node)
    graph.add_node("plan_planner", plan_planner)
    graph.add_node("plan_gate", plan_gate)
    graph.add_node("plan_apply", plan_apply)
    graph.add_node("plan_revise_team", plan_revise_team)
    graph.add_node("engineer_solo", engineer_solo)
    graph.add_node("reviewer_solo", reviewer_solo)
    graph.add_node("team_router", team_router)
    graph.add_node("team_lead", team_lead)
    graph.add_node("seo_expert", seo_expert)
    graph.add_node("product_manager", product_manager)
    graph.add_node("architect", architect)
    graph.add_node("task_view", task_view)
    graph.add_node("engineer", team_engineer)
    graph.add_node("engineer_anchor_core", engineer_anchor_core)
    graph.add_node("engineer_anchor_feature", engineer_anchor_feature)
    graph.add_node("engineer_anchor_integrate", engineer_anchor_integrate)
    graph.add_node("reviewer", reviewer)
    graph.add_node("data_analyst", data_analyst)
    graph.add_node("deep_researcher", deep_researcher)
    graph.add_node("team_finalize", team_finalize)

    graph.set_entry_point("init")
    graph.add_edge("init", "rule_node")
    graph.add_conditional_edges(
        "rule_node",
        route_from_init,
        {"team_router": "team_router", "plan_planner": "plan_planner", "engineer_solo": "engineer_solo"},
    )

    graph.add_edge("plan_planner", "plan_gate")
    graph.add_edge("plan_gate", "plan_apply")
    graph.add_conditional_edges(
        "plan_apply",
        route_after_plan_apply,
        plan_apply_targets,
    )

    graph.add_edge("engineer_solo", "reviewer_solo")
    graph.add_conditional_edges(
        "reviewer_solo",
        route_after_reviewer_solo,
        {"engineer_solo": "engineer_solo", "end": END},
    )

    graph.add_conditional_edges(
        "team_router",
        route_team_next,
        team_route_targets,
    )

    graph.add_edge("engineer_anchor_core", "engineer_anchor_feature")
    graph.add_edge("engineer_anchor_feature", "engineer_anchor_integrate")
    graph.add_conditional_edges(
        "engineer_anchor_integrate",
        route_team_next,
        team_route_targets,
    )

    for node in team_routed_nodes:
        graph.add_conditional_edges(
            node,
            route_team_next,
            team_route_targets,
        )

    graph.add_edge("team_finalize", END)

    return graph.compile()


WORKFLOW = build_workflow()
