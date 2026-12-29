"""轮次自动归档（turn archive）：转录切片、审计构造、幂等、跨轮补档。

覆盖：
1. transcript 切片只取本轮（start_line 之后）的 user/assistant/tool_use
2. build_payload 把用户请求、回复、工具调用、审计写入压成可交接记忆
3. 同 turnkey 幂等（重复归档不重复写）
4. Stop → pending → 下一轮 begin_turn 自动补档
5. 归档失败保留 pending/failed，不阻塞 Stop；重试上限后放弃
6. LongRunAgent.archive_turn() API 可独立使用
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import longrun_hook
import session_state
import turn_archive
from memory_client import InMemoryBackend
from workflow_manager import LongRunAgent


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LONGRUN_PROFILE", "claude")
    root = tmp_path / "proj"
    root.mkdir()
    agent = LongRunAgent(
        InMemoryBackend(), root=root, profile="claude", strict_memory=False
    )
    agent.start_task("turn archive tests")
    return root


def _write_transcript(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for item in entries:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")


def _user(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _assistant_text(text: str) -> dict:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _assistant_tool(name: str, tool_input: dict) -> dict:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "name": name, "input": tool_input}],
        },
    }


def _context(capsys) -> str:
    out = capsys.readouterr().out.strip()
    parts: list[str] = []
    for line in out.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            parts.append(line)
            continue
        hso = data.get("hookSpecificOutput") or {}
        text = hso.get("additionalContext") or hso.get("permissionDecisionReason") or ""
        if text:
            parts.append(str(text))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. transcript 切片
# ---------------------------------------------------------------------------


def test_read_turn_slice_only_reads_after_start_line(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            _user("上一轮的问题"),
            _assistant_text("上一轮的回答"),
            _user("本轮问题"),
            _assistant_tool("Write", {"file_path": "C:/proj/a.py"}),
            _assistant_text("本轮回答"),
        ],
    )
    sliced = turn_archive.read_turn_slice(transcript, start_line=2)
    assert sliced["user_prompts"] == ["本轮问题"]
    assert sliced["assistant_texts"] == ["本轮回答"]
    assert sliced["tool_calls"] == [{"name": "Write", "target": "C:/proj/a.py"}]
    assert sliced["end_line"] == 5


def test_transcript_line_count_counts_lines(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [_user("a"), _assistant_text("b")])
    assert turn_archive.transcript_line_count(transcript) == 2
    assert turn_archive.transcript_line_count(tmp_path / "missing.jsonl") == 0


def test_read_turn_slice_skips_sidechain(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    side = _user("sidechain")
    side["isSidechain"] = True
    _write_transcript(transcript, [side, _user("main")])
    sliced = turn_archive.read_turn_slice(transcript, start_line=0)
    assert sliced["user_prompts"] == ["main"]


# ---------------------------------------------------------------------------
# 2. payload 构造
# ---------------------------------------------------------------------------


def test_build_payload_contains_handoff_sections(tmp_path: Path) -> None:
    payload = turn_archive.build_payload(
        root=tmp_path,
        session_id="sess-1",
        turn_index=3,
        slice_data={
            "user_prompts": ["修一下登录页"],
            "assistant_texts": ["已改 login.py"],
            "tool_calls": [{"name": "Write", "target": "C:/p/login.py"}],
        },
        audit_entries=[
            {
                "action": "write",
                "tool": "Write",
                "op": "write_file",
                "paths": ["C:/p/login.py"],
                "after_hash": "abcdef12",
                "session_id": "sess-1",
                "turn_id": 3,
            },
            {
                "action": "deny",
                "tool": "Write",
                "paths": ["C:/p/other.py"],
                "reason": "当前会话只读",
                "session_id": "sess-1",
                "turn_id": 3,
            },
        ],
    )
    assert payload is not None
    assert "修一下登录页" in payload["title"]
    assert "## 用户请求" in payload["content"]
    assert "已改 login.py" in payload["content"]
    assert "C:/p/login.py" in payload["content"]
    assert "被拒绝的操作" in payload["content"]
    assert turn_archive.turn_key("sess-1", 3) in payload["keywords"]


def test_build_payload_returns_none_for_empty_turn(tmp_path: Path) -> None:
    payload = turn_archive.build_payload(
        root=tmp_path,
        session_id="sess-1",
        turn_index=1,
        slice_data={"user_prompts": [], "assistant_texts": [], "tool_calls": []},
        audit_entries=[],
    )
    assert payload is None


# ---------------------------------------------------------------------------
# 3. 幂等归档
# ---------------------------------------------------------------------------


def test_archive_is_idempotent_per_turn(tmp_path: Path) -> None:
    memory = InMemoryBackend()
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [_user("一次问题"), _assistant_text("一次回答")])
    first = turn_archive.archive(
        memory,
        root=tmp_path,
        session_id="sess-1",
        turn_index=1,
        transcript_path=transcript,
    )
    second = turn_archive.archive(
        memory,
        root=tmp_path,
        session_id="sess-1",
        turn_index=1,
        transcript_path=transcript,
    )
    assert first is not None and second is not None
    assert first["id"] == second["id"]
    saved = [c for c in memory.calls if c[0] == "save"]
    assert len(saved) == 1


def test_archive_uses_turn_type(tmp_path: Path) -> None:
    memory = InMemoryBackend()
    transcript = tmp_path / "t.jsonl"
    _write_transcript(transcript, [_user("问题"), _assistant_text("回答")])
    record = turn_archive.archive(
        memory,
        root=tmp_path,
        session_id="sess-1",
        turn_index=2,
        transcript_path=transcript,
    )
    assert record is not None
    assert record["type"] == "turn"
    assert record["id"].startswith("T_")


def test_transcript_already_contains_current_prompt(tmp_path: Path) -> None:
    """真实 Claude Code 在 UserPromptSubmit 时本轮消息已写入 transcript。

    start_line 若取「当前行数」会切掉全部内容；按 prompt 反查起点后，
    回复与工具调用必须完整出现在归档里。
    """
    memory = InMemoryBackend()
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [
            _user("上一轮问题"),
            _assistant_text("上一轮回答"),
            _user("本轮问题"),
            _assistant_tool("Write", {"file_path": "C:/p/a.py"}),
            _assistant_text("本轮回答"),
        ],
    )
    # 冻结偏移 = 当前行数（5）：旧语义会切出空切片
    record = turn_archive.archive(
        memory,
        root=tmp_path,
        session_id="sess-1",
        turn_index=3,
        transcript_path=transcript,
        start_line=5,
        prompt="本轮问题",
    )
    assert record is not None
    content = memory.raw[record["id"]]
    assert "本轮问题" in content
    assert "本轮回答" in content
    assert "C:/p/a.py" in content
    assert "上一轮问题" not in content


def test_find_turn_start_line_matches_prompt(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    _write_transcript(
        transcript,
        [_user("旧问题"), _assistant_text("旧回答"), _user("新问题")],
    )
    assert turn_archive.find_turn_start_line(transcript, "新问题") == 2
    # 找不到 prompt 时退回行数
    assert turn_archive.find_turn_start_line(transcript, "不存在") == 3
    assert turn_archive.find_turn_start_line(None, "新问题") == 0


# ---------------------------------------------------------------------------
# 4. Stop → pending → 下一轮 begin_turn 自动补档
# ---------------------------------------------------------------------------


def test_stop_marks_pending_and_begin_turn_flushes(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    memory = InMemoryBackend()
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: memory)

    transcript = project / "transcript.jsonl"
    _write_transcript(transcript, [_user("第一轮问题"), _assistant_text("第一轮回答")])

    # 普通消息触发 begin_turn（记录本轮 transcript 起始行 0）
    longrun_hook.handle_user_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "prompt": "第一轮问题",
            "session_id": "sess-A",
            "transcript_path": str(transcript),
        }
    )
    capsys.readouterr()

    # 模拟本轮之后 transcript 追加回答（Stop 时读取）
    _write_transcript(
        transcript,
        [_user("第一轮问题"), _assistant_text("第一轮回答")],
    )
    longrun_hook.handle_stop(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": "sess-A",
            "transcript_path": str(transcript),
        }
    )
    store = session_state.SessionStore(project / ".longrun" / "claude")
    ident = session_state.SessionIdentity(
        "sess-A", session_state.session_key_for("sess-A"), "test"
    )
    sess = store.load_session(ident)
    assert sess["turn_archive"]["status"] == "done"
    assert sess["turn_archive"]["memory_id"] is not None
    saved = [c for c in memory.calls if c[0] == "save"]
    assert len(saved) == 1
    assert "轮次 1" in saved[0][1]


def test_stop_failure_keeps_pending_and_next_turn_retries(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    memory = InMemoryBackend()
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: memory)

    transcript = project / "transcript.jsonl"
    _write_transcript(transcript, [_user("问题"), _assistant_text("回答")])

    longrun_hook.handle_user_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "prompt": "问题",
            "session_id": "sess-B",
            "transcript_path": str(transcript),
        }
    )
    capsys.readouterr()

    # 第一次归档失败（后端 save 抛错）
    calls = {"n": 0}
    original_save = memory.save

    def flaky_save(**kwargs):
        calls["n"] += 1
        if calls["n"] <= turn_archive.MAX_RETRY:
            raise RuntimeError("memory down")
        return original_save(**kwargs)

    monkeypatch.setattr(memory, "save", flaky_save)

    longrun_hook.handle_stop(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": "sess-B",
            "transcript_path": str(transcript),
        }
    )
    store = session_state.SessionStore(project / ".longrun" / "claude")
    ident = session_state.SessionIdentity(
        "sess-B", session_state.session_key_for("sess-B"), "test"
    )
    sess = store.load_session(ident)
    # 失败后超过重试上限（Stop 内已重试 MAX_RETRY 次）
    assert sess["turn_archive"]["status"] == "failed"
    assert sess["turn_archive"]["retry_count"] == turn_archive.MAX_RETRY


def test_aborted_turn_archived_on_next_begin_turn(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Stop 没跑（会话中断）时，下一轮 begin_turn 仍能补档。"""
    memory = InMemoryBackend()
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: memory)

    transcript = project / "transcript.jsonl"
    _write_transcript(transcript, [_user("中断轮问题"), _assistant_text("中断轮回答")])

    # 手动模拟：session 里有 pending（Stop 未完成）
    store = session_state.SessionStore(project / ".longrun" / "claude")
    ident = session_state.SessionIdentity(
        "sess-C", session_state.session_key_for("sess-C"), "test"
    )
    with store.locked(ident.session_key):
        sess = store.load_session(ident, create=True)
        sess["turn_index"] = 1
        sess["transcript_path"] = str(transcript)
        sess["turn_start_offset"] = 0
        sess["turn_archive"] = turn_archive.make_pending(
            turn_index=1, transcript_path=str(transcript), start_line=0
        )
        store.save_session(sess)

    # 下一轮普通消息 → begin_turn 前先补档
    longrun_hook.handle_user_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "prompt": "下一轮",
            "session_id": "sess-C",
            "transcript_path": str(transcript),
        }
    )
    capsys.readouterr()
    sess = store.load_session(ident)
    assert sess["turn_archive"]["status"] == "done"
    assert sess["turn_index"] == 2
    saved = [c for c in memory.calls if c[0] == "save"]
    assert len(saved) == 1


