# 第五人格命令行管理器

<!-- 徽章占位：替换为你的仓库地址后即可生效 -->
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![CI](https://img.shields.io/badge/ci-pending-lightgrey.svg)](#)
[![Coverage](https://img.shields.io/badge/coverage-pending-lightgrey.svg)](#)

> 一个用命令行管理第五人格多渠道服与多账号的工具，命令名为 `identityv`。

<!-- 截图占位：将真实截图放入 docs/assets/ 后取消下一行注释 -->
<!-- ![identityv help 界面](docs/assets/screenshot.png) -->

## 安装

```bash
# 推荐：pipx（隔离环境）
pipx install identityv-cli-manager

# 或：uv
uv tool install identityv-cli-manager

# 或：源码 + venv
git clone https://github.com/dwrg-team/identityv-cli-manager.git
cd identityv-cli-manager
python -m venv venv
source venv/bin/activate        # Windows：venv\Scripts\activate
pip install -e ".[dev]"
```

要求 Python 3.10 或更高版本。详见 [开始使用](docs/getting-started.md)。

## 快速开始

```bash
identityv --version
```

```text
Identity V CLI Manager 1.0.0
```

```bash
identityv help
```

```text
可用命令
 account    账号管理
 server     渠道服管理
 resource   画质档位资源包管理
 launch     启动管理
 config     配置管理
 plugin     插件管理
 gacha      抽卡记录
 checkout   秒级切换渠道服
 sync       校验并修复游戏文件
 download   下载客户端并选择档位
 predownload 下载 / 应用增量更新包
 log        提取抽卡记录链接
 update     更新工具自身
 diagnose   系统诊断
 status     状态检查
```

```bash
identityv account add --username tester --server official
```

```text
Password:
✓ 账号添加成功: tester (3f1c2ab9...)
```

```bash
identityv status
```

```text
 项目          值
 版本          1.0.0
 配置文件      /home/<user>/.config/identityv/config.yaml
 游戏目录      /home/<user>/.identityv_cli_manager/game
 当前渠道服    official (1.0.0)
 游戏版本      1.2.3
 当前默认档位  HD · 高清
 当前账号      tester (3f1c2ab9...)
 渠道服数量    3
 账号数量      1
! 游戏未运行
```

## 特性

| 能力 | 说明 |
|------|------|
| 秒级渠道服切换 | `identityv checkout` 利用 MD5 差异缓存实现切换：首次快照当前渠道服，之后任意切换从本地缓存恢复，不重下载整包；大版本变化自动重置缓存 |
| 全量校验与修复 | `identityv sync` 对比差异缓存快照的 MD5，报告损坏 / 缺失，`--repair` 从缓存修复；`identityv download` 从渠道服自备下载源拉取客户端框架（默认渠道服未提供公开直链时会明确失败） |
| 本地资源索引 | `identityv resource index <DIR>` 扫描目录生成清单（path / size / md5），原子写入；`HttpIndexTransport` 可用 HTTP ETag 当 MD5 作为补充源 |
| 画质档位包 | `identityv resource` 无参进入 `sd` / `hd` / `uhd` 档位菜单；`identityv resource hd --config-url <zip或目录>` 安装、校验、`--remove` 删除；档位来源来自 `app.quality_packs`，不内置伪造地址 |
| 增量包预下载 | `identityv predownload` 按 `--config-url` 指定的 JSON 配置提前下载增量 zip，`identityv predownload --apply` 在维护后应用；隐藏别名 `incremental` |
| 抽卡日志 | `identityv log` 优先读取 `Client/Saved/Logs/Client.log`，回落到日志目录扫描，`-o/--open` 一键打开 |
| 工具更新 | `identityv update` 自动识别源码仓库（`git pull` + `uv tool install`）或 `uv tool upgrade`；`self-update` 保留为版本检查 |
| 全局目录 | `identityv --path/-p <DIR> <命令>` 指定并记住游戏目录，后续命令无需重复传参 |
| 多渠道服 | 内置 `official` / `bserver` / `test_server`，支持新增、删除、设默认与并发延迟探测 |
| 多账号 | 创建、列出、切换、删除、登录 / 登出、加密导出 / 导入；密码以密文 + 哈希双形式存储 |
| 启动管理 | 路径解析、启动前检查（磁盘空间 / 进程冲突 / 可执行文件）、`--dry-run` 演练、画质档位参数、进程停止与状态查询 |
| 抽卡记录 | `identityv gacha` 扫描游戏日志提取记录链接，`-o/--open` 一键打开浏览器 |
| 自更新 | `identityv self-update` 后台查询 PyPI 版本，离线静默不报错 |
| 配置管理 | YAML / JSON 双格式；查看、设置、重置、导出、导入；原子写入 |
| 插件系统 | 目录 / 单文件布局动态加载 `Plugin` 子类，启用状态持久化 |
| 国际化 | 9 种语言代码，内置 `zh-CN` / `en-US` 文案，其余语言走回退链；日期时间本地化 |
| 安全 | Fernet 密钥文件（`0600`）、PBKDF2-HMAC-SHA256 哈希、集中式输入校验；所有缓存恢复经过 `validate_path` 防目录穿越 |
| 可观测性 | Rich 表格 / 面板、`--format json`、滚动日志、`diagnose` 诊断报告 |

## 能力边界（重要）

- **资源源不是渠道服**：渠道服（`official` / `bserver` / `test_server`）描述登录目标；
  资源源（`oversea_neox2` / `oversea_legacy`）才是下载地址。默认资源源是国际服
  **整包安装器**直链，`resource update` 下载到的是 `setup.exe`，不是可直接启动的
  游戏目录，需要先运行安装器完成安装。
- **国服 PC 端无公开直链**：国服/共研服 CDN 返回 403，官方通过网易发烧平台分发；
  `identityv` 不绕过官方启动器。已有安装可直接用 `--dir` 做本地索引、校验与缓存修复。
- **渠道服下载/切换需要自备源**：`download` / `checkout` 的缓存回落下载依赖渠道服
  可用的客户端下载基址；默认三个渠道服只有官网页面，没有公开客户端直链，因此首次
  切换会明确失败，而不会伪造下载。
- **画质档位包与增量包同样不内置地址**：`resource hd` 与 `predownload` 需要你提供
  真实的 zip 直链或本地目录（`quality_packs` / `--config-url`）；未配置时命令会给出
  明确提示。`.exe` 安装器不会被静默执行。
- **账号不做协议模拟**：账号密码加密存储，登录态文件中的 `token` 是占位值；启动时
  只通过 `IDV_*` 环境变量与命令行参数传递账号/渠道服信息，不会代替游戏完成登录。
- **能玩的场景**：已经通过官方启动器安装好 `IdentityV.exe` 的机器；`launch` 负责
  启动前检查、参数与环境变量注入、进程启停。

## 命令总览

| 命令 | 子命令 |
|------|--------|
| `identityv help` | — |
| `identityv diagnose` | — |
| `identityv status` | — |
| `identityv self-update` | `--check` 仅检查版本 |
| `identityv update` | — |
| `identityv log` | `--open/-o` `--dir/-d` |
| `identityv predownload` | `apply` `--apply` `--config-url` `--force` `--dir/-d` |
| `identityv account` | `add` `list` `switch` `remove` `status` `login` `logout` `export` `import` |
| `identityv server` | `list` `current` `detect` `switch` `show` `info` `add` `remove` `set-default` |
| `identityv checkout` | `[server]` `--path/-p` `--force-sync` `--force` |
| `identityv sync` | `--path/-p` `--repair` `--force` `--new` |
| `identityv download` | `[server] [tier]` `--path/-p` `--force` |
| `identityv resource` | `sd` `hd` `uhd`（无参进档位菜单）`index` `check` `verify` `update` `clean` `info` |
| `identityv launch` | `start` `stop` `status`（不带子命令时等同 `start`） |
| `identityv config` | `show` `set` `unset` `reset` `export` `import` |
| `identityv plugin` | `list` `info` `enable` `disable` |
| `identityv gacha` | `scan`（不带子命令时等同 `scan`） |

全局选项：`--path/-p`、`--version/-V`、`--verbose/-v`、`--lang`。子命令普遍支持 `--config`（`plugin` 子命令用 `--plugin-dir`）。完整说明见 [CLI 命令参考](docs/cli-reference.md)。

## 文档索引

| 文档 | 内容 |
|------|------|
| [开始使用](docs/getting-started.md) | 安装、首次运行、验证、卸载、常见问题 |
| [CLI 命令参考](docs/cli-reference.md) | 逐个命令的语法、选项、参数、示例与退出码 |
| [配置](docs/configuration.md) | 配置位置、格式、完整配置项表、环境变量 |
| [架构设计](docs/architecture.md) | 分层架构、模块职责、数据流与设计决策 |
| [安全](docs/security.md) | 密钥管理、密码哈希、校验规则、威胁模型 |
| [国际化](docs/i18n.md) | 语言切换、目录结构、`t()` 用法、新增语言 |
| [插件系统](docs/plugins.md) | 目录结构、`Plugin` 生命周期、开发示例 |
| [资源管理](docs/resources.md) | 下载 / 校验 / 打补丁流程、缓存、并发与续传 |
| [常见问题排查](docs/troubleshooting.md) | 常见错误信息 → 原因 → 解决 |
| [开发指南](docs/development.md) | 开发环境、质量命令、提交规范、新增命令 |
| [更新日志](docs/changelog.md) | Keep a Changelog 格式 |

## 开发

```bash
uv sync

uv run ruff format .
uv run ruff check .
uv run mypy src/
uv run pytest
```

本地预览文档（需安装 `docs` 可选依赖）：

```bash
pip install -e ".[docs]"
mkdocs serve
```

贡献流程与代码规范见 [开发指南](docs/development.md)，行为准则见仓库根目录 `CONTRIBUTING.md`。

## 许可证

本项目采用 MIT 许可证，详见 [LICENSE](LICENSE)。
