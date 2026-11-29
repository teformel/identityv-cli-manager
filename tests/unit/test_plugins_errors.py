"""插件系统的错误分支测试。

主测试文件覆盖发现 / 加载 / 启用的正常路径；本文件验证文档承诺的
「单个插件失败不影响其它插件」：非法插件名、入口缺失、回调抛错、
状态文件损坏或不可写都必须被隔离为 ``PluginError`` / ``ERROR`` 状态。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType

import pytest

from identityv_cli_manager.exceptions import PluginError
from identityv_cli_manager.plugins import PluginManager, PluginState
from identityv_cli_manager.plugins import manager as plugin_module
from identityv_cli_manager.plugins.manager import _DefaultPluginContext

pytestmark = pytest.mark.unit

VALID_PLUGIN = """\
from identityv_cli_manager.plugins import Plugin


class Demo(Plugin):
    name = "{name}"
    version = "1.0.0"

    def on_enable(self) -> None:
        pass
"""

FAILING_ENABLE_PLUGIN = """\
from identityv_cli_manager.plugins import Plugin


class Demo(Plugin):
    name = "{name}"
    version = "1.0.0"

    def on_enable(self) -> None:
        raise RuntimeError("enable boom")
"""

FAILING_DISABLE_PLUGIN = """\
from identityv_cli_manager.plugins import Plugin


class Demo(Plugin):
    name = "{name}"
    version = "1.0.0"

    def on_enable(self) -> None:
        pass

    def on_disable(self) -> None:
        raise RuntimeError("disable boom")
"""

FAILING_LOAD_PLUGIN = """\
from identityv_cli_manager.plugins import Plugin


class Demo(Plugin):
    name = "{name}"
    version = "1.0.0"

    def on_load(self) -> None:
        raise RuntimeError("load boom")

    def on_enable(self) -> None:
        pass
"""


def _manager(tmp_path: Path) -> PluginManager:
    """构造隔离的插件管理器。"""
    return PluginManager(tmp_path / "plugins", state_file=tmp_path / "plugins.json")


def _write_plugin(tmp_path: Path, name: str, body: str) -> Path:
    """写入一个单文件插件并返回路径。"""
    plugin_dir = tmp_path / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    path = plugin_dir / f"{name}.py"
    path.write_text(body.format(name=name), encoding="utf-8")
    return path


class TestPluginContext:
    """默认上下文的最小接口。"""

    def test_get_config_returns_empty_dict(self) -> None:
        """默认上下文不提供配置。"""
        assert _DefaultPluginContext("demo").get_config() == {}

    @pytest.mark.parametrize(
        "level", ["debug", "warning", "warn", "error", "critical", "info", "other"]
    )
    def test_log_accepts_all_levels(self, level: str) -> None:
        """任意日志级别都不应抛异常。"""
        _DefaultPluginContext("demo").log(level, "hello")


class TestDiscoveryAndLoadingFailures:
    """发现与加载阶段的失败隔离。"""

    def test_invalid_plugin_name_is_skipped(self, tmp_path: Path) -> None:
        """文件名不符合命名规范时跳过该插件。"""
        plugin_dir = tmp_path / "plugins"
        plugin_dir.mkdir()
        (plugin_dir / "bad name.py").write_text(VALID_PLUGIN.format(name="x"), "utf-8")

        assert _manager(tmp_path).discover() == []

    def test_load_unknown_plugin_raises(self, tmp_path: Path) -> None:
        """加载未发现的插件抛出 PluginError。"""
        with pytest.raises(PluginError):
            _manager(tmp_path).load_plugin("missing")

    def test_missing_entry_file_marks_error(self, tmp_path: Path) -> None:
        """发现后入口文件被删除时标记为 ERROR。"""
        path = _write_plugin(tmp_path, "demo", VALID_PLUGIN)
        manager = _manager(tmp_path)
        manager.discover()
        path.unlink()

        with pytest.raises(PluginError):
            manager.load_plugin("demo")

        meta = manager.get_plugin("demo")
        assert meta is not None
        assert meta.state is PluginState.ERROR
        assert meta.error

    def test_on_load_failure_marks_error(self, tmp_path: Path) -> None:
        """``on_load`` 抛错时加载失败并清理实例。"""
        _write_plugin(tmp_path, "demo", FAILING_LOAD_PLUGIN)
        manager = _manager(tmp_path)

        with pytest.raises(PluginError):
            manager.load_plugin("demo")

        meta = manager.get_plugin("demo")
        assert meta is not None
        assert meta.state is PluginState.ERROR
        assert "load boom" in (meta.error or "")

    def test_import_module_without_loader_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无法创建模块加载器时抛出 PluginError。"""
        _write_plugin(tmp_path, "demo", VALID_PLUGIN)
        monkeypatch.setattr(
            plugin_module.importlib.util,
            "spec_from_file_location",
            lambda *_a, **_k: None,
        )

        with pytest.raises(PluginError):
            _manager(tmp_path).load_plugin("demo")


