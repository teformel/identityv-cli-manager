"""
画质档位资源包管理

对标参考项目 ``wutheringwaves-cli-manager`` 的 ``ww resource``：把画质资源
按 ``sd`` / ``hd`` / ``uhd`` 三档独立安装到 ``<game_dir>/Client/Content/<TIER>``，
并在 ``<game_dir>/.identityv_cli_manager/resource_state.json`` 中记录安装情况与
当前默认档位。

设计要点：

* **不内置任何下载地址**：档位包来源来自 ``AppConfig.quality_packs`` 或命令行的
  ``--config-url``，支持 ``.zip`` 直链与本地目录两种形态；未配置时给出明确的
  「未配置来源」提示，而不是伪造 CDN。
* **可重复执行**：档位目录内存在 ``manifest.json``（``path`` / ``size`` / ``md5``）
  时先做完整性校验，全部通过就直接复用，``force_md5=True`` 才强制重新安装。
* **安全解压**：拒绝绝对路径与 ``..`` 越界条目，避免 zip-slip 覆盖游戏目录外文件。
* **删除即彻底**：删除档位目录、安装登记；若删除的是默认档位，同时清空默认选择，
  其它档位与公共资源保持不变。
"""

from __future__ import annotations

import asyncio
import json
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config.manager import ConfigManager
from ..config.models import QUALITY_PACK_TIERS
from ..exceptions import ResourceError
from ..utils.atomic import atomic_write_text
from ..utils.logger import get_logger
from .downloader import Downloader
from .validator import Validator

logger = get_logger(__name__)

#: 档位标识（小写）到中文名称的映射。
TIER_NAMES: dict[str, str] = {
    "sd": "流畅",
    "hd": "高清",
    "uhd": "极致",
}

#: 档位顺序（菜单与状态表按此顺序展示）。
TIER_ORDER: tuple[str, ...] = QUALITY_PACK_TIERS

#: 游戏目录内记录档位状态的相对路径。
STATE_FILE_RELATIVE = Path(".identityv_cli_manager") / "resource_state.json"

#: 档位包内可能携带的版本文件名。
VERSION_FILE_NAMES: tuple[str, ...] = ("version", "Version", "version.txt")

#: 档位包清单文件名（格式与资源清单一致：``files[].path/size/md5``）。
MANIFEST_FILE_NAME = "manifest.json"


def safe_extract_zip(archive: Path, dest: Path) -> None:
    """把 zip 安全解压到目标目录（拒绝绝对路径与 ``..`` 越界）。

    Args:
        archive: zip 文件路径。
        dest: 目标目录。

    Raises:
        ResourceError: 包损坏或包含越界条目。
    """
    try:
        with zipfile.ZipFile(archive) as bundle:
            dest_resolved = dest.resolve()
            for member in bundle.infolist():
                name = member.filename
                if not name or name.endswith("/"):
                    continue
                relative = Path(name.replace("\\", "/"))
                if relative.is_absolute() or ".." in relative.parts:
                    raise ResourceError(f"压缩包包含越界路径: {name}")
                target = (dest / relative).resolve()
                if dest_resolved not in target.parents and target != dest_resolved:
                    raise ResourceError(f"压缩包包含越界路径: {name}")
            dest.mkdir(parents=True, exist_ok=True)
            bundle.extractall(dest)
    except zipfile.BadZipFile as exc:
        raise ResourceError(f"不是有效的 zip 文件: {archive.name}") from exc
    except OSError as exc:
        raise ResourceError(f"解压失败: {exc}") from exc


def normalize_tier(tier: str) -> str:
    """把用户输入的档位规范化为小写标识。

    Args:
        tier: 用户输入的档位，例如 ``HD``。

    Returns:
        规范化后的档位标识（``sd`` / ``hd`` / ``uhd``）。

    Raises:
        ResourceError: 档位不受支持。
    """
    value = str(tier).strip().lower()
    if value not in TIER_NAMES:
        available = " / ".join(TIER_ORDER)
        raise ResourceError(f"无效的画质档位: {tier}，可用: {available}")
    return value


