"""``SystemManager`` 的平台分支与降级路径测试。

主测试文件 ``test_utils.py`` 只覆盖了当前平台可直接执行的主干；本文件用
假的 ``winreg`` 模块与 ``psutil`` 替身补齐 Windows 注册表探测、macOS / Linux
安装目录推导、以及各类「系统调用失败」的降级分支。所有替身都不访问真实
注册表，也不会终止真实进程。
"""

import io
import os
import socket
import stat
from types import SimpleNamespace

import psutil
import pytest

from identityv_cli_manager.utils import system as system_module
from identityv_cli_manager.utils.system import SystemManager


class _KeyContext:
    """``winreg.OpenKey`` 返回值的上下文替身。"""

    def __init__(self, key: str) -> None:
        self.key = key

    def __enter__(self) -> str:
        return self.key

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeWinreg:
    """最小化的 ``winreg`` 模块替身。"""

    HKEY_LOCAL_MACHINE = 1
    HKEY_CURRENT_USER = 2

    def __init__(
        self,
        *,
        values: dict[str, dict[str, str]] | None = None,
        children: dict[str, list[str]] | None = None,
        open_errors: tuple[str, ...] = (),
    ) -> None:
        self.values = values or {}
        self.children = children or {}
        self.open_errors = open_errors

    def OpenKey(self, _root: int, path: str) -> _KeyContext:
        if path in self.open_errors:
            raise OSError(f"cannot open {path}")
        if path in self.values or path in self.children:
            return _KeyContext(path)
        raise OSError(f"unknown key {path}")

    def QueryInfoKey(self, key: str) -> tuple[int, int, int]:
        return (len(self.children.get(key, [])), 0, 0)

    def EnumKey(self, key: str, index: int) -> str:
        return self.children[key][index]

    def QueryValueEx(self, key: str, name: str) -> tuple[str, int]:
        values = self.values.get(key, {})
        if name not in values:
            raise OSError(name)
        return values[name], 1


def _patch_winreg(monkeypatch: pytest.MonkeyPatch, fake: _FakeWinreg) -> None:
    """把 ``importlib.import_module('winreg')`` 替换为假模块。"""
    real_import = system_module.importlib.import_module

    def fake_import(name: str, *args, **kwargs):
        if name == "winreg":
            return fake
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(system_module.importlib, "import_module", fake_import)