class TestEnableDisableFailures:
    """启停回调抛错时的隔离。"""

    def test_enable_failure_returns_false(self, tmp_path: Path) -> None:
        """``on_enable`` 抛错时返回 False 并标记 ERROR。"""
        _write_plugin(tmp_path, "demo", FAILING_ENABLE_PLUGIN)
        manager = _manager(tmp_path)

        assert manager.enable_plugin("demo") is False
        meta = manager.get_plugin("demo")
        assert meta is not None
        assert meta.state is PluginState.ERROR

    def test_disable_callback_failure_is_tolerated(self, tmp_path: Path) -> None:
        """禁用时回调抛错仍应完成状态切换。"""
        _write_plugin(tmp_path, "demo", FAILING_DISABLE_PLUGIN)
        manager = _manager(tmp_path)
        assert manager.enable_plugin("demo") is True

        assert manager.disable_plugin("demo") is True
        meta = manager.get_plugin("demo")
        assert meta is not None
        assert meta.enabled is False

    def test_unload_not_loaded_returns_false(self, tmp_path: Path) -> None:
        """未加载的插件卸载返回 False。"""
        _write_plugin(tmp_path, "demo", VALID_PLUGIN)

        assert _manager(tmp_path).unload_plugin("demo") is False

    def test_unload_callback_failure_is_tolerated(self, tmp_path: Path) -> None:
        """卸载时 ``on_disable`` 抛错仍应成功移除实例。"""
        _write_plugin(tmp_path, "demo", FAILING_DISABLE_PLUGIN)
        manager = _manager(tmp_path)
        assert manager.enable_plugin("demo") is True

        assert manager.unload_plugin("demo") is True
        assert manager._instances.get("demo") is None


class TestPluginClassLookup:
    """``_find_plugin_class`` 的边界。"""

    def test_inspect_failure_raises_plugin_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``inspect.getmembers`` 失败时包装为 PluginError。"""
        module = ModuleType("demo_mod")
        monkeypatch.setattr(
            plugin_module.inspect, "getmembers", lambda *_a, **_k: 1 / 0
        )

        with pytest.raises(PluginError):
            _manager(tmp_path)._find_plugin_class(module, tmp_path / "demo.py")

    def test_module_without_plugin_subclass_raises(self, tmp_path: Path) -> None:
        """模块中没有 Plugin 子类时抛出 PluginError。"""
        module = ModuleType("empty_mod")
        module.plain_function = lambda: None  # type: ignore[attr-defined]

        with pytest.raises(PluginError):
            _manager(tmp_path)._find_plugin_class(module, tmp_path / "demo.py")


class TestStateFileFailures:
    """状态文件的读取与写入失败。"""

    def test_missing_state_file_returns_empty(self, tmp_path: Path) -> None:
        """状态文件不存在时视为没有启用项。"""
        manager = _manager(tmp_path)

        assert manager.is_enabled("demo") is False

    def test_corrupt_state_file_returns_empty(self, tmp_path: Path) -> None:
        """状态文件不是合法 JSON 时返回空集合。"""
        state = tmp_path / "plugins.json"
        state.write_text("{bad", encoding="utf-8")

        assert _manager(tmp_path).is_enabled("demo") is False

    def test_non_mapping_state_returns_empty(self, tmp_path: Path) -> None:
        """状态文件根节点不是对象时返回空集合。"""
        state = tmp_path / "plugins.json"
        state.write_text("[]", encoding="utf-8")

        assert _manager(tmp_path).is_enabled("demo") is False

    def test_non_list_enabled_returns_empty(self, tmp_path: Path) -> None:
        """``enabled`` 字段不是列表时返回空集合。"""
        state = tmp_path / "plugins.json"
        state.write_text(json.dumps({"enabled": "demo"}), encoding="utf-8")

        assert _manager(tmp_path).is_enabled("demo") is False

    def test_save_state_failure_raises_plugin_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """状态文件写入失败时抛出 PluginError。"""
        manager = _manager(tmp_path)

        def fail_write(*_args, **_kwargs) -> int:
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_text", fail_write)

        with pytest.raises(PluginError):
            manager._save_state()
