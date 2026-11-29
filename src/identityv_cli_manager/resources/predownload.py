"""
增量包预下载与应用

对标参考项目 ``wutheringwaves-cli-manager`` 的 ``ww predownload``：在版本
更新前先把增量包下载到本地缓存，维护结束后再一次性应用，避免更新当天
挤在官方 CDN 上。

与参考项目的差异（均为「不做假设」原则）：

* 不内置任何官方增量包地址。配置地址来自 ``--config-url`` 或
  ``AppConfig.predownload_config_url``，未配置时给出明确提示。
* 只处理 **zip** 增量包：``.exe`` 安装器需要人工确认许可协议，本工具不会
  静默执行；遇到非 zip 地址会直接报错。
* 配置 JSON 结构简单且向后兼容：

  .. code-block:: json

     {
       "version": "1.2.0",
       "packs": [
         {"name": "hd", "url": "https://example.com/hd_1.2.0.zip",
          "size": 123456, "md5": "…"}
       ]
     }

  ``url`` 支持相对配置地址解析；``size`` / ``md5`` 可选，提供时会做校验。
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp

from ..config.manager import ConfigManager
from ..exceptions import ResourceError
from ..utils.atomic import atomic_write_text
from ..utils.logger import get_logger
from .downloader import Downloader
from .tiers import safe_extract_zip
from .validator import Validator

logger = get_logger(__name__)

#: 增量包状态文件在游戏目录内的相对路径。
STATE_FILE_RELATIVE = Path(".identityv_cli_manager") / "predownload_state.json"

#: 配置 JSON 中承载增量包列表的候选字段名。
PACK_LIST_KEYS: tuple[str, ...] = ("packs", "packages")

#: 配置 JSON 中承载版本号的候选字段名。
VERSION_KEYS: tuple[str, ...] = ("version", "target_version")


class PredownloadManager:
    """增量包下载、状态查询与应用。

    Args:
        config_manager: 配置管理器；缺省使用默认配置。
        game_dir: 显式指定的游戏目录；缺省依次取 ``app.game_path`` 与
            ``data_dir/game``。
        downloader: 下载器替身（测试用）；缺省按配置构造。

    Example:
        >>> manager = PredownloadManager()  # doctest: +SKIP
        >>> manager.status()["packs"]  # doctest: +SKIP
        []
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
        self.timeout = app_config.download_timeout
        self._downloader = downloader or Downloader(
            concurrency=app_config.max_concurrent_downloads,
            timeout=app_config.download_timeout,
        )
        self.validator = Validator()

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
        """增量包状态文件路径。

        Returns:
            ``<game_dir>/.identityv_cli_manager/predownload_state.json``。
        """
        return self.game_dir / STATE_FILE_RELATIVE

    def read_state(self) -> dict[str, Any]:
        """读取增量包状态。

        Returns:
            含 ``packs`` 列表的字典；文件缺失或损坏时返回空状态。
        """
        path = self.state_path
        if not path.is_file():
            return {"version": "", "config_url": "", "packs": [], "applied": False}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("读取增量包状态失败: %s (%s)", path, exc)
            return {"version": "", "config_url": "", "packs": [], "applied": False}
        if not isinstance(data, dict):
            return {"version": "", "config_url": "", "packs": [], "applied": False}
        packs = data.get("packs")
        return {
            "version": str(data.get("version") or ""),
            "config_url": str(data.get("config_url") or ""),
            "downloaded_at": data.get("downloaded_at"),
            "applied": bool(data.get("applied")),
            "applied_at": data.get("applied_at"),
            "packs": packs if isinstance(packs, list) else [],
        }

    def write_state(self, state: dict[str, Any]) -> None:
        """原子写入增量包状态。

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
            raise ResourceError(f"写入增量包状态失败: {exc}") from exc

    def status(self) -> dict[str, Any]:
        """返回增量包状态，并附带文件是否仍然存在。

        Returns:
            状态字典；每个 pack 额外带 ``exists`` 字段。
        """
        state = self.read_state()
        packs = []
        for pack in state["packs"]:
            if not isinstance(pack, dict):
                continue
            item = dict(pack)
            path = Path(str(item.get("path") or ""))
            item["exists"] = path.is_file()
            packs.append(item)
        state["packs"] = packs
        return state

    # ------------------------------------------------------------------ #
    # 下载
    # ------------------------------------------------------------------ #
    def download(
        self,
        *,
        config_url: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """下载配置中列出的全部增量包。

        Args:
            config_url: 覆盖配置的增量包配置地址（http(s) 或本地 JSON）。
            force: 为 ``True`` 时即使同版本已下载也重新下载。

        Returns:
            更新后的状态字典。

        Raises:
            ResourceError: 未配置地址、配置不合法或任一下载失败。
        """
        source = (config_url or self._configured_url()).strip()
        if not source:
            raise ResourceError(
                "未配置增量包配置地址。请通过 --config-url 指定，或执行 "
                "identityv config set predownload_config_url <JSON 地址>"
            )

        version, entries = self._load_config(source)
        state = self.read_state()
        if (
            not force
            and state.get("version") == version
            and state.get("config_url") == source
            and state.get("packs")
            and not state.get("applied")
        ):
            logger.info("增量包已是版本 %s，跳过重复下载", version or "未知")
            return self.status()

        target_dir = self.cache_dir / "predownloads" / (version or "latest")
        downloaded: list[dict[str, Any]] = []
        for entry in entries:
            name = entry["name"]
            url: str = entry["url"]
            if not self._is_zip_url(url):
                raise ResourceError(
                    f"增量包 {name} 不是 zip 格式: {url}；exe 安装包请手动运行安装"
                )
            filename = self._archive_name(name, url)
            dest = target_dir / filename
            if url.lower().startswith(("http://", "https://")):
                result = asyncio.run(
                    self._downloader.download(
                        url,
                        dest,
                        expected_size=entry.get("size"),
                        expected_md5=entry.get("md5"),
                        resume=not force,
                    )
                )
                if not result.success:
                    raise ResourceError(f"下载增量包 {name} 失败: {result.error}")
            else:
                self._copy_local_pack(entry, Path(url), dest)
            downloaded.append(
                {
                    "name": name,
                    "url": url,
                    "path": str(dest),
                    "size": entry.get("size"),
                    "md5": entry.get("md5"),
                }
            )

        new_state = {
            "version": version,
            "config_url": source,
            "downloaded_at": datetime.now().isoformat(timespec="seconds"),
            "applied": False,
            "packs": downloaded,
        }
        self.write_state(new_state)
        logger.info("增量包下载完成: %d 个，版本 %s", len(downloaded), version)
        return self.status()

    def _copy_local_pack(self, entry: dict[str, Any], source: Path, dest: Path) -> None:
        """把本地增量包复制到缓存目录并校验。

        Args:
            entry: 配置条目（含期望大小 / MD5）。
            source: 本地增量包路径。
            dest: 缓存目标路径。

        Raises:
            ResourceError: 文件缺失、复制失败或校验不通过。
        """
        if not source.is_file():
            raise ResourceError(f"增量包文件不存在: {source}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(source, dest)
        except OSError as exc:
            raise ResourceError(f"复制增量包失败: {exc}") from exc
        size = entry.get("size")
        md5 = entry.get("md5")
        if not self.validator.verify(
            dest,
            size=int(size) if isinstance(size, int) else None,
            md5=str(md5) if md5 else None,
        ):
            dest.unlink(missing_ok=True)
            raise ResourceError(f"增量包校验失败: {source}")

    def _configured_url(self) -> str:
        """读取配置中的增量包配置地址。

        Returns:
            地址字符串；未配置时为空字符串。
        """
        return str(
            self.config_manager.get_app_config().predownload_config_url or ""
        ).strip()

    def _load_config(self, source: str) -> tuple[str, list[dict[str, Any]]]:
        """加载并校验增量包配置。

        Args:
            source: 配置地址（http(s) 或本地路径）。

        Returns:
            ``(版本号, 增量包条目列表)``。

        Raises:
            ResourceError: 读取失败或结构不合法。
        """
        if source.lower().startswith(("http://", "https://")):
            raw = asyncio.run(self._fetch_json(source))
            base: str | None = source
            local_base: Path | None = None
        else:
            path = Path(source).expanduser()
            if not path.is_file():
                raise ResourceError(f"增量包配置文件不存在: {path}")
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ResourceError(f"解析增量包配置失败: {exc}") from exc
            base = None
            local_base = path.parent

        version, packs = self._parse_config(raw)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in packs:
            if not isinstance(item, dict):
                raise ResourceError("增量包条目必须是对象")
            url = str(item.get("url") or "").strip()
            if not url:
                raise ResourceError("增量包条目缺少 url")
            if base is not None:
                url = urljoin(base, url)
            elif not url.lower().startswith(("http://", "https://")):
                url = str((local_base / url).resolve())
            name = str(item.get("name") or "").strip() or self._archive_name("", url)
            if name in seen:
                raise ResourceError(f"增量包名称重复: {name}")
            seen.add(name)
            size = item.get("size")
            md5 = item.get("md5")
            entries.append(
                {
                    "name": name,
                    "url": url,
                    "size": int(size) if isinstance(size, int) else None,
                    "md5": str(md5) if md5 else None,
                }
            )
        if not entries:
            raise ResourceError("增量包配置中没有任何 pack 条目")
        return version, entries

    @staticmethod
    def _parse_config(raw: Any) -> tuple[str, list[Any]]:
        """解析配置 JSON 的顶层结构。

        Args:
            raw: 已解析的 JSON 对象。

        Returns:
            ``(版本号, 原始 pack 列表)``。

        Raises:
            ResourceError: 结构不合法。
        """
        if isinstance(raw, list):
            return "", raw
        if not isinstance(raw, dict):
            raise ResourceError("增量包配置必须是对象或数组")
        version = ""
        for key in VERSION_KEYS:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                version = value.strip()
                break
        for key in PACK_LIST_KEYS:
            packs = raw.get(key)
            if isinstance(packs, list):
                return version, packs
        raise ResourceError(
            f"增量包配置缺少 pack 列表字段（{' / '.join(PACK_LIST_KEYS)}）"
        )

    async def _fetch_json(self, url: str) -> Any:
        """获取远程 JSON 配置。

        Args:
            url: 配置地址。

        Returns:
            解析后的 JSON 对象。

        Raises:
            ResourceError: 网络失败或内容不是合法 JSON。
        """
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        raise ResourceError(
                            f"获取增量包配置失败: HTTP {response.status}"
                        )
                    text = await response.text()
        except aiohttp.ClientError as exc:
            raise ResourceError(f"获取增量包配置失败: {exc}") from exc
        try:
            return json.loads(text)
        except ValueError as exc:
            raise ResourceError(f"增量包配置不是合法 JSON: {exc}") from exc

    @staticmethod
    def _is_zip_url(url: str) -> bool:
        """判断地址是否指向 zip。

        Args:
            url: 下载地址。

        Returns:
            路径部分以 ``.zip`` 结尾时为 ``True``。
        """
        return urlsplit(url).path.lower().endswith(".zip")

    @staticmethod
    def _archive_name(name: str, url: str) -> str:
        """推导增量包落盘文件名。

        Args:
            name: 配置中的包名，可为空。
            url: 下载地址。

        Returns:
            仅含安全字符、以 ``.zip`` 结尾的文件名。
        """
        base = Path(urlsplit(url).path).name or "pack.zip"
        stem = name or Path(base).stem or "pack"
        safe = "".join(
            char if char.isalnum() or char in "._-" else "_" for char in stem
        ).strip("._")
        return f"{safe or 'pack'}.zip"

    # ------------------------------------------------------------------ #
    # 应用
    # ------------------------------------------------------------------ #
    def apply(self) -> dict[str, Any]:
        """把已下载的增量包解压应用（合并）到游戏目录。

        zip 内条目以游戏目录为根；越界路径会被拒绝，避免覆盖目录外文件。

        Returns:
            更新后的状态字典。

        Raises:
            ResourceError: 没有可应用增量包、文件缺失或解压失败。
        """
        state = self.read_state()
        packs = [item for item in state.get("packs", []) if isinstance(item, dict)]
        if not packs:
            raise ResourceError("没有可应用的增量包，请先执行 identityv predownload")
        for pack in packs:
            path = Path(str(pack.get("path") or ""))
            if not path.is_file():
                raise ResourceError(f"增量包文件缺失: {path}")
            safe_extract_zip(path, self.game_dir)
            logger.info("已应用增量包: %s", pack.get("name") or path.name)

        state["applied"] = True
        state["applied_at"] = datetime.now().isoformat(timespec="seconds")
        self.write_state(state)
        return self.status()


__all__ = [
    "PACK_LIST_KEYS",
    "STATE_FILE_RELATIVE",
    "PredownloadManager",
]