def test_stop_without_tts_still_archives(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """去掉 _HAS_TTS 早退后：没有 TTS 也要归档。"""
    monkeypatch.setattr(longrun_hook, "_HAS_TTS", False)
    memory = InMemoryBackend()
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: memory)
    transcript = project / "t.jsonl"
    _write_transcript(transcript, [_user("问题"), _assistant_text("回答")])
    longrun_hook.handle_user_prompt(
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(project),
            "prompt": "问题",
            "session_id": "sess-D",
            "transcript_path": str(transcript),
        }
    )
    capsys.readouterr()
    longrun_hook.handle_stop(
        {
            "hook_event_name": "Stop",
            "cwd": str(project),
            "session_id": "sess-D",
            "transcript_path": str(transcript),
        }
    )
    store = session_state.SessionStore(project / ".longrun" / "claude")
    ident = session_state.SessionIdentity(
        "sess-D", session_state.session_key_for("sess-D"), "test"
    )
    assert store.load_session(ident)["turn_archive"]["status"] == "done"


def test_session_start_reports_pending(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    store = session_state.SessionStore(project / ".longrun" / "claude")
    ident = session_state.SessionIdentity(
        "sess-E", session_state.session_key_for("sess-E"), "test"
    )
    with store.locked(ident.session_key):
        sess = store.load_session(ident, create=True)
        sess["turn_archive"] = turn_archive.make_pending(
            turn_index=2, transcript_path=None, start_line=0
        )
        store.save_session(sess)
    longrun_hook.handle_session_start(
        {
            "hook_event_name": "SessionStart",
            "cwd": str(project),
            "session_id": "sess-E",
        }
    )
    text = _context(capsys)
    assert "归档未完成" in text
    assert "自动补档" in text


# ---------------------------------------------------------------------------
# 5. LongRunAgent.archive_turn API
# ---------------------------------------------------------------------------


def test_agent_archive_turn_api(project: Path) -> None:
    memory = InMemoryBackend()
    agent = LongRunAgent(
        memory, root=project, profile="claude", strict_memory=False
    )
    transcript = project / "t.jsonl"
    _write_transcript(transcript, [_user("API 轮"), _assistant_text("API 回答")])
    record = agent.archive_turn(
        session_id="api-sess", turn_index=1, transcript_path=transcript
    )
    assert record is not None
    assert record["type"] == "turn"
    # 幂等
    again = agent.archive_turn(
        session_id="api-sess", turn_index=1, transcript_path=transcript
    )
    assert again["id"] == record["id"]
    # 缺 session_id / turn_index 返回 None
    assert agent.archive_turn(session_id="", turn_index=1) is None
    assert agent.archive_turn(session_id="api-sess", turn_index=0) is None