@pytest.mark.unit
class TestWindowsBranches:
    """Windows 专属分支（在 Linux/macOS 上通过替身执行）。"""

    def test_get_windows_version_reads_product_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """注册表可读时应返回 ``ProductName``。"""
        fake = _FakeWinreg(
            values={
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion": {
                    "ProductName": "Windows 11 Pro"
                }
            }
        )
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()
        manager.platform = "windows"

        assert manager._get_windows_version() == "Windows 11 Pro"

    def test_get_windows_version_falls_back_to_unknown(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """注册表不可读时返回 ``Unknown``。"""
        fake = _FakeWinreg(
            open_errors=(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",)
        )
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()
        manager.platform = "windows"

        assert manager._get_windows_version() == "Unknown"

    def test_get_system_info_windows_branch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows 分支应附带 ``windows_version``。"""
        fake = _FakeWinreg(
            values={
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion": {
                    "ProductName": "Windows 10"
                }
            }
        )
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()
        manager.platform = "windows"

        info = manager.get_system_info()

        assert info["windows_version"] == "Windows 10"

    def test_get_system_info_darwin_branch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """macOS 分支应附带 ``mac_version``。"""
        monkeypatch.setattr(system_module.platform, "mac_ver", lambda: ("14.5", "", ""))
        manager = SystemManager()
        manager.platform = "darwin"

        info = manager.get_system_info()

        assert info["mac_version"] == "14.5"

    def test_registry_locations_are_skipped_on_other_platforms(self) -> None:
        """非 Windows 平台直接返回空列表。"""
        manager = SystemManager()
        manager.platform = "linux"

        assert manager._registry_install_locations() == []

    def test_registry_import_failure_is_tolerated(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``winreg`` 导入失败时返回空列表而不抛异常。"""

        def fail_import(name: str, *args, **kwargs):
            _ = (args, kwargs)
            raise ImportError(name)

        monkeypatch.setattr(system_module.importlib, "import_module", fail_import)
        manager = SystemManager()
        manager.platform = "windows"

        assert manager._registry_install_locations() == []

    def test_registry_walk_returns_install_directories(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """应同时使用 ``InstallLocation`` 与 ``UninstallString`` 反推目录。"""
        install_dir = tmp_path / "IdentityV"
        install_dir.mkdir()
        exe = install_dir / "IdentityV.exe"
        exe.write_text("", encoding="utf-8")

        sub_key = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
        child_path = sub_key + r"\IdentityV"
        fake = _FakeWinreg(
            children={sub_key: ["IdentityV"]},
            values={
                child_path: {
                    "InstallLocation": f'"{install_dir}"',
                    "UninstallString": f'"{exe}"',
                }
            },
        )
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()
        manager.platform = "windows"

        locations = manager._registry_install_locations()

        assert set(locations) == {install_dir}
        assert len(locations) >= 2

    def test_scan_uninstall_key_reports_open_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """根键无法打开时返回已收集结果（此处为空）并记日志。"""
        fake = _FakeWinreg(open_errors=("missing",))
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()

        assert manager._scan_uninstall_key(fake, 1, "missing") == []

    def test_read_uninstall_entry_skips_missing_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """路径不存在或只有空白时返回空列表。"""
        sub_key = r"SOFTWARE\Test"
        child_path = sub_key + r"\Child"
        fake = _FakeWinreg(
            values={
                child_path: {"InstallLocation": "  ", "UninstallString": "C:\\nope"}
            }
        )
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()

        assert manager._read_uninstall_entry(fake, 1, sub_key, "Child") == []

    def test_read_uninstall_entry_failure_returns_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """OpenKey 抛错时优雅返回空列表。"""
        fake = _FakeWinreg(open_errors=("SOFTWARE\\Test\\Child",))
        _patch_winreg(monkeypatch, fake)
        manager = SystemManager()

        assert manager._read_uninstall_entry(fake, 1, "SOFTWARE\\Test", "Child") == []

    def test_default_install_locations_per_platform(self) -> None:
        """三个平台分支都应返回非空候选列表并包含数据目录。"""
        manager = SystemManager()

        for name in ("windows", "darwin", "linux"):
            manager.platform = name
            locations = manager._default_install_locations()
            assert locations
            assert any(
                str(path).endswith(".identityv_cli_manager/game")
                or ".identityv_cli_manager" in str(path)
                for path in locations
            )

    def test_detect_install_locations_filters_non_executable_dirs(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """没有可执行文件的候选目录不应出现在结果中。"""
        good = tmp_path / "good"
        good.mkdir()
        (good / "IdentityV.exe").write_text("", encoding="utf-8")
        empty = tmp_path / "empty"
        empty.mkdir()

        manager = SystemManager()
        monkeypatch.setattr(
            manager, "_default_install_locations", lambda: [good, empty, good]
        )

        assert manager.detect_install_locations() == [good]

    def test_dedupe_paths_keeps_first_occurrence(self, tmp_path) -> None:
        """重复路径（大小写不敏感）只保留第一次出现。"""
        first = tmp_path / "Game"
        second = tmp_path / "game"

        assert SystemManager._dedupe_paths([first, second, first]) == [first]


@pytest.mark.unit
class TestSystemFallbacks:
    """跨平台的失败降级与边界分支。"""

    def test_read_os_release_falls_back_to_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``freedesktop_os_release`` 不可用时应解析 ``/etc/os-release``。"""

        def fail() -> dict[str, str]:
            raise OSError("unsupported")

        monkeypatch.setattr(system_module.platform, "freedesktop_os_release", fail)
        monkeypatch.setattr(
            system_module,
            "open",
            lambda *_a, **_k: io.StringIO('PRETTY_NAME="TestOS 1.0"\n'),
            raising=False,
        )

        assert system_module._read_os_release() == "TestOS 1.0"

    def test_read_os_release_unknown_when_unreadable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """所有来源都失败时返回 ``Unknown``。"""

        def fail() -> dict[str, str]:
            raise OSError("unsupported")

        monkeypatch.setattr(system_module.platform, "freedesktop_os_release", fail)

        def fail_open(*_a, **_k):
            raise OSError("no file")

        monkeypatch.setattr("builtins.open", fail_open)

        assert system_module._read_os_release() == "Unknown"

    def test_free_space_returns_zero_when_unreadable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``disk_usage`` 对目标与父目录都失败时返回 0。"""

        def fail(_path):
            raise OSError("nope")

        monkeypatch.setattr(system_module.shutil, "disk_usage", fail)

        assert SystemManager.free_space_bytes("/definitely/missing") == 0

    def test_free_space_falls_back_to_parent(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """目标不存在时改查父目录的可用空间。"""
        real_disk_usage = system_module.shutil.disk_usage

        def fake_usage(path):
            if str(path).endswith("missing"):
                raise OSError("missing")
            return real_disk_usage(path)

        monkeypatch.setattr(system_module.shutil, "disk_usage", fake_usage)

        assert SystemManager.free_space_bytes(tmp_path / "missing") > 0

    def test_is_writable_returns_false_for_missing_dir(self, tmp_path) -> None:
        """目录不存在时返回 ``False``。"""
        assert SystemManager.is_writable(tmp_path / "missing") is False

    def test_is_writable_returns_false_on_write_error(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写入探针失败时返回 ``False``。"""

        def fail_write(*_a, **_k):
            raise OSError("read-only")

        monkeypatch.setattr("pathlib.Path.write_text", fail_write)

        assert SystemManager.is_writable(tmp_path) is False

    @pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位仅在类 Unix 平台有意义")
    def test_key_file_mode_ok_accepts_0600(self, tmp_path) -> None:
        """``0600`` 权限合规。"""
        target = tmp_path / "keyfile"
        target.write_text("secret", encoding="utf-8")
        target.chmod(0o600)

        assert SystemManager.key_file_mode_ok(target) is True

    def test_key_file_mode_ok_rejects_missing_file(self, tmp_path) -> None:
        """文件不存在时返回 ``False``。"""
        assert SystemManager.key_file_mode_ok(tmp_path / "missing") is False

    @pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位仅在类 Unix 平台有意义")
    def test_key_file_mode_ok_windows_rule(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows 下只要没有组/其他读写位即视为合规。"""
        target = tmp_path / "keyfile"
        target.write_text("secret", encoding="utf-8")
        target.chmod(0o700)
        monkeypatch.setattr(
            system_module, "os", SimpleNamespace(name="nt", stat=os.stat)
        )

        assert SystemManager.key_file_mode_ok(target) is True

    @pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位仅在类 Unix 平台有意义")
    def test_key_file_mode_ok_windows_rejects_group_read(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows 下组可读权限同样应判为不合规。"""
        target = tmp_path / "keyfile"
        target.write_text("secret", encoding="utf-8")
        target.chmod(0o640)
        monkeypatch.setattr(
            system_module, "os", SimpleNamespace(name="nt", stat=os.stat)
        )

        assert SystemManager.key_file_mode_ok(target) is False

    def test_kill_process_force_uses_kill(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``force=True`` 应调用 ``kill``。"""
        calls: list[str] = []

        class _Proc:
            def kill(self) -> None:
                calls.append("kill")

            def terminate(self) -> None:
                calls.append("terminate")

        monkeypatch.setattr(system_module.psutil, "Process", lambda _pid: _Proc())

        assert SystemManager().kill_process(1, force=True) is True
        assert calls == ["kill"]

    def test_kill_process_generic_error_returns_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """其它 ``psutil`` 异常返回 ``False``。"""

        def fail(_pid: int):
            raise psutil.Error("boom")

        monkeypatch.setattr(system_module.psutil, "Process", fail)

        assert SystemManager().kill_process(1) is False

    def test_create_directory_reports_failure(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``mkdir`` 失败时返回 ``False``。"""

        def fail_mkdir(*_a, **_k):
            raise OSError("denied")

        monkeypatch.setattr("pathlib.Path.mkdir", fail_mkdir)

        assert SystemManager().create_directory(tmp_path / "x") is False

    def test_get_file_info_returns_empty_on_error(self, tmp_path) -> None:
        """不存在的路径返回空字典。"""
        assert SystemManager().get_file_info(tmp_path / "missing") == {}

    def test_run_command_reports_oserror(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """无法启动命令时返回 ``error``。"""

        def fail(*_a, **_k):
            raise OSError("not executable")

        monkeypatch.setattr(system_module.subprocess, "run", fail)

        assert "error" in SystemManager().run_command(["nope"])

    def test_check_port_uses_bind_fallback_when_denied(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``net_connections`` 无权限时改用绑定探测。"""

        def fail(*_a, **_k):
            raise psutil.AccessDenied()

        monkeypatch.setattr(system_module.psutil, "net_connections", fail)

        class _BusySocket:
            def __enter__(self):
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def setsockopt(self, *_a) -> None:
                return None

            def bind(self, *_a) -> None:
                raise OSError("in use")

        monkeypatch.setattr(
            system_module.socket, "socket", lambda *_a, **_k: _BusySocket()
        )

        assert SystemManager().check_port(1234) is True

    def test_check_port_returns_false_when_bind_succeeds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """绑定成功说明端口空闲。"""

        def fail(*_a, **_k):
            raise OSError("denied")

        monkeypatch.setattr(system_module.psutil, "net_connections", fail)

        class _FreeSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def setsockopt(self, *_a) -> None:
                return None

            def bind(self, *_a) -> None:
                return None

        monkeypatch.setattr(
            system_module.socket, "socket", lambda *_a, **_k: _FreeSocket()
        )

        assert SystemManager().check_port(1234) is False

    def test_get_process_info_skips_inaccessible_processes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """读取单个进程失败时跳过，不影响其它进程。"""

        class _DeniedProc:
            @property
            def info(self):
                raise psutil.AccessDenied(pid=1)

        class _GoodProc:
            info = {
                "pid": 2,
                "name": "Demo",
                "username": "tester",
                "memory_percent": 1.5,
                "cpu_percent": 2.5,
            }

        monkeypatch.setattr(
            system_module.psutil,
            "process_iter",
            lambda _attrs: iter([_DeniedProc(), _GoodProc()]),
        )

        processes = SystemManager().get_process_info()

        assert [item["pid"] for item in processes] == [2]

    def test_find_game_processes_matches_name_and_cmdline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """进程名或命令行命中时都应返回。"""

        class _Proc:
            def __init__(self, info: dict[str, object], *, fail: bool = False) -> None:
                self.info = info
                self._fail = fail

            def create_time(self) -> float:
                return 1_000_000.0

        procs = [
            _Proc({"pid": 1, "name": "IdentityV.exe", "username": "u", "cmdline": []}),
            _Proc(
                {
                    "pid": 2,
                    "name": "renamed.exe",
                    "username": "u",
                    "cmdline": ["/games/IdentityV/game.exe"],
                }
            ),
            _Proc({"pid": 3, "name": "other.exe", "username": "u", "cmdline": []}),
        ]
        monkeypatch.setattr(
            system_module.psutil, "process_iter", lambda _attrs: iter(procs)
        )

        found = SystemManager().find_game_processes("/games/IdentityV")

        assert [item["pid"] for item in found] == [1, 2]

    def test_find_game_processes_skips_unreadable_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``create_time`` 抛错时跳过该进程。"""

        class _BadProc:
            info = {"pid": 9, "name": "IdentityV.exe", "username": "", "cmdline": []}

            def create_time(self) -> float:
                raise RuntimeError("gone")

        monkeypatch.setattr(
            system_module.psutil, "process_iter", lambda _attrs: iter([_BadProc()])
        )

        assert SystemManager().find_game_processes() == []

    def test_format_bytes_converts_large_units(self) -> None:
        """超过 TB 时应输出 PB。"""
        assert SystemManager._format_bytes(2 * 1024**5).endswith("PB")

    @pytest.mark.skipif(os.name != "posix", reason="POSIX 权限位仅在类 Unix 平台有意义")
    def test_key_file_mode_ok_reads_regular_mode_on_posix(self, tmp_path) -> None:
        """POSIX 下非 0600 权限应判为不合规。"""
        target = tmp_path / "keyfile"
        target.write_text("secret", encoding="utf-8")
        target.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IROTH)

        assert SystemManager.key_file_mode_ok(target) is False


@pytest.mark.unit
class TestCheckPortWithRealSocket:
    """用真实 socket 验证绑定探测的成功路径。"""

    def test_free_port_is_reported_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """未占用的端口应返回 ``False``。"""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = probe.getsockname()[1]

        def fail(*_a, **_k):
            raise OSError("denied")

        monkeypatch.setattr(system_module.psutil, "net_connections", fail)

        assert SystemManager().check_port(free_port) is False
