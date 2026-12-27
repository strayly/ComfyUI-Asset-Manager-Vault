# AssetVault · 桌面版 AI / ComfyUI 资产管理软件

> 本地运行、目录为准、零订阅的 AI 创作者资产库。用一个界面管理 ComfyUI 模型、LoRA、工作流、提示词，以及图片 / 视频 / 音频成品，并在同一处直接生成与管理。

**Desktop AI asset manager for ComfyUI.** A local-first, directory-as-truth media vault for models, LoRAs, workflows, prompts, images, videos and audio. Built with Python FastAPI + a single-file Web UI, launched by one `.bat` file on Windows. No cloud upload, no subscription, no account.

---

## 一句话定位

给本地 AI 创作者用的**桌面版资产管理器**：不是网盘，不是云端图库，而是直接索引你磁盘上已经有的一切，做到「文件在哪，资产就在哪」。ComfyUI 生成的图和提示词自动归档，不需要手动导入；删除走 Windows 系统回收站，可恢复。

| 对比项 | 云端图库 / 在线素材站 | AssetVault |
|---|---|---|
| 数据位置 | 上传到服务器 | 只在本机磁盘 |
| 目录关系 | 打散成数据库记录 | **目录为准**，实时跟随文件夹变化 |
| 大模型 / LoRA | 一般不管 | 直接索引 safetensors / ckpt / gguf 等权重 |
| ComfyUI 联动 | 无或需手动导出 | 提示词 + 产出自动零复制归档，可回送工作流 |
| 费用 | 订阅 / 按量 | 一次买断，离线可用 |

---

## 核心特性

### 1. 目录为准，实时同步

- 你配置的索引目录就是唯一事实来源：在资源管理器里拷贝、移动、删除、新建空文件夹，界面实时反映（Windows `ReadDirectoryChangesW` 递归监听 + 0.35s 去抖 + 定时兜底）。
- 严格白名单：只显示索引目录内的资产，索引外的历史记录不会混进列表。
- 支持跨盘、多根目录；ComfyUI 的 `input` / `output` / `models` / `workflows` 可拆成独立索引根，避免互相包含。
- 默认输出目录与索引目录分离，且自动确保输出目录可被索引，生成完立刻可见。

### 2. SHA256 去重 + 多拷贝精细管理

- 按文件内容 SHA256 归并，同一份模型 / 图片在多处拷贝时只建一条资产，列出所有关联路径。
- **删除默认只删当前目录这一份**，其他拷贝不受影响；全部关联路径删完后才移入系统回收站。
- 生成与归档优先**零复制**（直接登记原生输出路径），不制造重复副本。
- 缩略图按需生成并缓存，支持 Range 分段加载大图 / 视频。

### 3. 系统回收站与文件夹操作

- 单文件、批量资产、整个文件夹删除，全部调用 Windows 系统回收站（`SHFileOperationW` + `FOF_ALLOWUNDO`），误删可恢复。
- 支持移动文件到指定文件夹、文件夹整体合并，以及删除文件夹及其内部所有文件。
- 目录树直接来自真实磁盘，空目录也会列出，可按层级浏览或一键展开全部。

### 4. 分类口径清晰

| 左侧菜单 | 内容 |
|---|---|
| 全部素材 | 仅图片 / 视频 / 音频成品 |
| 模型权重 | safetensors / ckpt / pth / pt / gguf / bin / onnx |
| LoRA | 模型目录下的 LoRA 权重 |
| 工作流 | 默认只认 ComfyUI `workflows` 目录的 JSON，可切换「全部索引目录」 |
| 提示词库 | ComfyUI 自动归档 + 手动新建 + H3 Desktop 模板导入 |

### 5. 生成能力（同一个桌面界面内完成）

- **生成图片**：Qwen Image 2.1，支持 LoRA 选择与强度（最多 8 个，[-2, 2]）、尺寸、步数、CFG、参考图上传；缺模型可按提示下载；支持中途停止。
- **生成视频**：纯 `tela.exe` 驱动（MiniMax H3 方向），支持首帧 / 尾帧 / 参考图、提示词、时长与参数，支持一键下载升级最新 tela 引擎。升级走**增量 + 分块并发 + 最快通道测速**：先比对本地文件大小与 CRC32 跳过未变文件，再用 Range 分块并发下载变化部分，跨代理断点续传；463 MB 的整包在只升级引擎时可降到 ~98 MB。
- **视频工具**：切分、高清放大、人脸修复、视频桥接（两个片段之间的衔接补帧 / 单段延长），页面内二级菜单切换。
- **本地 LLM 提示词**：可选本地 `llama-cpp-python` 服务做提示词扩写与反推，不依赖云端 API。

### 6. ComfyUI 与系统联动

