"""``ChannelSwitcher`` 的容错与错误分支测试。

主文件 ``test_checkout.py`` 覆盖了正常路径；本文件专门验证文档承诺的
「失败降级」：版本文件 / 渠道配置不可读、缓存元数据损坏、缓存文件缺失、
目录穿越、复制或写盘失败等场景都必须返回失败结果而不是抛出异常。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from identityv_cli_manager.servers import checkout as checkout_module
from identityv_cli_manager.servers.checkout import (
    CACHE_DIR_NAME,
    CACHE_META_NAME,
    DEFAULT_ENDPOINTS,
    SNAPSHOT_NAME,
    ChannelSwitcher,
    DownloadResult,
)

pytestmark = pytest.mark.unit


def _switcher(config_manager: Any) -> ChannelSwitcher:
    """构造不触网的切换器。"""
    return ChannelSwitcher(config_manager)


def _cache_dir(game_dir: Path, server: str = "bserver") -> Path:
    """返回指定渠道服的缓存目录。"""
    return game_dir / CACHE_DIR_NAME / server


def _write_meta(
    cache_dir: Path, *, version: str = "", files: list[str] | None = None
) -> None:
    """写入一份缓存元数据。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / CACHE_META_NAME).write_text(
        json.dumps(
            {
                "server": cache_dir.name,
                "version": version,
                "created_at": "2026-01-01T00:00:00",
                "files": files or [],
            }
        ),
        encoding="utf-8",
    )


class TestReadFailures:
    """版本与渠道配置读取失败时的降级。"""

    def test_read_version_skips_unreadable_file(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """版本文件不可读时继续尝试其它候选名，最终返回空串。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "version").write_text("1.0.0", encoding="utf-8")
        real_read = Path.read_text

        def fake_read(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == "version":
                raise OSError("denied")
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read)

        assert _switcher(config_manager).read_version(game_dir) == ""

    def test_detect_content_skips_unreadable_config(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """渠道配置不可读时按未命中处理。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "KRSDKConfig.json").write_text('{"channel": "bilibili"}', "utf-8")
        real_read = Path.read_text

        def fake_read(self: Path, *args: Any, **kwargs: Any) -> str:
            if self.name == "KRSDKConfig.json":
                raise OSError("denied")
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", fake_read)

        assert _switcher(config_manager)._detect_by_content(game_dir) is None

    def test_endpoint_falls_back_for_unknown_server(self, config_manager: Any) -> None:
        """未知渠道服回落到官方接口。"""
        switcher = _switcher(config_manager)

        assert switcher._endpoint("mystery") == DEFAULT_ENDPOINTS["official"]


