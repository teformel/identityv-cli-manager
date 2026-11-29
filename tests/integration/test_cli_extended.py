"""CLI 扩展分支集成测试。

主流程已由 ``test_cli_flows.py`` 覆盖；本文件补齐剩余命令分支：
确认被拒绝、空配置、离线探测、``checkout`` / ``sync`` / ``download``
三件套、资源命令、启动 dry-run、插件 CRUD、抽卡扫描、诊断输出、
状态探测与自更新提示。所有外部 IO 都通过替身或临时目录隔离。
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from identityv_cli_manager import cli as cli_module
from identityv_cli_manager.accounts.gacha import GachaScanResult
from identityv_cli_manager.cli import app
from identityv_cli_manager.launcher.models import GameStatus, LaunchPlan, LaunchResult
from identityv_cli_manager.resources.models import (
    ResourceCheckResult,
    ResourceUpdateResult,
)
from identityv_cli_manager.servers.checkout import (
    CheckoutResult,
    DownloadResult,
    SwitchMode,
    SyncResult,
)
from identityv_cli_manager.servers.models import ServerStatus
from identityv_cli_manager.utils.updater import (
    STATUS_OUTDATED,
    STATUS_UNKNOWN,
    STATUS_UP_TO_DATE,
)


def _write_config(path: Path, *, servers: dict[str, Any] | None = None) -> str:
    """写一份最小配置并返回路径字符串。

    Args:
        path: 配置文件路径。
        servers: 渠道服字典；``None`` 表示空集合。

    Returns:
        配置文件路径字符串。
    """
    payload = {
        "app": {
            "server": "" if not servers else next(iter(servers)),
            "language": "zh-CN",
        },
        "servers": servers or {},
        "accounts": {},
    }
    path.write_text(yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")
    return str(path)


@pytest.mark.integration
class TestCliMisc:
    """零散但用户可见的分支。"""

    def test_verbose_global_option(self, cli_runner: CliRunner) -> None:
        """``--verbose`` 应开启终端日志并提示。"""
        result = cli_runner.invoke(app, ["--verbose", "help"])

        assert result.exit_code == 0
        assert "详细输出" in result.stdout

    def test_server_list_and_current_with_empty_config(
        self, cli_runner: CliRunner, config_path: Path
    ) -> None:
        """空配置下应给出可读提示而不是异常。"""
        config = _write_config(config_path)

        listed = cli_runner.invoke(app, ["server", "list", "--config", config])
        current = cli_runner.invoke(app, ["server", "current", "--config", config])

        assert listed.exit_code == 0
        assert "暂无渠道服" in listed.stdout
        assert current.exit_code == 0
        assert "未设置当前渠道服" in current.stdout

    def test_server_detect_empty_and_offline(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """探测结果为空或全部离线时只告警，不视为失败。"""

        async def empty_probe(_self) -> dict[str, ServerStatus]:
            return {}

        monkeypatch.setattr(cli_module.ServerManager, "probe_all", empty_probe)
        empty = cli_runner.invoke(app, ["server", "detect"])
        assert empty.exit_code == 0
        assert "没有可探测的渠道服" in empty.stdout

        async def offline_probe(_self) -> dict[str, ServerStatus]:
            return {
                "official": ServerStatus(
                    name="official", status="offline", ping=float("inf")
                )
            }

        async def no_best(_self) -> None:
            return None

        monkeypatch.setattr(cli_module.ServerManager, "probe_all", offline_probe)
        monkeypatch.setattr(cli_module.ServerManager, "detect_current_server", no_best)
        offline = cli_runner.invoke(app, ["server", "detect"])
        assert offline.exit_code == 0
        assert "未能探测到可用渠道服" in offline.stdout

    def test_declining_confirmations_exits_zero(
        self, cli_runner: CliRunner, config_path: Path
    ) -> None:
        """账号/渠道服删除、切换与配置重置在拒绝确认时退出码为 0。"""
        config = _write_config(config_path)

        results = [
            cli_runner.invoke(
                app, ["account", "remove", "someid", "--config", config], input="n\n"
            ),
            cli_runner.invoke(
                app, ["server", "remove", "official", "--config", config], input="n\n"
            ),
            cli_runner.invoke(
                app, ["server", "switch", "bserver", "--config", config], input="n\n"
            ),
            cli_runner.invoke(
                app, ["config", "reset", "--config", config], input="n\n"
            ),
        ]

        assert all(result.exit_code == 0 for result in results)

    def test_account_import_empty_export(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """导出文件不含账号时给出提示而非成功。"""

        def empty_import(_self, path: str, *, force: bool = False) -> Any:
            _ = (path, force)
            return SimpleNamespace(total=0, details=[])

        monkeypatch.setattr(cli_module.AccountManager, "import_accounts", empty_import)

        result = cli_runner.invoke(app, ["account", "import", "dummy.json"])

        assert result.exit_code == 0
        assert "没有账号" in result.stdout


class _FakeSwitcher:
    """``ChannelSwitcher`` 的替身，用于驱动三件套命令。"""

    def __init__(self, result: Any, *, remember: list[Path] | None = None) -> None:
        self.result = result
        self.remembered = remember if remember is not None else []

    def resolve_game_dir(self, directory: str | None) -> Path:
        return Path(directory or "/tmp/game")

    def remember_game_dir(self, target: Path) -> None:
        self.remembered.append(target)

    def checkout(
        self, server: str, target: Path, *, force_sync: bool = False
    ) -> CheckoutResult:
        _ = (server, target, force_sync)
        return self.result

    def sync(self, directory: str | None, *, repair: bool = False) -> SyncResult:
        _ = (directory, repair)
        return self.result

    def download(self, server: str, directory: str | None = None) -> DownloadResult:
        _ = (server, directory)
        return self.result


@pytest.mark.integration
class TestCheckoutCommands:
    """``checkout`` / ``sync`` / ``download`` 的输出分支。"""

    def test_checkout_success_prints_modes(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """成功切换应展示模式、前序渠道服、恢复/下载文件数与缓存重置。"""
        fake = _FakeSwitcher(
            CheckoutResult(
                success=True,
                target="bserver",
                previous="official",
                mode=SwitchMode.CACHE,
                restored_files=3,
                downloaded_files=2,
                cache_reset=True,
            )
        )
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: fake)

        result = cli_runner.invoke(app, ["checkout", "bserver", "-p", "/tmp/game"])

        assert result.exit_code == 0
        assert "缓存恢复" in result.stdout
        assert "切换前渠道服" in result.stdout
        assert "从缓存恢复 3 个文件" in result.stdout
        assert "检测到大版本变化" in result.stdout

    def test_checkout_failure_exits_one(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """失败切换应以退出码 1 结束。"""
        fake = _FakeSwitcher(
            CheckoutResult(success=False, target="bserver", error="下载失败")
        )
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: fake)

        result = cli_runner.invoke(app, ["checkout", "bserver"])

        assert result.exit_code == 1
        assert "下载失败" in result.stdout

    def test_sync_reports_corrupted_and_missing(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """校验结果应逐条列出损坏与缺失文件。"""
        fake = _FakeSwitcher(
            SyncResult(
                success=True,
                total_files=4,
                healthy_files=1,
                corrupted_files=["a.bin"],
                missing_files=["b.bin"],
                repaired_files=["b.bin"],
                version="2.0.0",
            )
        )
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: fake)

        result = cli_runner.invoke(app, ["sync"])

        assert result.exit_code == 0
        assert "损坏" in result.stdout
        assert "a.bin" in result.stdout
        assert "b.bin" in result.stdout

    def test_sync_failure_and_clean_result(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """校验失败退出码为 1；全部通过时给出成功提示。"""
        failed = _FakeSwitcher(SyncResult(success=False, error="清单缺失"))
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: failed)
        result = cli_runner.invoke(app, ["sync"])
        assert result.exit_code == 1

        clean = _FakeSwitcher(SyncResult(success=True, total_files=2, healthy_files=2))
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: clean)
        result = cli_runner.invoke(app, ["sync"])
        assert result.exit_code == 0
        assert "所有文件校验通过" in result.stdout

    def test_download_success_and_failure(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """下载成功展示文件数；失败退出码为 1。"""
        ok = _FakeSwitcher(
            DownloadResult(
                success=True,
                server="bserver",
                game_dir=Path("/tmp/game"),
                files=["a", "b"],
                total_size=42,
            )
        )
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: ok)
        result = cli_runner.invoke(app, ["download", "bserver"])
        assert result.exit_code == 0
        assert "已下载 2 个文件" in result.stdout

        failed = _FakeSwitcher(
            DownloadResult(success=False, server="bserver", game_dir=Path("/tmp/game"))
        )
        monkeypatch.setattr(cli_module, "_switcher", lambda _config: failed)
        result = cli_runner.invoke(app, ["download", "bserver"])
        assert result.exit_code == 1


class _FakeResourceManager:
    """``ResourceManager`` 的替身。"""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def check_resources(self, server: str | None = None) -> ResourceCheckResult:
        _ = server
        return ResourceCheckResult(
            total_files=3, healthy_files=2, corrupted_files=1, missing_files=0
        )

    async def update_resources(
        self, server: str | None = None, force: bool = False
    ) -> ResourceUpdateResult:
        _ = (server, force)
        return ResourceUpdateResult(success=True, downloaded_files=2)

    def clean_cache(self, all_files: bool = False) -> bool:
        return all_files

    def get_cache_info(self) -> dict[str, Any]:
        return {
            "cache_dir": "/tmp/cache",
            "cache_files": 1,
            "cache_size_human": "1.00 KB",
            "game_dir": "/tmp/game",
            "game_files": 2,
            "game_size_human": "2.00 KB",
        }


@pytest.mark.integration
class TestResourceCommands:
    """资源命令的参数传递与输出。"""

    def test_resource_index_generates_manifest(
        self, cli_runner: CliRunner, tmp_path: Path
    ) -> None:
        """扫描目录应写出清单并报告文件数。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "a.bin").write_bytes(b"abc")

        result = cli_runner.invoke(app, ["resource", "index", str(game_dir)])

        assert result.exit_code == 0
        assert (game_dir / "manifest.json").is_file()
        assert "资源索引已生成" in result.stdout

    def test_resource_index_rejects_existing_manifest(
        self, cli_runner: CliRunner, tmp_path: Path
    ) -> None:
        """清单已存在且未加 ``--force`` 时应失败。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "manifest.json").write_text("{}", encoding="utf-8")

        result = cli_runner.invoke(app, ["resource", "index", str(game_dir)])

        assert result.exit_code == 1
        assert "清单已存在" in result.stdout

    def test_resource_check_update_info_clean(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """四个资源子命令都应正常渲染。"""
        monkeypatch.setattr(
            cli_module, "_resource_manager", lambda *a, **k: _FakeResourceManager()
        )

        checked = cli_runner.invoke(app, ["resource", "check"])
        assert checked.exit_code == 0
        assert "文件总数" in checked.stdout

        verified = cli_runner.invoke(app, ["resource", "verify"])
        assert verified.exit_code == 0

        updated = cli_runner.invoke(app, ["resource", "update", "--force"])
        assert updated.exit_code == 0
        assert "资源更新完成" in updated.stdout

        cleaned = cli_runner.invoke(app, ["resource", "clean", "--all"])
        assert cleaned.exit_code == 0
        assert "缓存清理完成" in cleaned.stdout

        info = cli_runner.invoke(app, ["resource", "info"])
        assert info.exit_code == 0
        assert "缓存目录" in info.stdout

    def test_resource_update_failure_reports_error(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """更新失败时输出错误信息并退出 1。"""

        class _Failing(_FakeResourceManager):
            async def update_resources(self, server=None, force=False):
                _ = (server, force)
                return ResourceUpdateResult(success=False, error="源不可达")

        monkeypatch.setattr(cli_module, "_resource_manager", lambda *a, **k: _Failing())

        result = cli_runner.invoke(app, ["resource", "update"])

        assert result.exit_code == 1
        assert "源不可达" in result.stdout


@pytest.mark.integration
class TestLaunchCommands:
    """启动相关命令的 dry-run 与状态分支。"""

    def test_launch_dry_run_prints_plan(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--dry-run`` 应打印计划而不启动进程。"""

        class _FakeLauncher:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.last_plan = LaunchPlan(
                    command=["IdentityV.exe", "-graphics=hd"],
                    working_dir="/tmp/game",
                    env_vars={"IDV_SERVER": "official"},
                    account_id="acc",
                    server_name="official",
                    game_path="/tmp/game/IdentityV.exe",
                )

            def launch(self, *args: Any, **kwargs: Any) -> LaunchResult:
                _ = (args, kwargs)
                return LaunchResult(success=True)

        monkeypatch.setattr(cli_module, "LauncherManager", _FakeLauncher)

        result = cli_runner.invoke(app, ["launch", "--dry-run"])

        assert result.exit_code == 0
        assert "启动计划" in result.stdout
        assert "IdentityV.exe" in result.stdout

    def test_launch_status_running_and_stop(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """运行状态应展示 PID 等信息；停止成功给出提示。"""

        class _FakeLauncher:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            def get_game_status(self) -> GameStatus:
                return GameStatus(
                    is_running=True,
                    process_id=321,
                    cpu_usage=1.0,
                    memory_usage=1024 * 1024,
                    running_time=5.0,
                )

            def stop_game(self, force: bool = False) -> bool:
                return force

        monkeypatch.setattr(cli_module, "LauncherManager", _FakeLauncher)

        status = cli_runner.invoke(app, ["launch", "status"])
        stopped = cli_runner.invoke(app, ["launch", "stop", "--force"])

        assert status.exit_code == 0
        assert "PID 321" in status.stdout
        assert stopped.exit_code == 0
        assert "已停止" in stopped.stdout


@pytest.mark.integration
class TestConfigAndPlugins:
    """配置查看与插件命令。"""

    def test_config_show_key_json_and_missing(
        self, cli_runner: CliRunner, config_path: Path
    ) -> None:
        """按 key 取值、JSON 输出与不存在 key 的错误路径。"""
        config = _write_config(config_path)
        cli_runner.invoke(
            app, ["config", "set", "log_level", "DEBUG", "--config", config]
        )

        keyed = cli_runner.invoke(
            app, ["config", "show", "-k", "log_level", "--config", config]
        )
        missing = cli_runner.invoke(
            app, ["config", "show", "-k", "nope", "--config", config]
        )
        as_json = cli_runner.invoke(
            app, ["config", "show", "-f", "json", "--config", config]
        )

        assert keyed.exit_code == 0
        assert "DEBUG" in keyed.stdout
        assert missing.exit_code == 1
        assert "配置项不存在" in missing.stdout
        assert as_json.exit_code == 0
        assert '"app"' in as_json.stdout

    def test_plugin_lifecycle_via_cli(
        self, cli_runner: CliRunner, tmp_path: Path
    ) -> None:
        """插件列表 / 详情 / 启用 / 禁用。"""
        plugin_dir = tmp_path / "plugins"
        plugin_dir.mkdir()
        (plugin_dir / "demo.py").write_text(
            "from identityv_cli_manager.plugins import Plugin\n"
            "class Demo(Plugin):\n"
            "    name = 'demo'\n"
            "    version = '1.0.0'\n"
            "    description = 'demo'\n"
            "    def on_enable(self):\n"
            "        pass\n"
            "    def on_disable(self):\n"
            "        pass\n",
            encoding="utf-8",
        )

        listed = cli_runner.invoke(
            app, ["plugin", "list", "--plugin-dir", str(plugin_dir)]
        )
        details = cli_runner.invoke(
            app, ["plugin", "info", "demo", "--plugin-dir", str(plugin_dir)]
        )
        enabled = cli_runner.invoke(
            app, ["plugin", "enable", "demo", "--plugin-dir", str(plugin_dir)]
        )
        disabled = cli_runner.invoke(
            app, ["plugin", "disable", "demo", "--plugin-dir", str(plugin_dir)]
        )

        assert listed.exit_code == 0
        assert "demo" in listed.stdout
        assert details.exit_code == 0
        assert "demo" in details.stdout
        assert enabled.exit_code == 0
        assert "已启用" in enabled.stdout
        assert disabled.exit_code == 0
        assert "已禁用" in disabled.stdout

    def test_plugin_list_empty_and_unknown(
        self, cli_runner: CliRunner, tmp_path: Path
    ) -> None:
        """空插件目录告警；未知插件退出 1。"""
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()

        listed = cli_runner.invoke(
            app, ["plugin", "list", "--plugin-dir", str(empty_dir)]
        )
        info = cli_runner.invoke(
            app, ["plugin", "info", "nope", "--plugin-dir", str(empty_dir)]
        )
        enable = cli_runner.invoke(
            app, ["plugin", "enable", "nope", "--plugin-dir", str(empty_dir)]
        )

        assert listed.exit_code == 0
        assert "未发现插件" in listed.stdout
        assert info.exit_code == 1
        assert enable.exit_code == 1


@pytest.mark.integration
class TestGachaAndDiagnostics:
    """抽卡扫描、诊断输出、状态与自更新。"""

    def test_gacha_encrypted_none_and_found(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """加密、未找到、找到三类结果分别渲染。"""
        monkeypatch.setattr(
            cli_module,
            "scan_gacha_logs",
            lambda _dir: GachaScanResult(encrypted=True),
        )
        encrypted = cli_runner.invoke(app, ["gacha"])
        assert encrypted.exit_code == 0
        assert "加密" in encrypted.stdout

        monkeypatch.setattr(
            cli_module,
            "scan_gacha_logs",
            lambda _dir: GachaScanResult(message="没有日志"),
        )
        none = cli_runner.invoke(app, ["gacha"])
        assert none.exit_code == 0
        assert "没有日志" in none.stdout

        monkeypatch.setattr(
            cli_module,
            "scan_gacha_logs",
            lambda _dir: GachaScanResult(
                log_dir=Path("/tmp/logs"),
                urls=["https://example.com/gacha/1"],
                scanned_files=2,
            ),
        )
        monkeypatch.setattr(cli_module, "open_url", lambda _url: False)
        found = cli_runner.invoke(app, ["gacha", "-o"])
        assert found.exit_code == 0
        assert "example.com/gacha/1" in found.stdout

        monkeypatch.setattr(cli_module, "open_url", lambda _url: True)
        opened = cli_runner.invoke(app, ["gacha", "-o"])
        assert opened.exit_code == 0
        assert "已在浏览器中打开" in opened.stdout

    def test_diagnose_json_and_file_output(
        self, cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--json`` 与 ``--output`` 都应写出完整报告。"""
        report = {"version": "1.0.0", "system": {}, "launch": {}}
        monkeypatch.setattr(
            cli_module, "_build_diagnose_report", lambda *a, **k: report
        )

        as_json = cli_runner.invoke(app, ["diagnose", "--json"])
        target = tmp_path / "report.json"
        to_file = cli_runner.invoke(app, ["diagnose", "-o", str(target)])

        assert as_json.exit_code == 0
        assert '"version"' in as_json.stdout
        assert to_file.exit_code == 0
        assert target.is_file()

    def test_status_shows_running_game(
        self, cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """探测到进程时应展示 PID 与运行时长。"""
        monkeypatch.setattr(
            cli_module,
            "_detect_running_game",
            lambda _manager: {
                "pid": 99,
                "name": "IdentityV.exe",
                "running_seconds": 65,
            },
        )

        result = cli_runner.invoke(app, ["status"])

        assert result.exit_code == 0
        assert "PID 99" in result.stdout

    @pytest.mark.parametrize(
        ("status", "latest", "has_update", "prerelease", "expect"),
        [
            (STATUS_UNKNOWN, None, False, False, "无法获取最新版本"),
            (STATUS_UP_TO_DATE, "1.0.0", False, False, "已是最新"),
            (STATUS_OUTDATED, "1.1.0", True, False, "uv tool install -U"),
            (STATUS_OUTDATED, "1.1.0b1", True, True, "预发布"),
        ],
    )
    def test_self_update_branches(
        self,
        cli_runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        latest: str | None,
        has_update: bool,
        prerelease: bool,
        expect: str,
    ) -> None:
        """四种版本检查结果都应有对应的用户提示。"""
        monkeypatch.setattr(
            cli_module,
            "check_latest_version",
            lambda: SimpleNamespace(
                current="1.0.0",
                latest=latest,
                status=status,
                has_update=has_update,
                is_prerelease=prerelease,
            ),
        )

        result = cli_runner.invoke(app, ["self-update"])

        assert result.exit_code == 0
        assert expect in result.stdout
