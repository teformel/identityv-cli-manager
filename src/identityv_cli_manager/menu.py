"""通用 CLI 单选菜单。

本模块只负责交互展示与按键处理，不联网、不读写配置、不执行副作用；
业务数据由调用方准备，选择结果再由调用方落地。

设计对标参考项目 ``wutheringwaves-cli-manager`` 的菜单组件：

* ``↑`` / ``↓`` 移动高亮，回车确认，``Esc`` / ``Ctrl-C`` 取消；
* 支持副标题、当前项标记、禁用原因与自定义快捷键；
* 支持注入 ``Input`` / ``Output``，便于在测试中无终端运行。
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style


@dataclass(frozen=True)
class MenuOption:
    """菜单选项。

    Attributes:
        key: 业务识别键。
        label: 主标题。
        description: 副标题（例如安装状态）。
        details: 更细的说明（例如体积）。
        blocked_reason: 非空时允许浏览但拒绝回车确认。
        description_style: 副标题样式。
        action: 动作标识；普通选择为 ``select``。
    """

    key: str
    label: str
    description: str = ""
    details: str = ""
    blocked_reason: str | None = None
    description_style: str = ""
    action: str = "select"


@dataclass(frozen=True)
class MenuShortcut:
    """菜单快捷键。

    Attributes:
        key: 按键。
        label: 提示文案。
        action: 快捷键触发的动作标识。
    """

    key: str
    label: str
    action: str


def build_selection_menu(
    options: Sequence[MenuOption],
    current_key: str | None = None,
    *,
    title: str = "请选择",
    subtitle: str = "",
    current_label: str = "当前默认",
    initial_key: str | None = None,
    shortcuts: Sequence[MenuShortcut] = (),
    input: Input | None = None,
    output: Output | None = None,
) -> Application[MenuOption | None]:
    """构造可运行的单选菜单应用。

    Args:
        options: 选项列表，``key`` 不得重复且不能为空。
        current_key: 当前默认项键，用于展示标记。
        title: 标题。
        subtitle: 副标题。
        current_label: 当前项标记文案。
        initial_key: 初始高亮项；缺省为 ``current_key``。
        shortcuts: 快捷键列表，不得重复或占用导航键。
        input: 可选的 prompt_toolkit 输入源（测试用）。
        output: 可选的 prompt_toolkit 输出源（测试用）。

    Returns:
        ``Application``；``run()`` 返回选项，取消时返回 ``None``。

    Raises:
        ValueError: 选项为空、键重复或快捷键非法。
    """
    if not options:
        raise ValueError("选项列表不能为空")
    items = tuple(options)
    if len({item.key for item in items}) != len(items):
        raise ValueError("选项 key 不得重复")
    reserved = {"up", "down", "enter", "escape", "c-c"}
    shortcut_keys = [shortcut.key for shortcut in shortcuts]
    if len(set(shortcut_keys)) != len(shortcut_keys) or any(
        key in reserved for key in shortcut_keys
    ):
        raise ValueError("快捷键不得重复或覆盖导航键")

    focus_key = initial_key if initial_key is not None else current_key
    focused = next((i for i, item in enumerate(items) if item.key == focus_key), 0)
    message = ""
    keys = KeyBindings()

    def render() -> StyleAndTextTuples:
        fragments: StyleAndTextTuples = [("class:title", title + "\n")]
        if subtitle:
            fragments.append(("class:hint", subtitle + "\n"))
        fragments.append(("", "\n"))
        for index, item in enumerate(items):
            focused_style = "class:focused" if index == focused else ""
            pointer = "›" if index == focused else " "
            current = f"  [{current_label}]" if item.key == current_key else ""
            fragments.append((focused_style, f" {pointer} {item.label}"))
            if item.description:
                fragments.append((item.description_style, f"  {item.description}"))
            fragments.append((focused_style, current + "\n"))
            if item.details:
                fragments.append(("class:hint", f"   {item.details}\n"))
        shortcut_hint = "".join(
            f"  {shortcut.key} {shortcut.label}" for shortcut in shortcuts
        )
        fragments.extend(
            [
                (
                    "class:hint",
                    f"\n↑/↓ 选择  回车 确认高亮项{shortcut_hint}  Esc 取消\n",
                ),
                ("class:warning", message + "\n"),
            ]
        )
        return fragments

    @keys.add("up")
    def move_up(_event: KeyPressEvent) -> None:
        nonlocal focused, message
        focused = (focused - 1) % len(items)
        message = ""

    @keys.add("down")
    def move_down(_event: KeyPressEvent) -> None:
        nonlocal focused, message
        focused = (focused + 1) % len(items)
        message = ""

    @keys.add("enter")
    def confirm(event: KeyPressEvent) -> None:
        nonlocal message
        item = items[focused]
        if item.blocked_reason:
            message = f"无法确认：{item.blocked_reason}。请选择其它项或按 Esc 取消。"
            return
        event.app.exit(result=item)

    def bind_shortcut(shortcut: MenuShortcut) -> None:
        @keys.add(shortcut.key)
        def invoke(event: KeyPressEvent) -> None:
            event.app.exit(result=replace(items[focused], action=shortcut.action))

    for shortcut in shortcuts:
        bind_shortcut(shortcut)

    @keys.add("escape")
    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    return Application(
        layout=Layout(Window(FormattedTextControl(render), always_hide_cursor=True)),
        key_bindings=keys,
        style=Style.from_dict(
            {
                "title": "bold ansicyan",
                "focused": "reverse bold",
                "hint": "ansibrightblack",
                "warning": "ansiyellow",
            }
        ),
        full_screen=False,
        erase_when_done=True,
        input=input,
        output=output,
    )


def is_interactive() -> bool:
    """判断当前是否为可交互终端。

    Returns:
        ``stdin`` 与 ``stdout`` 都是 TTY 时为 ``True``。
    """
    import sys

    return sys.stdin.isatty() and sys.stdout.isatty()


__all__ = [
    "MenuOption",
    "MenuShortcut",
    "build_selection_menu",
    "is_interactive",
]