@dataclass
class TierStatus:
    """单个画质档位的状态快照。

    Attributes:
        tier: 档位标识。
        label: 中文名称。
        installed: 是否已安装（目录存在且非空，或存在安装登记）。
        active: 是否为当前默认档位。
        version: 已安装版本；未安装时为 ``None``。
        files: 档位目录内的文件数。
        size: 档位目录占用的字节数。
        directory: 档位目录绝对路径。
        source: 最近一次安装使用来源；来自登记，可能为 ``None``。
        message: 附加说明（例如未安装原因）。
    """

    tier: str
    label: str
    installed: bool
    active: bool
    version: str | None
    files: int
    size: int
    directory: Path
    source: str | None = None
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        """导出为可 JSON 序列化的字典。

        Returns:
            含全部字段的字典，``directory`` 转为字符串。
        """
        return {
            "tier": self.tier,
            "label": self.label,
            "installed": self.installed,
            "active": self.active,
            "version": self.version,
            "files": self.files,
            "size": self.size,
            "directory": str(self.directory),
            "source": self.source,
            "message": self.message,
        }


@dataclass
class TierVerifyResult:
    """一次档位完整性校验的结果。

    Attributes:
        total: 清单中的文件总数；无清单时为目录内实际文件数。
        healthy: 校验通过的文件数。
        corrupted: 大小或哈希不符的文件相对路径。
        missing: 清单有、磁盘无的文件相对路径。
        has_manifest: 是否找到并成功解析 ``manifest.json``。
    """

    total: int = 0
    healthy: int = 0
    corrupted: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    has_manifest: bool = False

    @property
    def ok(self) -> bool:
        """是否全部文件都健康。

        Returns:
            没有损坏与缺失文件时为 ``True``。
        """
        return not self.corrupted and not self.missing


