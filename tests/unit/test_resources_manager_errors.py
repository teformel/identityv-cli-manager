"""资源管理器容错与来源模式分支单元测试。

与 ``test_resources.py`` 的正常路径互补，这里集中验证：

- 游戏目录解析优先级；
- 资源源选择（全部禁用 / 未知名称）；
- ``auto`` / ``local`` / ``http`` 三种来源模式及本地清单新鲜度判断；
- 传输层异常与本地清单损坏时的降级；
- 缓存清理与统计失败时返回安全值。

所有测试均使用 ``tmp_path`` 与假传输层，不访问真实网络，也不触碰真实 ``~/.identityv_cli_manager``。
"""

from pathlib import Path

import pytest

from identityv_cli_manager.config.manager import ConfigManager
from identityv_cli_manager.resources import manager as manager_module
from identityv_cli_manager.resources.manager import ResourceManager
from identityv_cli_manager.resources.models import (
    ResourceFile,
    ResourceManifest,
    ResourceServer,
)
from identityv_cli_manager.resources.transports import (
    HttpIndexTransport,
    LocalIndexTransport,
)
from identityv_cli_manager.resources.validator import Validator


# --------------------------------------------------------------------------- #
# 构造工具
# --------------------------------------------------------------------------- #
def _config(tmp_path: Path) -> ConfigManager:
    """构造数据/缓存目录都指向 tmp_path 的配置。"""
    config = ConfigManager(str(tmp_path / "config.yaml"))
    config.config.app.data_dir = str(tmp_path / "data")
    config.config.app.cache_dir = str(tmp_path / "cache")
    return config


def _manifest(version: str = "test") -> ResourceManifest:
    """构造一个空文件清单。"""
    return ResourceManifest(
        version=version, files=[], total_size=0, download_url="local"
    )


class _FakeTransport:
    """可控的假传输层：返回预设清单或抛出异常。"""

    def __init__(
        self,
        manifest: ResourceManifest | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.manifest = manifest
        self.error = error
        self.calls: list[str] = []

    async def fetch_manifest(self, server: ResourceServer) -> ResourceManifest | None:
        self.calls.append(server.name)
        if self.error is not None:
            raise self.error
        return self.manifest


class _RaisingPath:
    """模拟 stat 失败的清单路径。"""

    def is_file(self) -> bool:
        return True

    def stat(self) -> object:
        raise OSError("stat failed")

    def __str__(self) -> str:
        return "<bad manifest path>"


# --------------------------------------------------------------------------- #
# 游戏目录解析
# --------------------------------------------------------------------------- #
class TestGameDirResolution:
    """``_resolve_game_dir`` 的优先级：显式参数 → app.game_path → data_dir/game。"""

    def test_explicit_override_wins(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        config.config.app.game_path = str(tmp_path / "configured")
        override = tmp_path / "explicit"
        manager = ResourceManager(config, game_dir=override)
        assert manager.game_dir == override

    def test_configured_game_path_is_used(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        config.config.app.game_path = str(tmp_path / "configured")
        manager = ResourceManager(config)
        assert manager.game_dir == tmp_path / "configured"

    def test_defaults_to_data_dir_game(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path))
        assert manager.game_dir == tmp_path / "data" / "game"


# --------------------------------------------------------------------------- #
# 资源源选择与来源模式
# --------------------------------------------------------------------------- #
class TestSourceModes:
    """资源源选择与传输层构造。"""

    def test_select_server_returns_none_when_all_disabled(self, tmp_path: Path) -> None:
        config = _config(tmp_path)
        for source in config.config.app.resource_sources:
            source.is_available = False
        manager = ResourceManager(config)
        assert manager._select_server(None) is None

    def test_unknown_server_name_returns_none(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path))
        assert manager._select_server("no-such-source") is None

    def test_local_mode_builds_local_transport(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="local")
        assert isinstance(manager._build_transport(), LocalIndexTransport)

    def test_http_mode_builds_http_transport(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="http")
        assert isinstance(manager._build_transport(), HttpIndexTransport)

    def test_unknown_mode_falls_back_to_auto(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="bogus")
        assert manager.source == "auto"

    def test_transport_is_cached(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="http")
        first = manager._get_transport()
        second = manager._get_transport()
        assert first is second
        assert manager.transport is first

    def test_injected_transport_takes_precedence(self, tmp_path: Path) -> None:
        injected = _FakeTransport(_manifest())
        manager = ResourceManager(_config(tmp_path), transport=injected)
        assert manager._get_transport() is injected
        assert manager.transport is None


# --------------------------------------------------------------------------- #
# 清单获取与降级
# --------------------------------------------------------------------------- #
class TestManifestRetrieval:
    """``_get_manifest`` 的来源模式、新鲜度与异常降级。"""

    @pytest.mark.asyncio
    async def test_local_mode_fetches_from_transport(self, tmp_path: Path) -> None:
        manifest = _manifest("local")
        transport = _FakeTransport(manifest)
        manager = ResourceManager(_config(tmp_path), source="local")
        manager.transport = transport

        result = await manager._get_manifest("oversea_neox2")

        assert result is manifest
        assert transport.calls == ["oversea_neox2"]

    @pytest.mark.asyncio
    async def test_auto_mode_uses_fresh_local_manifest(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="auto")
        local = _manifest("fresh")
        manager.patcher.save_manifest(local)

        def fail_build() -> object:
            raise AssertionError("本地清单新鲜时不应构造传输层")

        manager._build_transport = fail_build  # type: ignore[method-assign]

        result = await manager._get_manifest()

        assert result is not None
        assert result.version == "fresh"

    @pytest.mark.asyncio
    async def test_corrupt_local_manifest_falls_back_to_transport(
        self, tmp_path: Path
    ) -> None:
        manager = ResourceManager(_config(tmp_path), source="auto")
        manager.patcher.manifest_path.write_text("{not json", encoding="utf-8")
        remote = _manifest("remote")
        transport = _FakeTransport(remote)
        manager.transport = transport

        result = await manager._get_manifest()

        assert result is remote
        assert transport.calls == ["oversea_neox2"]

    @pytest.mark.asyncio
    async def test_transport_exception_returns_none(self, tmp_path: Path) -> None:
        manager = ResourceManager(
            _config(tmp_path), transport=_FakeTransport(error=RuntimeError("boom"))
        )
        assert await manager._get_manifest() is None

    @pytest.mark.asyncio
    async def test_update_error_includes_server_name(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), transport=_FakeTransport(None))
        result = await manager.update_resources("oversea_neox2")
        assert result.success is False
        assert result.error is not None
        assert "oversea_neox2" in result.error

    def test_manifest_stat_failure_marks_stale(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="auto")
        manager.patcher.manifest_path = _RaisingPath()  # type: ignore[assignment]
        assert manager._is_local_manifest_fresh() is False

    def test_missing_local_manifest_is_stale(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), source="auto")
        assert manager._is_local_manifest_fresh() is False


