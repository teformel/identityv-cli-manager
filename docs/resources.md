# 资源管理

资源管理负责游戏文件的完整性检查、增量更新与缓存维护，实现位于 `identityv_cli_manager.resources`。

## 一、总体组成

| 组件 | 文件 | 职责 |
|------|------|------|
| `ResourceManager` | `manager.py` | 编排：选择服务器、获取清单、调用校验 / 补丁、缓存统计与清理 |
| `Downloader` | `downloader.py` | 并发下载、退避重试、断点续传、原子落盘 |
| `Validator` | `validator.py` | 分块流式哈希、全量校验、抽样快速校验、体积格式化 |
| `Patcher` | `patcher.py` | 清单比对、下载编排、失效文件删除、本地清单落盘 |
| `ResourceTierManager` | `tiers.py` | 画质档位包安装 / 校验 / 删除与默认档位状态 |
| `PredownloadManager` | `predownload.py` | 增量包配置解析、预下载、zip 安全解压应用 |
| 数据模型 | `models.py` | 清单 / 文件 / 任务 / 结果 / 计划等结构体 |

`ResourceManager` 只做「装配」，真正的下载 / 校验 / 比对逻辑分别在三个子模块。

## 二、目录与文件

| 路径 | 说明 |
|------|------|
| `data_dir` | 数据根目录，来自 `app.data_dir`（默认 `~/.identityv_cli_manager`） |
| `data_dir/game` | 游戏资源根目录（`game_dir`），清单文件按 `path` 落在此处 |
| `cache_dir` | 缓存目录，来自 `app.cache_dir`（默认 `~/.identityv_cli_manager/cache`） |
| `data_dir/manifest.json` | 本地已记录的资源清单（由 `Patcher` 读写） |

三个目录在 `ResourceManager` 初始化时自动创建。

### 资源源

`ResourceManager` 不内置任何写死的资源域名，资源源全部来自配置
`app.resource_sources`（默认预置两条**已实测可用**的国际服直链）：

| 默认名称 | 地址 | 说明 |
|----------|------|------|
| `oversea_neox2` | `https://h55na.gdl.easebar.com/identityv_setup_neox2_oversea_release_240912.exe` | ETag 即整文件 MD5，支持 Range |
| `oversea_legacy` | `https://h55na.gdl.easebar.com/identityv_setup_release_oversea.exe` | ETag 带 `-N` 后缀，只能校验大小 |

> **注意**：这两条是**整包安装器**（3.68 / 3.81 GiB 的 `setup.exe`），
> `resource update` 下载的是安装器本身，不会把游戏目录变成可启动状态；
> 安装完成后才能用 `launch` 启动。逐文件的真实客户端清单需要从官方启动器
> 抓包获取，不在默认能力内。

国服 PC 端公开直链已关闭（403），因此默认不预置国服源；需要管理国服时，
用 `--dir` 指向本地已安装目录走本地索引模式，或在配置中自行添加资源源。
`--server` 选项用于选择资源源名称，传入时只探测并下载该源；省略时使用
`resource_source` 指定的源，未指定则取第一个可用源。

### 清单来源模式

`resource check` / `verify` / `update` 均支持 `--source`：

| 模式 | 行为 |
|------|------|
| `auto`（默认） | 本地清单存在且未过期（24 小时）时直接用本地清单，否则走 HTTP 索引 |
| `local` | 扫描 `game_dir` 生成清单（与自身比对，主要用于生成 / 刷新索引） |
| `http` | 对配置的资源源发 `HEAD`，用 `Content-Length` / `ETag` / `Last-Modified` 构造单文件清单 |

`resource index <DIR>` 可把任意本地目录扫描成清单（`path` / `size` / `md5`），
默认写入 `<DIR>/manifest.json`，供上述三种模式复用。

## 三、清单结构

### 1. `ResourceManifest`

| 字段 | 类型 | 说明 |
|------|------|------|
| `version` | `str` | 清单版本 |
| `files` | `list[ResourceFile]` | 文件列表 |
| `total_size` | `int` | 总大小 |
| `created_at` | `datetime` | 创建时间 |
| `download_url` | `str` | 下载基础 URL |

### 2. `ResourceFile`

| 字段 | 类型 | 说明 |
|------|------|------|
| `name` | `str` | 文件名（用于拼接下载 URL） |
| `path` | `str` | 相对路径（文件身份标识与落盘位置） |
| `size` | `int` | 大小（字节） |
| `md5` | `str` | 整文件 MD5 |
| `version` | `str` | 所属版本 |
| `is_optional` | `bool` | 是否可选 |
| `last_modified` | `datetime` | 最后修改时间 |
| `partial_hash` | `str \| null` | 抽样哈希，可选；缺失时只能全量校验 |
| `sha256` | `str \| null` | 整文件 SHA256，可选 |