- ComfyUI 桥接：探测服务状态、发送 prompt、查询队列 / 历史、中断任务、归档产出与提示词、回送工作流 JSON。
- 服务管理页：ComfyUI / tela / RelayVSR 等服务的启动、停止、重启与状态监控。
- **释放 GPU**：按白名单结束占用显存的进程，给 tela / ComfyUI 腾出显存（避免误杀系统进程）。
- 设置页：索引根目录管理、默认输出目录、标签组、同步导入 / 导出（跨机迁移索引，不搬原始大文件）。

---

## 快速开始（Windows）

### 运行方式

直接双击项目根目录的 `启动 AssetVault.bat`。

- 前台常驻窗口，自动打开 `http://127.0.0.1:8765`（端口被占用会自动顺延），关闭窗口即停止服务。
- 服务只监听 `127.0.0.1`，不对外网暴露。
- `bat` 优先使用 `D:\Python\Python311\python.exe`，找不到则回退到 PATH 里的 `python`。

### 安装依赖

```bash
pip install fastapi uvicorn httpx psutil
```

可选（仅使用本地 LLM 提示词功能时）：

```bash
pip install llama-cpp-python
```

视频生成与视频工具还需要本机的 `tela.exe` / `ffmpeg.exe`（可在设置或生成页一键下载引擎），ComfyUI 联动需要已运行的 ComfyUI（默认 `127.0.0.1:8188`）。

### 环境变量

| 变量 | 作用 |
|---|---|
| `ASSETVAULT_DATA` | 指定数据目录（默认 `<程序目录>/data`，不可写时回退 `%LOCALAPPDATA%/AssetVault/data`） |
| `ASSETVAULT_PORT` | 指定 Web 端口（默认 8765，被占用则自动选择空闲端口） |

也可以手动启动：

```bash
cd asset-vault
python server.py
```

---

## 目录结构

```text
.
├── 启动 AssetVault.bat       # 一键启动（Windows）
├── README.md
├── asset-vault-design.md     # 产品设计文档（分层、数据模型、验收）
├── asset-vault.html          # 早期单文件 UI 原型
└── asset-vault/
    ├── server.py             # FastAPI 主服务、状态与 API、静态页面
    ├── scanner.py            # 多根目录扫描、媒体类型识别、元数据解析
    ├── comfy.py              # ComfyUI 归档与代理（SHA256 零复制归并）
    ├── generate.py           # Qwen Image 2.1 生图、LoRA 加载、模型状态
    ├── tela_video.py         # tela 引擎调用与增量加速升级
    ├── video_tools.py        # 切分 / 放大 / 修脸 / 桥接
    ├── video_models.py       # 视频工具所需模型下载
    ├── file_ops.py           # 系统回收站、移动、合并、路径白名单
    ├── fs_watch.py           # Windows 实时目录监听
    ├── services.py           # ComfyUI / tela / RelayVSR 服务管理
    ├── gpu.py                # GPU 占用查询与白名单释放
    ├── local_llm.py          # 本地 LLM 客户端
    ├── llm_server.py         # 可选本地 llama.cpp 服务
    ├── web/index.html        # 单文件前端界面
    └── data/                 # 运行数据（已 gitignore：SQLite、缩略图、日志）
```

---

## 技术实现

- **后端**：Python 3.11 + FastAPI + uvicorn，SQLite 持久化（`data/assetvault.db`），整库状态使用 `_rev` 乐观锁，避免多标签页互相覆盖。
- **前端**：原生 HTML / CSS / JavaScript 单文件，无构建步骤；导航偏好独立存 `localStorage`，切换菜单不触发整库写入；内容 DOM 差异更新，长库浏览依旧顺滑。
- **文件层**：`ReadDirectoryChangesW` 递归监听 + SHA256 内容去重 + Windows 系统回收站；媒体文件通过 Range 请求分段输出。
- **本地优先**：所有核心功能离线可用；外部网络只用于模型 / 引擎下载与 ComfyUI / tela 本地服务通信。

---

## 使用建议

1. 首次打开先在「设置」里添加索引根目录。建议把 ComfyUI 的 `input`、`output`、`models`、`workflows` 分别添加，不要互相包含。
2. 把「默认输出目录」设为索引目录之外的独立文件夹（程序会自动确保可索引），这样生成物不会污染原始素材。
3. 同一文件有多份拷贝时，删除默认只清当前路径；确认全部关联路径都不要了再逐份删除，仍可从系统回收站找回。
4. 启动 tela 前若提示显存不足，先点「释放 GPU」释放 ComfyUI 占用，再启动 tela。

---

## 许可与状态

个人开发者项目，持续迭代中。欢迎在 Issues 反馈问题与功能建议。

关键词：ComfyUI asset manager · local AI asset library · desktop AI media vault · LoRA / safetensors manager · workflow manager · Qwen Image · MiniMax H3 · Tela · offline AI organizer