class ResourceTierManager:
    """画质档位包的安装、校验、删除与默认档位管理。

    Args:
        config_manager: 配置管理器；缺省使用默认配置。
        game_dir: 显式指定的游戏目录；缺省依次取 ``app.game_path`` 与
            ``data_dir/game``。

    Example:
        >>> manager = ResourceTierManager()  # doctest: +SKIP
        >>> [status.tier for status in manager.statuses()]  # doctest: +SKIP
        ['sd', 'hd', 'uhd']
    """

    def __init__(
        self,
        config_manager: ConfigManager | None = None,
        *,
        game_dir: str | Path | None = None,
        downloader: Downloader | None = None,
    ) -> None:
        self.config_manager = config_manager or ConfigManager()
        app_config = self.config_manager.get_app_config()
        self.game_dir = self._resolve_game_dir(app_config, game_dir)
        self.cache_dir = Path(app_config.cache_dir).expanduser()
        self._downloader = downloader or Downloader(
            concurrency=app_config.max_concurrent_downloads,
            timeout=app_config.download_timeout,
        )
        self.validator = Validator()

    # ------------------------------------------------------------------ #
    # 路径与状态
    # ------------------------------------------------------------------ #
    @staticmethod
    def _resolve_game_dir(app_config: Any, override: str | Path | None) -> Path:
        """解析游戏目录。

        Args:
            app_config: 应用级配置。
            override: 显式指定的游戏目录。

        Returns:
            展开用户目录后的绝对路径。
        """
        if override:
            return Path(override).expanduser()
        configured = str(getattr(app_config, "game_path", "") or "").strip()
        if configured:
            return Path(configured).expanduser()
        return Path(app_config.data_dir).expanduser() / "game"

    @property
    def state_path(self) -> Path:
        """档位状态文件路径。

        Returns:
            ``<game_dir>/.identityv_cli_manager/resource_state.json``。
        """
        return self.game_dir / STATE_FILE_RELATIVE

    def tier_dir(self, tier: str) -> Path:
        """返回档位安装目录。

        Args:
            tier: 档位标识。

        Returns:
            ``<game_dir>/Client/Content/<TIER>``。
        """
        return self.game_dir / "Client" / "Content" / normalize_tier(tier).upper()

    def read_state(self) -> dict[str, Any]:
        """读取档位状态文件。

        Returns:
            含 ``active_tier`` 与 ``installed`` 的字典；文件缺失或损坏时返回
            空状态（不抛异常）。
        """
        path = self.state_path
        if not path.is_file():
            return {"active_tier": None, "installed": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("读取档位状态失败: %s (%s)", path, exc)
            return {"active_tier": None, "installed": {}}
        if not isinstance(data, dict):
            return {"active_tier": None, "installed": {}}
        installed = data.get("installed")
        active = data.get("active_tier")
        return {
            "active_tier": active if active in TIER_NAMES else None,
            "installed": installed if isinstance(installed, dict) else {},
        }

    def write_state(self, state: dict[str, Any]) -> None:
        """原子写入档位状态文件。

        Args:
            state: 待写入的状态字典。

        Raises:
            ResourceError: 写入失败。
        """
        try:
            atomic_write_text(
                self.state_path,
                json.dumps(state, ensure_ascii=False, indent=2),
            )
        except OSError as exc:
            raise ResourceError(f"写入档位状态失败: {exc}") from exc

    @property
    def active_tier(self) -> str | None:
        """当前默认档位。

        Returns:
            已记录的默认档位；未选择时为 ``None``。
        """
        return self.read_state()["active_tier"]

    def select(self, tier: str) -> TierStatus:
        """把指定档位设为默认档位。

        Args:
            tier: 档位标识。

        Returns:
            更新后的 :class:`TierStatus`。

        Raises:
            ResourceError: 档位未安装。
        """
        value = normalize_tier(tier)
        state = self.read_state()
        status = self._status_for(value, state)
        if not status.installed:
            raise ResourceError(
                f"{value.upper()} 档位尚未安装，请先执行 identityv resource {value}"
            )
        return self.set_active(value)

    def set_active(self, tier: str) -> TierStatus:
        """记录默认档位（不要求已安装）。

        Args:
            tier: 档位标识。

        Returns:
            更新后的 :class:`TierStatus`。
        """
        value = normalize_tier(tier)
        state = self.read_state()
        state["active_tier"] = value
        self.write_state(state)
        return self._status_for(value, state)

    def space_shortage(
        self,
        tier: str,
        *,
        source: str | None = None,
        force: bool = False,
    ) -> str | None:
        """检查安装档位所需空间是否充足。

        仅对本地目录来源做估算；远程 zip 无法在下载前得知确切大小，因此
        不做拦截。

        Args:
            tier: 档位标识。
            source: 覆盖配置的来源；``None`` 时读配置。
            force: 为 ``True`` 时直接返回 ``None``。

        Returns:
            空间不足或未配置来源时返回说明文案；否则返回 ``None``。
        """
        if force:
            return None
        value = normalize_tier(tier)
        origin = (source or self._configured_source(value)).strip()
        if not origin:
            return "未配置档位包来源"
        local = Path(origin).expanduser()
        if not local.is_dir():
            return None
        needed, _ = self._dir_stats(local)
        try:
            free = shutil.disk_usage(self.game_dir).free
        except OSError:  # pragma: no cover - 依赖文件系统
            return None
        if needed > free:
            return (
                f"磁盘空间不足（需要约 {needed} 字节，可用 {free} 字节）；"
                "使用 --force 绕过检查"
            )
        return None

    # ------------------------------------------------------------------ #
    # 状态查询
    # ------------------------------------------------------------------ #
    def statuses(self) -> list[TierStatus]:
        """返回全部档位的状态。

        Returns:
            按 :data:`TIER_ORDER` 排列的 :class:`TierStatus` 列表。
        """
        state = self.read_state()
        return [self._status_for(tier, state) for tier in TIER_ORDER]

    def _status_for(self, tier: str, state: dict[str, Any]) -> TierStatus:
        """构造单个档位的状态。

        Args:
            tier: 档位标识。
            state: 已读取的状态字典。

        Returns:
            :class:`TierStatus`。
        """
        directory = self.tier_dir(tier)
        record = state.get("installed", {}).get(tier)
        record = record if isinstance(record, dict) else {}
        files, size = self._dir_stats(directory)
        installed = bool(record) or (directory.is_dir() and files > 0)
        version = str(record.get("version") or "") or self._read_version(directory)
        message = ""
        if not installed:
            message = "未安装"
        return TierStatus(
            tier=tier,
            label=TIER_NAMES[tier],
            installed=installed,
            active=state.get("active_tier") == tier,
            version=version or None,
            files=files,
            size=size,
            directory=directory,
            source=str(record.get("source") or "") or None,
            message=message,
        )

    def _read_version(self, directory: Path) -> str:
        """从档位目录读取版本号。

        Args:
            directory: 档位目录。

        Returns:
            版本号；未找到时为空字符串。
        """
        for name in VERSION_FILE_NAMES:
            candidate = directory / name
            if not candidate.is_file():
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if text:
                return text
        return ""

    @staticmethod
    def _dir_stats(directory: Path) -> tuple[int, int]:
        """统计目录内文件数与总大小。

        Args:
            directory: 目标目录。

        Returns:
            ``(文件数, 总字节数)``；目录不存在时返回 ``(0, 0)``。
        """
        if not directory.is_dir():
            return 0, 0
        files = 0
        size = 0
        for path in directory.rglob("*"):
            if path.is_file():
                files += 1
                try:
                    size += path.stat().st_size
                except OSError:  # pragma: no cover - 依赖文件系统
                    continue
        return files, size

    def reminder(self) -> str:
        """返回未安装任何档位时的提醒文案。

        Returns:
            有档位已安装时返回空字符串，否则返回可执行提示。
        """
        if any(status.installed for status in self.statuses()):
            return ""
        return "尚未安装任何画质档位包，可运行 identityv resource hd 安装高清档位"

    # ------------------------------------------------------------------ #
    # 安装与校验
    # ------------------------------------------------------------------ #
    def install(
        self,
        tier: str,
        *,
        config_url: str | None = None,
        force_md5: bool = False,
        force_space: bool = False,
    ) -> TierStatus:
        """安装或修复指定画质档位。

        来源优先级：``config_url`` → ``AppConfig.quality_packs[tier]``。
        来源可以是 ``.zip`` 的 http(s) 直链，也可以是本地目录 / 本地 zip。

        Args:
            tier: 档位标识。
            config_url: 覆盖配置的档位包来源。
            force_md5: 为 ``True`` 时不复用已通过校验的安装，强制重新落盘。
            force_space: 为 ``True`` 时跳过本地来源的磁盘空间检查。

        Returns:
            安装后的 :class:`TierStatus`。

        Raises:
            ResourceError: 未配置来源、空间不足、下载失败、包格式不受支持
                或解压失败。
        """
        value = normalize_tier(tier)
        source = (config_url or self._configured_source(value)).strip()
        if not source:
            raise ResourceError(
                f"未配置 {value.upper()} 档位包来源。请通过 "
                f"identityv config set quality_packs '{value}=<zip 直链或本地目录>' "
                f"或 identityv resource {value} --config-url <地址> 指定"
            )
        shortage = self.space_shortage(value, source=source, force=force_space)
        if shortage:
            raise ResourceError(shortage)

        directory = self.tier_dir(value)
        if not force_md5 and directory.is_dir():
            check = self.verify(value)
            if check.has_manifest and check.ok and check.total > 0:
                logger.info("档位 %s 已安装且校验通过，跳过重复安装", value)
                return self._record(value, source, directory)

        local = Path(source).expanduser()
        if local.exists() and local.is_dir():
            if self._is_same_or_parent(local, directory):
                raise ResourceError(f"档位包来源不能是安装目录自身: {local}")
            directory.mkdir(parents=True, exist_ok=True)
            self._copy_tree(local, directory)
        elif local.exists() and local.is_file() and local.suffix.lower() == ".zip":
            self._extract_zip(local, directory)
        elif source.lower().startswith(("http://", "https://")):
            if not self._is_zip_url(source):
                raise ResourceError(
                    "仅支持 .zip 格式的远程档位包；"
                    "exe 安装包请手动安装，或用 --config-url 指向本地已解压目录"
                )
            archive = self._download_archive(value, source)
            self._extract_zip(archive, directory)
        else:
            raise ResourceError(f"档位包来源不存在或格式不支持: {source}")

        return self._record(value, source, directory)

    def _configured_source(self, tier: str) -> str:
        """读取配置中的档位包来源。

        Args:
            tier: 档位标识。

        Returns:
            来源字符串；未配置时为空字符串。
        """
        return self.config_manager.get_app_config().quality_packs.get(tier, "")

    @staticmethod
    def _is_same_or_parent(candidate: Path, target: Path) -> bool:
        """判断 candidate 是否等于 target 或为其父目录。

        Args:
            candidate: 来源目录。
            target: 安装目录。

        Returns:
            来源包含安装目录时为 ``True``（用于阻止自我复制）。
        """
        try:
            candidate_resolved = candidate.resolve()
            target_resolved = target.resolve()
        except OSError:  # pragma: no cover - 依赖文件系统
            return False
        return (
            candidate_resolved == target_resolved
            or candidate_resolved in target_resolved.parents
        )

    @staticmethod
    def _is_zip_url(url: str) -> bool:
        """判断远程地址是否指向 zip 包。

        Args:
            url: 下载地址。

        Returns:
            路径部分以 ``.zip`` 结尾时为 ``True``。
        """
        from urllib.parse import urlsplit

        return urlsplit(url).path.lower().endswith(".zip")

    def _download_archive(self, tier: str, url: str) -> Path:
        """下载远程档位包到缓存目录。

        Args:
            tier: 档位标识。
            url: zip 直链。

        Returns:
            下载后的本地 zip 路径。

        Raises:
            ResourceError: 下载失败。
        """
        target = self.cache_dir / "quality_packs" / f"{tier}.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        target.with_name(target.name + ".part").unlink(missing_ok=True)
        result = asyncio.run(self._downloader.download(url, target, resume=False))
        if not result.success:
            raise ResourceError(f"下载 {tier.upper()} 档位包失败: {result.error}")
        return target

    @staticmethod
    def _copy_tree(source: Path, dest: Path) -> None:
        """把来源目录内容合并复制到档位目录。

        Args:
            source: 来源目录。
            dest: 档位目录。

        Raises:
            ResourceError: 复制失败。
        """
        try:
            for item in source.iterdir():
                target = dest / item.name
                if item.is_dir():
                    shutil.copytree(item, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, target)
        except OSError as exc:
            raise ResourceError(f"复制档位文件失败: {exc}") from exc

    def _extract_zip(self, archive: Path, dest: Path) -> None:
        """安全解压 zip 到档位目录。

        Args:
            archive: zip 文件路径。
            dest: 档位目录。

        Raises:
            ResourceError: 包损坏或包含越界条目。
        """
        safe_extract_zip(archive, dest)

    def _record(self, tier: str, source: str, directory: Path) -> TierStatus:
        """写入安装登记并返回最新状态。

        Args:
            tier: 档位标识。
            source: 本次安装来源。
            directory: 档位目录。

        Returns:
            :class:`TierStatus`。
        """
        files, size = self._dir_stats(directory)
        state = self.read_state()
        state.setdefault("installed", {})[tier] = {
            "version": self._read_version(directory) or "local",
            "files": files,
            "size": size,
            "source": source,
            "installed_at": datetime.now().isoformat(timespec="seconds"),
        }
        if state.get("active_tier") is None:
            state["active_tier"] = tier
        self.write_state(state)
        logger.info("档位 %s 安装完成: %d 个文件，%d 字节", tier, files, size)
        return self._status_for(tier, state)

    def verify(self, tier: str) -> TierVerifyResult:
        """校验档位目录完整性。

        档位目录内存在 ``manifest.json`` 且包含 ``files`` 数组时按其中的
        ``path`` / ``size`` / ``md5`` 逐项校验；否则只统计现有文件。

        Args:
            tier: 档位标识。

        Returns:
            :class:`TierVerifyResult`。
        """
        value = normalize_tier(tier)
        directory = self.tier_dir(value)
        result = TierVerifyResult()
        if not directory.is_dir():
            result.missing.append(str(directory))
            return result

        entries = self._load_manifest(directory)
        if entries is None:
            files = [item for item in directory.rglob("*") if item.is_file()]
            result.total = len(files)
            result.healthy = len(files)
            return result

        result.has_manifest = True
        result.total = len(entries)
        for entry in entries:
            relative = str(entry.get("path") or "")
            path = directory / relative
            if not relative or not path.is_file():
                result.missing.append(relative)
                continue
            size = entry.get("size")
            md5 = entry.get("md5")
            if self.validator.verify(
                path,
                size=int(size) if isinstance(size, int) else None,
                md5=str(md5) if md5 else None,
            ):
                result.healthy += 1
            else:
                result.corrupted.append(relative)
        return result

    @staticmethod
    def _load_manifest(directory: Path) -> list[dict[str, Any]] | None:
        """读取档位目录内的清单文件。

        Args:
            directory: 档位目录。

        Returns:
            文件条目列表；清单缺失、损坏或结构不符时返回 ``None``。
        """
        path = directory / MANIFEST_FILE_NAME
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(files, list):
            return None
        return [item for item in files if isinstance(item, dict)]

    # ------------------------------------------------------------------ #
    # 删除
    # ------------------------------------------------------------------ #
    def remove(self, tier: str) -> TierStatus:
        """删除指定档位的目录、缓存与安装登记。

        Args:
            tier: 档位标识。

        Returns:
            删除后的状态快照。

        Raises:
            ResourceError: 删除失败。
        """
        value = normalize_tier(tier)
        directory = self.tier_dir(value)
        try:
            if directory.is_dir():
                shutil.rmtree(directory)
            self.cache_dir.joinpath("quality_packs", f"{value}.zip").unlink(
                missing_ok=True
            )
        except OSError as exc:
            raise ResourceError(f"删除档位目录失败: {exc}") from exc

        state = self.read_state()
        state.get("installed", {}).pop(value, None)
        if state.get("active_tier") == value:
            state["active_tier"] = None
        self.write_state(state)
        logger.info("档位 %s 已删除: %s", value, directory)
        return self._status_for(value, state)


__all__ = [
    "MANIFEST_FILE_NAME",
    "STATE_FILE_RELATIVE",
    "TIER_NAMES",
    "TIER_ORDER",
    "ResourceTierManager",
    "TierStatus",
    "TierVerifyResult",
    "normalize_tier",
    "safe_extract_zip",
]
