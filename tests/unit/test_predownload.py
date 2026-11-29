"""增量包预下载 / 应用单元测试。

使用本地 JSON 配置与本地 zip 包，不访问真实网络。
"""

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from identityv_cli_manager.config.manager import ConfigManager
from identityv_cli_manager.exceptions import ResourceError
from identityv_cli_manager.resources.predownload import PredownloadManager

pytestmark = pytest.mark.unit


def make_manager(tmp_path: Path) -> tuple[PredownloadManager, ConfigManager]:
    """构造隔离的增量包管理器。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        ``(管理器, 配置管理器)``。
    """
    config = ConfigManager(str(tmp_path / "config.yaml"))
    config.config.app.data_dir = str(tmp_path / "data")
    config.config.app.cache_dir = str(tmp_path / "cache")
    config.config.app.game_path = str(tmp_path / "game")
    manager = PredownloadManager(config, game_dir=tmp_path / "game")
    return manager, config


def make_pack(tmp_path: Path) -> Path:
    """创建一个含游戏文件的增量 zip 包。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        zip 文件路径。
    """
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Client/Content/HD/a.bin", b"patched")
    return archive


def make_config(tmp_path: Path, pack: Path, *, url: str | None = None) -> Path:
    """写出增量包配置 JSON。

    Args:
        tmp_path: pytest 临时目录。
        pack: 增量包路径。
        url: 覆盖条目中的 url。

    Returns:
        配置文件路径。
    """
    payload = {
        "version": "9.9.9",
        "packs": [
            {
                "name": "hd",
                "url": url or pack.name,
                "size": pack.stat().st_size,
                "md5": hashlib.md5(pack.read_bytes()).hexdigest(),
            }
        ],
    }
    path = tmp_path / "packs.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_download_and_apply_local_pack(tmp_path: Path) -> None:
    """本地配置与本地 zip 应完成下载、登记与应用。"""
    manager, _ = make_manager(tmp_path)
    pack = make_pack(tmp_path)
    config_path = make_config(tmp_path, pack)

    state = manager.download(config_url=str(config_path))

    assert state["version"] == "9.9.9"
    assert len(state["packs"]) == 1
    assert Path(state["packs"][0]["path"]).is_file()

    applied = manager.apply()

    assert applied["applied"] is True
    assert (
        manager.game_dir / "Client" / "Content" / "HD" / "a.bin"
    ).read_bytes() == b"patched"


def test_download_without_config_url_raises(tmp_path: Path) -> None:
    """未配置地址时应给出明确错误。"""
    manager, _ = make_manager(tmp_path)

    with pytest.raises(ResourceError, match="未配置增量包配置地址"):
        manager.download()


def test_download_rejects_non_zip(tmp_path: Path) -> None:
    """非 zip 增量包应被拒绝。"""
    manager, _ = make_manager(tmp_path)
    pack = tmp_path / "pack.exe"
    pack.write_bytes(b"x")
    config_path = make_config(tmp_path, pack, url="pack.exe")

    with pytest.raises(ResourceError, match="不是 zip 格式"):
        manager.download(config_url=str(config_path))


def test_download_rejects_invalid_structure(tmp_path: Path) -> None:
    """缺少 pack 列表的配置应被拒绝。"""
    manager, _ = make_manager(tmp_path)
    config_path = tmp_path / "packs.json"
    config_path.write_text('{"version": "1.0"}', encoding="utf-8")

    with pytest.raises(ResourceError, match="缺少 pack 列表"):
        manager.download(config_url=str(config_path))


def test_apply_without_download_raises(tmp_path: Path) -> None:
    """没有已下载增量包时应用应失败。"""
    manager, _ = make_manager(tmp_path)

    with pytest.raises(ResourceError, match="没有可应用的增量包"):
        manager.apply()


def test_apply_rejects_traversal_pack(tmp_path: Path) -> None:
    """含越界路径的增量包不得写出游戏目录。"""
    manager, _ = make_manager(tmp_path)
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../evil.txt", b"x")
    config_path = make_config(tmp_path, archive, url="bad.zip")

    manager.download(config_url=str(config_path))
    with pytest.raises(ResourceError, match="越界路径"):
        manager.apply()
    assert not (tmp_path / "evil.txt").exists()
