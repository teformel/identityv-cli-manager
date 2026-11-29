# 更新日志

本文件记录本项目的所有重要变更。

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### 新增

#### 包与命令更名

- Python 包目录由 `identityv_manager` 改为 `identityv_cli_manager`，所有导入、
  `pyproject.toml` 的 wheel 包路径与 console script 同步更新。
- 控制台命令由 `dwrg` 改为 `identityv`（`identityv = "identityv_cli_manager.main:app"`），
  文档、示例、脚本与测试中的命令示例一并替换。
- 配置目录改为 `~/.config/identityv`，日志文件改为 `identityv.log`，数据目录随包名
  变为 `~/.identityv_cli_manager`；游戏目录内的差异缓存与备份目录分别改为
  `identityv_server_diff_cache` 与 `identityv_server_config_backup`。

#### 参考项目功能面补齐

- 新增全局选项 `--path/-p`：指定并写入 `app.game_path`，后续命令无需重复传参。
- 新增 `identityv update`：识别源码仓库时执行 `git pull` + `uv tool install`，
  否则回落到 `uv tool upgrade identityv-cli-manager`。
- 新增 `identityv log`：优先读取 `<game_dir>/Client/Saved/Logs/Client.log` 提取抽卡
  记录链接，找不到时回落到日志目录扫描，支持 `-o/--open`。
- 新增 `identityv predownload` 与隐藏别名 `identityv incremental`：按 `--config-url`
  指定的 JSON 配置预下载增量 zip，`apply` / `--apply` 在维护后安全解压应用。
- `identityv resource` 改为不带子命令时进入 `sd` / `hd` / `uhd` 档位菜单；新增
  `resource sd|hd|uhd` 子命令，支持 `--config-url` / `--force-md5` /
  `--remove` / `--force`，状态记录在 `<game_dir>/.identityv_cli_manager/resource_state.json`。
- `identityv download` 的位置参数改为可选，不带参数时依次选择渠道服与档位，
  并记住默认档位；`identityv checkout` 省略渠道服时进入选择菜单。
- `identityv sync` 新增 `--force`（跳过修复空间检查）与 `--new`（新版本校验并重置缓存）。
- `identityv status` 补充游戏目录、游戏版本与当前默认档位。
- 新增通用单选菜单组件 `menu.py`（↑/↓、回车、Esc、快捷键与禁用项）。
- 新增 `AppConfig.quality_packs` 与 `AppConfig.predownload_config_url` 配置项；
  不内置任何档位包 / 增量包地址，未配置时明确提示。

#### 秒级渠道服切换

- 新增顶层命令 `identityv checkout <server>`、`identityv sync`、`identityv download <server>`，
  对标 `wutheringwaves-cli-manager` 的 `ww checkout` / `ww sync` / `ww download` 三件套。
- 差异缓存机制：首次切换把当前渠道服文件快照进
  `<game_dir>/identityv_server_diff_cache/<server>/`，之后任意切换优先从本地缓存恢复。
- 大版本变化（`version` 文件内容改变）自动重置缓存。
- 切换前备份渠道配置文件（`identityv_server_config_backup/`），失败即中止，
  不留中间态。
- `ChannelSwitcher` 新增 `detect_current_server` / `rollback` / `cache_info` / `reset_cache` 能力。

#### 资源管理

- 新增 `identityv resource index <DIR>`：扫描本地目录生成清单（path / size / md5），
  默认写入 `<DIR>/manifest.json`（原子写入）。
- 新增 `HttpIndexTransport` / `LocalIndexTransport`。
- 删除编造的 `resources.identityv.com` 资源源，资源源改为从
  `AppConfig.resource_sources` 读取（默认为已实测的国际服直链）。
- `resource check` / `verify` / `update` 新增 `--dir` 与 `--source local|http|auto` 选项。

#### 账号管理

- 新增 `identityv account export` / `identityv account import`：Fernet 加密导出上下文，
  import 重失误时全量校验后再逐条应用。
- 新增登录态（`~/.identityv_cli_manager/session.json`，0600）；`launch` 在启动配置未显式
  指定账号 / 渠道服时自动注入。
