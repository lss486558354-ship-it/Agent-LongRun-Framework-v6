"""让 tests/ 能直接 import 仓库根目录的模块，并隔离测试环境。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_hook_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """测试不读取真实 `~/.claude/settings.json`。

    `config_change_warning()` 会比较 settings.json 的 mtime 与会话 stamp；
    PID 复用命中旧 stamp 时会让「allow 时 stdout 为空」的断言偶发失败。
    把 SETTINGS_PATH 指到不存在的临时文件即可隔离。
    """
    import longrun_hook

    monkeypatch.setattr(
        longrun_hook, "SETTINGS_PATH", tmp_path / "no-settings.json"
    )
