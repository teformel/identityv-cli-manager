"""``LauncherManager`` 的错误分支与平台分支测试。

覆盖主测试文件未触及的部分：Windows 候选路径、启动前检查的各类失败
建议、进程停止超时、状态读取失败与登录态环境变量注入。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from identityv_cli_manager.launcher import manager as launcher_module
from identityv_cli_manager.launcher.manager import (
    LauncherManager,
    default_game_candidates,
)

pytestmark = pytest.mark.unit


class _FakeSystem:
    """``SystemManager`` 的最小替身。"""

    def __init__(
        self, processes: list[dict[str, Any]] | None = None, *, error: bool = False
    ) -> None:
        self.processes = processes or []
        self.error = error

    def free_space_bytes(self, _path: Path) -> int:
        return launcher_module.MIN_FREE_BYTES

    def find_game_processes(
        self, _game_dir: Path | None = None
    ) -> list[dict[str, Any]]:
        if self.error:
            raise RuntimeError("probe failed")
        return self.processes


def _launcher(
    config_manager: Any, system: _FakeSystem | None = None
) -> LauncherManager:
    """构造注入替身系统管理器的启动管理器。"""
    return LauncherManager(config_manager, system or _FakeSystem())  # type: ignore[arg-type]


class TestCandidatePaths:
    """候选路径与路径解析。"""

    def test_windows_candidates_include_program_files(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows 平台追加 Program Files 路径。"""
        monkeypatch.setattr(launcher_module.platform, "system", lambda: "Windows")

        candidates = [str(path) for path in default_game_candidates()]

        assert any("Program Files" in path for path in candidates)

    def test_get_game_path_finds_existing_candidate(self, config_manager: Any) -> None:
        """默认候选目录中存在可执行文件时直接返回。"""
        target = Path.home() / "Games" / "IdentityV" / "IdentityV.exe"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")

        assert _launcher(config_manager)._get_game_path() == target


class TestLaunchChecks:
    """启动前检查的失败建议。"""

    def test_process_probe_failure_is_tolerated(self, config_manager: Any) -> None:
        """进程探测异常时检查项按通过处理。"""
        launcher = _launcher(config_manager, _FakeSystem(error=True))

        item = launcher._check_running_process(None)

        assert item.passed is True
        assert "跳过重复启动检查" in item.message

    def test_running_process_reports_failure(self, config_manager: Any) -> None:
        """已有游戏进程时给出停止建议。"""
        launcher = _launcher(
            config_manager, _FakeSystem(processes=[{"pid": 7}, {"pid": 8}])
        )

        item = launcher._check_running_process(None)

        assert item.passed is False
        assert "PID 7" in item.message
        assert item.suggestion

    def test_server_config_requires_current_server(self, config_manager: Any) -> None:
        """未设置当前渠道服时检查失败。"""
        config_manager.get_app_config().server = ""

        item = _launcher(config_manager)._check_server_config(None)

        assert item.passed is False
        assert "未设置当前渠道服" in item.message

    def test_server_config_rejects_unknown_server(self, config_manager: Any) -> None:
        """渠道服不存在时给出可用列表。"""
        config_manager.get_app_config().server = "ghost"

        item = _launcher(config_manager)._check_server_config(None)

        assert item.passed is False
        assert "可用渠道服" in (item.suggestion or "")

    def test_account_config_rejects_unknown_account(self, config_manager: Any) -> None:
        """账号不存在时检查失败。"""
        config_manager.get_app_config().account = "ghost-account"

        item = _launcher(config_manager)._check_account_config(None)

        assert item.passed is False
        assert "账号不存在" in item.message


class _FakeProcess:
    """``psutil.Process`` 的最小替身。"""

    def __init__(
        self,
        *,
        running: bool = True,
        wait_error: BaseException | None = None,
        memory_error: BaseException | None = None,
    ) -> None:
        self.pid = 4321
        self.running = running
        self.wait_error = wait_error
        self.memory_error = memory_error
        self.killed = False
        self.terminated = False

    def is_running(self) -> bool:
        return self.running

    def kill(self) -> None:
        self.killed = True

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: int = 0) -> None:
        _ = timeout
        if self.wait_error is not None:
            raise self.wait_error

    def memory_info(self) -> Any:
        if self.memory_error is not None:
            raise self.memory_error
        return SimpleNamespace(rss=1024)

    def cpu_percent(self) -> float:
        return 1.5


class TestStopAndStatus:
    """停止进程与状态读取的异常分支。"""

    def test_stop_force_kills_process(self, config_manager: Any) -> None:
        """``force=True`` 直接强杀。"""
        launcher = _launcher(config_manager)
        process = _FakeProcess()
        launcher.game_process = process  # type: ignore[assignment]

        assert launcher.stop_game(force=True) is True
        assert process.killed is True
        assert launcher.game_process is None

    def test_stop_escalates_when_graceful_times_out(self, config_manager: Any) -> None:
        """优雅终止超时后升级为强杀。"""
        launcher = _launcher(config_manager)
        process = _FakeProcess(wait_error=psutil.TimeoutExpired(10))
        launcher.game_process = process  # type: ignore[assignment]

        assert launcher.stop_game() is True
        assert process.terminated is True
        assert process.killed is True

    def test_status_handles_process_read_failure(self, config_manager: Any) -> None:
        """读取进程信息失败时返回未运行状态。"""
        launcher = _launcher(config_manager)
        launcher.game_process = _FakeProcess(  # type: ignore[assignment]
            memory_error=psutil.AccessDenied()
        )

        status = launcher.get_game_status()

        assert status.is_running is False


class TestEnvironment:
    """环境变量注入。"""

    def test_session_supplements_missing_fields(
        self, config_manager: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """登录态只补充启动配置缺失的账号 / 渠道服字段。"""
        launcher = _launcher(config_manager)
        monkeypatch.setattr(
            launcher_module,
            "get_active_session",
            lambda: SimpleNamespace(
                account_id="acc-1", server="bserver", username="hero"
            ),
        )

        env = launcher._build_environment()

        assert env["IDV_ACCOUNT"] == "acc-1"
        assert env["IDV_SERVER"] == "bserver"
        assert env["IDV_ACCOUNT_NAME"] == "hero"