## 四、检查流程 `resource check` / `resource verify`

```mermaid
flowchart LR
    A["check_resources"] --> B["_get_manifest"]
    B -->|失败| Z["返回全 0 结果并记错误日志"]
    B -->|成功| C["遍历 manifest.files"]
    C --> D{"文件存在？"}
    D -->|否| E["missing_files++"]
    D -->|是| F["_verify_file"]
    F -->|通过| G["healthy_files++"]
    F -->|失败| H["corrupted_files++"]
```

`_verify_file` 的判定顺序：

（1）文件不存在 → 失败；
（2）若清单提供 `partial_hash` 且 `Validator.quick_check` 通过 → **直接判定通过**；
（3）否则回退 `Validator.verify(path, size, md5, sha256)` 做全量校验。

输出为面板：

```text
资源检查结果
 文件总数: ...
 正常文件: ...
 损坏文件: ...
 缺失文件: ...
```

## 五、校验器 `Validator`

| 方法 | 说明 |
|------|------|
| `hash_file(path, algorithm="md5")` | 分块流式哈希（块 1 MiB），返回十六进制小写串 |
| `sample_hash(path, sample_size=1024)` | 抽样哈希：头 `sample_size` 字节 + 尾 `sample_size` 字节（文件 ≤ `sample_size` 时只取头部） |
| `verify(path, *, size=None, md5=None, sha256=None)` | 全量校验；任一条件不符或读取失败返回 `False` |
| `quick_check(path, size, partial_hash=None)` | 快速校验：仅在「大小一致」且「提供了抽样哈希」时比较；否则返回 `False` 提示回退全量 |
| `human_size(num_bytes)` | 格式化体积（1024 进制，保留两位小数，如 `1.23 MB`） |

所有校验方法**失败只记日志并返回 `False`，不抛异常**。

## 六、更新流程 `resource update`

```mermaid
flowchart TB
    A["update_resources(server, force)"] --> B["_get_manifest"]
    B -->|None| E["success=False<br/>error='无法获取资源清单'"]
    B -->|Manifest| C["Patcher.load_manifest()"]
    C --> D{"非 force 且<br/>本地 version == 远端 version？"}
    D -->|是| F["短路：success=True, 下载 0 个"]
    D -->|否| G{"force？"}
    G -->|是| H["_build_repair_plan<br/>以磁盘现状为准"]
    G -->|否| I["Patcher.plan<br/>以本地清单为旧状态"]
    H --> J["Patcher.apply(plan, downloader)"]
    I --> J
    J --> K{"全部下载成功？"}
    K -->|是| L["save_manifest 落盘远端清单"]
    K -->|否| M["记录 failed_files"]
```

### 1. 增量计划 `Patcher.plan`

以 `path` 为文件身份，对比本地清单与远端清单：

| 分类 | 判定 |
|------|------|
| `added`（新增） | 本地清单无该 `path` |
| `updated`（更新） | 大小或 MD5 与本地记录不同 |
| `unchanged`（未变化） | 大小与 MD5 均一致 |
| `removed`（删除） | 本地有、远端不再包含 |

### 2. 修复计划 `_build_repair_plan`（`--force`）

忽略「版本是否变化」的短路，直接以**文件系统**为准：缺失进 `added`、校验不通过进 `updated`、通过进 `unchanged`；`removed` 依据本地清单中远端不再包含的文件。

### 3. `Patcher.apply`

- 下载任务 URL = `<download_url>/<file.name>`；
- 全部下载成功（`not failed_files`）才落盘远端清单，保证清单与文件一致；
- 删除 `plan.removed` 中的失效文件；
- 返回 `PatchResult`：`success` / `added` / `updated` / `removed` / `failed_files` / `results` / `error` / `elapsed_time`。

### 4. 更新结果

`resource update` 成功时输出：

```text
✓ 资源更新完成：下载 <N> 个文件
```

`downloaded_files = added + updated`。

## 七、下载器 `Downloader`

### 1. 参数

| 参数 | 默认 | 来源 |
|------|------|------|
| `concurrency` | `5` | `app.max_concurrent_downloads`（1–10） |
| `timeout` | `300` | `app.download_timeout`（5–3600 秒） |
| `retries` | `3` | 单个文件最大尝试次数 |
| `chunk_size` | `65536`（64 KiB） | 流式读写块大小 |
| `retry_backoff` | `0.5` | 指数退避基数（秒） |