- 新增 `identityv gacha` / `identityv gacha scan`：扫描游戏日志提取抽卡记录链接，
  支持 `-o/--open` 打开浏览器；日志加密时给出提示而非报错。

#### 启动与可观测性

- 新增 `identityv self-update`（`--check` 仅检查）：后台查询 PyPI，离线静默失败。
- `launch` 新增 `--dry-run`：只打印将执行的命令行、环境变量与工作目录。
- `launch` / `launch start` 新增 `--graphics/-g <sd|hd|uhd>`，以 `-graphics=<档位>` 透传（对标 ww 3.7 的 `-krqlv` 档位机制）。
- `diagnose` 新增检查项：游戏目录可写性、磁盘空间、密钥文件权限（0600）、
  渠道服配置完整性、资源源可达性（HEAD 探测，失败仅告警）。
- `status` 补充游戏进程探测（PID / 进程名 / 运行时长）。

### 修复

- `identityv account list --format json` 不再输出 `encrypted_password` /
  `password_hash`；`Account` 运行时视图序列化时排除密钥材料，避免脚本与
  日志意外记录密码密文。
- `validate_path` 在提供 `base` 时将相对路径以 `base` 为根解析，而不是按进程
  CWD 解析；修复了 `identityv sync` 把清单里的 `IdentityV.exe` 误判为路径越界、
  导致全部文件被跳过的问题。
- `identityv diagnose` 的懒加载相对导入修正为单点导入（`cli.py` 位于包根，
  `..` 超出顶层包会抛 `ImportError`）。
- `ChannelSwitcher` 的 `_downloader` 属性与方法重名冲突（导致 mypy 报
  `method-assign`）重命名为 `_downloader_ref`。
- `identityv gacha` 不带子命令时因命令组设置了 `no_args_is_help=True`，只会打印
  帮助并以退出码 2 结束，与文档描述的「等同 `gacha scan`」不符；现改为正常
  执行扫描。
- `HttpIndexTransport` 生成的清单把资源源的**完整文件直链**当作下载基址，
  `Patcher` 再拼接文件名后会得到 `.../setup.exe/setup.exe`，导致真实资源源
  下载必然 404；现改为优先使用所在目录 `base_url`。
- `resource update --server <名称>` 之前仍会探测并下载全部启用的资源源
  （默认会同时拉取两个约 3.8 GiB 的安装器）；现按名称只处理选中的资源源。
- `launch` 之前不读取 `app.game_path`，导致 `checkout` / `download --path`
  记录的游戏目录对启动无效；现优先复用该目录并解析其中的 `IdentityV.exe`。

### 文档

- `docs/resources.md` 更正资源源说明：删除已废弃的 `official` / `backup`
  编造域名，改为配置驱动的 `oversea_neox2` / `oversea_legacy`，并补充
  `--source` 三种清单来源模式与 `resource index` 的定位。
- `docs/cli-reference.md` 为 `resource check` / `update` 补齐 `--dir` 与
  `--source` 选项；`docs/troubleshooting.md` 同步资源源名称。
- `README.md` 新增「能力边界」：说明资源源与渠道服的区别、默认资源源是整包
  安装器、国服无公开直链、渠道服下载需自备源，以及账号登录不做协议模拟。
- 测试覆盖率由 86% 提升至 96%（补充 Windows 注册表探测、CLI 扩展分支、
  兼容层、checkout / 插件 / 启动器 / 资源管理器的失败路径），全量 718 个
  测试通过。

### 变更

- ruff 新增 `extend-exclude = [".archive"]`；该目录是重构前的遗留脚本式测试，
  不参与 pytest 收集，因此也不再计入 lint。

## [1.0.0] - 2026-10-03

首个完整版本，一次性交付全部核心能力。命令名 `identityv`，包名 `identityv-cli-manager`，要求 Python 3.10+。

### 新增

#### 命令行

- 顶层命令：`help`、`diagnose`、`status`，以及 `account` / `server` / `resource` / `launch` / `config` / `plugin` 六个子命令组。
- 全局选项：`--version/-V`、`--verbose/-v`、`--lang`。
- 统一输出约定：成功 `✓`、警告 `!`、失败 `✗`；`--format json` 提供机器可读输出。

