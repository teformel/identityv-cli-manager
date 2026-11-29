"""画质档位资源包管理单元测试。

覆盖本地目录 / zip 安装、清单校验复用、强制重装、删除、空间检查与
zip-slip 防护；全部使用 ``tmp_path``，不访问网络。
"""

import hashlib
import zipfile
from pathlib import Path

import pytest

from identityv_cli_manager.config.manager import ConfigManager
from identityv_cli_manager.exceptions import ResourceError
from identityv_cli_manager.resources.tiers import (
    ResourceTierManager,
    normalize_tier,
    safe_extract_zip,
)

pytestmark = pytest.mark.unit


def make_manager(
    tmp_path: Path, *, packs: dict[str, str] | None = None
) -> tuple[ResourceTierManager, ConfigManager]:
    """构造隔离的档位管理器。

    Args:
        tmp_path: pytest 临时目录。
        packs: 预置的档位来源。

    Returns:
        ``(管理器, 配置管理器)``。
    """
    game_dir = tmp_path / "game"
    config = ConfigManager(str(tmp_path / "config.yaml"))
    config.config.app.data_dir = str(tmp_path / "data")
    config.config.app.cache_dir = str(tmp_path / "cache")
    config.config.app.game_path = str(game_dir)
    config.config.app.quality_packs = packs or {}
    manager = ResourceTierManager(config, game_dir=game_dir)
    return manager, config


def write_manifest(directory: Path) -> None:
    """为目录生成一个含 ``path/size/md5`` 的清单。

    Args:
        directory: 档位目录。
    """
    entries = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.name != "manifest.json":
            data = path.read_bytes()
            entries.append(
                {
                    "path": path.relative_to(directory).as_posix(),
                    "size": len(data),
                    "md5": hashlib.md5(data).hexdigest(),
                }
            )
    import json

    (directory / "manifest.json").write_text(
        json.dumps({"version": "1.0.0", "files": entries}), encoding="utf-8"
    )


def test_normalize_tier_rejects_unknown() -> None:
    """非法档位应抛出资源错误。"""
    assert normalize_tier("HD") == "hd"
    with pytest.raises(ResourceError):
        normalize_tier("4k")


def test_install_from_local_directory(tmp_path: Path) -> None:
    """本地目录来源应复制到档位目录并登记默认档位。"""
    manager, _ = make_manager(tmp_path)
    source = tmp_path / "pack"
    source.mkdir()
    (source / "version").write_text("1.2.0", encoding="utf-8")
    (source / "a.bin").write_bytes(b"abc")

    status = manager.install("hd", config_url=str(source))

    assert status.installed is True
    assert status.active is True
    assert status.files == 2
    assert (manager.game_dir / "Client" / "Content" / "HD" / "a.bin").is_file()
    assert manager.active_tier == "hd"


def test_install_skips_when_manifest_ok_and_force_reinstalls(
    tmp_path: Path,
) -> None:
    """清单校验通过时复用安装，``force_md5`` 则强制重新落盘。"""
    manager, _ = make_manager(tmp_path)
    source = tmp_path / "pack"
    source.mkdir()
    target_file = source / "a.bin"
    target_file.write_bytes(b"abc")
    write_manifest(source)

    manager.install("hd", config_url=str(source))
    installed = manager.game_dir / "Client" / "Content" / "HD"
    installed_file = installed / "a.bin"
    first_mtime = installed_file.stat().st_mtime_ns

    manager.install("hd", config_url=str(source))
    assert installed_file.stat().st_mtime_ns == first_mtime

    installed_file.write_bytes(b"broken")
    assert manager.verify("hd").corrupted == ["a.bin"]

    manager.install("hd", config_url=str(source), force_md5=True)
    assert installed_file.read_bytes() == b"abc"


def test_install_from_zip(tmp_path: Path) -> None:
    """zip 来源应被安全解压到档位目录。"""
    manager, _ = make_manager(tmp_path)
    archive = tmp_path / "hd.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("a.bin", b"abc")
        bundle.writestr("version", "2.0.0")

    status = manager.install("uhd", config_url=str(archive))

    assert status.installed is True
    assert status.version == "2.0.0"
    assert (manager.tier_dir("uhd") / "a.bin").read_bytes() == b"abc"


def test_remove_clears_directory_and_active(tmp_path: Path) -> None:
    """删除档位后目录消失、默认档位清空。"""
    manager, _ = make_manager(tmp_path)
    source = tmp_path / "pack"
    source.mkdir()
    (source / "a.bin").write_bytes(b"abc")
    manager.install("sd", config_url=str(source))

    status = manager.remove("sd")

    assert status.installed is False
    assert manager.active_tier is None
    assert not manager.tier_dir("sd").exists()


def test_space_shortage_reports_unconfigured(tmp_path: Path) -> None:
    """未配置来源时应提示配置方式。"""
    manager, _ = make_manager(tmp_path)

    assert manager.space_shortage("hd") == "未配置档位包来源"
    with pytest.raises(ResourceError, match="未配置 HD 档位包来源"):
        manager.install("hd")


def test_safe_extract_rejects_traversal(tmp_path: Path) -> None:
    """含 ``..`` 的 zip 条目必须被拒绝。"""
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../evil.txt", b"x")

    with pytest.raises(ResourceError, match="越界路径"):
        safe_extract_zip(archive, tmp_path / "dest")
    assert not (tmp_path / "evil.txt").exists()