### 2. 并发模型

- 使用 `asyncio.Semaphore(concurrency)` 限制同时在下载的文件数；
- `download_many(tasks)` 对任务列表 `asyncio.gather`，返回顺序与输入一致；
- 支持 `on_progress` 回调，每完成一个文件调用一次。

### 3. 断点续传

```mermaid
flowchart LR
    A["开始"] --> B{".part 存在且允许续传？"}
    B -->|是| C["Range: bytes=<size>-"]
    B -->|否| D["整文件下载"]
    C --> E{"响应状态"}
    D --> E
    E -->|206 且续传| F["追加写 (ab)"]
    E -->|200| G["重写 (wb)，续传归零"]
    E -->|416| H["删除 .part 并报错重试"]
    F --> I["大小 / MD5 校验"]
    G --> I
    I -->|通过| J["os.replace 到目标"]
    I -->|失败| K["大小失败保留 .part；MD5 失败删除 .part"]
```

要点：

- 临时文件为 `<目标名>.part`；
- 服务器不支持 Range（返回 200）时回退整文件重下；
- **大小校验失败时保留 `.part`**，以便下次继续续传；**MD5 校验失败时删除 `.part`**，避免脏数据；
- 重试等待为 `retry_backoff * 2 ** (attempt - 1)`（0.5、1、2 秒…）；
- 所有磁盘写入与哈希计算通过 `asyncio.to_thread` 在子线程执行，避免阻塞事件循环；
- 单个文件最终失败**不抛异常**，而是返回 `success=False` 且带 `error`。

## 八、缓存清理与统计

### 1. `resource clean`

| 选项 | 行为 |
|------|------|
| 无 | 仅删除 `cache_dir` 与 `game_dir` 下的 `*.tmp` / `*.part` 临时文件 |
| `--all` / `-a` | 删除整个 `cache_dir` 后重建（不动 `game_dir`） |

### 2. `resource info`

`get_cache_info()` 返回：

| 键 | 说明 |
|----|------|
| `cache_dir` / `game_dir` | 目录路径 |
| `cache_size` / `game_size` | 字节数 |
| `cache_size_human` / `game_size_human` | 人类可读体积 |
| `cache_files` / `game_files` | 文件数量 |

读取异常时返回 `{}`（命令会以默认值渲染表格）。

## 九、离线与容错

| 场景 | 表现 |
|------|------|
| 无法获取清单 | `check` 返回全 0；`update` 返回 `success=False`，`error` 指明原因 |
| 资源源名称不存在 | `_select_server` 记录错误并返回 `None`，进而降级 |
| 传输层异常 | 统一降级为 `None` |
| 单文件下载失败 | 计入 `failed_files`，清单不落盘 |

> 默认资源源是国际服 CDN 直链；在离线或网络受限环境下，资源类命令通常表现为
> 「检查结果全 0 / 更新失败」，属预期行为。需要完全离线管理时，先用
> `identityv resource index <DIR>` 生成清单，再以 `--source local` 运行。

## 十、画质档位包与增量包

### 1. 画质档位包 `ResourceTierManager`

档位包按 `sd` / `hd` / `uhd` 独立安装到：

```text
<game_dir>/Client/Content/SD|HD|UHD
<game_dir>/.identityv_cli_manager/resource_state.json   # active_tier + installed 记录
```

来源优先级为 `--config-url` → `app.quality_packs[tier]`，支持：

| 来源 | 行为 |
|------|------|
| 本地目录 | 内容合并复制到档位目录 |
| 本地 / 远程 `.zip` | 安全解压到档位目录（拒绝绝对路径与 `..`） |
| 远程非 zip | 明确拒绝；`.exe` 安装器不会被静默执行 |

档位目录存在 `manifest.json`（`files[].path/size/md5`）时，安装前会先做完整性
校验，通过则复用；`--force-md5` 强制重新安装。删除档位会移除目录、缓存 zip 与
安装登记，若删除的是默认档位同时清空选择。

### 2. 增量包 `PredownloadManager`

增量包清单来自 `--config-url` 或 `app.predownload_config_url` 指向的 JSON：

```json
{
  "version": "1.2.0",
  "packs": [
    {"name": "hd", "url": "https://example.com/hd_1.2.0.zip", "size": 123, "md5": "..."}
  ]
}
```

下载缓存位于 `<cache_dir>/predownloads/<version>/`，状态记录在
`<game_dir>/.identityv_cli_manager/predownload_state.json`；`predownload --apply`
会逐个安全解压到游戏目录。未配置地址或没有已下载包时均返回明确错误，不会
凭空猜测官方补丁地址。
