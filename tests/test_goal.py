"""目标导向（goal）：对齐结论 → 目标固化 → 目标复核门禁。

覆盖：
1. goal.json 读写 / CRUD / 幂等 / 阶段流转（aligning → active → achieved）
2. 命令解析（/longrun-goal set|freeze|decision|add|done|reopen|clear|show）
3. 模型输出块解析（【对齐结论】/【目标固化】/【目标复核】）与校验
4. Stop 目标门禁：对齐阶段吸收结论、固化、拦截缺块/缺条目/缺证据/改写
5. 上下文强制回灌（UserPromptSubmit / /yes / SessionStart）
6. LongRunAgent 目标 API 与 turn archive 携带「目标与验收清单」段
7. 安装表：goal.py 模块 + longrun-goal 命令 + goal-oriented skill
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import cli
import goal
import longrun_hook
import longrun_install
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
    agent.start_task("goal tests")
    return root


@pytest.fixture
def sdir(project: Path) -> Path:
    return project / ".longrun" / "claude"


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


def _stop_lines(capsys) -> list[dict]:
    out = capsys.readouterr().out.strip()
    items: list[dict] = []
    for line in out.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            items.append(data)
    return items


def _stop_block(capsys) -> str | None:
    for item in _stop_lines(capsys):
        if item.get("decision") == "block":
            return str(item.get("reason") or "")
    return None


def _user_prompt(project: Path, prompt: str, session_id: str = "sess-G", transcript: Path | None = None) -> None:
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": str(project),
        "prompt": prompt,
        "session_id": session_id,
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    longrun_hook.handle_user_prompt(payload)


def _stop(project: Path, session_id: str = "sess-G", transcript: Path | None = None, **extra) -> None:
    payload = {
        "hook_event_name": "Stop",
        "cwd": str(project),
        "session_id": session_id,
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    payload.update(extra)
    longrun_hook.handle_stop(payload)


DIRECTION = "做一个 PCB 遥控器：\n- 布局照参考图，元器件可采购\n- 不追求走线美观，优先 ERC/DRC 通过"


def _sample_goal(sdir: Path) -> dict:
    return goal.set_goal(
        sdir,
        DIRECTION,
        ["ERC 全部通过且无 error", "BOM 元器件全部可采购"],
        ["不改封装", "不用停产器件"],
    )


# ---------------------------------------------------------------------------
# 1. goal.json 读写 / CRUD / 阶段
# ---------------------------------------------------------------------------


def test_set_goal_persists_multiline_direction_and_criteria(sdir: Path) -> None:
    g = _sample_goal(sdir)
    assert g["phase"] == goal.PHASE_ACTIVE
    assert "\n" in g["direction"]
    assert [c["id"] for c in g["criteria"]] == ["A1", "A2"]
    assert all(c["status"] == "pending" for c in g["criteria"])
    assert g["constraints"] == ["不改封装", "不用停产器件"]
    loaded = goal.load_goal(sdir)
    assert loaded is not None
    assert loaded["direction"] == DIRECTION
    assert loaded["revision"] == g["revision"]


def test_set_goal_is_idempotent_for_same_content(sdir: Path) -> None:
    first = _sample_goal(sdir)
    second = _sample_goal(sdir)
    assert second["revision"] == first["revision"]


def test_set_goal_rejects_empty_or_placeholder(sdir: Path) -> None:
    with pytest.raises(goal.GoalError):
        goal.set_goal(sdir, "  ", ["A"])
    with pytest.raises(goal.GoalError):
        goal.set_goal(sdir, "<精确导向>", ["A"])
    with pytest.raises(goal.GoalError):
        goal.set_goal(sdir, "目标", [])
    assert goal.load_goal(sdir) is None


def test_mark_criterion_done_requires_evidence_and_achieves(sdir: Path) -> None:
    g = _sample_goal(sdir)
    with pytest.raises(goal.GoalError):
        goal.mark_criterion(sdir, "A1", "done", "")
    g = goal.mark_criterion(sdir, "A1", "done", "pytest tests/test_erc.py -q -> 8 passed")
    assert g["criteria"][0]["status"] == "done"
    assert g["criteria"][0]["evidence"].startswith("pytest")
    assert g["phase"] == goal.PHASE_ACTIVE
    g = goal.mark_criterion(sdir, "A2", "done", "BOM 导出后 12/12 有库存")
    assert g["phase"] == goal.PHASE_ACHIEVED
    assert g["achieved_at"]
    # reopen 回到 active
    g = goal.mark_criterion(sdir, "A2", "pending")
    assert g["phase"] == goal.PHASE_ACTIVE
    assert g["criteria"][1]["evidence"] == ""


def test_unknown_criterion_raises(sdir: Path) -> None:
    _sample_goal(sdir)
    with pytest.raises(goal.GoalError):
        goal.mark_criterion(sdir, "A9", "done", "x")


def test_add_criterion_assigns_next_id_and_dedupes(sdir: Path) -> None:
    _sample_goal(sdir)
    g = goal.add_criterion(sdir, "- [ ] A9: DRC 无 error")
    assert g["criteria"][-1]["id"] == "A3"
    assert g["criteria"][-1]["text"] == "DRC 无 error"
    with pytest.raises(goal.GoalError):
        goal.add_criterion(sdir, "DRC 无 error")
    with pytest.raises(goal.GoalError):
        goal.add_criterion(sdir, "   ")


def test_add_decisions_autocreates_aligning_draft(sdir: Path) -> None:
    g, added = goal.add_decisions(
        sdir, [" 结论一 ", "- 结论二", "结论一"], session_id="sess-1", turn_index=3
    )
    assert added == ["D1", "D2"]
    assert g["phase"] == goal.PHASE_ALIGNING
    assert [d["text"] for d in g["decisions"]] == ["结论一", "结论二"]
    assert g["decisions"][0]["session_id"] == "sess-1"
    assert g["decisions"][0]["turn_index"] == 3
    # 重复不追加、不涨 revision
    before = g["revision"]
    g2, added2 = goal.add_decisions(sdir, ["结论一"], session_id="sess-1", turn_index=4)
    assert added2 == []
    assert g2["revision"] == before


def test_add_decisions_refused_after_freeze(sdir: Path) -> None:
    _sample_goal(sdir)
    with pytest.raises(goal.GoalError):
        goal.add_decisions(sdir, ["试图追加"], session_id="s", turn_index=1)


def test_freeze_goal_validates_and_preserves_decisions(sdir: Path) -> None:
    goal.add_decisions(sdir, ["先做只读调研"], session_id="s", turn_index=1)
    with pytest.raises(goal.GoalError):
        goal.freeze_goal(sdir)  # 缺导向与验收
    g = goal.freeze_goal(
        sdir,
        direction=DIRECTION,
        criteria=["ERC 全部通过", "BOM 可采购"],
        constraints=["不改封装"],
        source={"session_id": "s", "turn_index": 3},
    )
    assert g["phase"] == goal.PHASE_ACTIVE
    assert [d["text"] for d in g["decisions"]] == ["先做只读调研"]
    assert [c["id"] for c in g["criteria"]] == ["A1", "A2"]
    assert g["source"] == {"session_id": "s", "turn_index": 3}


def test_clear_goal_removes_file(sdir: Path) -> None:
    _sample_goal(sdir)
    assert goal.clear_goal(sdir) is True
    assert goal.load_goal(sdir) is None
    assert goal.clear_goal(sdir) is False


def test_corrupt_goal_raises(sdir: Path) -> None:
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "goal.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(goal.GoalCorruptError):
        goal.load_goal(sdir)


# ---------------------------------------------------------------------------
# 2. 命令与正文解析
# ---------------------------------------------------------------------------


def test_parse_command_set_sectioned_multiline() -> None:
    body = (
        "导向：\n"
        "做一个 PCB 遥控器：\n"
        "- 布局照参考图\n"
        "约束：\n"
        "- 不改封装\n"
        "- 不用停产器件\n"
        "验收：\n"
        "- ERC 全部通过\n"
        "- BOM 元器件可采购\n"
    )
    action, data = goal.parse_command("set\n" + body)
    assert action == "set"
    assert data["direction"] == "做一个 PCB 遥控器：\n- 布局照参考图"
    assert data["constraints"] == ["不改封装", "不用停产器件"]
    assert data["criteria"] == ["ERC 全部通过", "BOM 元器件可采购"]


def test_parse_command_set_pipe_flat() -> None:
    action, data = goal.parse_command("set 做个遥控器 | 照参考图布局 | ERC 通过 | ! 不改封装")
    assert action == "set"
    assert data["direction"] == "做个遥控器"
    assert data["criteria"] == ["照参考图布局", "ERC 通过"]
    assert data["constraints"] == ["不改封装"]


def test_parse_command_misc_and_errors() -> None:
    assert goal.parse_command("") == ("show", {})
    assert goal.parse_command("clear")[0] == "clear"
    assert goal.parse_command("freeze")[0] == "freeze"
    assert goal.parse_command("decision 用户确认只做 A") == (
        "decision",
        {"text": "用户确认只做 A"},
    )
    assert goal.parse_command("add 新的验收") == ("add", {"text": "新的验收"})
    assert goal.parse_command("done A1 pytest 通过") == (
        "done",
        {"id": "A1", "evidence": "pytest 通过"},
    )
    assert goal.parse_command("reopen A2") == ("reopen", {"id": "A2"})
    assert goal.parse_command("done A1")[0] == "error"
    assert goal.parse_command("set 只有目标没有验收")[0] == "error"
    assert goal.parse_command("bogus")[0] == "error"


def test_parse_goal_body_skips_placeholders_and_checkboxes() -> None:
    body = "导向：\n<精确导向：做什么>\n约束：\n- <约束>\n验收：\n- [ ] <可验证的验收标准>\n- [x] A1: 真正验收项"
    parsed, err = goal.parse_goal_body(body)
    assert err is not None and parsed is None  # 导向是占位符 → 不合格
    parsed, err = goal.parse_goal_body(
        "导向：\n多行导向\n第二行\n验收：\n- [ ] A1: 真正验收项\n- 第二条"
    )
    assert err is None and parsed is not None
    assert parsed["direction"] == "多行导向\n第二行"
    assert parsed["criteria"] == ["真正验收项", "第二条"]


# ---------------------------------------------------------------------------
# 3. 模型输出块解析
# ---------------------------------------------------------------------------


def test_parse_alignment_block() -> None:
    text = "调研完成。\n\n【对齐结论】\n- 用户确认：只做 A\n- 用户确认：不做 B\n\n下一段文字"
    assert goal.parse_alignment_block(text) == ["用户确认：只做 A", "用户确认：不做 B"]
    assert goal.parse_alignment_block("没有块") is None
    # 半角方括号也接受
    assert goal.parse_alignment_block("[对齐结论]\n1. 结论一") == ["结论一"]


def test_parse_freeze_block_ok_and_malformed() -> None:
    text = (
        "【目标固化】\n"
        "导向：\n多行导向一\n多行导向二\n"
        "约束：\n- 约束一\n"
        "验收：\n- 验收一\n- 验收二\n"
    )
    present, parsed, err = goal.parse_freeze_block(text)
    assert present is True and err is None and parsed is not None
    assert parsed["direction"] == "多行导向一\n多行导向二"
    assert parsed["criteria"] == ["验收一", "验收二"]
    assert parsed["constraints"] == ["约束一"]

    present, parsed, err = goal.parse_freeze_block("【目标固化】\n导向：\nX\n")
    assert present is True and parsed is None and err and "验收" in err
    assert goal.parse_freeze_block("没有块") == (False, None, None)


def test_inline_block_mentions_are_not_parsed() -> None:
    """说明/汇报文字里行内提到块名，不能当成模型输出块（真实误触发回归）。"""
    text = (
        "已落地：\n"
        "- 块解析：`【对齐结论】` / `【目标固化】`（导向：/ 约束：/ 验收：）/ "
        "`【目标复核】`（`A1: done | 证据：...`）\n"
        "- Stop 目标门禁：吸收 `【对齐结论】` 写入 decisions；"
        "`【目标固化】` 校验合格则固化，不合格拦截一次\n"
        "- active：模型输出 `【目标固化】` 改写已固化目标直接拦截\n"
        "- 验收清单：\n"
        "- [ ] A1 `achieved`：不再拦截\n"
    )
    assert goal.parse_alignment_block(text) is None
    assert goal.parse_freeze_block(text) == (False, None, None)
    assert goal.parse_review_text(text) is None
    assert goal.has_block(text, goal.FREEZE_HEADER) is False


def test_freeze_block_requires_sectioned_format() -> None:
    """固化块不接受扁平回退：散文列表不能被冻结成精确导向/验收清单。"""
    text = "【目标固化】\n只做 ERC\n- 验收一\n- 验收二\n"
    present, parsed, err = goal.parse_freeze_block(text)
    assert present is True and parsed is None and err and "分节" in err


def test_standalone_and_quoted_headers_still_parse() -> None:
    text = "说明\n> 【对齐结论】\n> - 用户确认：只做 A\n"
    assert goal.parse_alignment_block(text) == ["用户确认：只做 A"]
    freeze = "【目标固化】\n导向：\n多行导向\n验收：\n- 验收一\n"
    present, parsed, err = goal.parse_freeze_block(freeze)
    assert present is True and err is None and parsed["direction"] == "多行导向"


def test_parse_review_text_and_validate() -> None:
    text = (
        "做完了。\n\n【目标复核】\n"
        "A1: done | 证据：pytest -q → 5 passed\n"
        "A2：pending | 原因：还没采购\n"
    )
    parsed = goal.parse_review_text(text)
    assert parsed == {
        "A1": {"status": "done", "evidence": "pytest -q → 5 passed"},
        "A2": {"status": "pending", "evidence": "还没采购"},
    }
    assert goal.parse_review_text("没有块") is None
    assert goal.parse_review_text("【目标复核】\n（空）") == {}
    # 模板占位行不算合格复核
    template = "【目标复核】\nA1: done|pending | 证据/原因：…\n"
    parsed_tpl = goal.parse_review_text(template)
    assert parsed_tpl == {}


def test_validate_review_requires_every_criterion_and_evidence(sdir: Path) -> None:
    g = _sample_goal(sdir)
    issues = goal.validate_review(
        g, {"A1": {"status": "done", "evidence": "pytest 通过"}}
    )
    assert len(issues) == 1 and "A2" in issues[0]
    issues = goal.validate_review(
        g,
        {
            "A1": {"status": "done", "evidence": ""},
            "A2": {"status": "pending", "evidence": ""},
        },
    )
    assert len(issues) == 1 and "A1" in issues[0] and "证据" in issues[0]
    assert goal.validate_review(
        g,
        {
            "A1": {"status": "done", "evidence": "pytest 通过"},
            "A2": {"status": "pending", "evidence": ""},
        },
    ) == []


def test_apply_review_updates_status_and_last_review(sdir: Path) -> None:
    _sample_goal(sdir)
    updated = goal.apply_review(
        sdir,
        {
            "A1": {"status": "done", "evidence": "pytest 通过"},
            "A2": {"status": "pending", "evidence": "未开始"},
        },
        turn_index=4,
    )
    assert updated["criteria"][0]["status"] == "done"
    assert updated["criteria"][1]["status"] == "pending"
    assert updated["last_review"]["turn_index"] == 4
    assert updated["last_review"]["done"] == 1
    assert updated["phase"] == goal.PHASE_ACTIVE


def test_last_assistant_text_skips_tool_entries_and_sidechain(tmp_path: Path) -> None:
    transcript = tmp_path / "t.jsonl"
    side = _assistant_text("sidechain 文本")
    side["isSidechain"] = True
    _write_transcript(
        transcript,
        [
            _user("问题"),
            _assistant_text("第一段回复"),
            _assistant_tool("Read", {"file_path": "a.py"}),
            side,
            _assistant_text("最终回复\n【目标复核】\nA1: done | 证据：x"),
        ],
    )
    assert goal.last_assistant_text(transcript) == "最终回复\n【目标复核】\nA1: done | 证据：x"
    assert goal.last_assistant_text(None) == ""
    assert goal.last_assistant_text(tmp_path / "missing.jsonl") == ""


# ---------------------------------------------------------------------------
# 4. render_brief
# ---------------------------------------------------------------------------


def test_render_brief_aligning_and_active(sdir: Path) -> None:
    assert goal.render_brief(None) == ""
    goal.add_decisions(sdir, ["用户确认只做 A"], session_id="s", turn_index=1)
    draft = goal.load_goal(sdir)
    assert draft is not None
    aligning = goal.render_brief(draft)
    assert "对齐中" in aligning and "用户确认只做 A" in aligning
    assert "【对齐结论】" in aligning and "【目标固化】" in aligning

    _sample_goal(sdir)
    active = goal.render_brief(goal.load_goal(sdir))
    assert "已固化" in active
    assert DIRECTION.splitlines()[0] in active and DIRECTION.splitlines()[1] in active
    assert "A1" in active and "A2" in active and "约束 / 非目标" in active
    assert "【目标复核】" in active and "done|pending" in active


# ---------------------------------------------------------------------------
# 5. hook：/longrun-goal 命令与上下文回灌
# ---------------------------------------------------------------------------


def test_longrun_goal_command_set_show_done_clear(project: Path, sdir: Path, capsys) -> None:
    prompt = (
        "/longrun-goal set\n"
        "导向：\n" + DIRECTION + "\n"
        "约束：\n- 不改封装\n"
        "验收：\n- ERC 全部通过\n- BOM 可采购\n"
    )
    _user_prompt(project, prompt)
    text = _context(capsys)
    assert "目标已固化" in text and "ERC 全部通过" in text
    g = goal.load_goal(sdir)
    assert g is not None and g["phase"] == goal.PHASE_ACTIVE
    assert len(g["criteria"]) == 2
    # 命令不推进 turn
    store = session_state.SessionStore(sdir)
    ident = session_state.SessionIdentity(
        "sess-G", session_state.session_key_for("sess-G"), "test"
    )
    assert int(store.load_session(ident).get("turn_index") or 0) == 0

    _user_prompt(project, "/longrun-goal show")
    assert "精确导向" in _context(capsys)

    _user_prompt(project, "/longrun-goal done A1 pytest -q → 5 passed")
    assert "A1 已标记完成" in _context(capsys)
    assert goal.load_goal(sdir)["criteria"][0]["status"] == "done"

    _user_prompt(project, "/longrun-goal reopen A1")
    assert goal.load_goal(sdir)["criteria"][0]["status"] == "pending"
    _context(capsys)

    _user_prompt(project, "/longrun-goal clear")
    assert "已清除" in _context(capsys)
    assert goal.load_goal(sdir) is None


def test_longrun_goal_command_errors_are_reported(project: Path, capsys) -> None:
    _user_prompt(project, "/longrun-goal done A1")
    assert "必须附带证据" in _context(capsys)
    _user_prompt(project, "/longrun-goal add 新验收")
    assert "尚未设置目标" in _context(capsys)


def test_user_prompt_injects_goal_brief_every_turn(project: Path, sdir: Path, capsys) -> None:
    # 无目标：不注入
    _user_prompt(project, "你好")
    assert _context(capsys) == ""
    _sample_goal(sdir)
    _user_prompt(project, "继续")
    text = _context(capsys)
    assert "已固化" in text and "精确导向" in text
    assert "A1" in text and "ERC 全部通过" in text and "【目标复核】" in text
    # 第 2 轮仍强制回灌（上下文压缩后以此为准）
    _user_prompt(project, "再继续")
    assert "ERC 全部通过" in _context(capsys)


def test_session_start_shows_protocol_hint_or_brief(project: Path, sdir: Path, capsys) -> None:
    longrun_hook.handle_session_start(
        {"hook_event_name": "SessionStart", "cwd": str(project), "session_id": "sess-G"}
    )
    text = _context(capsys)
    assert "目标导向" in text and "【对齐结论】" in text
    _sample_goal(sdir)
    longrun_hook.handle_session_start(
        {"hook_event_name": "SessionStart", "cwd": str(project), "session_id": "sess-G"}
    )
    text = _context(capsys)
    assert "精确导向" in text and "ERC 全部通过" in text


# ---------------------------------------------------------------------------
# 6. Stop 目标门禁
# ---------------------------------------------------------------------------


def test_stop_aligning_absorbs_decisions_and_injects(project: Path, sdir: Path, capsys) -> None:
    transcript = project / "t.jsonl"
    _write_transcript(
        transcript,
        [
            _user("我们先只读对齐一下"),
            _assistant_text("明白。\n\n【对齐结论】\n- 用户确认：只做模块 A，不做 B\n- 用户确认：验收以可采购 BOM 为准"),
        ],
    )
    _user_prompt(project, "我们先只读对齐一下", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    g = goal.load_goal(sdir)
    assert g is not None and g["phase"] == goal.PHASE_ALIGNING
    assert [d["text"] for d in g["decisions"]] == [
        "用户确认：只做模块 A，不做 B",
        "用户确认：验收以可采购 BOM 为准",
    ]
    assert g["decisions"][0]["session_id"] == "sess-G"
    assert g["decisions"][0]["turn_index"] == 1
    # 下一轮强制回灌已确认结论
    _user_prompt(project, "继续对齐")
    text = _context(capsys)
    assert "对齐中" in text
    assert "用户确认：只做模块 A，不做 B" in text


def test_stop_aligning_freezes_on_goal_block(project: Path, sdir: Path, capsys) -> None:
    transcript = project / "t.jsonl"
    reply = (
        "用户已确认，固化目标：\n\n"
        "【目标固化】\n"
        "导向：\n" + DIRECTION + "\n"
        "约束：\n- 不改封装\n"
        "验收：\n- ERC 全部通过\n- BOM 可采购\n"
    )
    _write_transcript(transcript, [_user("确认"), _assistant_text(reply)])
    _user_prompt(project, "确认", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    g = goal.load_goal(sdir)
    assert g is not None and g["phase"] == goal.PHASE_ACTIVE
    assert g["direction"] == DIRECTION
    assert [c["text"] for c in g["criteria"]] == ["ERC 全部通过", "BOM 可采购"]
    assert g["source"]["session_id"] == "sess-G"
    assert g["source"]["turn_index"] == 1


def test_stop_aligning_blocks_malformed_goal_block(project: Path, sdir: Path, capsys) -> None:
    transcript = project / "t.jsonl"
    reply = "【目标固化】\n导向：\n只有导向\n"
    _write_transcript(transcript, [_user("确认"), _assistant_text(reply)])
    _user_prompt(project, "确认", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    reason = _stop_block(capsys)
    assert reason is not None and "【目标固化】" in reason and "验收" in reason
    assert goal.load_goal(sdir) is None
    # stop_hook_active 不再重复拦截
    _stop(project, transcript=transcript, stop_hook_active=True)
    assert _stop_block(capsys) is None


def test_stop_active_blocks_missing_review_and_keeps_goal(project: Path, sdir: Path, capsys) -> None:
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    _write_transcript(
        transcript,
        [_user("继续做"), _assistant_text("我已经改了几个文件，基本完成。")],
    )
    _user_prompt(project, "继续做", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    reason = _stop_block(capsys)
    assert reason is not None
    assert "【目标复核】" in reason and "A1" in reason and "ERC 全部通过" in reason
    g = goal.load_goal(sdir)
    assert g["criteria"][0]["status"] == "pending"
    assert g["last_review"] is None
    # 被拦时不归档（session 里没有 done 的 turn_archive）
    store = session_state.SessionStore(sdir)
    ident = session_state.SessionIdentity(
        "sess-G", session_state.session_key_for("sess-G"), "test"
    )
    sess = store.load_session(ident)
    assert (sess.get("turn_archive") or {}).get("status") in (None, "pending")


def test_stop_active_review_missing_criterion_or_evidence_blocks(project: Path, sdir: Path, capsys) -> None:
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    # 缺 A2
    _write_transcript(
        transcript,
        [_user("继续"), _assistant_text("【目标复核】\nA1: done | 证据：pytest 通过")],
    )
    _user_prompt(project, "继续", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    reason = _stop_block(capsys)
    assert reason is not None and "A2" in reason
    # done 缺证据
    _write_transcript(
        transcript,
        [
            _user("继续"),
            _assistant_text(
                "【目标复核】\nA1: done | \nA2: pending | 原因：还没开始"
            ),
        ],
    )
    _stop(project, transcript=transcript)
    reason = _stop_block(capsys)
    assert reason is not None and "A1" in reason and "证据" in reason


def test_stop_active_accepts_review_applies_and_archives_goal(
    project: Path, sdir: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    memory = InMemoryBackend()
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: memory)
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    _write_transcript(
        transcript,
        [
            _user("继续做"),
            _assistant_text(
                "改完了 A1。\n\n【目标复核】\n"
                "A1: done | 证据：pytest tests/test_erc.py -q → 8 passed\n"
                "A2: pending | 原因：BOM 尚未导出"
            ),
        ],
    )
    _user_prompt(project, "继续做", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    g = goal.load_goal(sdir)
    assert g["criteria"][0]["status"] == "done"
    assert "8 passed" in g["criteria"][0]["evidence"]
    assert g["criteria"][1]["status"] == "pending"
    assert g["last_review"]["turn_index"] == 1
    assert g["last_review"]["done"] == 1
    # turn archive 带「目标与验收清单」段（精确导向 + 对齐结论 + 验收状态）
    saved = [c for c in memory.calls if c[0] == "save"]
    assert len(saved) == 1
    turn_records = [r for r in memory.entities.values() if r.get("type") == "turn"]
    assert len(turn_records) == 1
    blob = memory.raw[turn_records[0]["id"]]
    assert "## 目标与验收清单" in blob
    assert "精确导向" in blob
    assert "[x] A1" in blob and "8 passed" in blob
    assert "[ ] A2" in blob


def test_stop_active_all_done_achieves_and_stops_gating(
    project: Path, sdir: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: None)
    goal.set_goal(sdir, DIRECTION, ["ERC 全部通过"], ["不改封装"])
    transcript = project / "t.jsonl"
    _write_transcript(
        transcript,
        [
            _user("收尾"),
            _assistant_text("【目标复核】\nA1: done | 证据：ERC 报告 0 error"),
        ],
    )
    _user_prompt(project, "收尾", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    g = goal.load_goal(sdir)
    assert g["phase"] == goal.PHASE_ACHIEVED
    # achieved 之后不再要求复核
    _write_transcript(transcript, [_user("还有事吗"), _assistant_text("都已验收完成。")])
    _user_prompt(project, "还有事吗", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None


def test_stop_active_blocks_model_rewrite(project: Path, sdir: Path, capsys) -> None:
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    reply = (
        "【目标固化】\n"
        "导向：\n简化版目标：只做 ERC\n"
        "验收：\n- ERC 通过\n"
    )
    _write_transcript(transcript, [_user("继续"), _assistant_text(reply)])
    _user_prompt(project, "继续", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    reason = _stop_block(capsys)
    assert reason is not None and "目标已固化" in reason
    g = goal.load_goal(sdir)
    assert g["direction"] == DIRECTION
    assert [c["text"] for c in g["criteria"]] == ["ERC 全部通过且无 error", "BOM 元器件全部可采购"]


def test_stop_respects_stop_hook_active_guard(project: Path, sdir: Path, capsys) -> None:
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    _write_transcript(transcript, [_user("继续"), _assistant_text("没有复核块")])
    _user_prompt(project, "继续", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript, stop_hook_active=True)
    assert _stop_block(capsys) is None
    assert goal.load_goal(sdir)["last_review"] is None


def test_stop_without_goal_is_unaffected(project: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: None)
    transcript = project / "t.jsonl"
    _write_transcript(transcript, [_user("短问答"), _assistant_text("直接回答")])
    _user_prompt(project, "短问答", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    assert goal.load_goal(project / ".longrun" / "claude") is None


def test_stop_gate_skips_when_no_transcript(project: Path, sdir: Path, capsys) -> None:
    _sample_goal(sdir)
    _stop(project, transcript=None)
    assert _stop_block(capsys) is None


def test_stop_aligning_ignores_inline_mentions(
    project: Path, sdir: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """对齐阶段：说明文字里行内提到块名，不产生 goal/结论（真实误触发回归）。"""
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: None)
    transcript = project / "t.jsonl"
    reply = (
        "汇报：\n"
        "- `【对齐结论】` 用于吸收结论\n"
        "- `【目标固化】` 用于固化目标\n"
        "- `【目标复核】` 用于逐条核对\n"
        "- 验收清单：\n"
    )
    _write_transcript(transcript, [_user("做完聊聊"), _assistant_text(reply)])
    _user_prompt(project, "做完聊聊", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    assert goal.load_goal(sdir) is None


def test_stop_active_inline_freeze_mention_is_not_rewrite(
    project: Path, sdir: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """执行阶段：回复里行内提到固化块名只是提及，不触发「改写已固化目标」拦截。"""
    monkeypatch.setattr(longrun_hook, "_turn_archive_backend", lambda root: None)
    _sample_goal(sdir)
    transcript = project / "t.jsonl"
    reply = (
        "说明：本轮没有输出 `【目标固化】`，只是提到块名。\n\n"
        "【目标复核】\n"
        "A1: done | 证据：pytest -q → 5 passed\n"
        "A2: pending | 原因：BOM 还没导出"
    )
    _write_transcript(transcript, [_user("继续"), _assistant_text(reply)])
    _user_prompt(project, "继续", transcript=transcript)
    capsys.readouterr()
    _stop(project, transcript=transcript)
    assert _stop_block(capsys) is None
    g = goal.load_goal(sdir)
    assert g["direction"] == DIRECTION
    assert g["criteria"][0]["status"] == "done"
    assert g["last_review"]["done"] == 1


# ---------------------------------------------------------------------------
# 7. LongRunAgent API 与 CLI
# ---------------------------------------------------------------------------


def test_agent_goal_api_roundtrip(project: Path, sdir: Path) -> None:
    agent = LongRunAgent(InMemoryBackend(), root=project, profile="claude", strict_memory=False)
    g = agent.set_goal(DIRECTION, ["ERC 通过", "BOM 可采购"], ["不改封装"])
    assert g["phase"] == goal.PHASE_ACTIVE
    assert agent.get_goal()["direction"] == DIRECTION
    agent.check_goal("A1", "pytest -q → 5 passed")
    assert agent.get_goal()["criteria"][0]["status"] == "done"
    agent.add_goal_criterion("DRC 无 error")
    assert agent.get_goal()["criteria"][-1]["id"] == "A3"
    agent.check_goal("A1", done=False)
    assert agent.get_goal()["criteria"][0]["status"] == "pending"
    assert "精确导向" in agent.render_goal_brief()
    assert agent.clear_goal() is True
    assert agent.get_goal() is None
    # 对齐阶段 API：追加结论 → 自动建 aligning 草稿；freeze 需要导向
    g2, added = agent.add_alignment_decision("只做模块 A", session_id="s", turn_index=2)
    assert added == ["D1"] and g2["phase"] == goal.PHASE_ALIGNING
    with pytest.raises(goal.GoalError):
        agent.freeze_goal()


def test_agent_archive_turn_includes_goal_section(project: Path, sdir: Path) -> None:
    _sample_goal(sdir)
    goal.mark_criterion(sdir, "A1", "done", "ERC 报告 0 error")
    memory = InMemoryBackend()
    agent = LongRunAgent(memory, root=project, profile="claude", strict_memory=False)
    transcript = project / "t.jsonl"
    _write_transcript(transcript, [_user("API 轮"), _assistant_text("API 回答")])
    record = agent.archive_turn(session_id="api-s", turn_index=1, transcript_path=transcript)
    assert record is not None
    content = memory.raw[record["id"]]
    assert "## 目标与验收清单" in content
    assert "ERC 全部通过且无 error" in content
    assert "[x] A1" in content and "ERC 报告 0 error" in content
    assert "[ ] A2" in content


def test_turn_archive_build_payload_with_goal(sdir: Path) -> None:
    _sample_goal(sdir)
    payload = turn_archive.build_payload(
        root=sdir.parent.parent,
        session_id="s",
        turn_index=1,
        slice_data={"user_prompts": ["继续"], "assistant_texts": ["好"], "tool_calls": []},
        audit_entries=[],
        goal=goal.load_goal(sdir),
    )
    assert payload is not None
    assert "## 目标与验收清单" in payload["content"]
    assert "精确导向" in payload["content"]
    assert "验收进度：0/2 完成" in payload["content"]


def test_cli_goal_set_show_check(project: Path, sdir: Path, capsys) -> None:
    rc = cli.main(
        [
            "goal",
            "set",
            DIRECTION,
            "--criterion",
            "ERC 通过",
            "--criterion",
            "BOM 可采购",
            "--constraint",
            "不改封装",
            "-r",
            str(project),
            "--profile",
            "claude",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "精确导向" in out and "ERC 通过" in out
    assert goal.load_goal(sdir)["direction"] == DIRECTION

    rc = cli.main(["goal", "check", "A1", "pytest -q → 5 passed", "-r", str(project), "--profile", "claude"])
    assert rc == 0
    assert goal.load_goal(sdir)["criteria"][0]["status"] == "done"
    capsys.readouterr()

    rc = cli.main(["goal", "show", "-r", str(project), "--profile", "claude"])
    assert rc == 0
    assert "ERC 通过" in capsys.readouterr().out

    # 缺证据 → 非 0
    rc = cli.main(["goal", "check", "A2", "-r", str(project), "--profile", "claude"])
    assert rc == 1


# ---------------------------------------------------------------------------
# 8. 安装表
# ---------------------------------------------------------------------------


def test_install_includes_goal_module_command_and_skill() -> None:
    assert "goal.py" in longrun_install.MODULES
    assert "longrun-goal" in longrun_install.COMMANDS
    body = longrun_install._command_body("longrun-goal", Path("D:/longrun/claude/hook.cmd"))
    assert "【目标复核】" in body and "【目标固化】" in body and "【对齐结论】" in body
    assert "hook.cmd" not in body
    skill = (
        longrun_install.package_dir() / "skills" / "goal-oriented" / "SKILL.md"
    )
    assert skill.is_file()
    text = skill.read_text(encoding="utf-8")
    assert "【对齐结论】" in text and "【目标固化】" in text and "【目标复核】" in text
