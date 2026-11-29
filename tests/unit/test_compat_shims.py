"""向后兼容层与包入口的单元测试。

覆盖 :mod:`identityv_cli_manager.utils.config` 的轻量 YAML 读写，以及
``utils.crypto`` / ``utils.security`` 两个再导出层与 ``main`` / ``get_app``
入口是否仍可用。这些代码本身不承载业务逻辑，但一旦被误删或改名，
旧脚本的 ``from identityv_cli_manager.utils import ...`` 会直接崩溃。
"""

import importlib

import pytest

from identityv_cli_manager import __version__, get_app
from identityv_cli_manager.exceptions import ConfigError
from identityv_cli_manager.utils import config as config_utils


@pytest.mark.unit
class TestCompatExports:
    """兼容再导出层与包入口。"""

    def test_utils_crypto_reexports_security_functions(self) -> None:
        """``utils.crypto`` 应再导出与安全模块相同的函数对象。"""
        compat = importlib.import_module("identityv_cli_manager.utils.crypto")
        security = importlib.import_module("identityv_cli_manager.security.crypto")

        assert compat.encrypt_data is security.encrypt_data
        assert compat.decrypt_data is security.decrypt_data
        assert compat.hash_password is security.hash_password
        assert compat.verify_password is security.verify_password
        assert compat.generate_key is security.generate_key

    def test_utils_security_reexports_password_helpers(self) -> None:
        """``utils.security`` 应再导出与安全模块相同的密码函数对象。"""
        compat = importlib.import_module("identityv_cli_manager.utils.security")
        crypto = importlib.import_module("identityv_cli_manager.security.crypto")

        assert compat.encrypt_with_password is crypto.encrypt_with_password
        assert compat.decrypt_with_password is crypto.decrypt_with_password
        assert compat.hash_password is crypto.hash_password
        assert compat.verify_password is crypto.verify_password

    def test_get_app_returns_typer_instance(self) -> None:
        """``get_app()`` 应惰性返回 CLI 应用实例。"""
        import typer

        assert isinstance(get_app(), typer.Typer)
        assert __version__

    def test_main_module_exposes_app(self) -> None:
        """``python -m identityv_cli_manager.main`` 的入口对象应存在。"""
        main = importlib.import_module("identityv_cli_manager.main")

        assert main.app is get_app()


@pytest.mark.unit
class TestConfigUtils:
    """轻量 YAML 配置读写。"""

    def test_default_config_path_points_to_user_profile(self) -> None:
        """默认路径应为 ``~/.config/identityv/config.yaml``。"""
        path = config_utils.default_config_path()

        assert path.name == "config.yaml"
        assert path.parent.name == "identityv"

    def test_load_missing_file_returns_empty_dict(self, tmp_path) -> None:
        """文件不存在时返回空字典。"""
        assert config_utils.load_config(tmp_path / "missing.yaml") == {}

    def test_load_empty_file_returns_empty_dict(self, tmp_path) -> None:
        """空的 YAML 文件返回空字典。"""
        target = tmp_path / "empty.yaml"
        target.write_text("", encoding="utf-8")

        assert config_utils.load_config(target) == {}

    def test_load_rejects_non_mapping_root(self, tmp_path) -> None:
        """根节点不是映射时抛出 :class:`ConfigError`。"""
        target = tmp_path / "list.yaml"
        target.write_text("- a\n- b\n", encoding="utf-8")

        with pytest.raises(ConfigError):
            config_utils.load_config(target)

    def test_load_invalid_yaml_raises_config_error(self, tmp_path) -> None:
        """无法解析的 YAML 抛出 :class:`ConfigError`。"""
        target = tmp_path / "broken.yaml"
        target.write_text("key: [unclosed\n", encoding="utf-8")

        with pytest.raises(ConfigError):
            config_utils.load_config(target)

    def test_save_and_reload_roundtrip(self, tmp_path) -> None:
        """保存后重新读取应得到相同数据，并自动创建父目录。"""
        target = tmp_path / "nested" / "config.yaml"
        written = config_utils.save_config({"language": "zh-CN"}, target)

        assert written == target
        assert target.is_file()
        assert config_utils.load_config(target) == {"language": "zh-CN"}

    def test_save_reports_oserror_as_config_error(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写入失败应包装为 :class:`ConfigError`。"""

        def fail_open(*_args, **_kwargs):
            raise OSError("read-only")

        monkeypatch.setattr("builtins.open", fail_open)

        with pytest.raises(ConfigError):
            config_utils.save_config({}, tmp_path / "config.yaml")
