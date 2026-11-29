"""
CLI 命令定义

本模块组装 ``identityv`` 的全部命令与子命令组，并作为 Typer 应用的唯一定义处
（``main.py`` 仅做入口转发）。

约定：

* 所有子命令组使用 :func:`typer.Typer` 的 ``no_args_is_help=True``，直接执行
  ``identityv account`` 会打印帮助而不是报错。
* 业务异常统一为 :class:`~identityv_cli_manager.exceptions.IDVError`，通过
  :func:`_cli_errors` 上下文管理器转换成用户可读的单行提示，退出码为 1。
* 面向用户的文案统一经 :func:`identityv_cli_manager.i18n.t` 输出，便于多语言切换。
"""

import asyncio
import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

import typer
from rich import print as rprint
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .accounts import AccountManager
from .accounts.gacha import extract_gacha_urls, open_url, scan_gacha_logs
from .config.manager import ConfigManager
from .exceptions import IDVError
from .i18n import set_language, t
from .launcher import LauncherManager, LaunchPlan
from .launcher.manager import MIN_FREE_BYTES
from .resources.manager import ResourceManager
from .resources.models import ResourceServer
from .resources.predownload import PredownloadManager
from .resources.tiers import (
    TIER_NAMES,
    TIER_ORDER,
    ResourceTierManager,
    normalize_tier,
)
from .resources.transports import LocalIndexTransport
from .servers import (
    ChannelSwitcher,
    CheckoutResult,
    ServerManager,
    SwitchMode,
)
from .utils.logger import get_logger, setup_logging
from .utils.network import probe_url
from .utils.system import SystemManager
from .utils.updater import (
    STATUS_UNKNOWN,
    build_upgrade_hint,
    check_latest_version,
)
from .utils.version import get_version

logger = get_logger(__name__)
console = Console()

# --------------------------------------------------------------------------- #
# 应用与子命令组
# --------------------------------------------------------------------------- #

app = typer.Typer(
    name="identityv",
    help=t("cli.app.help", default="第五人格游戏多渠道服和多账号管理工具"),
    add_completion=False,
    no_args_is_help=True,
)
account_app = typer.Typer(
    help=t("cli.group.account", default="账号管理"), no_args_is_help=True
)
server_app = typer.Typer(
    help=t("cli.group.server", default="渠道服管理"), no_args_is_help=True
)
resource_app = typer.Typer(
    help=t("cli.group.resource", default="资源管理"), no_args_is_help=False
)
launch_app = typer.Typer(help=t("cli.group.launch", default="启动管理"))
config_app = typer.Typer(
    help=t("cli.group.config", default="配置管理"), no_args_is_help=True
)
plugin_app = typer.Typer(
    help=t("cli.group.plugin", default="插件管理"), no_args_is_help=True
)
gacha_app = typer.Typer(
    help=t("cli.group.gacha", default="抽卡记录"), no_args_is_help=False
)

app.add_typer(account_app, name="account")
app.add_typer(server_app, name="server")
app.add_typer(resource_app, name="resource")
app.add_typer(launch_app, name="launch")
app.add_typer(config_app, name="config")
app.add_typer(plugin_app, name="plugin")
app.add_typer(gacha_app, name="gacha")


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #


def _ok(message: str) -> None:
    """打印成功提示。

    Args:
        message: 提示内容。
    """
    rprint(f"[green]✓[/green] {message}")


def _warn(message: str) -> None:
    """打印警告提示。

    Args:
        message: 提示内容。
    """
    rprint(f"[yellow]![/yellow] {message}")


def _fail(message: str, code: int = 1) -> NoReturn:
    """打印错误并终止进程。

    Args:
        message: 错误内容。
        code: 退出码。

    Raises:
        typer.Exit: 始终抛出，携带给定退出码。
    """
    rprint(f"[red]✗[/red] {message}")
    raise typer.Exit(code)


@contextmanager
def _cli_errors(action: str) -> Iterator[None]:
    """把业务异常转换为用户可读的提示。

    Args:
        action: 正在执行的动作描述，用于日志前缀。

    Yields:
        None：业务代码块。
    """
    try:
        yield
    except IDVError as exc:
        logger.error("%s 失败: %s", action, exc.user_message())
        rprint(
            f"[red]✗[/red] {action}"
            f"{t('cli.common.failed_suffix', default='失败')}: {exc.user_message()}"
        )
        raise typer.Exit(1) from None
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        rprint(t("cli.common.cancelled", default="已取消"))
        raise typer.Exit(130) from None


def _json_out(data: Any) -> None:
    """以 JSON 形式输出数据。

    直接写标准输出而不经 Rich，避免长行被按终端宽度折行而破坏 JSON 结构
    （折行后的内容无法被 ``jq`` 等工具解析）。

    Args:
        data: 支持 ``model_dump`` 的对象、对象列表或普通可序列化对象。
    """
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json")
    elif isinstance(data, (list, tuple)):
        data = [
            item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            for item in data
        ]
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _table(*columns: str) -> Table:
    """创建一个带表头的 Rich 表格。

    Args:
        *columns: 列标题。

    Returns:
        配置好的 :class:`rich.table.Table`。
    """
    table = Table(show_header=True, header_style="bold magenta")
    for column in columns:
        table.add_column(column)
    return table


# --------------------------------------------------------------------------- #
# 顶层回调
# --------------------------------------------------------------------------- #


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    path: str | None = typer.Option(
        None, "--path", "-p", help="游戏安装目录；指定后记住为默认目录"
    ),
    version: bool = typer.Option(
        False, "--version", "-V", help="显示版本信息", is_eager=True
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="详细输出"),
    lang: str | None = typer.Option(
        None, "--lang", help="输出语言，例如 zh-CN / en-US"
    ),
) -> None:
    """第五人格命令行管理器。

    Args:
        ctx: Typer 上下文，用于在子命令之间传递游戏目录。
        path: 游戏安装目录；指定后会写入配置并长期生效。
        version: 是否只打印版本号。
        verbose: 是否把日志同时输出到终端。
        lang: 覆盖配置中的输出语言。
    """
    if version:
        rprint(f"[bold green]Identity V CLI Manager[/bold green] {get_version()}")
        raise typer.Exit()

    manager = ConfigManager()
    app_config = manager.get_app_config()
    try:
        set_language(lang or app_config.language)
    except IDVError as exc:  # pragma: no cover - 配置损坏时仍然可用
        logger.warning("语言初始化失败，回退默认: %s", exc)

    ctx.ensure_object(dict)
    game_path = (
        Path(app_config.game_path).expanduser() if app_config.game_path else None
    )
    if path:
        resolved = Path(path).expanduser().resolve()
        if str(resolved) != str(game_path or ""):
            app_config.game_path = str(resolved)
            manager.save_config()
            _warn(f"默认游戏目录已更新为 {resolved}")
        game_path = resolved
    ctx.obj["game_path"] = game_path

    if verbose:
        setup_logging(level="DEBUG", console=True, force=True)
        _warn(t("cli.common.verbose_on", default="详细输出模式已启用"))


@app.command("help")
def help_command() -> None:
    """显示命令总览。"""
    table = Table(show_header=False, box=None)
    table.add_column("命令", style="cyan")
    table.add_column("描述", style="white")
    for cmd, desc in (
        ("account", "账号管理"),
        ("server", "渠道服管理"),
        ("resource", "画质档位资源包管理"),
        ("launch", "启动管理"),
        ("config", "配置管理"),
        ("plugin", "插件管理"),
        ("gacha", "抽卡记录"),
        ("checkout", "秒级切换渠道服"),
        ("sync", "校验并修复游戏文件"),
        ("download", "下载客户端并选择档位"),
        ("predownload", "下载 / 应用增量更新包"),
        ("log", "提取抽卡记录链接"),
        ("update", "更新工具自身"),
        ("diagnose", "系统诊断"),
        ("status", "状态检查"),
    ):
        table.add_row(f"[bold]{cmd}[/bold]", desc)
    console.print(
        Panel(table, title=t("cli.help.title", default="可用命令"), border_style="blue")
    )


# --------------------------------------------------------------------------- #
# 账号管理
# --------------------------------------------------------------------------- #


