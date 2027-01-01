"""Command line entry point for Agent-LongRun-Framework v4.

    agent-longrun demo

The demo is intentionally self-contained: it creates a temporary project,
runs a v4 checkpoint (state CAS -> journal -> archive), opens a new agent to
resume it, and shows that the single-turn write lease does not survive the
resume.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import tempfile
from pathlib import Path

from memory_client import LocalMemoryBackend, MemoryBackendError
from workflow_manager import LongRunAgent, TaskStatus, WriteGateViolation


def _utf8_console() -> None:
    """Windows 控制台默认 GBK，中文标点会把输出打断。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(encoding="utf-8", errors="replace")


def run_demo() -> int:
    _utf8_console()
    home = Path(tempfile.mkdtemp(prefix="longrun-demo-"))
    print(f"project root: {home}")

    memory = LocalMemoryBackend(project_path=home)
    agent = LongRunAgent(memory, root=home)

    print("\n[1] start_task: read-only by default")
    started = agent.start_task("demo: interrupted long task")
    print(started.summary)
    try:
        agent.require_writable("demo write")
    except WriteGateViolation as exc:
        print(f"gate: {exc}")

    print("\n[2] enable_writes: lease for this turn only")
    state = agent.enable_writes("plan confirmed")
    print(f"gate: {state.access_mode.value}; turn: {state.turn_index}")
    agent.require_writable("demo write")
    print("write allowed for the current turn")

    print("\n[3] checkpoint: commit state, archive, then emit the resume token")
    checkpoint = agent.checkpoint(
        reason="token budget",
        summary="read-only probe done",
        next_step="resume and continue",
        decisions=["read-only first"],
    )
    print(checkpoint.text)
    print(
        f"commit: seq={checkpoint.state.commit_seq} "
        f"key={checkpoint.state.checkpoint_key[:8]} "
        f"pending={checkpoint.state.archive_pending} "
        f"journal={'present' if agent.store.journal_path.exists() else 'cleared'}"
    )

    print("\n[4] new agent: resume")
    resumed = LongRunAgent(memory, root=home)
    bundle = resumed.resume()
    print(bundle.summary)
    print(
        f"gate after resume: {bundle.state.access_mode.value}; "
        f"turn: {bundle.state.turn_index}"
    )
    try:
        resumed.require_writable("write after resume")
    except WriteGateViolation as exc:
        print(f"gate: {exc}")
        print("expected: the write lease does not survive resume")

    print("\n[5] re-authorize for the new turn, then finish")
    resumed.enable_writes("re-authorize after resume")
    resumed.require_writable("write after resume")
    done = resumed.finish("demo complete")
    print(f"status: {done.state.status.value}; memory: {done.memory_id}")

    print("\nOK: checkpoint -> resume -> single-turn write lease -> finish")
    print(f"temp project: {home}")
    return 0 if done.state.status is TaskStatus.COMPLETED else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-longrun",
        description="Runtime contracts for long-running LLM agents.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("demo", help="run a self-contained checkpoint/resume demo")

    hooks = sub.add_parser(
        "hooks",
        help="install / uninstall / inspect the Claude Code write gate",
    )
    hooks.add_argument(
        "action",
        choices=("install", "uninstall", "status"),
        help="install: 注册 hook 与 slash command；status: 查看当前状态",
    )
    hooks.add_argument(
        "--cli",
        choices=("claude", "codex", "all"),
        default="claude",
        help="目标 CLI，默认 claude；all 表示全部",
    )

    goal_cmd = sub.add_parser(
        "goal",
        help="目标导向：设置/查看/勾选 精确导向与验收清单（goal.json）",
    )
    goal_cmd.add_argument(
        "action",
        nargs="?",
        default="show",
        choices=("show", "set", "add", "check", "reopen", "clear", "freeze"),
    )
    goal_cmd.add_argument("args", nargs="*", help="目标正文 / 验收项编号 / 证据")
    goal_cmd.add_argument("-r", "--root", default=".", help="项目根，默认当前目录")
    goal_cmd.add_argument("--profile", default=None, help="状态隔离键（默认 LONGRUN_PROFILE）")
    goal_cmd.add_argument(
        "--criterion",
        action="append",
        default=[],
        help="set 时的验收标准（可重复）",
    )
    goal_cmd.add_argument(
        "--constraint",
        action="append",
        default=[],
        help="set 时的约束 / 非目标（可重复）",
    )
    return parser


def _run_goal(args: argparse.Namespace) -> int:
    """`agent-longrun goal ...`：目标导向的 CLI 入口。"""
    _utf8_console()
    import goal as goal_mod
    from state_machine import StateStore

    root = Path(args.root).expanduser().resolve()
    profile = args.profile or (os.environ.get("LONGRUN_PROFILE") or "").strip() or None
    sdir = StateStore(root, profile=profile).dir
    try:
        if args.action == "show":
            goal = goal_mod.load_goal(sdir)
            if goal is None:
                print("尚无目标：agent-longrun goal set <精确导向> --criterion <验收> ...")
                return 0
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "set":
            direction = " ".join(args.args).strip()
            goal = goal_mod.set_goal(
                sdir,
                direction,
                list(args.criterion),
                list(args.constraint),
                source={"via": "cli"},
            )
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "add":
            text = " ".join(args.args).strip()
            goal = goal_mod.add_criterion(sdir, text)
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "check":
            if not args.args:
                print("用法：agent-longrun goal check <A1> <证据>", file=sys.stderr)
                return 2
            cid = args.args[0]
            evidence = " ".join(args.args[1:]).strip()
            goal = goal_mod.mark_criterion(sdir, cid, "done", evidence)
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "reopen":
            if not args.args:
                print("用法：agent-longrun goal reopen <A1>", file=sys.stderr)
                return 2
            goal = goal_mod.mark_criterion(sdir, args.args[0], "pending")
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "freeze":
            goal = goal_mod.freeze_goal(sdir, source={"via": "cli"})
            print(goal_mod.render_brief(goal))
            return 0
        if args.action == "clear":
            removed = goal_mod.clear_goal(sdir)
            print("已清除目标" if removed else "当前没有目标")
            return 0
    except goal_mod.GoalError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "hooks":
        import longrun_install

        return longrun_install.main([args.action, "--cli", args.cli])
    if args.command == "goal":
        return _run_goal(args)
    if args.command in (None, "demo"):
        try:
            return run_demo()
        except MemoryBackendError as exc:
            print(f"agent-longrun demo failed: {exc}", file=sys.stderr)
            print(
                "Hint: install the router in the same environment "
                "(agent-memory-router), or set AGENT_MEMORY_ROUTER_PATH.",
                file=sys.stderr,
            )
            return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
