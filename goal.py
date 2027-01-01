"""目标导向（goal-oriented）—— LongRun 的目标与验收清单持久化。

长任务真正的「目标」不是一句话，而是**多轮只读对齐对话**里与用户逐条确认后
沉淀出来的精确导向。上下文被压缩 / 熔断后，聊天里的导向最先丢失，模型会转而
优化「好测量的局部指标」。本模块把导向固化成 `<state_dir>/goal.json`：

三个阶段（`phase`）：

- `aligning`：只读对齐阶段。模型每轮在回复末尾输出 `【对齐结论】` 块（每行
  一条本轮用户确认的结论），Stop hook 自动追加进 `decisions`（带
  `session_id + turn_index` 溯源）。`UserPromptSubmit` 每轮把已确认结论回灌上下文。
- `active`：用户确认完整导向后，模型输出 `【目标固化】` 块（导向 / 约束 /
  验收 三节）或用户 `/longrun-goal set|freeze` 固化。之后每轮注入完整精确
  导向 + 对齐结论 + 约束 + 验收清单；Stop hook 要求本轮回复末尾有
  `【目标复核】` 块逐条核对（缺块 / 缺条目 / done 无证据 → 拦截）。固化后
  模型输出块不能再改写导向 / 增删验收项（只有用户命令 / API 可以）。
- `achieved`：全部验收项 done，Stop 不再拦截。

本模块只做读写与解析，hook / API / CLI 共用；`goal.json` 的写盘由 hook
（Stop / `/longrun-goal`）或 LongRunAgent API 完成，模型无需写权限。
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from state_machine import now_iso

GOAL_FILENAME = "goal.json"
ALIGN_HEADER = "【对齐结论】"
FREEZE_HEADER = "【目标固化】"
REVIEW_HEADER = "【目标复核】"

MAX_DIRECTION_CHARS = 2400
MAX_DECISION_CHARS = 240
MAX_CRITERION_CHARS = 160
MAX_EVIDENCE_CHARS = 200
MAX_ITEMS = 16
MAX_BRIEF_CHARS = 6000

PHASE_ALIGNING = "aligning"
PHASE_ACTIVE = "active"
PHASE_ACHIEVED = "achieved"


class GoalError(RuntimeError):
    """目标操作失败（参数不合法 / 未设置 / 未知验收项）。"""


class GoalCorruptError(GoalError):
    """goal.json 损坏，拒绝静默当成「没有目标」。"""


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _to_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clip(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _norm_key(text: Any) -> str:
    return " ".join(str(text or "").split()).lower()


def _is_placeholder(text: Any) -> bool:
    """模板占位符（<...>、…、TODO 等）不算有效内容。"""
    s = str(text or "").strip()
    if not s:
        return True
    if s.startswith("<") and s.endswith(">"):
        return True
    if s in ("…", "...", "…。", "待补充", "TODO", "-", "—", "待定"):
        return True
    # 纯标点 / 空白（如「…」）不算有效内容
    return not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", s)


def _clean_bullet(text: Any) -> str:
    """去掉行首列表符号 / 编号。"""
    s = str(text or "").strip()
    s = re.sub(r"^([-*•·]|\d+\s*[.、)）])\s*", "", s)
    return s.strip()


def _clean_item_text(text: Any) -> str:
    """验收标准 / 约束的清洗：去列表符号、复选框、A1: 之类编号前缀。"""
    s = _clean_bullet(text)
    s = re.sub(r"^\[[ xX✓]\]\s*", "", s)
    s = re.sub(r"^[A-Za-z]\d+\s*[:：.、]\s*", "", s)
    return s.strip()


def _as_items(value: Any) -> list[str]:
    if value is None:
        return []
    raw = value.splitlines() if isinstance(value, str) else [str(v) for v in value]
    out: list[str] = []
    for item in raw:
        text = _clean_item_text(item)
        if text and not _is_placeholder(text):
            out.append(text)
    return out


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------


def goal_path(state_dir: str | os.PathLike[str]) -> Path:
    return Path(state_dir) / GOAL_FILENAME


def _normalize(data: dict[str, Any]) -> dict[str, Any]:
    phase = str(data.get("phase") or PHASE_ALIGNING).strip().lower()
    if phase not in (PHASE_ALIGNING, PHASE_ACTIVE, PHASE_ACHIEVED):
        phase = PHASE_ALIGNING
    criteria: list[dict[str, Any]] = []
    for idx, item in enumerate(data.get("criteria") or [], start=1):
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        status = "done" if str(item.get("status") or "").strip().lower() == "done" else "pending"
        criteria.append(
            {
                "id": str(item.get("id") or f"A{idx}").strip().upper(),
                "text": text,
                "status": status,
                "evidence": str(item.get("evidence") or "").strip() if status == "done" else "",
                "updated_at": str(item.get("updated_at") or ""),
            }
        )
    decisions: list[dict[str, Any]] = []
    for idx, item in enumerate(data.get("decisions") or [], start=1):
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        decisions.append(
            {
                "id": str(item.get("id") or f"D{idx}").strip().upper(),
                "text": text,
                "session_id": str(item.get("session_id") or ""),
                "turn_index": _to_int(item.get("turn_index")),
                "at": str(item.get("at") or ""),
            }
        )
    constraints = [
        str(x).strip() for x in (data.get("constraints") or []) if str(x).strip()
    ]
    return {
        "schema_version": 1,
        "phase": phase,
        "direction": str(data.get("direction") or "").strip(),
        "constraints": constraints,
        "criteria": criteria,
        "decisions": decisions,
        "source": data.get("source") if isinstance(data.get("source"), dict) else {},
        "task_id": str(data.get("task_id") or ""),
        "created_at": str(data.get("created_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
        "revision": _to_int(data.get("revision")) or 1,
        "last_review": (
            data.get("last_review") if isinstance(data.get("last_review"), dict) else None
        ),
        "achieved_at": data.get("achieved_at") or None,
    }


def load_goal(state_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    """读取目标；不存在返回 None，损坏抛 GoalCorruptError。"""
    path = goal_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GoalCorruptError(f"goal.json 无法解析：{exc}") from exc
    if not isinstance(data, dict):
        raise GoalCorruptError("goal.json 顶层必须是对象")
    return _normalize(data)


def _load_or_none(state_dir: str | os.PathLike[str]) -> dict[str, Any] | None:
    try:
        return load_goal(state_dir)
    except GoalCorruptError:
        return None


def save_goal(state_dir: str | os.PathLike[str], goal: dict[str, Any]) -> None:
    directory = Path(state_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / GOAL_FILENAME
    tmp = directory / f".{GOAL_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(
        json.dumps(goal, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)


def _stamp(goal: dict[str, Any]) -> None:
    goal["updated_at"] = now_iso()
    goal["revision"] = int(goal.get("revision") or 0) + 1


def _empty_draft() -> dict[str, Any]:
    now = now_iso()
    return {
        "schema_version": 1,
        "phase": PHASE_ALIGNING,
        "direction": "",
        "constraints": [],
        "criteria": [],
        "decisions": [],
        "source": {},
        "task_id": "",
        "created_at": now,
        "updated_at": now,
        "revision": 0,
        "last_review": None,
        "achieved_at": None,
    }


def _next_id(items: list[dict[str, Any]], prefix: str) -> str:
    max_n = 0
    for item in items:
        m = re.match(rf"^{prefix}(\d+)$", str(item.get("id") or ""), re.IGNORECASE)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{prefix}{max_n + 1}"


def _refresh_phase(goal: dict[str, Any]) -> None:
    """active ↔ achieved 由验收清单自动推导；aligning 不自动跳阶段。"""
    if goal.get("phase") == PHASE_ALIGNING:
        goal["achieved_at"] = None
        return
    crits = goal.get("criteria") or []
    all_done = bool(crits) and all(c.get("status") == "done" for c in crits)
    if all_done:
        if goal.get("phase") != PHASE_ACHIEVED:
            goal["phase"] = PHASE_ACHIEVED
            goal["achieved_at"] = now_iso()
    else:
        if goal.get("phase") == PHASE_ACHIEVED:
            goal["phase"] = PHASE_ACTIVE
        goal["achieved_at"] = None


# ---------------------------------------------------------------------------
# 变更操作
# ---------------------------------------------------------------------------


def set_goal(
    state_dir: str | os.PathLike[str],
    direction: str,
    criteria: Iterable[str] | str,
    constraints: Iterable[str] | None = None,
    *,
    phase: str = PHASE_ACTIVE,
    source: dict[str, Any] | None = None,
    task_id: str = "",
) -> dict[str, Any]:
    """用户命令 / API 显式设置目标与验收清单（默认直接固化 active）。"""
    direction_clean = str(direction or "").strip()
    if not direction_clean or direction_clean.startswith("<") and direction_clean.endswith(">"):
        raise GoalError("缺少精确导向（direction 不能为空或占位符）")
    crit_items = _as_items(criteria)
    if not crit_items:
        raise GoalError("至少需要一条验收标准")
    cons_items = _as_items(constraints)
    old = _load_or_none(state_dir)
    if old is not None and phase != PHASE_ALIGNING:
        old_texts = [str(c.get("text") or "") for c in old.get("criteria") or []]
        if (
            old.get("phase") in (PHASE_ACTIVE, PHASE_ACHIEVED)
            and old.get("direction") == direction_clean
            and old_texts == crit_items
            and list(old.get("constraints") or []) == cons_items
        ):
            return old  # 幂等：内容未变不递增 revision
    now = now_iso()
    goal = {
        "schema_version": 1,
        "phase": PHASE_ALIGNING if phase == PHASE_ALIGNING else PHASE_ACTIVE,
        "direction": direction_clean,
        "constraints": cons_items,
        "criteria": [
            {"id": f"A{i}", "text": text, "status": "pending", "evidence": "", "updated_at": now}
            for i, text in enumerate(crit_items, start=1)
        ],
        "decisions": list(old.get("decisions") or []) if old else [],
        "source": dict(source or {}),
        "task_id": str(task_id or ((old or {}).get("task_id") or "") or ""),
        "created_at": ((old or {}).get("created_at") or "") or now,
        "updated_at": now,
        "revision": (int((old or {}).get("revision") or 0)) + 1,
        "last_review": None,
        "achieved_at": None,
    }
    _refresh_phase(goal)
    save_goal(state_dir, goal)
    return goal


def freeze_goal(
    state_dir: str | os.PathLike[str],
    *,
    direction: str | None = None,
    criteria: Iterable[str] | str | None = None,
    constraints: Iterable[str] | None = None,
    source: dict[str, Any] | None = None,
    task_id: str = "",
) -> dict[str, Any]:
    """把对齐草稿固化为 active：精确导向与验收标准必须非空。"""
    goal = _load_or_none(state_dir)
    if goal is None:
        goal = _empty_draft()
    if goal.get("phase") in (PHASE_ACTIVE, PHASE_ACHIEVED) and direction is None and criteria is None:
        return goal
    direction_clean = (
        str(direction).strip()
        if direction is not None
        else str(goal.get("direction") or "").strip()
    )
    if not direction_clean or (
        direction_clean.startswith("<") and direction_clean.endswith(">")
    ):
        raise GoalError("固化失败：缺少「导向：」（精确导向不能为空或占位符）")
    if criteria is not None:
        crit_items = _as_items(criteria)
    else:
        crit_items = [str(c.get("text") or "") for c in goal.get("criteria") or []]
        crit_items = [t for t in crit_items if t]
    if not crit_items:
        raise GoalError("固化失败：缺少「验收：」（至少一条可验证的验收标准）")
    if constraints is not None:
        cons_items = _as_items(constraints)
    else:
        cons_items = list(goal.get("constraints") or [])
    old_texts = [str(c.get("text") or "") for c in goal.get("criteria") or []]
    now = now_iso()
    if old_texts == crit_items and goal.get("criteria"):
        criteria_list = [dict(c) for c in goal["criteria"]]
    else:
        criteria_list = [
            {"id": f"A{i}", "text": text, "status": "pending", "evidence": "", "updated_at": now}
            for i, text in enumerate(crit_items, start=1)
        ]
    goal["direction"] = direction_clean
    goal["constraints"] = cons_items
    goal["criteria"] = criteria_list
    goal["phase"] = PHASE_ACTIVE
    goal["achieved_at"] = None
    goal["last_review"] = None
    if source:
        goal["source"] = dict(source)
    if task_id and not goal.get("task_id"):
        goal["task_id"] = str(task_id)
    _refresh_phase(goal)
    _stamp(goal)
    save_goal(state_dir, goal)
    return goal


def add_decisions(
    state_dir: str | os.PathLike[str],
    texts: Iterable[str],
    *,
    session_id: str = "",
    turn_index: int = 0,
    task_id: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """追加对齐结论（去重，带轮次溯源）；无 goal 时自动创建 aligning 草稿。

    固化后（active / achieved）拒绝：模型输出块不能改写已固化目标。
    """
    goal = _load_or_none(state_dir)
    created = False
    if goal is None:
        goal = _empty_draft()
        created = True
    if goal.get("phase") in (PHASE_ACTIVE, PHASE_ACHIEVED):
        raise GoalError("目标已固化，模型输出块不能追加对齐结论；变更需用户 /longrun-goal")
    existing = {_norm_key(d.get("text")) for d in goal.get("decisions") or []}
    added: list[str] = []
    now = now_iso()
    for raw in texts or []:
        text = _clean_bullet(raw)
        if not text or _is_placeholder(text):
            continue
        key = _norm_key(text)
        if key in existing:
            continue
        did = _next_id(goal["decisions"], "D")
        goal["decisions"].append(
            {
                "id": did,
                "text": text,
                "session_id": str(session_id or ""),
                "turn_index": _to_int(turn_index),
                "at": now,
            }
        )
        existing.add(key)
        added.append(did)
    if added or created:
        if task_id and not goal.get("task_id"):
            goal["task_id"] = str(task_id)
        _stamp(goal)
        save_goal(state_dir, goal)
    return goal, added


def add_criterion(state_dir: str | os.PathLike[str], text: str) -> dict[str, Any]:
    goal = _load_or_none(state_dir)
    if goal is None:
        raise GoalError("尚未设置目标；先用 /longrun-goal set 或【目标固化】固化导向")
    clean = _clean_item_text(text)
    if not clean or _is_placeholder(clean):
        raise GoalError("验收标准不能为空")
    existing = {_norm_key(c.get("text")) for c in goal.get("criteria") or []}
    if _norm_key(clean) in existing:
        raise GoalError(f"验收标准已存在：{clean}")
    now = now_iso()
    goal["criteria"].append(
        {
            "id": _next_id(goal.get("criteria") or [], "A"),
            "text": clean,
            "status": "pending",
            "evidence": "",
            "updated_at": now,
        }
    )
    _refresh_phase(goal)
    _stamp(goal)
    save_goal(state_dir, goal)
    return goal


def mark_criterion(
    state_dir: str | os.PathLike[str],
    criterion_id: str,
    status: str = "done",
    evidence: str = "",
) -> dict[str, Any]:
    """用户命令 / API 手动勾选或重置验收项；done 必须带证据。"""
    goal = _load_or_none(state_dir)
    if goal is None:
        raise GoalError("尚未设置目标")
    norm_status = (
        "done"
        if str(status or "").strip().lower() in ("done", "完成", "已满足")
        else "pending"
    )
    cid = str(criterion_id or "").strip().upper()
    target = next(
        (c for c in goal.get("criteria") or [] if str(c.get("id") or "").upper() == cid),
        None,
    )
    if target is None:
        ids = ", ".join(str(c.get("id")) for c in goal.get("criteria") or []) or "（无）"
        raise GoalError(f"未知验收项 {criterion_id}（现有：{ids}）")
    ev = str(evidence or "").strip()
    if norm_status == "done" and not ev:
        raise GoalError("标记 done 必须附带可复现证据（命令输出 / 文件 / 测试名）")
    target["status"] = norm_status
    target["evidence"] = ev if norm_status == "done" else ""
    target["updated_at"] = now_iso()
    _refresh_phase(goal)
    _stamp(goal)
    save_goal(state_dir, goal)
    return goal


def clear_goal(state_dir: str | os.PathLike[str]) -> bool:
    path = goal_path(state_dir)
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def apply_review(
    state_dir: str | os.PathLike[str],
    parsed: dict[str, dict[str, str]],
    *,
    turn_index: int = 0,
) -> dict[str, Any]:
    """把合格的【目标复核】回写到 goal.json（只改 status / evidence，不改文字）。"""
    goal = _load_or_none(state_dir)
    if goal is None:
        raise GoalError("尚未设置目标")
    if goal.get("phase") != PHASE_ACTIVE:
        raise GoalError(f"当前目标状态为 {goal.get('phase')}，不接受【目标复核】")
    now = now_iso()
    for crit in goal.get("criteria") or []:
        item = parsed.get(str(crit.get("id") or "").upper())
        if not item:
            continue
        status = "done" if item.get("status") == "done" else "pending"
        evidence = str(item.get("evidence") or "").strip() if status == "done" else ""
        if crit.get("status") != status or crit.get("evidence") != evidence:
            crit["status"] = status
            crit["evidence"] = evidence
            crit["updated_at"] = now
    crits = goal.get("criteria") or []
    done = sum(1 for c in crits if c.get("status") == "done")
    goal["last_review"] = {
        "turn_index": _to_int(turn_index),
        "at": now,
        "done": done,
        "pending": len(crits) - done,
    }
    _refresh_phase(goal)
    _stamp(goal)
    save_goal(state_dir, goal)
    return goal


# ---------------------------------------------------------------------------
# 命令与正文解析
# ---------------------------------------------------------------------------

USAGE = (
    "用法：\n"
    "/longrun-goal  → 查看目标 / 对齐结论 / 验收清单\n"
    "/longrun-goal set <分节正文>  → 直接固化（分节：导向：/ 约束：/ 验收：，每节多行）\n"
    "/longrun-goal freeze  → 把对齐草稿固化为 active\n"
    "/longrun-goal decision <结论>  → 手动追加一条对齐结论\n"
    "/longrun-goal add <验收标准>\n"
    "/longrun-goal done <A1> <证据>\n"
    "/longrun-goal reopen <A1>\n"
    "/longrun-goal clear"
)

_SECTION_KEYS = {
    "导向": "direction",
    "方向": "direction",
    "目标": "direction",
    "objective": "direction",
    "direction": "direction",
    "约束": "constraints",
    "非目标": "constraints",
    "constraint": "constraints",
    "constraints": "constraints",
    "验收": "criteria",
    "验收标准": "criteria",
    "criteria": "criteria",
    "acceptance": "criteria",
    "acceptance criteria": "criteria",
}

_HEADER_RE = re.compile(
    r"^\s*(?:[-*#>]+\s*)?"
    r"(导向|方向|目标|objective|direction|约束|非目标|constraints?|"
    r"验收标准|验收|acceptance(?:\s+criteria)?|criteria)"
    r"\s*[:：]\s*(.*)$",
    re.IGNORECASE,
)

_CONSTRAINT_PREFIX_RE = re.compile(
    r"^([!！]|(约束|非目标|constraint[s]?)\s*[:：])\s*", re.IGNORECASE
)


def _section_key(word: str) -> str | None:
    key = " ".join(str(word or "").split()).lower()
    return _SECTION_KEYS.get(key)


def _has_section_headers(body: str) -> bool:
    return any(_HEADER_RE.match(line.strip()) for line in body.splitlines() if line.strip())


def _parse_sectioned(body: str) -> dict[str, Any]:
    direction_lines: list[str] = []
    criteria: list[str] = []
    constraints: list[str] = []
    current: str | None = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _HEADER_RE.match(line)
        if m:
            key = _section_key(m.group(1))
            if key is None:
                continue
            current = key
            inline = m.group(2).strip()
            if inline:
                if key == "direction":
                    direction_lines.append(inline)
                elif key == "criteria":
                    criteria.append(inline)
                else:
                    constraints.append(inline)
            continue
        if current == "criteria":
            criteria.append(line)
        elif current == "constraints":
            constraints.append(line)
        else:
            # 「导向」正文，或首个分节标题之前的引导文字
            direction_lines.append(line)
    direction = "\n".join(
        x.strip() for x in direction_lines if x.strip() and not _is_placeholder(x)
    ).strip()
    crit = [
        t
        for t in (_clean_item_text(x) for x in criteria)
        if t and not _is_placeholder(t)
    ]
    cons = [
        t
        for t in (_clean_item_text(x) for x in constraints)
        if t and not _is_placeholder(t)
    ]
    return {"direction": direction, "criteria": crit, "constraints": cons}


def _parse_flat(body: str) -> dict[str, Any]:
    if "\n" in body:
        lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    else:
        lines = [ln.strip() for ln in body.split("|") if ln.strip()]
    direction = ""
    criteria: list[str] = []
    constraints: list[str] = []
    if lines:
        first = re.sub(
            r"^(导向|方向|目标|objective|direction)\s*[:：]\s*",
            "",
            lines[0],
            flags=re.IGNORECASE,
        ).strip()
        if not _is_placeholder(first):
            direction = first
    for line in lines[1:]:
        if _CONSTRAINT_PREFIX_RE.match(line):
            c = _clean_item_text(_CONSTRAINT_PREFIX_RE.sub("", line))
            if c and not _is_placeholder(c):
                constraints.append(c)
        else:
            c = _clean_item_text(line)
            if c and not _is_placeholder(c):
                criteria.append(c)
    return {"direction": direction, "criteria": criteria, "constraints": constraints}


def parse_goal_body(body: str) -> tuple[dict[str, Any] | None, str | None]:
    """解析「导向 / 约束 / 验收」正文：优先分节格式，回退行/竖线格式。"""
    body = (body or "").strip()
    if not body:
        return None, "缺少目标正文"
    if _has_section_headers(body):
        parsed = _parse_sectioned(body)
        hint = "分节格式：导向：（多行） / 约束：（每行一条） / 验收：（每行一条）"
    else:
        parsed = _parse_flat(body)
        hint = "格式：第一行是目标，之后每行一条验收标准（! 开头是约束），或用 | 分隔"
    if not parsed["direction"]:
        return None, f"缺少目标导向。{hint}"
    if not parsed["criteria"]:
        return None, f"缺少验收标准（至少一条可验证的标准）。{hint}"
    return parsed, None


def parse_command(rest: str) -> tuple[str, dict[str, Any]]:
    """解析 /longrun-goal 之后的参数文本。"""
    text = (rest or "").strip()
    if not text:
        return "show", {}
    m = re.match(r"^(\S+)(?:\s+([\s\S]*))?$", text)
    word = (m.group(1) if m else "").lower()
    body = (m.group(2) or "").strip() if m else ""
    if word in ("show", "status", "查看"):
        return "show", {}
    if word == "clear":
        return "clear", {}
    if word == "freeze":
        return "freeze", {}
    if word == "set":
        parsed, err = parse_goal_body(body)
        if err or parsed is None:
            return "error", {"message": f"{err}\n{USAGE}"}
        return "set", parsed
    if word == "decision":
        text_clean = _clean_bullet(body)
        if not text_clean or _is_placeholder(text_clean):
            return "error", {"message": f"decision 缺少结论正文\n{USAGE}"}
        return "decision", {"text": text_clean}
    if word == "add":
        text_clean = _clean_item_text(body)
        if not text_clean or _is_placeholder(text_clean):
            return "error", {"message": f"add 缺少验收标准正文\n{USAGE}"}
        return "add", {"text": text_clean}
    if word in ("done", "reopen", "pending"):
        cid, _, ev = body.partition(" ")
        cid = cid.strip().upper()
        ev = ev.strip()
        if not cid:
            return "error", {"message": f"{word} 缺少验收项编号（如 A1）\n{USAGE}"}
        if word == "done":
            if not ev:
                return "error", {
                    "message": "done 必须附带证据：/longrun-goal done A1 <可复现证据>"
                }
            return "done", {"id": cid, "evidence": ev}
        return "reopen", {"id": cid}
    return "error", {"message": f"未知子命令 {word}\n{USAGE}"}


# ---------------------------------------------------------------------------
# 模型回复块解析（对齐结论 / 目标固化 / 目标复核）
# ---------------------------------------------------------------------------


def _header_line_re(header: str) -> re.Pattern[str]:
    """块头必须独占一行（行首，允许 `>` 引用前缀；半角 [] 也接受）。

    行内提及块名不算块：模型在汇报/说明里引用 `【目标固化】` 之类很常见，
    旧实现按「任意位置出现」匹配，会把说明文字误解析成模型输出块。
    """
    inner = re.escape(header.strip("【】"))
    return re.compile(rf"^\s*(?:>\s*)?(?:【{inner}】|\[{inner}\])\s*[:：]?\s*(.*)$")


# 块体遇到下一个「块头行」即结束：全角【...】标题行，或三种已知半角块头
_NEXT_HEADER_LINE_RE = re.compile(
    r"^\s*(?:>\s*)?(?:【[^】]+】|\[(?:对齐结论|目标固化|目标复核)\])"
)


def _block_body(text: str, header: str) -> str | None:
    """取最后一个独占一行的块头之后、下一个块头行之前的正文；没有该块返回 None。"""
    lines = str(text or "").splitlines()
    pattern = _header_line_re(header)
    idx = -1
    tail = ""
    for i, line in enumerate(lines):
        m = pattern.match(line)
        if m:
            idx = i
            tail = (m.group(1) or "").strip()
    if idx < 0:
        return None
    out: list[str] = [tail] if tail else []
    for line in lines[idx + 1:]:
        if _NEXT_HEADER_LINE_RE.match(line):
            break
        # 允许块体整体写在 `>` 引用里：逐行剥掉引用前缀
        out.append(re.sub(r"^\s*>\s?", "", line))
    return "\n".join(out).strip()


def has_block(text: str, header: str) -> bool:
    pattern = _header_line_re(header)
    return any(pattern.match(line) for line in str(text or "").splitlines())


def parse_alignment_block(text: str) -> list[str] | None:
    """解析【对齐结论】块：返回对齐结论列表；没有该块返回 None。

    块的边界：空行（出现过条目后）或「已开始列表后遇到非列表行」即结束；
    有条目时只认列表行，避免把块后面的正文误当结论。
    """
    body = _block_body(str(text or ""), ALIGN_HEADER)
    if body is None:
        return None
    items: list[str] = []
    seen_item = False
    seen_bullet = False
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            if seen_item:
                break
            continue
        is_bullet = bool(re.match(r"^([-*•·]|\d+\s*[.、)）])\s+", line))
        if seen_bullet and not is_bullet:
            break
        cleaned = _clean_bullet(line)
        if cleaned and not _is_placeholder(cleaned):
            items.append(cleaned)
            seen_item = True
            if is_bullet:
                seen_bullet = True
    return items


def parse_freeze_block(text: str) -> tuple[bool, dict[str, Any] | None, str | None]:
    """解析【目标固化】块。返回 (是否出现该块, 解析结果, 错误信息)。

    固化块必须是分节格式（导向：/ 约束：/ 验收：），不接受扁平回退：
    模型输出块一旦能被「第一行 + 列表行」的散文命中，就会把普通总结误冻结成目标。
    """
    body = _block_body(str(text or ""), FREEZE_HEADER)
    if body is None:
        return False, None, None
    if not _has_section_headers(body):
        return True, None, "【目标固化】必须使用分节格式：导向：/ 约束：/ 验收："
    parsed = _parse_sectioned(body)
    if not parsed["direction"]:
        return True, None, "【目标固化】缺少「导向：」（精确导向不能为空或占位符）"
    if not parsed["criteria"]:
        return True, None, "【目标固化】缺少「验收：」（至少一条可验证的验收标准）"
    return True, parsed, None


_REVIEW_LINE_RE = re.compile(
    r"^\s*(?:[-*•]\s*)?(A\d+)\s*[:：]\s*"
    r"(done|pending|完成|未完成|已满足|未满足|进行中)"
    r"(?!\s*[|｜]\s*(?:done|pending|完成|未完成|已满足|未满足|进行中))"
    r"\s*(?:[|｜]\s*(.*))?$",
    re.IGNORECASE,
)


def parse_review_text(text: str) -> dict[str, dict[str, str]] | None:
    """解析【目标复核】块；没有该块返回 None，有块但没解析出条目返回 {}。"""
    body = _block_body(str(text or ""), REVIEW_HEADER)
    if body is None:
        return None
    result: dict[str, dict[str, str]] = {}
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _REVIEW_LINE_RE.match(line)
        if not m:
            continue
        cid = m.group(1).upper()
        raw_status = m.group(2).strip().lower()
        status = "done" if raw_status in ("done", "完成", "已满足") else "pending"
        tail = (m.group(3) or "").strip()
        tail = re.sub(
            r"^(证据/原因|证据|说明|原因|备注|依据|evidence)\s*[:：]\s*",
            "",
            tail,
            flags=re.IGNORECASE,
        ).strip()
        if _is_placeholder(tail):
            tail = ""
        result[cid] = {"status": status, "evidence": tail}
    return result


def validate_review(
    goal: dict[str, Any], parsed: dict[str, dict[str, str]]
) -> list[str]:
    """校验复核块：必须逐条覆盖所有验收项，done 必须带证据。"""
    issues: list[str] = []
    for crit in goal.get("criteria") or []:
        cid = str(crit.get("id") or "")
        item = parsed.get(cid)
        if item is None:
            issues.append(f"缺少 {cid}「{_clip(crit.get('text'), 30)}」的复核")
            continue
        if item.get("status") == "done" and not str(item.get("evidence") or "").strip():
            issues.append(f"{cid} 标为 done 但没有给出证据")
    return issues


# ---------------------------------------------------------------------------
# transcript 读取（Stop 时取本轮最终回复）
# ---------------------------------------------------------------------------


def last_assistant_text(transcript_path: str | os.PathLike[str] | None) -> str:
    """读 transcript 里最后一条含文本的 assistant 消息（跳过 sidechain）。"""
    if not transcript_path:
        return ""
    try:
        raw_text = Path(transcript_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for raw in reversed(raw_text.splitlines()):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain"):
            continue
        if obj.get("type") != "assistant":
            continue
        message = obj.get("message") or {}
        content = message.get("content")
        texts: list[str] = []
        if isinstance(content, str):
            if content.strip():
                texts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = str(block.get("text") or "")
                    if text.strip():
                        texts.append(text)
        if texts:
            return "\n".join(texts)
    return ""


# ---------------------------------------------------------------------------
# 渲染（上下文回灌 / Stop 拦截 / turn archive）
# ---------------------------------------------------------------------------


def render_brief(goal: dict[str, Any] | None) -> str:
    """把目标与清单渲染成注入上下文的 brief（按 phase 区分对齐/固化）。"""
    if not goal:
        return ""
    phase = goal.get("phase") or PHASE_ALIGNING
    crits = goal.get("criteria") or []
    cons = goal.get("constraints") or []
    decisions = goal.get("decisions") or []
    lines: list[str] = []
    if phase == PHASE_ALIGNING:
        lines.append("【LongRun 目标·对齐中（只读，未固化）】")
        if goal.get("direction"):
            lines.append("当前导向草稿：")
            lines.append(_clip(goal.get("direction"), MAX_DIRECTION_CHARS))
        lines.append(f"已确认对齐结论（{len(decisions)} 条，来自只读对齐轮次）：")
        if decisions:
            for d in decisions[-MAX_ITEMS:]:
                lines.append(f"- {d.get('id')} {_clip(d.get('text'), MAX_DECISION_CHARS)}")
        else:
            lines.append("- （暂无：把本轮用户确认的结论写进【对齐结论】块）")
        if cons:
            lines.append("约束草稿：")
            for c in cons[:MAX_ITEMS]:
                lines.append(f"- {_clip(c, MAX_CRITERION_CHARS)}")
        if crits:
            lines.append(f"验收草稿（{len(crits)} 条）：")
            for c in crits[:MAX_ITEMS]:
                lines.append(f"- {c.get('id')} {_clip(c.get('text'), MAX_CRITERION_CHARS)}")
        lines.append("对齐阶段不要求【目标复核】，不产生写权限。本轮回复末尾按块输出：")
        lines.append(ALIGN_HEADER)
        lines.append("- <本轮用户确认的结论，每行一条>")
        lines.append("用户确认完整精确导向后输出（固化后模型不得再改写）：")
        lines.append(FREEZE_HEADER)
        lines.append("导向：")
        lines.append("<精确导向：做什么、做成什么样、不做什么>")
        lines.append("约束：")
        lines.append("- <约束 / 非目标 / 禁区>")
        lines.append("验收：")
        lines.append("- <可验证的验收标准>")
    else:
        done = sum(1 for c in crits if c.get("status") == "done")
        lines.append(f"【LongRun 目标（已固化 · {done}/{len(crits)} 完成）】")
        lines.append(
            "精确导向（多轮只读对齐后固化；状态以 goal.json 为准，"
            "上下文被压缩后以本段为准，不得凭记忆改写）："
        )
        lines.append(_clip(goal.get("direction") or "（空）", MAX_DIRECTION_CHARS))
        if cons:
            lines.append("约束 / 非目标：")
            for c in cons[:MAX_ITEMS]:
                lines.append(f"- {_clip(c, MAX_CRITERION_CHARS)}")
        if decisions:
            lines.append(f"对齐结论（已确认，不得推翻；共 {len(decisions)} 条）：")
            for d in decisions[-MAX_ITEMS:]:
                lines.append(f"- {d.get('id')} {_clip(d.get('text'), MAX_DECISION_CHARS)}")
        lines.append("验收清单（逐条可验证；不得偷换、删除或弱化验收项）：")
        for c in crits[:MAX_ITEMS]:
            box = "x" if c.get("status") == "done" else " "
            line = f"- [{box}] {c.get('id')} {_clip(c.get('text'), MAX_CRITERION_CHARS)}"
            if c.get("status") == "done" and c.get("evidence"):
                line += f" —— 证据：{_clip(c.get('evidence'), MAX_EVIDENCE_CHARS)}"
            lines.append(line)
        if phase == PHASE_ACHIEVED:
            lines.append("状态：achieved（全部验收项已完成）。")
        else:
            lines.append(
                "本轮结束前必须在回复末尾输出【目标复核】块，逐条覆盖以上所有验收项；"
                "标 done 必须附可复现证据；缺块/缺条目/缺证据会被 Stop hook 拦截："
            )
            lines.append(REVIEW_HEADER)
            for c in crits[:MAX_ITEMS]:
                lines.append(f"{c.get('id')}: done|pending | 证据/原因：…")
    text = "\n".join(lines)
    if len(text) > MAX_BRIEF_CHARS:
        text = text[:MAX_BRIEF_CHARS] + "\n…（目标清单过长已截断，完整内容见 goal.json）"
    return text


def render_stop_block(
    goal: dict[str, Any] | None,
    *,
    issues: list[str] | None = None,
    kind: str = "review",
) -> str:
    """Stop hook 拦截原因（decision=block 的 reason）。"""
    lines: list[str] = []
    if kind == "freeze":
        lines.append("LongRun 目标门禁：Stop 被拦截——【目标固化】不合格，精确导向尚未固化。")
    elif kind == "rewrite":
        lines.append(
            "LongRun 目标门禁：Stop 被拦截——目标已固化，模型输出块不能改写"
            "精确导向 / 约束 / 验收清单。"
        )
    else:
        lines.append("LongRun 目标门禁：Stop 被拦截——本轮回复末尾缺少合格的【目标复核】。")
    if issues:
        lines.append("问题：")
        lines.extend(f"- {issue}" for issue in issues)
    lines.append("")
    brief = render_brief(goal) if goal else ""
    if brief:
        lines.append(brief)
    lines.append("")
    if kind == "review":
        lines.append(
            "请直接在回复末尾按【目标复核】格式逐条写出所有验收项的现状与可复现证据"
            "（done 必须带证据）；不得改验收清单。"
        )
    elif kind == "freeze":
        lines.append(
            "请按分节格式重新输出【目标固化】：导向：（多行精确导向）/ 约束：（每行一条）"
            "/ 验收：（每行一条可验证标准）。"
        )
    elif kind == "rewrite":
        lines.append(
            "如用户确实要变更导向或验收清单，请让用户用 /longrun-goal set|add|reopen|clear "
            "明确修改；本轮按当前清单输出【目标复核】。"
        )
    return "\n".join(lines)


def render_archive_lines(goal: dict[str, Any] | None) -> list[str]:
    """turn archive 里的「目标与验收清单」段（前导空行 + 标题）。"""
    if not goal:
        return []
    crits = goal.get("criteria") or []
    cons = goal.get("constraints") or []
    decisions = goal.get("decisions") or []
    lines = ["", "## 目标与验收清单"]
    lines.append(f"- 阶段：{goal.get('phase') or PHASE_ALIGNING}")
    direction = str(goal.get("direction") or "").strip()
    if direction:
        lines.append("- 精确导向：")
        for ln in direction.splitlines():
            if ln.strip():
                lines.append(f"  {ln.strip()}")
    if cons:
        lines.append("- 约束：" + "；".join(_clip(c, 120) for c in cons[:MAX_ITEMS]))
    if decisions:
        lines.append("- 对齐结论：")
        for d in decisions[-MAX_ITEMS:]:
            lines.append(f"  - {d.get('id')} {_clip(d.get('text'), 200)}")
    if crits:
        done = sum(1 for c in crits if c.get("status") == "done")
        lines.append(f"- 验收进度：{done}/{len(crits)} 完成")
        for c in crits[:MAX_ITEMS]:
            box = "x" if c.get("status") == "done" else " "
            line = f"  - [{box}] {c.get('id')} {_clip(c.get('text'), 120)}"
            if c.get("status") == "done" and c.get("evidence"):
                line += f"（证据：{_clip(c.get('evidence'), 160)}）"
            lines.append(line)
    return lines