class TestCacheMetadata:
    """缓存元数据的缺失 / 损坏 / 类型错误。"""

    def test_read_meta_missing_returns_empty(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """元数据文件缺失时返回空元数据。"""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()

        meta = _switcher(config_manager)._read_meta(cache_dir)

        assert meta.server == "cache"
        assert meta.version == ""
        assert meta.files == []

    def test_read_meta_corrupt_json_returns_empty(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """元数据不是合法 JSON 时返回空元数据。"""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / CACHE_META_NAME).write_text("{oops", encoding="utf-8")

        assert _switcher(config_manager)._read_meta(cache_dir).files == []

    def test_read_meta_non_mapping_returns_empty(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """元数据根节点不是对象时返回空元数据。"""
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / CACHE_META_NAME).write_text("[]", encoding="utf-8")

        assert _switcher(config_manager)._read_meta(cache_dir).version == ""

    def test_version_changed_without_version_file_returns_false(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """没有版本文件时视为版本未变化。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()

        assert _switcher(config_manager)._version_changed(game_dir) is False


class TestCacheWriteFailures:
    """写缓存 / 快照 / 配置失败时的降级。"""

    def test_write_cache_skips_missing_and_copy_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """源文件缺失与复制失败都只跳过该文件。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "ok.bin").write_text("data", encoding="utf-8")

        def fail_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("copy failed")

        monkeypatch.setattr(checkout_module.shutil, "copy2", fail_copy)
        result = DownloadResult(
            success=True,
            server="bserver",
            game_dir=game_dir,
            files=["missing.bin", "ok.bin"],
        )

        stored = _switcher(config_manager)._write_cache(game_dir, "bserver", result)

        assert stored == []

    def test_write_cache_meta_failure_is_tolerated(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """元数据写盘失败不影响已复制的文件统计。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "ok.bin").write_text("data", encoding="utf-8")
        real_write = Path.write_text

        def fake_write(self: Path, *args: Any, **kwargs: Any) -> int:
            if self.name == CACHE_META_NAME:
                raise OSError("disk full")
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fake_write)
        result = DownloadResult(
            success=True, server="bserver", game_dir=game_dir, files=["ok.bin"]
        )

        assert _switcher(config_manager)._write_cache(game_dir, "bserver", result) == [
            "ok.bin"
        ]

    def test_capture_current_handles_copy_and_meta_failures(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """快照当前渠道服时复制失败与元数据写入失败都不抛异常。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "IdentityV.exe").write_text("x", encoding="utf-8")
        switcher = _switcher(config_manager)
        monkeypatch.setattr(
            switcher,
            "client_files",
            lambda _server: [
                {"name": "IdentityV.exe", "path": "IdentityV.exe", "url": ""}
            ],
        )

        def fail_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("copy failed")

        real_copy = shutil.copy2
        monkeypatch.setattr(checkout_module.shutil, "copy2", fail_copy)
        assert switcher._capture_current(game_dir, "official") == []

        real_write = Path.write_text
        meta_write_failed = {"value": False}

        def fake_write(self: Path, *args: Any, **kwargs: Any) -> int:
            if self.name == CACHE_META_NAME and not meta_write_failed["value"]:
                meta_write_failed["value"] = True
                raise OSError("disk full")
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(checkout_module.shutil, "copy2", real_copy)
        monkeypatch.setattr(Path, "write_text", fake_write)
        assert switcher._capture_current(game_dir, "official") == ["IdentityV.exe"]

    def test_load_snapshot_handles_corrupt_and_non_mapping(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """快照损坏或根节点不是对象时返回 None。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        snapshot = game_dir / CACHE_DIR_NAME / SNAPSHOT_NAME
        snapshot.parent.mkdir(parents=True)

        snapshot.write_text("{bad", encoding="utf-8")
        assert _switcher(config_manager)._load_snapshot(game_dir) is None

        snapshot.write_text("[]", encoding="utf-8")
        assert _switcher(config_manager)._load_snapshot(game_dir) is None


class TestRestoreFailures:
    """从缓存恢复时的各类失败。"""

    def test_is_corrupted_without_cache_returns_false(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """没有缓存基准时无法判定损坏。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        path = game_dir / "a.bin"
        path.write_text("x", encoding="utf-8")

        assert (
            _switcher(config_manager)._is_corrupted(game_dir, "bserver", path, "a.bin")
            is False
        )

    def test_is_corrupted_hash_error_returns_false(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """哈希计算失败时按未损坏处理。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        cache_dir = _cache_dir(game_dir)
        cache_dir.mkdir(parents=True)
        (cache_dir / "a.bin").write_text("x", encoding="utf-8")
        path = game_dir / "a.bin"
        path.write_text("y", encoding="utf-8")

        def fail_hash(*_args: Any, **_kwargs: Any) -> str:
            raise OSError("denied")

        monkeypatch.setattr(
            "identityv_cli_manager.resources.validator.Validator.hash_file", fail_hash
        )

        assert (
            _switcher(config_manager)._is_corrupted(game_dir, "bserver", path, "a.bin")
            is False
        )

    def test_restore_single_missing_and_copy_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缓存缺失返回 False，复制失败也返回 False。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        switcher = _switcher(config_manager)
        assert switcher._restore_single(game_dir, "bserver", "a.bin") is False

        cache_dir = _cache_dir(game_dir)
        cache_dir.mkdir(parents=True)
        (cache_dir / "a.bin").write_text("x", encoding="utf-8")

        def fail_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("copy failed")

        monkeypatch.setattr(checkout_module.shutil, "copy2", fail_copy)
        assert switcher._restore_single(game_dir, "bserver", "a.bin") is False

    def test_restore_from_cache_version_mismatch(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """缓存记录的版本与当前版本不一致时回落。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "version").write_text("2.0", encoding="utf-8")
        _write_meta(_cache_dir(game_dir), version="1.0", files=[])

        assert (
            _switcher(config_manager)._restore_from_cache(game_dir, "bserver") is None
        )

    def test_restore_from_cache_missing_file(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """元数据列出但缓存文件缺失时回落。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        _write_meta(_cache_dir(game_dir), files=["gone.bin"])

        assert (
            _switcher(config_manager)._restore_from_cache(game_dir, "bserver") is None
        )

    def test_restore_from_cache_traversal_rejected(
        self, config_manager: Any, tmp_path: Path
    ) -> None:
        """缓存元数据中的越界路径被拒绝。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        cache_root = game_dir / CACHE_DIR_NAME
        cache_root.mkdir()
        (cache_root / "evil.bin").write_text("x", encoding="utf-8")
        _write_meta(cache_root / "bserver", files=["../evil.bin"])

        assert (
            _switcher(config_manager)._restore_from_cache(game_dir, "bserver") is None
        )
        assert not (tmp_path / "evil.bin").exists()

    def test_restore_from_cache_copy_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """复制缓存文件失败时回落。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        cache_dir = _cache_dir(game_dir)
        cache_dir.mkdir(parents=True)
        (cache_dir / "a.bin").write_text("x", encoding="utf-8")
        _write_meta(cache_dir, files=["a.bin"])

        def fail_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("copy failed")

        monkeypatch.setattr(checkout_module.shutil, "copy2", fail_copy)

        assert (
            _switcher(config_manager)._restore_from_cache(game_dir, "bserver") is None
        )


class TestMaintenanceFailures:
    """维护类操作的失败分支。"""

    def test_reset_cache_reports_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """删除缓存目录失败时返回 False。"""
        game_dir = tmp_path / "game"
        (game_dir / CACHE_DIR_NAME / "bserver").mkdir(parents=True)

        def fail_rmtree(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("busy")

        monkeypatch.setattr(checkout_module.shutil, "rmtree", fail_rmtree)

        assert _switcher(config_manager).reset_cache(game_dir) is False

    def test_backup_channel_configs_copy_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """备份单个配置失败时跳过并返回已备份数量。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        (game_dir / "KRSDKConfig.json").write_text("{}", encoding="utf-8")

        def fail_copy(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("copy failed")

        monkeypatch.setattr(checkout_module.shutil, "copy2", fail_copy)

        assert _switcher(config_manager)._backup_channel_configs(game_dir) == 0

    def test_apply_channel_configs_write_failure(
        self, config_manager: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """渠道标记写入失败时只记日志。"""
        game_dir = tmp_path / "game"
        game_dir.mkdir()
        real_write = Path.write_text

        def fake_write(self: Path, *args: Any, **kwargs: Any) -> int:
            if self.name == "channel_bserver.json":
                raise OSError("read-only")
            return real_write(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fake_write)

        _switcher(config_manager)._apply_channel_configs(game_dir, "bserver")

        assert not (game_dir / "channel_bserver.json").exists()


def test_lazy_downloader_is_cached(config_manager: Any) -> None:
    """默认下载器只构造一次。"""
    switcher = _switcher(config_manager)

    first = switcher._downloader()
    second = switcher._downloader()

    assert first is second