#### 账号管理

- `account add / list / switch / remove / status / login / logout`。
- 账号密码以**密文**（Fernet）+ **哈希**（PBKDF2-HMAC-SHA256，100 000 次迭代）两种形式持久化。
- 输入校验：用户名 3–20 位 `[A-Za-z0-9_]`，密码 6–128 位且非全空白，账号 ID 长度 ≥ 8。

#### 渠道服管理

- `server list / current / detect / switch / show / info / add / remove / set-default`。
- 内置 `official` / `bserver` / `test_server` 三个渠道服。
- 异步并发探测延迟与在线状态，失败降级为 `offline`/`inactive` 而非抛异常。

#### 资源管理

- `resource check / verify / update / clean / info`。
- 基于清单的增量更新：以 `path` 为身份标识比对新增 / 更新 / 未变化 / 删除。
- 并发下载（信号量限流）、指数退避重试（最多 3 次）、基于 HTTP `Range` 的断点续传。
- 校验器支持分块流式哈希、整文件 MD5/SHA256 校验与抽样快速校验。
- 配置文件与本地清单采用「临时文件 + 原子替换」写入。

#### 启动管理

- `launch`（等同 `start`）/ `stop` / `status`。
- 游戏路径解析优先级：显式路径 → `IDV_GAME_PATH` → 平台默认安装位置。
- 启动环境注入 `IDV_LAUNCHED` / `IDV_ACCOUNT` / `IDV_SERVER`。

#### 配置管理

- `config show / set / unset / reset / export / import`。
- 默认配置 `~/.config/identityv/config.yaml`，支持 YAML 与 JSON（按扩展名）。
- 首次运行自动创建预置渠道服的初始配置。

#### 插件系统

- 插件目录（默认 `~/.identityv_cli_manager/plugins`）动态加载，支持目录布局（`<name>/plugin.py`）与单文件布局（`<name>.py`）。
- `Plugin` 基类生命周期 `on_load` / `on_enable` / `on_disable`；`PluginContext` 提供配置与日志最小接口。
- `plugin list / info / enable / disable`；启用状态持久化于 `plugins.json`。

#### 国际化

- 9 种语言代码支持，扁平点号键目录（`locales/<lang>.json`）。
- 回退链：精确语言 → 同语系基础语言 → `zh-CN` → `default` → 键名。
- 日期、时间、时长与相对时间的本地化格式化（纯标准库实现）。

#### 安全

- `security` 包作为加密与校验的**唯一实现来源**；`utils.crypto` / `utils.security` 保留为兼容再导出层。
- Fernet 密钥文件默认 `~/.identityv_cli_manager/keyfile`，权限 `0600`，跨进程复用；支持 `IDV_ENCRYPTION_KEY` / `IDV_KEY_FILE` 覆盖。
- `validate_path` 提供目录穿越防护。
- 统一异常体系 `IDVError` 及 8 个子类，CLI 层统一转换为用户可读信息。

#### 工具与可观测性

- 标准库 `logging` 日志，滚动文件 `~/.identityv_cli_manager/logs/identityv.log`（5 MiB × 5）。
- 系统诊断 `diagnose`，可导出 JSON 报告。
- `utils.network` 提供渠道服探测所需的异步 HTTP 能力并统一包装为 `ServerError`。

### 变更

- `ServerConfig` 收敛为单一定义（`config/models.py`），`servers/models.py` 改为再导出，消除了重复定义。
- 版本号唯一来源为包根 `__version__`，`utils/version.py` 改为惰性转发。
- 加密能力由 `utils` 迁移至 `security` 包。

### 修复

- 修复账号密码在重启后无法解密的问题（密钥改为落盘复用）。
- 修复校验密码时引用不存在 `password_hash` 字段的问题。
- 修复配置写入中断可能损坏文件的问题（改为原子写入）。

### 说明

- 本版本日期为文档基线日期，正式发布时以仓库标签为准。
