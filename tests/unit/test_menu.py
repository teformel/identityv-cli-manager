"""通用单选菜单单元测试。"""

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from identityv_cli_manager.menu import (
    MenuOption,
    MenuShortcut,
    build_selection_menu,
)

pytestmark = pytest.mark.unit


def test_build_rejects_empty_options() -> None:
    """空选项列表应报错。"""
    with pytest.raises(ValueError, match="不能为空"):
        build_selection_menu([])


def test_build_rejects_duplicate_keys() -> None:
    """重复 key 应报错。"""
    with pytest.raises(ValueError, match="不得重复"):
        build_selection_menu([MenuOption("a", "A"), MenuOption("a", "B")])


def test_build_rejects_reserved_shortcut() -> None:
    """快捷键不得覆盖导航键。"""
    with pytest.raises(ValueError, match="导航键"):
        build_selection_menu(
            [MenuOption("a", "A")],
            shortcuts=[MenuShortcut("enter", "确认", "select")],
        )


def test_menu_selects_with_arrow_and_enter() -> None:
    """按 ↓ 后回车应选中第二项。"""
    options = [MenuOption("sd", "SD"), MenuOption("hd", "HD")]
    with create_pipe_input() as pipe:
        pipe.send_text("\x1b[B\r")
        application = build_selection_menu(
            options, "sd", input=pipe, output=DummyOutput()
        )
        result = application.run()

    assert result is not None
    assert result.key == "hd"


def test_menu_shortcut_returns_action() -> None:
    """快捷键应返回带 action 的选项副本。"""
    with create_pipe_input() as pipe:
        pipe.send_text("d")
        application = build_selection_menu(
            [MenuOption("hd", "HD")],
            shortcuts=[MenuShortcut("d", "删除", "remove")],
            input=pipe,
            output=DummyOutput(),
        )
        result = application.run()

    assert result is not None
    assert result.key == "hd"
    assert result.action == "remove"


def test_menu_blocked_item_stays_open_then_escape() -> None:
    """禁用项回车不退出，随后 Esc 取消。"""
    options = [MenuOption("hd", "HD", blocked_reason="未配置来源")]
    with create_pipe_input() as pipe:
        pipe.send_text("\r\x1b")
        application = build_selection_menu(options, input=pipe, output=DummyOutput())
        result = application.run()

    assert result is None
