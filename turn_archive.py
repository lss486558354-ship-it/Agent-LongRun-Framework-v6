"""轮次自动归档（turn archive）—— LongRun 的可选记忆组件。

与 `checkpoint()` 的分工：

- `checkpoint()` 是 Agent 主动提交的断点，走 state CAS → journal → archive 协议；
- `turn archive` 是宿主 hook 在**每轮对话结束时**自动触发的 best-effort 归档，
  不进入 state.json 的 CAS 协议，只写 `type=turn` 的「可交接审计记忆」。

归档内容（给下一位接手者/下一轮 LLM 读的交接记录）：

- 本轮用户请求（transcript 的 user 消息）
- Agent 可见回复（assistant 的 text 块；不存 thinking / tool_result 原文）
- 本轮工具调用（写文件路径、Bash 命令前 160 字）
- 本轮文件改动与授权（来自 `audit.jsonl` 的 write / yes / deny 记录）
- 当前任务状态摘要（state.json 的 task_id / status / next_step）

幂等：keywords 里带 `turnkey:<会话哈希>:<轮次>`，重复归档先搜后写。

pending 协议（跨轮补档）：Stop 前先把 pending 记进 session JSON，归档失败
只标记 pending/failed 不阻塞用户；下一轮 `do_begin_turn` 先补档再推进轮次。
重试上限 `MAX_RETRY`，超过后保留失败原因不再无休止重试。
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import goal as goal_mod
from state_machine import now_iso

TURN_TYPE = "turn"
MAX_RETRY = 2
MAX_PROMPT_CHARS = 1200
MAX_TEXT_CHARS = 1200
MAX_ITEMS = 12


# ---------------------------------------------------------------------------
# transcript 抽取
# ---------------------------------------------------------------------------


def transcript_line_count(transcript_path: str | os.PathLike[str] | None) -> int:
    """返回 transcript 当前行数（作为下一轮的起始偏移）。读取失败返回 0。"""
    if not transcript_path:
        return 0
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _extract_user_text(obj: dict[str, Any]) -> str:
    """从一条 transcript 记录里取用户文本（只认 user 的非 tool_result 消息）。"""
    if obj.get("type") != "user":
        return ""
    message = obj.get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = str(block.get("text") or "").strip()
                if text:
                    return text
    return ""


def find_turn_start_line(
    transcript_path: str | os.PathLike[str] | None,
    prompt: str = "",
) -> int:
    """定位本轮用户消息在 transcript 中的行号（找不到则回退到行数）。

    Claude Code 的 `UserPromptSubmit` hook 触发时，本轮用户消息**已经写入**
    transcript。冻结的起始偏移若取「当前行数」会把本轮内容全部切掉。
    正确做法是从 transcript 末尾向前找匹配 `prompt` 的用户消息行；
    匹配不到（prompt 为空/被改写）时退回当前行数（只归档后续新增内容）。
    """
    if not transcript_path:
        return 0
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return 0
    needle = _short(prompt, MAX_PROMPT_CHARS)
    if needle:
        for idx in range(len(lines) - 1, -1, -1):
            try:
                obj = json.loads(lines[idx])
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            text = _extract_user_text(obj)
            if text and _short(text, MAX_PROMPT_CHARS) == needle:
                return idx
    return len(lines)


def _short(text: Any, limit: int) -> str:
    s = str(text or "").strip()
    s = " ".join(s.split())
    if len(s) > limit:
        return s[:limit] + "…"
    return s


def _tool_brief(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return _short(tool_input, 120)
    if name in ("Write", "Edit", "MultiEdit"):
        return str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if name == "NotebookEdit":
        return str(tool_input.get("notebook_path") or tool_input.get("file_path") or "")
    if name == "Bash":
        return _short(tool_input.get("command"), 160)
    for key in ("file_path", "path", "pattern"):
        if tool_input.get(key):
            return _short(tool_input.get(key), 120)
    return _short(json.dumps(tool_input, ensure_ascii=False), 120)


def read_turn_slice(
    transcript_path: str | os.PathLike[str] | None,
    start_line: int = 0,
) -> dict[str, Any]:
    """读取 transcript 从 start_line 到当前末尾的本轮消息切片。"""
    slice_data: dict[str, Any] = {
        "user_prompts": [],
        "assistant_texts": [],
        "tool_calls": [],
        "end_line": max(0, int(start_line or 0)),
    }
    if not transcript_path:
        return slice_data
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return slice_data

    end = len(lines)
    start = max(0, int(start_line or 0))
    for raw in lines[start:end]:
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("isSidechain"):
            continue
        kind = obj.get("type")
        if kind not in ("user", "assistant"):
            continue
        message = obj.get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            if kind == "user" and content.strip():
                slice_data["user_prompts"].append(_short(content, MAX_PROMPT_CHARS))
            elif kind == "assistant" and content.strip():
                slice_data["assistant_texts"].append(_short(content, MAX_TEXT_CHARS))
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = _short(block.get("text"), MAX_TEXT_CHARS)
                if not text:
                    continue
                if kind == "user" and block.get("text"):
                    slice_data["user_prompts"].append(text)
                elif kind == "assistant":
                    slice_data["assistant_texts"].append(text)
            elif block_type == "tool_use":
                name = str(block.get("name") or "")
                slice_data["tool_calls"].append(
                    {"name": name, "target": _tool_brief(name, block.get("input"))}
                )
    slice_data["end_line"] = end
    return slice_data


# ---------------------------------------------------------------------------
# 审计记录（audit.jsonl）
# ---------------------------------------------------------------------------


def read_audit_entries(
    audit_path: str | os.PathLike[str] | None,
    *,
    session_id: str,
    turn_index: int,
) -> list[dict[str, Any]]:
    """取本轮该会话的审计记录（write / deny / yes / flash）。"""
    if not audit_path:
        return []
    path = Path(audit_path)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for line in lines[-800:]:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("session_id") != session_id:
            continue
        try:
            turn = int(entry.get("turn_id"))
        except (TypeError, ValueError):
            continue
        if turn != int(turn_index):
            continue
        if entry.get("action") in ("write", "deny", "yes", "flash"):
            out.append(entry)
    return out


# ---------------------------------------------------------------------------
# 归档内容构造
# ---------------------------------------------------------------------------


def turn_key(session_id: str, turn_index: int) -> str:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
    return f"turnkey:{digest}:{turn_index}"


def _keywords(text: str) -> str:
    try:
        from workflow_manager import extract_keywords

        return ",".join(extract_keywords(text))
    except Exception:  # noqa: BLE001 - 关键词抽取失败不影响归档
        return ""


def build_payload(
    *,
    root: Path,
    session_id: str,
    turn_index: int,
    slice_data: dict[str, Any],
    audit_entries: list[dict[str, Any]],
    task_state: Any = None,
    note: str = "",
    archived_at: str | None = None,
    goal: dict[str, Any] | None = None,
) -> dict[str, str] | None:
    """把一轮切片 + 审计压成可交接审计记忆；无可归档内容返回 None。

    `goal` 非空时额外写入「目标与验收清单」段（精确导向 / 对齐结论 / 验收状态），
    让交接记忆不止是流水，还带目标与逐条验收现状。
    """
    user_prompts = list(slice_data.get("user_prompts") or [])
    assistant_texts = list(slice_data.get("assistant_texts") or [])
    tool_calls = list(slice_data.get("tool_calls") or [])
    writes = [e for e in audit_entries if e.get("action") == "write"]
    denies = [e for e in audit_entries if e.get("action") == "deny"]
    grants = [e for e in audit_entries if e.get("action") == "yes"]

    if not user_prompts and not assistant_texts and not tool_calls and not writes:
        return None

    key = turn_key(session_id, turn_index)
    first_prompt = user_prompts[0] if user_prompts else ""
    if first_prompt:
        title = f"轮次 {turn_index}：{_short(first_prompt, 50)}"
    elif assistant_texts:
        title = f"轮次 {turn_index}：{_short(assistant_texts[0], 50)}"
    else:
        title = f"轮次 {turn_index}：{len(tool_calls)} 次工具调用"

    lines: list[str] = []
    lines.append(f"# 轮次 {turn_index} 交接记录")
    lines.append("")
    lines.append(f"- 项目：{root}")
    lines.append(f"- 会话：{session_id}")
    lines.append(f"- 轮次：{turn_index}")
    lines.append(f"- 归档时间：{archived_at or now_iso()}")
    if task_state is not None:
        try:
            lines.append(
                f"- 任务：{task_state.task_id} / {task_state.status.value}"
                f" / phase={task_state.phase}"
            )
            if getattr(task_state, "next_step", ""):
                lines.append(f"- 下一步：{task_state.next_step}")
        except Exception:  # noqa: BLE001
            pass

    if goal:
        lines.extend(goal_mod.render_archive_lines(goal))

    lines.append("")
    lines.append("## 用户请求")
    if user_prompts:
        for text in user_prompts[:MAX_ITEMS]:
            lines.append(f"- {text}")
    else:
        lines.append("- （本轮 transcript 未记录到用户消息）")

    lines.append("")
    lines.append("## Agent 可见回复")
    if assistant_texts:
        for text in assistant_texts[:MAX_ITEMS]:
            lines.append(f"- {text}")
    else:
        lines.append("- （无文本回复）")

    lines.append("")
    lines.append("## 工具调用")
    if tool_calls:
        for call in tool_calls[:MAX_ITEMS]:
            target = call.get("target") or ""
            lines.append(f"- {call.get('name')}: {target}".rstrip(": "))
        if len(tool_calls) > MAX_ITEMS:
            lines.append(f"- …另有 {len(tool_calls) - MAX_ITEMS} 次")
    else:
        lines.append("- （无）")

    lines.append("")
    lines.append("## 本轮文件改动（审计）")
    if writes:
        for entry in writes[:MAX_ITEMS]:
            paths = ", ".join(str(p) for p in (entry.get("paths") or []))
            tool = entry.get("tool") or ""
            op = entry.get("op") or ""
            after = str(entry.get("after_hash") or "")[:8]
            suffix = f" hash={after}" if after else ""
            lines.append(f"- {paths} ({op or tool}){suffix}")
    else:
        lines.append("- （无授权内写入）")

    if denies:
        lines.append("")
        lines.append("## 被拒绝的操作")
        for entry in denies[:MAX_ITEMS]:
            paths = ", ".join(str(p) for p in (entry.get("paths") or []))
            reason = _short(entry.get("reason"), 120)
            lines.append(f"- {entry.get('tool')} {paths}：{reason}")

    if grants:
        lines.append("")
        lines.append("## 本轮授权")
        for entry in grants[:MAX_ITEMS]:
            paths = ", ".join(str(p) for p in (entry.get("allowed_paths") or []))
            ops = ", ".join(str(o) for o in (entry.get("allowed_ops") or []))
            lines.append(
                f"- {entry.get('tool') or ''} {paths} ({ops})："
                f"{_short(entry.get('reason'), 100)}".strip()
            )

    if note:
        lines.append("")
        lines.append("## 备注")
        lines.append(f"- {_short(note, 600)}")

    content = "\n".join(lines) + "\n"
    keyword_text = ",".join(
        p
        for p in (
            _keywords(" ".join(user_prompts[:3] + [c.get("target", "") for c in tool_calls[:5]])),
            "longrun,turn,轮次交接",
            key,
        )
        if p
    )
    return {"title": title, "content": content, "keywords": keyword_text, "key": key}


# ---------------------------------------------------------------------------
# 归档写入（幂等）
# ---------------------------------------------------------------------------


def archive(
    memory: Any,
    *,
    root: Path,
    session_id: str,
    turn_index: int,
    transcript_path: str | os.PathLike[str] | None = None,
    start_line: int = 0,
    audit_path: str | os.PathLike[str] | None = None,
    task_state: Any = None,
    note: str = "",
    prompt: str = "",
    goal: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """归档一轮；同一 turnkey 已存在时直接复用。无可归档内容返回 None。"""
    key = turn_key(session_id, turn_index)
    try:
        rows = memory.search(key, limit=20)
    except Exception:  # noqa: BLE001 - 搜索失败当作未命中，继续尝试写入
        rows = []
    for row in rows or []:
        if row.get("type") == TURN_TYPE and key in str(row.get("keywords") or ""):
            return row

    effective_start = int(start_line or 0)
    if str(prompt or "").strip() and transcript_path:
        # transcript 可能已包含本轮用户消息：按 prompt 反查真正的本轮起点。
        # find_turn_start_line 找不到时返回行数（等于末尾），此时保留原 start_line。
        try:
            with open(transcript_path, encoding="utf-8", errors="replace") as fh:
                line_total = sum(1 for _ in fh)
        except OSError:
            line_total = 0
        located = find_turn_start_line(transcript_path, prompt)
        if located < line_total:
            effective_start = located
    slice_data = read_turn_slice(transcript_path, effective_start)
    if not slice_data.get("user_prompts") and str(prompt or "").strip():
        # transcript 尚未写入本轮用户消息时，退回 UserPromptSubmit payload 的 prompt
        slice_data["user_prompts"] = [_short(prompt, MAX_PROMPT_CHARS)]
    audit_entries = read_audit_entries(
        audit_path, session_id=session_id, turn_index=turn_index
    )
    payload = build_payload(
        root=root,
        session_id=session_id,
        turn_index=turn_index,
        slice_data=slice_data,
        audit_entries=audit_entries,
        task_state=task_state,
        note=note,
        goal=goal,
    )
    if payload is None:
        return None

    relates_to = ""
    if task_state is not None and getattr(task_state, "checkpoint_id", None):
        relates_to = f"{task_state.checkpoint_id}:related_to"
    record = memory.save(
        type=TURN_TYPE,
        title=payload["title"],
        content=payload["content"],
        keywords=payload["keywords"],
        relates_to=relates_to,
    )
    return record


# ---------------------------------------------------------------------------
# session 里的 pending 标记与跨轮补档
# ---------------------------------------------------------------------------


def pending_status(session: dict[str, Any] | None) -> str | None:
    pending = (session or {}).get("turn_archive")
    if isinstance(pending, dict):
        return str(pending.get("status") or "")
    return None


def make_pending(
    *,
    turn_index: int,
    transcript_path: str | None,
    start_line: int,
    retry_count: int = 0,
    prompt: str = "",
) -> dict[str, Any]:
    return {
        "status": "pending",
        "turn_index": int(turn_index),
        "transcript_path": transcript_path or "",
        "start_line": int(start_line or 0),
        "prompt": str(prompt or "")[:MAX_PROMPT_CHARS],
        "requested_at": now_iso(),
        "archived_at": None,
        "memory_id": None,
        "retry_count": int(retry_count),
        "last_error": None,
    }


def flush_pending(
    root: Path,
    store: Any,
    ident: Any,
    memory: Any,
    *,
    audit_path: str | os.PathLike[str] | None = None,
    task_state: Any = None,
    goal: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """补档 session 里尚未完成的轮次归档（best-effort）。

    同一调用内最多重试到 `MAX_RETRY` 上限；超过后保留失败原因并放弃。
    返回归档记录；无待归档、已成功或超过重试上限返回 None。
    """
    with store.locked(ident.session_key):
        sess = store.load_session(ident)
        pending = sess.get("turn_archive")
        if not isinstance(pending, dict):
            return None
        status = str(pending.get("status") or "")
        if status == "done":
            return None
        retries = int(pending.get("retry_count") or 0)
        if retries >= MAX_RETRY:
            return None
        turn_index = int(pending.get("turn_index") or 0)
        transcript_path = pending.get("transcript_path") or None
        start_line = int(pending.get("start_line") or 0)
        prompt = str(pending.get("prompt") or "")

    last_error = ""
    while retries < MAX_RETRY:
        try:
            record = archive(
                memory,
                root=root,
                session_id=ident.session_id,
                turn_index=turn_index,
                transcript_path=transcript_path,
                start_line=start_line,
                audit_path=audit_path,
                task_state=task_state,
                prompt=prompt,
                goal=goal,
            )
        except Exception as exc:  # noqa: BLE001 - 归档失败绝不阻断主流程
            last_error = f"{type(exc).__name__}: {exc}"[:300]
            retries += 1
            with store.locked(ident.session_key):
                sess = store.load_session(ident)
                pending = sess.get("turn_archive")
                if isinstance(pending, dict) and pending.get("turn_index") == turn_index:
                    pending["status"] = "failed"
                    pending["retry_count"] = retries
                    pending["last_error"] = last_error
                    sess["turn_archive"] = pending
                    store.save_session(sess)
            continue

        with store.locked(ident.session_key):
            sess = store.load_session(ident)
            pending = sess.get("turn_archive")
            if isinstance(pending, dict) and pending.get("turn_index") == turn_index:
                pending["status"] = "done"
                pending["retry_count"] = retries
                pending["archived_at"] = now_iso()
                pending["memory_id"] = (
                    str(record.get("id")) if isinstance(record, dict) else None
                )
                pending["last_error"] = None
                sess["turn_archive"] = pending
                store.save_session(sess)
        return record if isinstance(record, dict) else None
    return None


def now_turn_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")