@account_app.command("add")
def account_add(
    username: str = typer.Option(..., "--username", "-u", help="用户名"),
    password: str = typer.Option(
        ..., "--password", "-p", help="密码", prompt=True, hide_input=True
    ),
    server: str = typer.Option("official", "--server", "-s", help="渠道服"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """添加账号。"""
    with _cli_errors("账号添加"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        account = manager.create_account(username, server, password)
        _ok(f"账号添加成功: {account.username} ({account.display_id()})")


@account_app.command("list")
def account_list(
    server: str | None = typer.Option(None, "--server", "-s", help="仅显示该渠道服"),
    fmt: str = typer.Option("table", "--format", "-f", help="输出格式: table | json"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """列出账号。"""
    with _cli_errors("列出账号"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        accounts = manager.list_accounts(server)
        if fmt == "json":
            _json_out(accounts)
            return
        if not accounts:
            _warn("暂无账号")
            return
        table = _table("账号ID", "用户名", "渠道服", "当前", "最后登录")
        for acc in accounts:
            table.add_row(
                acc.display_id(),
                acc.username,
                acc.server,
                "★" if acc.is_current else "",
                acc.last_login.strftime("%Y-%m-%d %H:%M")
                if acc.last_login
                else "从未登录",
            )
        console.print(table)


@account_app.command("switch")
def account_switch(
    account_id: str = typer.Argument(..., help="账号ID"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """切换当前账号。"""
    with _cli_errors("账号切换"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        if manager.switch_account(account_id):
            _ok("账号切换成功")
        else:
            _fail(f"账号不存在: {account_id}")


@account_app.command("remove")
def account_remove(
    account_id: str = typer.Argument(..., help="账号ID"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过确认"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """删除账号。"""
    if not force and not typer.confirm(f"确定要删除账号 {account_id} 吗？"):
        raise typer.Exit(0)
    with _cli_errors("账号删除"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        if manager.remove_account(account_id):
            _ok("账号删除成功")
        else:
            _fail(f"账号不存在: {account_id}")


@account_app.command("status")
def account_status(
    account_id: str | None = typer.Argument(None, help="账号ID，省略则显示当前账号"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """查看账号状态。"""
    with _cli_errors("查询账号状态"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        account = (
            manager.get_account(account_id)
            if account_id
            else manager.get_current_account()
        )
        if account is None:
            _fail("未找到账号")
        panel = Panel(
            f"[cyan]账号ID:[/cyan] {account.id}\n"
            f"[green]用户名:[/green] {account.username}\n"
            f"[yellow]渠道服:[/yellow] {account.server}\n"
            f"[white]当前账号:[/white] {'是' if account.is_current else '否'}\n"
            f"[blue]最后登录:[/blue] "
            f"{account.last_login.strftime('%Y-%m-%d %H:%M:%S') if account.last_login else '从未登录'}",
            title="账号状态",
            border_style="blue",
        )
        console.print(panel)


@account_app.command("login")
def account_login(
    account_id: str = typer.Argument(..., help="账号ID"),
    server: str | None = typer.Option(None, "--server", "-s", help="目标渠道服"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """登录账号（写入登录态供启动器使用）。"""
    with _cli_errors("账号登录"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        result = manager.login(account_id, server)
        if result.success:
            _ok(f"{result.username} 登录 {result.server} 成功")
        else:
            _fail(result.message or "登录失败")


@account_app.command("logout")
def account_logout(
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """登出当前账号（清除登录态与配置中的当前账号）。"""
    with _cli_errors("账号登出"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        account = manager.get_current_account()
        session = manager.get_session()
        if account is None and session is None:
            _warn(t("cli.account.logout.none", default="当前没有登录的账号"))
            return
        manager.logout()
        name = account.username if account else (session.username if session else "")
        _ok(
            t(
                "cli.account.logout.success",
                default="已登出账号: {username}",
                username=name,
            )
        )


@account_app.command("export")
def account_export(
    path: str = typer.Argument(..., help="导出目标文件路径"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """加密导出全部账号为单文件。"""
    with _cli_errors("导出账号"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        accounts = manager.list_accounts()
        if not accounts:
            _fail(t("cli.account.export.empty", default="没有可导出的账号"))
        target = manager.export_accounts(path)
        _ok(
            t(
                "cli.account.export.success",
                default="已导出 {count} 个账号到 {path}",
                count=len(accounts),
                path=target,
            )
        )


@account_app.command("import")
def account_import(
    path: str = typer.Argument(..., help="待导入的导出文件路径"),
    force: bool = typer.Option(False, "--force", "-f", help="覆盖已存在的账号"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """从加密导出文件导入并合并账号。"""
    with _cli_errors("导入账号"):
        manager = AccountManager(ConfigManager(config) if config else ConfigManager())
        report = manager.import_accounts(path, force=force)
        for detail in report.details:
            rprint(f"  [dim]{detail}[/dim]")
        if report.total == 0:
            _warn(t("cli.account.import.empty", default="导出文件中没有账号"))
            return
        _ok(
            t(
                "cli.account.import.success",
                default="导入完成：新增 {imported}，覆盖 {overwritten}，跳过 {skipped}",
                imported=report.imported,
                overwritten=report.overwritten,
                skipped=report.skipped,
            )
        )


# --------------------------------------------------------------------------- #
# 渠道服管理
# --------------------------------------------------------------------------- #


@server_app.command("list")
def server_list(
    fmt: str = typer.Option("table", "--format", "-f", help="输出格式: table | json"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """列出渠道服。"""
    with _cli_errors("列出渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        servers = manager.list_servers()
        if fmt == "json":
            _json_out(servers)
            return
        if not servers:
            _warn("暂无渠道服")
            return
        table = _table("名称", "状态", "版本", "地区", "默认", "地址")
        for srv in servers:
            color = "green" if srv.status == "active" else "red"
            table.add_row(
                srv.name,
                f"[{color}]{srv.status}[/{color}]",
                srv.version,
                srv.region,
                "★" if srv.is_default else "",
                srv.endpoint or "-",
            )
        console.print(table)


@server_app.command("current")
def server_current(
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示当前渠道服。"""
    with _cli_errors("查询当前渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        current = manager.get_current_server()
        if current is None:
            _warn("未设置当前渠道服")
            return
        rprint(f"[cyan]当前渠道服:[/cyan] {current.name} ({current.version})")


@server_app.command("detect")
def server_detect(
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """探测各渠道服延迟并推荐最优。"""
    with _cli_errors("探测渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        results = asyncio.run(manager.probe_all())
        if not results:
            _warn("没有可探测的渠道服")
            return
        table = _table("名称", "状态", "延迟(ms)", "在线玩家")
        for name, status in sorted(results.items()):
            ping = "超时" if status.ping == float("inf") else f"{status.ping:.1f}"
            color = "green" if status.status != "offline" else "red"
            table.add_row(
                name, f"[{color}]{status.status}[/{color}]", ping, str(status.players)
            )
        console.print(table)
        best = asyncio.run(manager.detect_current_server())
        if best:
            _ok(f"推荐渠道服: {best}")
        else:
            _warn("未能探测到可用渠道服（离线环境下属正常）")


@server_app.command("switch")
def server_switch(
    server_name: str = typer.Argument(..., help="渠道服名称"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过确认"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """切换当前渠道服。"""
    if not force and not typer.confirm(f"确定要切换到 {server_name} 吗？"):
        raise typer.Exit(0)
    with _cli_errors("渠道服切换"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        if manager.switch_server(server_name):
            _ok(f"已切换到 {server_name}")
        else:
            _fail(f"渠道服不存在: {server_name}")


def _show_server(manager: ServerManager, server_name: str) -> None:
    """打印单个渠道服的详情面板。

    Args:
        manager: 渠道服管理器。
        server_name: 渠道服名称。
    """
    server = manager.get_server(server_name)
    if server is None:
        _fail(f"未找到渠道服: {server_name}")
    last_check = (
        server.last_check.strftime("%Y-%m-%d %H:%M:%S")
        if server.last_check
        else "尚未探测"
    )
    ping = "未知" if server.ping is None else f"{server.ping:.1f} ms"
    console.print(
        Panel(
            f"[cyan]名称:[/cyan] {server.name}\n"
            f"[green]状态:[/green] {server.status}\n"
            f"[yellow]版本:[/yellow] {server.version}\n"
            f"[white]地区:[/white] {server.region}\n"
            f"[blue]地址:[/blue] {server.endpoint or '-'}\n"
            f"[magenta]延迟:[/magenta] {ping}\n"
            f"[magenta]最近探测:[/magenta] {last_check}",
            title=f"渠道服信息 - {server.name}",
            border_style="blue",
        )
    )


@server_app.command("show")
def server_show(
    server_name: str = typer.Argument(..., help="渠道服名称"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示渠道服详情。"""
    with _cli_errors("显示渠道服信息"):
        _show_server(
            ServerManager(ConfigManager(config) if config else ConfigManager()),
            server_name,
        )


@server_app.command("info")
def server_info(
    server_name: str = typer.Argument(..., help="渠道服名称"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """``server show`` 的别名。"""
    server_show(server_name, config)


@server_app.command("add")
def server_add(
    name: str = typer.Argument(..., help="渠道服名称"),
    endpoint: str = typer.Option("", "--endpoint", "-e", help="接口地址"),
    region: str = typer.Option("CN", "--region", "-r", help="地区"),
    version: str = typer.Option("1.0.0", "--version", help="版本号"),
    is_default: bool = typer.Option(False, "--default", help="设为默认渠道服"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """新增渠道服。"""
    with _cli_errors("新增渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        server = manager.add_server(
            name=name,
            endpoint=endpoint,
            region=region,
            version=version,
            is_default=is_default,
        )
        _ok(f"渠道服已添加: {server.name}")


@server_app.command("remove")
def server_remove(
    name: str = typer.Argument(..., help="渠道服名称"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过确认"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """删除渠道服。"""
    if not force and not typer.confirm(f"确定要删除渠道服 {name} 吗？"):
        raise typer.Exit(0)
    with _cli_errors("删除渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        if manager.remove_server(name):
            _ok(f"渠道服已删除: {name}")
        else:
            _fail(f"渠道服不存在: {name}")


@server_app.command("set-default")
def server_set_default(
    name: str = typer.Argument(..., help="渠道服名称"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """设置默认渠道服。"""
    with _cli_errors("设置默认渠道服"):
        manager = ServerManager(ConfigManager(config) if config else ConfigManager())
        if manager.set_default(name):
            _ok(f"默认渠道服已设置为 {name}")
        else:
            _fail(f"渠道服不存在: {name}")


# --------------------------------------------------------------------------- #
# 秒级渠道服切换（checkout / sync / download）
# --------------------------------------------------------------------------- #


def _switcher(config: str | None) -> ChannelSwitcher:
    """构造绑定了配置的渠道服切换器。

    Args:
        config: 自定义配置文件路径；为 ``None`` 时使用默认路径。

    Returns:
        配置好的 :class:`ChannelSwitcher` 实例。
    """
    return ChannelSwitcher(ConfigManager(config) if config else ConfigManager())


def _game_dir(ctx: typer.Context, config: str | None) -> Path:
    """解析当前命令应使用的游戏目录。

    Args:
        ctx: Typer 上下文（可能携带全局 ``--path``）。
        config: 自定义配置文件路径。

    Returns:
        解析后的游戏目录。
    """
    override = None
    if ctx.obj:
        override = ctx.obj.get("game_path")
    return _switcher(config).resolve_game_dir(override)


def _interactive() -> bool:
    """判断当前是否为可交互终端（惰性导入菜单依赖）。

    Returns:
        ``stdin`` 与 ``stdout`` 都是 TTY 时为 ``True``。
    """
    from .menu import is_interactive

    return is_interactive()


def _run_menu(application: Any) -> Any:
    """运行菜单并在中断时返回 ``None``。

    Args:
        application: :func:`build_selection_menu` 构造的应用。

    Returns:
        选中的菜单项；取消或中断时为 ``None``。
    """
    try:
        return application.run()
    except (EOFError, KeyboardInterrupt):  # pragma: no cover - 交互中断
        return None


def _select_server(config: str | None, *, title: str) -> str | None:
    """交互选择渠道服。

    Args:
        config: 自定义配置文件路径。
        title: 菜单标题。

    Returns:
        渠道服名称；取消时为 ``None``。
    """
    from .menu import MenuOption, build_selection_menu

    manager = ConfigManager(config) if config else ConfigManager()
    servers = manager.list_servers()
    current = manager.get_app_config().server
    if not servers:
        return None
    selected = _run_menu(
        build_selection_menu(
            [
                MenuOption(
                    key=srv.name,
                    label=srv.name,
                    description=srv.endpoint or srv.region,
                )
                for srv in servers
            ],
            current,
            title=title,
            current_label="当前渠道服",
        )
    )
    return selected.key if selected is not None else None


def _select_tier(current: str | None, *, title: str) -> str | None:
    """交互选择画质档位。

    Args:
        current: 当前默认档位。
        title: 菜单标题。

    Returns:
        档位标识；取消时为 ``None``。
    """
    from .menu import MenuOption, build_selection_menu

    selected = _run_menu(
        build_selection_menu(
            [
                MenuOption(key=tier, label=f"{tier.upper()} · {TIER_NAMES[tier]}")
                for tier in TIER_ORDER
            ],
            current,
            title=title,
            current_label="默认档位",
        )
    )
    return selected.key if selected is not None else None


def _tier_manager(
    config: str | None, game_dir: str | Path | None = None
) -> ResourceTierManager:
    """构造画质档位管理器。

    Args:
        config: 自定义配置文件路径。
        game_dir: 游戏目录；``None`` 时按配置解析。

    Returns:
        :class:`ResourceTierManager` 实例。
    """
    return ResourceTierManager(
        ConfigManager(config) if config else ConfigManager(),
        game_dir=game_dir,
    )


def _print_tier_table(manager: ResourceTierManager) -> None:
    """打印档位状态表。

    Args:
        manager: 画质档位管理器。
    """
    table = _table("档位", "状态", "版本", "文件数", "大小", "默认")
    for status in manager.statuses():
        state = (
            "[green]已安装[/green]" if status.installed else "[yellow]未安装[/yellow]"
        )
        table.add_row(
            f"{status.tier.upper()} · {status.label}",
            state,
            status.version or "—",
            str(status.files),
            str(status.size),
            "●" if status.active else "",
        )
    console.print(table)


def _remind_tiers(manager: ResourceTierManager) -> None:
    """在下载/切换后提醒未安装任何档位。

    Args:
        manager: 画质档位管理器。
    """
    message = manager.reminder()
    if message:
        _warn(message)


def _print_checkout_result(result: CheckoutResult) -> None:
    """打印一次切换的结果。

    Args:
        result: 切换结果。
    """
    if not result.success:
        _fail(result.error or "切换失败")
    mode_labels = {
        SwitchMode.CACHE: "缓存恢复",
        SwitchMode.DOWNLOAD: "下载",
        SwitchMode.ROLLBACK: "回滚",
        SwitchMode.NOOP: "无需切换",
    }
    _ok(
        f"已切换到 {result.target}"
        f"（模式：{mode_labels.get(result.mode, result.mode.value)}）"
    )
    if result.previous and result.previous != result.target:
        rprint(f"[dim]切换前渠道服: {result.previous}[/dim]")
    if result.restored_files:
        rprint(f"[dim]从缓存恢复 {result.restored_files} 个文件[/dim]")
    if result.downloaded_files:
        rprint(f"[dim]下载 {result.downloaded_files} 个文件[/dim]")
    if result.cache_reset:
        _warn("检测到大版本变化，已重置差异缓存")


@app.command("checkout")
def channel_checkout(
    ctx: typer.Context,
    server: str | None = typer.Argument(None, help="目标渠道服；省略进入选择菜单"),
    directory: str | None = typer.Option(
        None, "--path", "-p", help="游戏目录；缺省读取配置"
    ),
    force_sync: bool = typer.Option(
        False, "--force-sync", help="跳过缓存，强制走全量下载"
    ),
    force: bool = typer.Option(False, "--force", help="跳过下载空间预检查"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """秒级切换渠道服（优先本地差异缓存）。"""
    with _cli_errors("切换渠道服"):
        if server is None:
            if not _interactive():
                _fail("非交互环境请指定渠道服，例如 identityv checkout bserver")
            server = _select_server(config, title="切换渠道服")
            if server is None:
                raise typer.Exit(0)
        _ = force
        switcher = _switcher(config)
        target_dir = switcher.resolve_game_dir(directory or ctx.obj.get("game_path"))
        switcher.remember_game_dir(target_dir)
        result = switcher.checkout(server, target_dir, force_sync=force_sync)
        _print_checkout_result(result)
        if result.success:
            _remind_tiers(_tier_manager(config, target_dir))


@app.command("sync")
def channel_sync(
    ctx: typer.Context,
    directory: str | None = typer.Option(
        None, "--path", "-p", help="游戏目录；缺省读取配置"
    ),
    repair: bool = typer.Option(False, "--repair", help="从缓存修复损坏/缺失文件"),
    force: bool = typer.Option(False, "--force", help="跳过修复前的磁盘空间检查"),
    check_new: bool = typer.Option(
        False, "--new", help="校验并修复新版本文件状态（用于增量更新应用后）"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """全量校验游戏文件，报告（可选修复）损坏与缺失。"""
    with _cli_errors("校验资源"):
        options: dict[str, Any] = {"repair": repair or check_new}
        if force:
            options["force"] = True
        if check_new:
            options["check_new"] = True
        result = _switcher(config).sync(
            directory or ctx.obj.get("game_path"), **options
        )
        if not result.success:
            _fail(result.error or "校验失败")
        table = _table("检查项", "值")
        table.add_row("版本", result.version or "未知")
        table.add_row("文件总数", str(result.total_files))
        table.add_row("健康", str(result.healthy_files))
        table.add_row("损坏", str(len(result.corrupted_files)))
        table.add_row("缺失", str(len(result.missing_files)))
        table.add_row("已修复", str(len(result.repaired_files)))
        console.print(table)
        if result.cache_reset:
            _warn("检测到新版本，已重置差异缓存")
        for relative in result.corrupted_files:
            rprint(f"[yellow]! 损坏:[/yellow] {relative}")
        for relative in result.missing_files:
            rprint(f"[yellow]! 缺失:[/yellow] {relative}")
        if not result.corrupted_files and not result.missing_files:
            _ok("所有文件校验通过")


@app.command("download")
def channel_download(
    ctx: typer.Context,
    server: str | None = typer.Argument(None, help="目标渠道服；省略进入选择菜单"),
    tier: str = typer.Argument("hd", help="画质档位: sd / hd / uhd"),
    directory: str | None = typer.Option(
        None, "--path", "-p", help="下载目录；缺省读取配置"
    ),
    force: bool = typer.Option(False, "--force", help="跳过下载空间预检查"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """下载指定渠道服的客户端，并选择默认画质档位。"""
    with _cli_errors("下载客户端"):
        if server is None:
            if not _interactive():
                _fail(
                    "非交互环境请指定渠道服和档位，例如 identityv download bserver hd"
                )
            server = _select_server(config, title="下载客户端 · 1/2 选择渠道服")
            if server is None:
                raise typer.Exit(0)
            chosen = _select_tier("hd", title="下载客户端 · 2/2 选择画质档位")
            if chosen is None:
                raise typer.Exit(0)
            tier = chosen
        value = normalize_tier(tier)
        result = _switcher(config).download(
            server, directory or ctx.obj.get("game_path")
        )
        if not result.success:
            _fail(result.error or "下载失败")
        _ok(
            f"已下载 {len(result.files)} 个文件到 {result.game_dir}"
            f"（{result.total_size} 字节）"
        )
        tier_manager = _tier_manager(config, result.game_dir)
        if tier_manager.game_dir.is_dir():
            try:
                tier_manager.set_active(value)
            except IDVError as exc:  # pragma: no cover - 状态写入失败不致命
                logger.warning("记录默认档位失败: %s", exc)
        configured = tier_manager.config_manager.get_app_config().quality_packs.get(
            value
        )
        if configured:
            status = tier_manager.install(value, force_space=force)
            _ok(
                f"{value.upper()} 档位已安装：{status.files} 个文件，{status.size} 字节"
            )
        else:
            _warn(
                f"默认档位已选择 {value.upper()} · {TIER_NAMES[value]}，"
                f"但尚未配置档位包来源；可运行 identityv resource {value} --config-url <地址>"
            )


# --------------------------------------------------------------------------- #
# 资源管理
# --------------------------------------------------------------------------- #


def _resource_manager(
    config: str | None,
    *,
    source: str = "auto",
    game_dir: str | None = None,
) -> ResourceManager:
    """构造绑定了指定配置 / 目录 / 来源模式的资源管理器。

    Args:
        config: 自定义配置文件路径；``None`` 使用默认路径。
        source: 清单来源模式，见 ``ResourceManager.SOURCE_MODES``。
        game_dir: 显式指定的游戏目录。

    Returns:
        配置好的 :class:`ResourceManager` 实例。
    """
    config_manager = ConfigManager(config) if config else ConfigManager()
    return ResourceManager(config_manager, source=source, game_dir=game_dir)


@resource_app.callback(invoke_without_command=True)
def resource_entry(
    ctx: typer.Context,
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path 或 data_dir/game"
    ),
    force: bool = typer.Option(False, "--force", "-f", help="跳过磁盘空间检查"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """管理画质档位资源包（sd / hd / uhd）；不带子命令时进入档位菜单。"""
    if ctx.invoked_subcommand is not None:
        return
    _do_resource_menu(config, directory or ctx.obj.get("game_path"), force)


def _do_resource_menu(
    config: str | None, game_dir: str | Path | None, force: bool
) -> None:
    """展示档位菜单或状态表。

    Args:
        config: 自定义配置文件路径。
        game_dir: 游戏目录。
        force: 是否跳过磁盘空间检查。
    """
    from .menu import MenuOption, MenuShortcut, build_selection_menu

    manager = _tier_manager(config, game_dir)
    if not _interactive():
        _print_tier_table(manager)
        message = manager.reminder()
        if message:
            _warn(message)
        return

    focused: str | None = None
    while True:
        statuses = manager.statuses()
        options: list[MenuOption] = []
        for status in statuses:
            blocked = (
                None
                if status.installed
                else manager.space_shortage(status.tier, force=force)
            )
            description = (
                f"✓ 已安装 · v{status.version}" if status.installed else "× 未安装"
            )
            options.append(
                MenuOption(
                    key=status.tier,
                    label=f"{status.tier.upper()} · {status.label}",
                    description=description,
                    details=f"{status.files} 个文件 · {status.size} 字节",
                    blocked_reason=blocked,
                    description_style=(
                        "fg:ansigreen bold" if status.installed else "fg:ansired bold"
                    ),
                )
            )
        subtitle = f"游戏目录 {manager.game_dir}"
        if force:
            subtitle += " · --force 已跳过空间检查"
        selected = _run_menu(
            build_selection_menu(
                options,
                manager.active_tier,
                title="画质档位",
                subtitle=subtitle,
                initial_key=focused,
                shortcuts=[MenuShortcut("d", "删除高亮档位", "remove")],
            )
        )
        if selected is None:
            return
        status = next(item for item in statuses if item.tier == selected.key)
        if selected.action == "remove":
            focused = selected.key
            if not status.installed:
                _warn(f"{selected.key.upper()} 档位尚未安装")
                continue
            if typer.confirm(
                f"确定删除 {selected.key.upper()} · {status.label} 档位吗？\n"
                f"目录：{status.directory}\n"
                "将删除该目录内所有文件与安装登记；其它档位与公共资源保留。",
                default=False,
            ):
                try:
                    manager.remove(selected.key)
                    _ok(f"{selected.key.upper()} 档位已删除")
                except IDVError as exc:
                    _warn(exc.user_message())
            continue
        try:
            if not status.installed:
                result = manager.install(selected.key, force_space=force)
                _ok(
                    f"{selected.key.upper()} 档位已安装："
                    f"{result.files} 个文件，{result.size} 字节"
                )
            manager.select(selected.key)
            _ok(f"默认档位已设为 {selected.key.upper()} · {status.label}")
        except IDVError as exc:
            _warn(exc.user_message())
            continue
        return


def _resource_tier(
    tier: str,
    *,
    config_url: str | None,
    force_md5: bool,
    remove: bool,
    force: bool,
    directory: str | Path | None,
    config: str | None,
) -> None:
    """安装 / 修复 / 删除单个画质档位。

    Args:
        tier: 档位标识。
        config_url: 覆盖配置的档位包来源。
        force_md5: 是否强制重新校验 / 安装。
        remove: 是否删除档位。
        force: 是否跳过磁盘空间检查。
        directory: 游戏目录。
        config: 自定义配置文件路径。
    """
    with _cli_errors("管理画质档位"):
        value = normalize_tier(tier)
        manager = _tier_manager(config, directory)
        if remove:
            status = next(item for item in manager.statuses() if item.tier == value)
            if not status.installed:
                _fail(f"{value.upper()} 档位尚未安装")
            if not typer.confirm(
                f"确定删除 {value.upper()} · {status.label} 档位吗？\n"
                f"目录：{status.directory}\n"
                "将删除该目录内所有文件与安装登记；其它档位与公共资源保留。",
                default=False,
            ):
                raise typer.Exit(0)
            manager.remove(value)
            _ok(f"{value.upper()} 档位已删除")
            return
        status = manager.install(
            value,
            config_url=config_url,
            force_md5=force_md5,
            force_space=force,
        )
        manager.select(value)
        _ok(
            f"{value.upper()} · {status.label} 已就绪："
            f"v{status.version or 'local'}，{status.files} 个文件，{status.size} 字节"
        )


@resource_app.command("sd")
def resource_sd(
    config_url: str | None = typer.Option(
        None, "--config-url", help="覆盖配置的档位包来源（zip 直链或本地目录）"
    ),
    force_md5: bool = typer.Option(
        False, "--force-md5", help="忽略已安装校验结果，强制重新安装"
    ),
    remove: bool = typer.Option(False, "--remove", help="确认后删除该档位"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过磁盘空间检查"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """安装 / 管理 SD（流畅）画质档位。"""
    _resource_tier(
        "sd",
        config_url=config_url,
        force_md5=force_md5,
        remove=remove,
        force=force,
        directory=directory,
        config=config,
    )


@resource_app.command("hd")
def resource_hd(
    config_url: str | None = typer.Option(
        None, "--config-url", help="覆盖配置的档位包来源（zip 直链或本地目录）"
    ),
    force_md5: bool = typer.Option(
        False, "--force-md5", help="忽略已安装校验结果，强制重新安装"
    ),
    remove: bool = typer.Option(False, "--remove", help="确认后删除该档位"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过磁盘空间检查"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """安装 / 管理 HD（高清）画质档位。"""
    _resource_tier(
        "hd",
        config_url=config_url,
        force_md5=force_md5,
        remove=remove,
        force=force,
        directory=directory,
        config=config,
    )


@resource_app.command("uhd")
def resource_uhd(
    config_url: str | None = typer.Option(
        None, "--config-url", help="覆盖配置的档位包来源（zip 直链或本地目录）"
    ),
    force_md5: bool = typer.Option(
        False, "--force-md5", help="忽略已安装校验结果，强制重新安装"
    ),
    remove: bool = typer.Option(False, "--remove", help="确认后删除该档位"),
    force: bool = typer.Option(False, "--force", "-f", help="跳过磁盘空间检查"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """安装 / 管理 UHD（极致）画质档位。"""
    _resource_tier(
        "uhd",
        config_url=config_url,
        force_md5=force_md5,
        remove=remove,
        force=force,
        directory=directory,
        config=config,
    )


@resource_app.command("index")
def resource_index(
    directory: str = typer.Argument(..., help="待扫描的游戏目录", metavar="DIR"),
    output: str | None = typer.Option(
        None,
        "--output",
        "-o",
        help="清单输出路径；缺省为 <目录>/manifest.json",
    ),
    force: bool = typer.Option(False, "--force", "-f", help="目标已存在也强制重新生成"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """扫描本地目录生成资源清单（path / size / md5）。"""
    with _cli_errors("生成资源索引"):
        _ = _resource_manager(config)
        target_dir = Path(directory).expanduser()
        if not target_dir.is_dir():
            _fail(f"目录不存在: {target_dir}")
        manifest_path = (
            Path(output).expanduser() if output else target_dir / "manifest.json"
        )
        if manifest_path.exists() and not force:
            _fail(f"清单已存在（使用 --force 覆盖）: {manifest_path}")

        transport = LocalIndexTransport(
            directory=target_dir, manifest_path=manifest_path
        )
        server = ResourceServer(
            name="local",
            endpoint=str(target_dir),
            base_url=str(target_dir),
            current_version="",
            latest_version="",
        )
        manifest = asyncio.run(transport.fetch_manifest(server))
        if manifest is None:
            _fail("未在目录中发现任何可索引文件")
        if not LocalIndexTransport.save_manifest(manifest, manifest_path):
            _fail(f"清单写入失败: {manifest_path}")
        _ok(
            f"资源索引已生成: {manifest_path} "
            f"（{len(manifest.files)} 个文件，"
            f"{manifest.total_size} 字节）"
        )


@resource_app.command("check")
def resource_check(
    server: str | None = typer.Option(None, "--server", "-s", help="资源源名称"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path 或 data_dir/game"
    ),
    source: str = typer.Option(
        "auto", "--source", help="清单来源: auto | local | http"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """检查游戏资源完整性。"""
    with _cli_errors("检查资源"):
        manager = _resource_manager(config, source=source, game_dir=directory)
        result = asyncio.run(manager.check_resources(server))
        console.print(
            Panel(
                f"[white]文件总数:[/white] {result.total_files}\n"
                f"[green]正常文件:[/green] {result.healthy_files}\n"
                f"[red]损坏文件:[/red] {result.corrupted_files}\n"
                f"[yellow]缺失文件:[/yellow] {result.missing_files}",
                title="资源检查结果",
                border_style="blue",
            )
        )


@resource_app.command("verify")
def resource_verify(
    server: str | None = typer.Option(None, "--server", "-s", help="资源源名称"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path 或 data_dir/game"
    ),
    source: str = typer.Option(
        "auto", "--source", help="清单来源: auto | local | http"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """``resource check`` 的别名。"""
    resource_check(server, directory, source, config)


@resource_app.command("update")
def resource_update(
    server: str | None = typer.Option(None, "--server", "-s", help="资源源名称"),
    force: bool = typer.Option(False, "--force", "-f", help="强制全量更新"),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省取 app.game_path 或 data_dir/game"
    ),
    source: str = typer.Option(
        "auto", "--source", help="清单来源: auto | local | http"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """下载/更新游戏资源。"""
    with _cli_errors("更新资源"):
        manager = _resource_manager(config, source=source, game_dir=directory)
        result = asyncio.run(manager.update_resources(server, force))
        if result.success:
            _ok(f"资源更新完成：下载 {result.downloaded_files} 个文件")
        else:
            _fail(result.error or "资源更新失败")


@resource_app.command("clean")
def resource_clean(
    all_files: bool = typer.Option(False, "--all", "-a", help="清理全部缓存"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """清理缓存与临时文件。"""
    with _cli_errors("清理缓存"):
        manager = _resource_manager(config)
        if manager.clean_cache(all_files):
            _ok("缓存清理完成")
        else:
            _fail("缓存清理失败")


@resource_app.command("info")
def resource_info(
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示缓存与游戏目录信息。"""
    with _cli_errors("读取缓存信息"):
        manager = _resource_manager(config)
        info = manager.get_cache_info()
        table = _table("项目", "值")
        table.add_row("缓存目录", str(info.get("cache_dir", "-")))
        table.add_row("缓存文件数", str(info.get("cache_files", 0)))
        table.add_row(
            "缓存大小", str(info.get("cache_size_human", info.get("cache_size", 0)))
        )
        table.add_row("游戏目录", str(info.get("game_dir", "-")))
        table.add_row("游戏文件数", str(info.get("game_files", 0)))
        table.add_row(
            "游戏大小", str(info.get("game_size_human", info.get("game_size", 0)))
        )
        console.print(table)


@launch_app.callback(invoke_without_command=True)
def launch_entry(
    ctx: typer.Context,
    account: str | None = typer.Option(None, "--account", "-a", help="账号ID"),
    server: str | None = typer.Option(None, "--server", "-s", help="渠道服"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="透传游戏输出"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="只打印将执行的命令与环境变量，不真正启动"
    ),
    graphics: str | None = typer.Option(
        None, "--graphics", "-g", help="画质档位: sd / hd / uhd"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """启动游戏；不带子命令时直接执行 ``identityv launch``。

    Args:
        ctx: Typer 上下文，用于判断是否指定了子命令。
        account: 账号 ID。
        server: 渠道服。
        verbose: 是否透传子进程输出。
        dry_run: 是否只演练而不真正启动。
        graphics: 画质档位；为 ``None`` 时使用默认 ``hd``。
        config: 自定义配置文件路径。
    """
    if ctx.invoked_subcommand is not None:
        return
    _do_launch(account, server, verbose, dry_run, config, graphics)


@launch_app.command("start")
def launch_start(
    account: str | None = typer.Option(None, "--account", "-a", help="账号ID"),
    server: str | None = typer.Option(None, "--server", "-s", help="渠道服"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="透传游戏输出"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="只打印将执行的命令与环境变量，不真正启动"
    ),
    graphics: str | None = typer.Option(
        None, "--graphics", "-g", help="画质档位: sd / hd / uhd"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """启动游戏（等价于 ``identityv launch``）。"""
    _do_launch(account, server, verbose, dry_run, config, graphics)


def _do_launch(
    account: str | None,
    server: str | None,
    verbose: bool,
    dry_run: bool = False,
    config: str | None = None,
    graphics: str | None = None,
) -> None:
    """执行启动逻辑。

    Args:
        account: 账号 ID。
        server: 渠道服。
        verbose: 是否透传子进程输出。
        dry_run: 为 ``True`` 时只展示启动计划，不拉起进程。
        config: 自定义配置文件路径。
        graphics: 画质档位；为 ``None`` 时使用默认 ``hd``。
    """
    with _cli_errors("启动游戏"):
        launcher = LauncherManager(ConfigManager(config) if config else ConfigManager())
        result = launcher.launch(
            account, server, verbose, dry_run=dry_run, graphics=graphics
        )
        if dry_run:
            _show_launch_plan(launcher.last_plan)
            return
        if result.success:
            _ok(f"游戏已启动，进程ID: {result.process_id}")
        else:
            _fail(result.error_message or "游戏启动失败")


def _show_launch_plan(plan: LaunchPlan | None) -> None:
    """打印 dry-run 的启动计划。

    Args:
        plan: 启动计划；为 ``None`` 时提示未通过启动前检查。
    """
    if plan is None:
        _warn("未生成启动计划：启动前检查未通过")
        return
    console.print(
        Panel(
            "\n".join(
                [
                    f"[cyan]工作目录:[/cyan] {plan.working_dir or '-'}",
                    f"[cyan]可执行文件:[/cyan] {plan.game_path or '-'}",
                    f"[cyan]渠道服:[/cyan] {plan.server_name or '-'}",
                    f"[cyan]账号:[/cyan] {plan.account_id or '-'}",
                    "[cyan]命令行:[/cyan] " + " ".join(plan.command),
                    "[cyan]环境变量:[/cyan] "
                    + (
                        ", ".join(
                            f"{key}={value}" for key, value in plan.env_vars.items()
                        )
                        or "（无）"
                    ),
                ]
            ),
            title="启动计划（dry-run，未实际启动）",
            border_style="blue",
        )
    )


@launch_app.command("stop")
def launch_stop(
    force: bool = typer.Option(False, "--force", "-f", help="强制终止"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """停止游戏进程。"""
    with _cli_errors("停止游戏"):
        launcher = LauncherManager(ConfigManager(config) if config else ConfigManager())
        if launcher.stop_game(force):
            _ok("游戏进程已停止")
        else:
            _fail("停止游戏失败")


@launch_app.command("status")
def launch_status(
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示本次会话中游戏进程的状态。"""
    with _cli_errors("查询游戏状态"):
        launcher = LauncherManager(ConfigManager(config) if config else ConfigManager())
        status = launcher.get_game_status()
        if status.is_running:
            _ok(
                f"游戏运行中：PID {status.process_id}，"
                f"CPU {status.cpu_usage:.1f}%，内存 {status.memory_usage / 1024 / 1024:.1f} MB，"
                f"已运行 {status.running_time:.0f}s"
            )
        else:
            _warn("游戏未在本会话中运行")


# --------------------------------------------------------------------------- #
# 配置管理
# --------------------------------------------------------------------------- #


@config_app.command("show")
def config_show(
    key: str | None = typer.Option(None, "--key", "-k", help="仅显示指定配置项"),
    fmt: str = typer.Option("table", "--format", "-f", help="输出格式: table | json"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示配置。"""
    with _cli_errors("显示配置"):
        manager = ConfigManager(config) if config else ConfigManager()
        data = manager.get_config_dict()
        if key:
            node: Any = data
            # 支持三种写法：顶层键（servers/accounts）、带前缀的全路径（app.log_level）、
            # 以及省略 ``app.`` 的裸字段名（log_level）。
            parts = key.split(".")
            if parts[0] != "app" and key not in data:
                parts = ["app", *parts]
            for part in parts:
                if isinstance(node, dict) and part in node:
                    node = node[part]
                else:
                    _fail(f"配置项不存在: {key}")
            rprint(f"[cyan]{key}:[/cyan] {node}")
            return
        if fmt == "json":
            _json_out(data)
            return
        table = _table("配置项", "值")
        for field, value in data["app"].items():
            table.add_row(f"app.{field}", str(value))
        table.add_row("servers", f"{len(data['servers'])} 个渠道服")
        table.add_row("accounts", f"{len(data['accounts'])} 个账号")
        console.print(table)


@config_app.command("set")
def config_set(
    key: str = typer.Argument(..., help="配置键，例如 log_level"),
    value: str = typer.Argument(..., help="配置值"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """设置配置项。"""
    with _cli_errors("设置配置"):
        manager = ConfigManager(config) if config else ConfigManager()
        manager.set_config(key, value)
        _ok(f"配置已更新: {key} = {value}")


@config_app.command("unset")
def config_unset(
    key: str = typer.Argument(..., help="配置键"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """把配置项恢复为默认值。"""
    with _cli_errors("重置配置"):
        manager = ConfigManager(config) if config else ConfigManager()
        manager.unset_config(key)
        _ok(f"配置项已重置: {key}")


@config_app.command("reset")
def config_reset(
    force: bool = typer.Option(False, "--force", "-f", help="跳过确认"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """重置全部配置为默认值。"""
    if not force and not typer.confirm("确定要重置全部配置吗？"):
        raise typer.Exit(0)
    with _cli_errors("重置配置"):
        from .config.models import default_config

        manager = ConfigManager(config) if config else ConfigManager()
        manager.config = default_config()
        manager.save_config()
        _ok("配置已重置为默认值")


@config_app.command("export")
def config_export(
    path: str = typer.Argument(..., help="导出目标路径"),
    fmt: str = typer.Option("yaml", "--format", "-f", help="导出格式: yaml | json"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """导出配置。"""
    with _cli_errors("导出配置"):
        manager = ConfigManager(config) if config else ConfigManager()
        target = manager.export_config(path, fmt)
        _ok(f"配置已导出到 {target}")


@config_app.command("import")
def config_import(
    path: str = typer.Argument(..., help="待导入的配置文件路径"),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """导入配置。"""
    with _cli_errors("导入配置"):
        manager = ConfigManager(config) if config else ConfigManager()
        manager.import_config(path)
        _ok(f"配置已从 {path} 导入")


# --------------------------------------------------------------------------- #
# 插件管理
# --------------------------------------------------------------------------- #


def _plugin_manager(plugin_dir: str | None = None) -> Any:
    """惰性构造插件管理器。

    Args:
        plugin_dir: 自定义插件目录；为 ``None`` 时使用 ``~/.identityv_cli_manager/plugins``。

    Returns:
        :class:`identityv_cli_manager.plugins.PluginManager` 实例。
    """
    from .plugins import PluginManager

    return PluginManager(plugin_dir) if plugin_dir else PluginManager()


@plugin_app.command("list")
def plugin_list(
    fmt: str = typer.Option("table", "--format", "-f", help="输出格式: table | json"),
    plugin_dir: str | None = typer.Option(None, "--plugin-dir", help="插件目录"),
) -> None:
    """列出已安装插件。"""
    with _cli_errors("列出插件"):
        manager = _plugin_manager(plugin_dir)
        plugins = manager.list_plugins() if hasattr(manager, "list_plugins") else []
        if fmt == "json":
            _json_out(
                [
                    p.model_dump(mode="json") if hasattr(p, "model_dump") else p
                    for p in plugins
                ]
            )
            return
        if not plugins:
            _warn("未发现插件")
            return
        table = _table("名称", "版本", "状态", "描述")
        for plugin in plugins:
            table.add_row(
                getattr(plugin, "name", "-"),
                getattr(plugin, "version", "-"),
                "启用" if getattr(plugin, "enabled", False) else "禁用",
                getattr(plugin, "description", ""),
            )
        console.print(table)


@plugin_app.command("info")
def plugin_info(
    name: str = typer.Argument(..., help="插件名称"),
    plugin_dir: str | None = typer.Option(None, "--plugin-dir", help="插件目录"),
) -> None:
    """显示插件详情。"""
    with _cli_errors("读取插件信息"):
        manager = _plugin_manager(plugin_dir)
        plugin = manager.get_plugin(name)
        if plugin is None:
            _fail(f"插件不存在: {name}")
        _json_out(plugin)


@plugin_app.command("enable")
def plugin_enable(
    name: str = typer.Argument(..., help="插件名称"),
    plugin_dir: str | None = typer.Option(None, "--plugin-dir", help="插件目录"),
) -> None:
    """启用插件。"""
    with _cli_errors("启用插件"):
        if _plugin_manager(plugin_dir).enable_plugin(name):
            _ok(f"插件已启用: {name}")
        else:
            _fail(f"启用失败: {name}")


@plugin_app.command("disable")
def plugin_disable(
    name: str = typer.Argument(..., help="插件名称"),
    plugin_dir: str | None = typer.Option(None, "--plugin-dir", help="插件目录"),
) -> None:
    """禁用插件。"""
    with _cli_errors("禁用插件"):
        if _plugin_manager(plugin_dir).disable_plugin(name):
            _ok(f"插件已禁用: {name}")
        else:
            _fail(f"禁用失败: {name}")


# --------------------------------------------------------------------------- #
# 抽卡记录
# --------------------------------------------------------------------------- #


@gacha_app.callback(invoke_without_command=True)
def gacha_entry(
    ctx: typer.Context,
    game_dir: str | None = typer.Option(
        None, "--dir", "-p", help="游戏日志目录（默认按平台自动探测）"
    ),
    open_link: bool = typer.Option(False, "--open", "-o", help="在浏览器中打开链接"),
) -> None:
    """扫描游戏日志并导出抽卡记录链接；不带子命令时直接执行 ``identityv gacha``。

    Args:
        ctx: Typer 上下文，用于判断是否指定了子命令。
        game_dir: 日志目录；为 ``None`` 时按平台分支探测。
        open_link: 是否在默认浏览器中打开找到的链接。
    """
    if ctx.invoked_subcommand is not None:
        return
    _do_gacha(game_dir, open_link)


@gacha_app.command("scan")
def gacha_scan(
    game_dir: str | None = typer.Option(
        None, "--dir", "-p", help="游戏日志目录（默认按平台自动探测）"
    ),
    open_link: bool = typer.Option(False, "--open", "-o", help="在浏览器中打开链接"),
) -> None:
    """扫描游戏日志并导出抽卡记录链接（等价于 ``identityv gacha``）。"""
    _do_gacha(game_dir, open_link)


def _do_gacha(game_dir: str | None, open_link: bool) -> None:
    """执行抽卡记录扫描与可选打开。

    Args:
        game_dir: 日志目录；为 ``None`` 时按平台分支探测。
        open_link: 是否在默认浏览器中打开找到的链接。
    """
    with _cli_errors("扫描抽卡记录"):
        result = scan_gacha_logs(game_dir)
        if result.encrypted:
            _warn(
                t(
                    "cli.gacha.encrypted",
                    default="日志已被客户端加密，无法提取抽卡记录链接",
                )
            )
            return
        if not result.found:
            _warn(result.message or t("cli.gacha.none", default="未找到抽卡记录链接"))
            return
        table = _table("序号", "抽卡记录链接")
        for index, url in enumerate(result.urls, start=1):
            table.add_row(str(index), url)
        console.print(table)
        rprint(
            t(
                "cli.gacha.summary",
                default="共 {count} 条链接，扫描目录 {dir}（{files} 个文件）",
                count=len(result.urls),
                dir=result.log_dir,
                files=result.scanned_files,
            )
        )
        if open_link:
            opened = open_url(result.urls[0])
            if opened:
                _ok(t("cli.gacha.opened", default="已在浏览器中打开第一条链接"))
            else:
                _warn(
                    t(
                        "cli.gacha.open_failed",
                        default="无法调用默认浏览器，请手动复制链接打开",
                    )
                )


# --------------------------------------------------------------------------- #
# 工具自身更新 / 日志 / 增量包
# --------------------------------------------------------------------------- #


def _is_project_repo(path: Path) -> bool:
    """判断目录是否为本项目的源码仓库。

    Args:
        path: 候选目录。

    Returns:
        目录是 git 仓库且 origin 指向本项目时为 ``True``。
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    url = (result.stdout or "").lower()
    return "identityv-cli-manager" in url or "dwrgcli" in url


def _detect_source_repo() -> Path | None:
    """检测当前是否从源码仓库运行。

    Returns:
        源码仓库根目录；未检测到时返回 ``None``。
    """
    candidates = [Path.cwd(), Path(__file__).resolve().parents[2]]
    for candidate in candidates:
        if (candidate / ".git").exists() and _is_project_repo(candidate):
            return candidate
    return None


@app.command("update")
def update_tool() -> None:
    """更新工具自身（源码仓库 / uv tool / PyPI）。"""
    with _cli_errors("更新工具"):
        repo = _detect_source_repo()
        try:
            if repo is not None:
                _ok(f"检测到源码仓库: {repo}")
                rprint("[cyan]正在拉取最新代码...[/cyan]")
                subprocess.run(
                    ["git", "-C", str(repo), "pull"], check=True, timeout=300
                )
                rprint("[cyan]正在通过 uv 重新安装...[/cyan]")
                subprocess.run(
                    ["uv", "tool", "install", str(repo), "--force"],
                    check=True,
                    timeout=600,
                )
                _ok("源码更新完成")
                return
            if shutil.which("uv"):
                rprint("[cyan]正在通过 uv tool 升级...[/cyan]")
                subprocess.run(
                    ["uv", "tool", "upgrade", "identityv-cli-manager"],
                    check=True,
                    timeout=600,
                )
                _ok("uv 更新指令已执行")
                return
        except (OSError, subprocess.SubprocessError) as exc:
            raise IDVError(f"更新失败: {exc}") from exc
        _warn("无法识别安装环境，请手动执行：pip install -U identityv-cli-manager")


@app.command("log")
def gacha_log(
    ctx: typer.Context,
    open_browser: bool = typer.Option(
        False, "--open", "-o", help="在默认浏览器中打开第一条链接"
    ),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省读取配置"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """从游戏日志中提取抽卡记录链接（先在游戏内打开抽卡记录）。"""
    with _cli_errors("扫描抽卡记录"):
        game_dir = Path(directory).expanduser() if directory else _game_dir(ctx, config)
        log_file = game_dir / "Client" / "Saved" / "Logs" / "Client.log"
        urls: list[str] = []
        scanned = 0
        if log_file.is_file():
            scanned = 1
            try:
                text = log_file.read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                _fail(f"读取日志失败: {exc}")
            urls = extract_gacha_urls(text)
        if not urls:
            result = scan_gacha_logs(game_dir)
            if result.encrypted:
                _warn(
                    t(
                        "cli.gacha.encrypted",
                        default="日志已被客户端加密，无法提取抽卡记录链接",
                    )
                )
                return
            if not result.found:
                _warn(
                    result.message or t("cli.gacha.none", default="未找到抽卡记录链接")
                )
                return
            urls = result.urls
            scanned = result.scanned_files
        table = _table("序号", "抽卡记录链接")
        for index, url in enumerate(urls, start=1):
            table.add_row(str(index), url)
        console.print(table)
        rprint(
            t(
                "cli.gacha.summary",
                default="共 {count} 条链接，扫描目录 {dir}（{files} 个文件）",
                count=len(urls),
                dir=game_dir,
                files=scanned,
            )
        )
        if open_browser:
            if open_url(urls[0]):
                _ok(t("cli.gacha.opened", default="已在浏览器中打开第一条链接"))
            else:
                _warn(
                    t(
                        "cli.gacha.open_failed",
                        default="无法调用默认浏览器，请手动复制链接打开",
                    )
                )


def _do_incremental(
    ctx: typer.Context,
    action: str | None,
    apply_flag: bool,
    config_url: str | None,
    force: bool,
    directory: str | None,
    config: str | None,
) -> None:
    """执行增量包下载或应用。

    Args:
        ctx: Typer 上下文。
        action: 位置参数；仅接受 ``apply``。
        apply_flag: 是否应用已下载的增量包。
        config_url: 增量包配置地址。
        force: 是否强制重新下载。
        directory: 游戏目录。
        config: 自定义配置文件路径。
    """
    with _cli_errors("增量更新"):
        if action and action != "apply":
            _fail(f"未知的参数: {action}；应用增量包请使用 apply")
        manager = PredownloadManager(
            ConfigManager(config) if config else ConfigManager(),
            game_dir=directory or ctx.obj.get("game_path"),
        )
        if action == "apply" or apply_flag:
            if not typer.confirm(
                "确定要应用增量更新吗？\n这会修改现有游戏文件，请确认游戏已维护完成。",
                default=False,
            ):
                raise typer.Exit(0)
            state = manager.apply()
            _ok(
                f"已应用 {len(state.get('packs', []))} 个增量包"
                f"（版本 {state.get('version') or '未知'}）"
            )
            return
        state = manager.download(config_url=config_url, force=force)
        _ok(
            f"增量包下载完成：{len(state.get('packs', []))} 个，"
            f"版本 {state.get('version') or '未知'}"
        )
        for pack in state.get("packs", []):
            rprint(f"[dim]  {pack.get('name')} -> {pack.get('path')}[/dim]")
        rprint("[dim]维护结束后执行 identityv predownload --apply 应用更新[/dim]")


@app.command("predownload")
def predownload(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", "-f", help="强制重新下载"),
    action: str | None = typer.Argument(None, help="输入 'apply' 以应用已下载的增量包"),
    apply_flag: bool = typer.Option(False, "--apply", help="应用已下载的增量包"),
    config_url: str | None = typer.Option(
        None, "--config-url", help="覆盖自动获取的增量包配置地址"
    ),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省读取配置"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """下载或应用增量更新包。"""
    _do_incremental(ctx, action, apply_flag, config_url, force, directory, config)


@app.command("incremental", hidden=True)
def incremental(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", "-f", help="强制重新下载"),
    action: str | None = typer.Argument(None, help="输入 'apply' 以应用已下载的增量包"),
    apply_flag: bool = typer.Option(False, "--apply", help="应用已下载的增量包"),
    config_url: str | None = typer.Option(
        None, "--config-url", help="覆盖自动获取的增量包配置地址"
    ),
    directory: str | None = typer.Option(
        None, "--dir", "-d", help="游戏目录；缺省读取配置"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """``predownload`` 的隐藏别名。"""
    _do_incremental(ctx, action, apply_flag, config_url, force, directory, config)


# --------------------------------------------------------------------------- #
# 系统命令
# --------------------------------------------------------------------------- #


def _build_diagnose_report(
    manager: ConfigManager, system: SystemManager, launcher: LauncherManager
) -> dict[str, Any]:
    """组装系统诊断报告。

    在既有「系统信息 + 启动诊断」之外补充三类检查：

    * ``game_dir``：游戏目录可写性；
    * ``disk``：磁盘剩余空间；
    * ``key_file``：密钥文件权限（要求 ``0600``）；
    * ``servers``：渠道服配置完整性（逐个校验存在性）；
    * ``resource_sources``：资源源可达性（HEAD 探测，失败仅告警）。

    Args:
        manager: 配置管理器。
        system: 系统管理器。
        launcher: 启动管理器。

    Returns:
        可 JSON 序列化的诊断报告字典。
    """
    from .security.crypto import default_key_file

    app_config = manager.get_app_config()
    game_dir = Path(app_config.data_dir).expanduser() / "game"
    key_file = default_key_file()

    server_names = [srv.name for srv in manager.list_servers()]
    missing_servers = [
        name for name in server_names if manager.get_server_config(name) is None
    ]

    sources = ResourceManager(manager).resource_servers
    probes = [
        {
            "name": source.name,
            "endpoint": source.endpoint,
            **probe_url(source.endpoint),
        }
        for source in sources
    ]

    report: dict[str, Any] = {
        "version": get_version(),
        "system": system.get_system_info(),
        "config_path": str(manager.config_path),
        "servers": len(server_names),
        "accounts": len(manager.list_accounts()),
        "launch": launcher.diagnose_launch(),
        "memory": system.get_memory_info(),
        "game_dir": {
            "path": str(game_dir),
            "writable": system.is_writable(game_dir),
        },
        "disk": {
            "free_bytes": system.free_space_bytes(game_dir),
            "free_human": system._format_bytes(system.free_space_bytes(game_dir)),
            "required_bytes": MIN_FREE_BYTES,
            "sufficient": system.free_space_bytes(game_dir) >= MIN_FREE_BYTES,
        },
        "key_file": {
            "path": str(key_file),
            "mode_ok": system.key_file_mode_ok(key_file),
        },
        "server_config": {
            "total": len(server_names),
            "missing": missing_servers,
            "complete": not missing_servers,
        },
        "resource_sources": probes,
    }
    return report


@app.command("diagnose")
def diagnose_system(
    output: str | None = typer.Option(
        None, "--output", "-o", help="把诊断结果写入文件"
    ),
    json_output: bool = typer.Option(
        False, "--json", help="以 JSON 形式输出到标准输出"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """系统诊断：环境、配置与启动条件。"""
    with _cli_errors("系统诊断"):
        manager = ConfigManager(config) if config else ConfigManager()
        system = SystemManager()
        launcher = LauncherManager(manager, system)

        report = _build_diagnose_report(manager, system, launcher)

        if json_output:
            _json_out(report)
            return

        if output:
            from pathlib import Path

            Path(output).expanduser().write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            _ok(f"诊断报告已写入 {output}")
            return

        table = _table("检查项", "结果")
        for field, value in report["system"].items():
            table.add_row(f"system.{field}", str(value))
        for field, value in report["launch"].items():
            if field == "recommendations":
                continue
            if field == "checks":
                continue
            table.add_row(f"launch.{field}", str(value))
        console.print(table)

        checks = _table("检查项", "状态", "说明")
        for item in report["launch"]["checks"]["items"]:
            status = "[green]通过[/green]" if item["passed"] else "[red]未通过[/red]"
            checks.add_row(item["name"], status, item["message"])
        console.print(checks)

        for advice in report["launch"]["recommendations"] or []:
            _warn(str(advice))

        game_dir = report["game_dir"]
        if game_dir["writable"]:
            _ok(f"游戏目录可写: {game_dir['path']}")
        else:
            _warn(f"游戏目录不可写: {game_dir['path']}（建议检查权限或以管理员运行）")

        disk = report["disk"]
        if disk["sufficient"]:
            _ok(f"磁盘剩余空间充足: {disk['free_human']}")
        else:
            _warn(f"磁盘剩余空间不足: {disk['free_human']}（建议至少 10 GiB）")

        key_file = report["key_file"]
        if key_file["mode_ok"]:
            _ok(f"密钥文件权限合规: {key_file['path']}")
        else:
            _warn(
                f"密钥文件权限过宽: {key_file['path']}（建议 chmod 600 或删除后重建）"
            )

        server_config = report["server_config"]
        if server_config["complete"]:
            _ok(f"渠道服配置完整: {server_config['total']} 个渠道服")
        else:
            _warn(
                f"渠道服配置缺失: {server_config['missing']}（建议 identityv config reset 后重新添加）"
            )

        for probe in report["resource_sources"]:
            if probe["reachable"]:
                _ok(f"资源源可达: {probe['name']} ({probe['elapsed_ms']} ms)")
            else:
                _warn(
                    f"资源源不可达: {probe['name']} - {probe['error']}（不影响已有资源的使用）"
                )


def _read_game_version(game_dir: Path) -> str:
    """读取游戏版本号。

    优先读取 ``launcherDownloadConfig.json`` 的 ``version`` 字段，其次回落到
    游戏目录内的 version 文件。

    Args:
        game_dir: 游戏目录。

    Returns:
        版本号；未知时为空字符串。
    """
    config_file = game_dir / "launcherDownloadConfig.json"
    if config_file.is_file():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            version = str(data.get("version") or "").strip()
            if version:
                return version
    return ChannelSwitcher().read_version(game_dir)


@app.command("status")
def show_status(
    ctx: typer.Context,
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """显示游戏目录、版本、档位与运行状态。"""
    with _cli_errors("显示状态"):
        manager = ConfigManager(config) if config else ConfigManager()
        server = manager.get_current_server()
        account = manager.get_current_account()
        game_dir = _game_dir(ctx, config)
        tier_manager = _tier_manager(config, game_dir)
        tier = tier_manager.active_tier

        table = _table("项目", "值")
        table.add_row("版本", get_version())
        table.add_row("配置文件", str(manager.config_path))
        table.add_row("游戏目录", str(game_dir))
        table.add_row(
            "当前渠道服",
            f"{server.name} ({server.version})" if server else "未设置",
        )
        table.add_row("游戏版本", _read_game_version(game_dir) or "未知")
        table.add_row(
            "当前默认档位",
            f"{tier.upper()} · {TIER_NAMES[tier]}" if tier else "未选择",
        )
        table.add_row(
            "当前账号",
            f"{account.username} ({account.display_id()})" if account else "未设置",
        )
        table.add_row("渠道服数量", str(len(manager.list_servers())))
        table.add_row("账号数量", str(len(manager.list_accounts())))
        console.print(table)

        game = _detect_running_game(manager)
        if game is None:
            _warn("游戏未运行")
        else:
            _ok(
                f"游戏运行中：PID {game.get('pid')}，"
                f"进程名 {game.get('name')}，"
                f"已运行 {_format_seconds(float(game.get('running_seconds') or 0.0))}"
            )


def _detect_running_game(manager: ConfigManager) -> dict[str, Any] | None:
    """探测系统中是否已有游戏进程在运行。

    Args:
        manager: 配置管理器，用于解析游戏目录。

    Returns:
        首个匹配进程的信息字典；未运行时返回 ``None``。
    """
    from .utils.system import SystemManager

    launcher = LauncherManager(manager, SystemManager())
    processes = launcher.system_manager.find_game_processes()
    return processes[0] if processes else None


def _format_seconds(seconds: float) -> str:
    """把秒数格式化为易读时长。

    Args:
        seconds: 时长（秒）。

    Returns:
        形如 ``1小时2分3秒`` 的字符串。
    """
    from .i18n.datetime_utils import format_duration

    return format_duration(seconds)


@app.command("self-update")
def self_update(
    check_only: bool = typer.Option(
        False, "--check", help="只检查是否有新版本，不执行更新"
    ),
    config: str | None = typer.Option(None, "--config", help="自定义配置文件路径"),
) -> None:
    """检查并提示升级到最新版本。"""
    _ = config
    with _cli_errors("自更新"):
        info = check_latest_version()
        rprint(
            f"[cyan]当前版本:[/cyan] {info.current}\n"
            f"[cyan]最新版本:[/cyan] {info.latest or '未知（查询失败）'}"
        )
        if info.status == STATUS_UNKNOWN:
            _warn(
                t(
                    "cli.self_update.check_failed",
                    default="无法获取最新版本信息（可能处于离线环境），已跳过更新检查",
                )
            )
            return
        if not info.has_update:
            _ok(
                t(
                    "cli.self_update.up_to_date",
                    default="当前已是最新版本",
                )
            )
            return
        if check_only:
            _warn(
                t(
                    "cli.self_update.new_available",
                    default="发现新版本 {latest}，可执行 identityv self-update 升级",
                    latest=info.latest,
                )
            )
            return
        if info.is_prerelease:
            _warn(
                t(
                    "cli.self_update.prerelease",
                    default="最新版本 {latest} 为预发布版本，建议手动确认后再升级",
                    latest=info.latest,
                )
            )
            return
        for command in build_upgrade_hint():
            rprint(f"[green]➜[/green] {command}")


__all__ = ["app"]

if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
