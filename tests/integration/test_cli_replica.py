"""复刻功能面的 CLI 集成测试。

覆盖 ``resource`` 档位菜单 / 子命令、``predownload``、``log``、全局
``--path``、``update`` 与省略参数的非交互分支。
"""

import hashlib
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from identityv_cli_manager import cli as cli_module
from identityv_cli_manager.cli import app
from identityv_cli_manager.config.manager import ConfigManager

pytestmark = pytest.mark.integration


def make_config(tmp_path: Path) -> str:
    """创建指向临时目录的配置文件并返回路径。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        配置文件路径字符串。
    """
    config = ConfigManager(str(tmp_path / "config.yaml"))
    config.config.app.data_dir = str(tmp_path / "data")
    config.config.app.cache_dir = str(tmp_path / "cache")
    config.config.app.game_path = str(tmp_path / "game")
    config.save_config()
    return str(config.config_path)


def make_tier_pack(tmp_path: Path) -> Path:
    """创建本地档位包目录。

    Args:
        tmp_path: pytest 临时目录。

    Returns:
        档位包目录。
    """
    source = tmp_path / "pack"
    source.mkdir()
    (source / "version").write_text("3.0.0", encoding="utf-8")
    (source / "a.bin").write_bytes(b"abc")
    return source


def test_resource_menu_without_subcommand(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """非交互终端下 ``resource`` 应打印档位状态表。"""
    config = make_config(tmp_path)

    result = cli_runner.invoke(app, ["resource", "--config", config])

    assert result.exit_code == 0
    assert "SD · 流畅" in result.stdout
    assert "未安装" in result.stdout


def test_resource_hd_install_status_and_remove(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """``resource hd`` 应安装、被 status 展示，并可用 ``--remove`` 删除。"""
    config = make_config(tmp_path)
    source = make_tier_pack(tmp_path)

    installed = cli_runner.invoke(
        app,
        ["resource", "hd", "--config-url", str(source), "--config", config],
    )

    assert installed.exit_code == 0
    assert "HD · 高清 已就绪" in installed.stdout
    assert (tmp_path / "game" / "Client" / "Content" / "HD" / "a.bin").is_file()

    status = cli_runner.invoke(app, ["status", "--config", config])
    assert status.exit_code == 0
    assert "HD · 高清" in status.stdout

    removed = cli_runner.invoke(
        app,
        ["resource", "hd", "--remove", "--config", config],
        input="y\n",
    )
    assert removed.exit_code == 0
    assert "HD 档位已删除" in removed.stdout
    assert not (tmp_path / "game" / "Client" / "Content" / "HD").exists()


def test_resource_hd_without_source_fails(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """未配置来源时安装应失败并提示配置方式。"""
    config = make_config(tmp_path)

    result = cli_runner.invoke(app, ["resource", "hd", "--config", config])

    assert result.exit_code == 1
    assert "未配置 HD 档位包来源" in result.stdout


def test_predownload_and_apply(cli_runner: CliRunner, tmp_path: Path) -> None:
    """``predownload`` 下载后可用 ``apply`` 合并到游戏目录。"""
    config = make_config(tmp_path)
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Client/Content/HD/a.bin", b"patched")
    payload = {
        "version": "9.9.9",
        "packs": [
            {
                "name": "hd",
                "url": archive.name,
                "size": archive.stat().st_size,
                "md5": hashlib.md5(archive.read_bytes()).hexdigest(),
            }
        ],
    }
    packs_config = tmp_path / "packs.json"
    packs_config.write_text(json.dumps(payload), encoding="utf-8")

    downloaded = cli_runner.invoke(
        app,
        [
            "predownload",
            "--config-url",
            str(packs_config),
            "--dir",
            str(tmp_path / "game"),
            "--config",
            config,
        ],
    )
    assert downloaded.exit_code == 0
    assert "增量包下载完成" in downloaded.stdout

    applied = cli_runner.invoke(
        app,
        [
            "predownload",
            "apply",
            "--dir",
            str(tmp_path / "game"),
            "--config",
            config,
        ],
        input="y\n",
    )
    assert applied.exit_code == 0
    assert "已应用 1 个增量包" in applied.stdout
    assert (
        tmp_path / "game" / "Client" / "Content" / "HD" / "a.bin"
    ).read_bytes() == b"patched"


def test_log_extracts_gacha_url(cli_runner: CliRunner, tmp_path: Path) -> None:
    """``log`` 应从 Client.log 提取抽卡链接。"""
    game_dir = tmp_path / "game"
    logs = game_dir / "Client" / "Saved" / "Logs"
    logs.mkdir(parents=True)
    (logs / "Client.log").write_text(
        "visit https://example.com/gacha/records?id=42 now", encoding="utf-8"
    )

    result = cli_runner.invoke(app, ["log", "--dir", str(game_dir)])

    assert result.exit_code == 0
    assert "https://example.com/gacha/records?id=42" in result.stdout
    assert "共 1 条链接" in result.stdout


def test_log_missing_file_reports(cli_runner: CliRunner, tmp_path: Path) -> None:
    """日志缺失时应给出提示而不是崩溃。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    result = cli_runner.invoke(app, ["log", "--dir", str(empty)])

    assert result.exit_code == 0
    assert "未在日志中找到抽卡记录链接" in result.stdout


def test_global_path_is_remembered(cli_runner: CliRunner, tmp_path: Path) -> None:
    """全局 ``--path`` 应写入配置并在 status 中展示。"""
    game_dir = tmp_path / "game"
    game_dir.mkdir()

    result = cli_runner.invoke(app, ["--path", str(game_dir), "status"])

    assert result.exit_code == 0
    assert "默认游戏目录已更新" in result.stdout
    stored = ConfigManager().get_app_config().game_path
    assert Path(stored) == game_dir.resolve()


def test_download_requires_server_in_non_interactive(
    cli_runner: CliRunner,
) -> None:
    """非交互终端省略渠道服时应明确报错。"""
    result = cli_runner.invoke(app, ["download"])

    assert result.exit_code == 1
    assert "非交互环境请指定渠道服" in result.stdout


def test_config_set_quality_packs_accepts_json(
    cli_runner: CliRunner, tmp_path: Path
) -> None:
    """``config set`` 应接受字典类配置的 JSON 字符串。"""
    config = make_config(tmp_path)

    result = cli_runner.invoke(
        app,
        [
            "config",
            "set",
            "quality_packs",
            '{"hd": "/packs/hd.zip"}',
            "--config",
            config,
        ],
    )

    assert result.exit_code == 0
    loaded = ConfigManager(config).get_app_config().quality_packs
    assert loaded == {"hd": "/packs/hd.zip"}


def test_update_prefers_uv_when_no_repo(
    cli_runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无源码仓库时应回落到 ``uv tool upgrade``。"""
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        _ = kwargs
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_module, "_detect_source_repo", lambda: None)
    monkeypatch.setattr(cli_module.shutil, "which", lambda _name: "uv")
    monkeypatch.setattr(cli_module.subprocess, "run", fake_run)

    result = cli_runner.invoke(app, ["update"])

    assert result.exit_code == 0
    assert calls == [["uv", "tool", "upgrade", "identityv-cli-manager"]]
    assert "uv 更新指令已执行" in result.stdout


def test_update_from_source_repo(
    cli_runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """检测到源码仓库时应先 git pull 再 uv tool install。"""
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        _ = kwargs
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_module, "_detect_source_repo", lambda: tmp_path)
    monkeypatch.setattr(cli_module.subprocess, "run", fake_run)

    result = cli_runner.invoke(app, ["update"])

    assert result.exit_code == 0
    assert calls[0] == ["git", "-C", str(tmp_path), "pull"]
    assert calls[1][:3] == ["uv", "tool", "install"]
    assert "源码更新完成" in result.stdout