# --------------------------------------------------------------------------- #
# 文件校验
# --------------------------------------------------------------------------- #
class TestFileVerification:
    """``_verify_file`` 的缺失与抽样快检分支。"""

    def test_missing_file_is_invalid(self, tmp_path: Path) -> None:
        manager = ResourceManager(_config(tmp_path), transport=_FakeTransport())
        file_info = ResourceFile(
            name="a.bin", path="a.bin", size=0, md5="0" * 32, version="1"
        )
        assert manager._verify_file(file_info, tmp_path / "missing.bin") is False

    def test_partial_hash_fast_path(self, tmp_path: Path) -> None:
        data = b"payload" * 100
        path = tmp_path / "a.bin"
        path.write_bytes(data)
        validator = Validator()
        file_info = ResourceFile(
            name="a.bin",
            path="a.bin",
            size=len(data),
            md5="0" * 32,
            version="1",
            partial_hash=validator.sample_hash(path),
        )
        manager = ResourceManager(_config(tmp_path), transport=_FakeTransport())

        assert manager._verify_file(file_info, path) is True


# --------------------------------------------------------------------------- #
# 缓存维护
# --------------------------------------------------------------------------- #
class TestCacheMaintenance:
    """缓存清理/统计失败时返回安全值。"""

    def test_clean_cache_reports_rmtree_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = ResourceManager(_config(tmp_path), transport=_FakeTransport())

        def fail_rmtree(*_args: object, **_kwargs: object) -> None:
            raise OSError("busy")

        monkeypatch.setattr(manager_module.shutil, "rmtree", fail_rmtree)
        assert manager.clean_cache(all_files=True) is False

    def test_cache_info_reports_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = ResourceManager(_config(tmp_path), transport=_FakeTransport())

        def fail_stats(_directory: Path) -> tuple[int, int]:
            raise OSError("denied")

        monkeypatch.setattr(ResourceManager, "_dir_stats", staticmethod(fail_stats))
        assert manager.get_cache_info() == {}

    def test_dir_stats_missing_directory(self, tmp_path: Path) -> None:
        assert ResourceManager._dir_stats(tmp_path / "nope") == (0, 0)
