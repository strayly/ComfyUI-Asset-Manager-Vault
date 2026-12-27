# 本地素材资产库管理（AI 创作者专用）· 产品设计文档

> 代号：**AssetVault** ｜ 版本：v0.2（本地程序已实现）｜ 日期：2026-12-24
> 交付：本文档 + P0 单文件 HTML 原型 `asset-vault.html` + **P1 可执行程序 `asset-vault/dist/AssetVault/AssetVault.exe`**（源码在 `asset-vault/`，双击 `asset-vault/启动 AssetVault.bat` 启动）

---

## 一、结论先行：做什么、不做什么

**一句话定位**：把散落在各盘的**模型权重、LoRA、参考图、工作流 JSON、提示词**统一索引成一座本地资产库，用标签 + 预览 + 全文搜索 + 版本记录管起来，并与 ComfyUI 双向打通。

**核心判断（3 条）**：

1. **不要重做 Eagle / Stability Matrix**。Eagle 强在视觉素材的组织与检索，Stability Matrix 强在多后端安装与共享模型目录，ComfyUI-LoRA-Manager 强在模型下载与配方。我们的差异化只有一个：**把「模型 / 参考图 / 工作流 / 提示词」四类对象放进同一套标签与关联体系，并绑定 ComfyUI 的生成链路**。换工作流时，一步找到「这套图 → 用了哪些模型 + 哪条提示词 + 哪个工作流」，这是现有工具都割裂的地方。
2. **非侵入式索引，绝不搬动原文件**。库只存索引 + 元数据 + 缩略图缓存，原文件原地保留。用户敢用，才谈得上 Pro 的跨盘索引和一键同步。
3. **形态演进：HTML 原型 → Tauri 2 桌面版 → Skill**。HTML 版先验证信息架构与交互；桌面版补本地文件系统、SQLite、SHA256、缩略图生成；Skill 做轻量的「扫描 → 索引 → 自然语言检索」，服务 AI Agent 调用（参考 Eagle Skill / MCP 的路径）。

**明确不做**（避免成本失控）：不做生图引擎、不做模型下载器/P2P、不做云盘、不做团队协作权限、不做向量模型训练（P2 才评估）。

---

## 二、竞品对照与取舍

| 项目 | 定位 | 值得抄的点 | 不抄的原因 |
|---|---|---|---|
| **Eagle** | 视觉素材库（买断，45 万+ 用户） | 标签/颜色/星级/智能文件夹、非侵入式引用 + 独立 metadata.json、本地 HTTP API + Plugin API + Skill/MCP | 不覆盖模型权重与工作流；闭源商业软件仅参考功能 |
| **Billfish** | 设计师素材管家（基础免费） | 与资源管理器文件夹同步、100+ 格式预览、重复文件检测、版本管理 | 企业协作/审核流超出个人开发者范围 |
| **Stability Matrix** | 多后端包管理 + 共享模型库（AGPL-3.0） | symlink 共享模型目录省磁盘、导入时「链接而非复制」、从生成图反推生成状态 | 我们不做多后端安装器；AGPL copyleft 需回避直接复用代码 |
| **ComfyUI-Manager** | 节点/模型治理（GPL-3.0） | 安装状态快照与回滚、缺失节点检测 | 与 ComfyUI 版本强绑定，作为后期可选能力而非核心 |
| **ComfyUI-LoRA-Manager** | 最接近「模型资产库」（GPL-3.0） | 多模型根目录 + `extra_model_paths.yaml`、**Recipe（带权重的 LoRA 组合）**、按基础模型/标签自动归类、`.preview.png` 旁挂预览 | 只管模型，不管参考图与提示词 |
| **Civitai + civitai CLI** | 模型元数据基础设施 | **SHA256 反查模型版本**（`/api/v1/model-versions/by-hash`，支持批量 100 个）、`Model → ModelVersion` 层级、触发词/底模/AIR/许可 | 在线服务，只作为离线元数据补全源 |
| **ComfyUI 内置资产面板 / wandering-gallery** | 生成结果画廊 | 读取 PNG tEXt / WebP EXIF / MP4 容器里的 `prompt` + `workflow` 字段，还原 seed/sampler/模型/LoRA | 只限单实例、只管输出图，不管模型与提示词库 |

**结论**：抄 Eagle 的交互心智、Civitai 的数据模型、LoRA Manager 的模型目录约定、ComfyUI 输出文件的元数据解析；把它们合成一个「四类资产统一库」。

---

## 三、目标用户与典型场景

用户画像：本地跑 ComfyUI 的 AI 创作者（绘图 / 视频 / 短剧），模型几十到几百 GB，分布在 D/E 盘与 ComfyUI 目录；提示词记在备忘录或散在聊天记录里。

| 场景 | 现状 | 目标（3 步以内） |
|---|---|---|
| 换工作流找模型 | 翻 4 个文件夹 + 搜聊天记录 | 搜索 `#仙侠 #写实` 或模型名 → 卡片直接看预览、底模、触发词、存放路径 → 复制路径 / 一键送入 ComfyUI |
| 复用一张好图的配方 | 忘记当初用的 LoRA 权重和提示词 | 点开图片详情 → 直接看到反解出的 `prompt / seed / sampler / models / loras` → 一键复制提示词或加载工作流 |
| 管理同一模型的多个版本 | 文件名 `v1 / v2_final / v2_最终版` | 版本时间线：同一资产下挂多个版本记录，标注改动、体积、哈希、上次使用时间 |
| 保存提示词 | 散在 Notion / 微信 / txt | 独立提示词库：正向/负向、参数预设、标签、关联素材、一键复制 / 发送到 ComfyUI |
| 换电脑迁移 | 手动拷几百 GB，路径全断 | 导出**索引快照**（只含元数据与相对路径，几 MB）+ 目录映射重绑定；Pro 支持按映射一键同步 |

---

## 四、功能分层与变现设计

### 4.1 基础版（一次买断）

| 模块 | 功能 |
|---|---|
| 资产总览 | 模型（checkpoint / LoRA / VAE / ControlNet / upscale / diffusion_model）、参考图、工作流 JSON、提示词四类统一网格 + 列表视图 |
| 导入 | 单文件/多文件拖拽导入、目录扫描；自动识别类型；图片生成缩略图；`.safetensors` 读取前 8 字节 header 长度 + JSON 头解析 `__metadata__` |
| 组织 | 多级标签、颜色标记、星级、收藏、备注、智能文件夹（条件保存，如 `kind=lora AND tag=仙侠`） |
| 检索 | 全文搜索 + 搜索语法 `#标签` `@类型` `path:`；类型/标签/磁盘/时间多维筛选；重复文件检测（大小 + 哈希） |
| 详情与版本 | 元数据面板、标签编辑、版本时间线（新增版本/记录改动与哈希）、关联的提示词与工作流 |
| 提示词库 | 正向/负向提示词、参数预设（steps/cfg/sampler/seed）、标签、关联素材、一键复制、导入导出；**有资产的显示缩略图条，无资产的只标「无资产」** |
| 自动归档 | 开启后轮询 ComfyUI `/history`，每次生成自动保存提示词 + 输出图资产并双向关联（`prompt_id` 去重），自动回填 seed/sampler/模型/LoRA/输入参考图血缘；支持手动「立即同步」 |
| 批量与回收站 | 资产与提示词均支持批量选择、全选当前筛选结果、批量移入回收站；回收站可恢复或彻底删除，不直接硬删 |
| ComfyUI 只读联动 | 配置实例地址（默认 `127.0.0.1:8188`）、连接测试、读取 `/models` + `/object_info` 核对本地模型、解析工作流 JSON 里的模型引用与缺失项、从生成图反解 `workflow/prompt` |

### 4.2 Pro 版（买断升级，解决「量」与「迁移」）

| 功能 | 价值 | 技术卡点（可授权校验） |
|---|---|---|
| **批量导入** | 一次导入整盘几百 GB / 上万张图，后台队列 + 断点续扫 + 增量哈希 | 任务队列与并发调度模块由授权码解锁 |
| **跨盘索引** | 多根目录、网络盘、移动硬盘统一索引，路径重绑定与离线状态标记 | 根目录数量 > 1 或跨卷标时校验 Pro 授权 |
| **一键同步给另一台电脑** | 导出加密同步包（元数据 + 缩略图 + 相对路径映射），另一台电脑导入后自动重绑定并提示缺失文件 | 同步包导出/导入 + 授权签名 |
| 附加 | SHA256 全量校验与 Civitai 哈希反查补全、生成历史自动入库（监听 `/history`） | 可选打包进 Pro |

> 定价建议（个人开发者、买断制）：基础版 ¥69 / Pro 升级 ¥49，或 Pro 捆绑 ¥99。一次性买断，不含云同步服务器成本 —— 同步走「导出包 + 用户自己的网盘/移动硬盘」，边际成本为零。

### 4.3 后期可选（V2，不进首发）

- pHash 以图搜图、本地 CLIP 语义搜索
- 监听 ComfyUI `/ws` 自动归档生成物并反解元数据
- 自定义节点插件（侧边栏一键「加入素材库」）
- 环境快照（节点清单 + 模型清单，对标 ComfyUI-Manager）
- 局域网只读访问、Skill / MCP 封装

---

## 五、数据模型

### 5.0 核心关系规则（先定关系，再定字段）

**一句话：一个物理文件 = 一条 Asset；「参考图」「生成输出」是角色，不是互斥文件夹；「全部素材」= 图片 + 视频 + 音频，不含模型与工作流；模型 / LoRA / 工作流在各自菜单单独查看。**

| 概念 | 回答的问题 | 取值 | 是否互斥 |
|---|---|---|---|
| `asset`（资产本体） | 这是哪一个文件 | 以 `sha256` 为身份 | 唯一，一个文件只建一条 |
| `modality`（媒介） | 它是什么格式 | `image` / `video` / `model` / `workflow` / `audio` / `text` | 单选 |
| `sub_type`（子类） | 更细的类型 | `checkpoint`/`lora`/`vae`/`png`/`mp4`/`workflow_json`... | 单选 |
| `roles[]`（角色） | 它在创作流程里担当什么 | `model`/`lora`/`workflow`/`reference`/`output`/`reusable` | **多选、可叠加** |
| `locations[]`（路径） | 它存在于哪些位置 | `[{path, root_id, primary}]` | 多路径归一条 |
| `lineage`（血缘） | 它从哪来、用到了哪 | `derived_from` / `used_as_input` / `used_in` | 有向图，非树 |

**对「全部素材 / 参考图 / 生成输出」关系的直接回答**：

1. **参考图算不算素材？算。** `reference` 是角色，不是独立类型。参考图与生成图都是 Asset 里的图片/视频/音频，都在「全部素材」里。
2. **生成图能不能当参考图？能。** 给这条 Asset 增加一个 `reference` 角色即可：不复制文件、不新增记录，卡片同时显示「输出」「参考」两个徽标，两个视图都能检索到它。角色可随时勾选/取消。
3. **图片、视频、音频怎么处理？** 统一归入 `modality: image|video|audio`，作为「全部素材」的子项（图片 / 视频 / 音频）；视频抽首帧做缩略图并记录时长、帧率、分辨率，音频用 `ffprobe` 记录时长、编码、采样率、声道，详情页可直接播放。三者同样可挂 `output` 与 `reference` 角色，在同一套标签和血缘里流转。
4. **共用 / 重复怎么处理？分三层**：
   - **同一文件多处路径**（复制件、硬链接、软链接、跨盘备份）：SHA256 相同 → 归为同一条 Asset，`locations[]` 记多个路径，主路径失效自动切到可用路径；同步时任意一处存在即可。
   - **同内容不同文件**（裁切、调色、压缩、转码）：哈希不同 → 各自是独立 Asset，用 `derived_from` 连成谱系，支持一键查看父子与对比。
   - **同一资产被多处引用**（工作流、提示词、镜头、项目）：不复制文件，用 `used_in[]` 与 `Prompt.linked_assets[]` 多对多关联。
5. **侧栏计数会重叠**：「全部素材」（仅图片/视频/音频）、默认标签（人物、环境、音色）与角色视图（参考与输入、生成输出）不是互斥分割，界面明确标注「可叠加」，避免被误认为总数对不上是 bug。

典型链路（有向图，不是文件夹树）：

```
外部参考图 [reference]
   └─(ComfyUI LoadImage 输入)→ 生成图 [output + reference]
                                   └─(H3 首帧/参考)→ 生成视频 [output + reference]
                                                          └─(抽帧)→ 新参考图 [reference]
```

### 5.1 核心对象

```
Asset {
  id: uuid
  sha256: string            // 身份主键；大文件可先快速哈希，后台补全量
  modality: "image"|"video"|"model"|"workflow"|"audio"|"text"
  sub_type: "checkpoint"|"lora"|"vae"|"controlnet"|"upscale"|"diffusion"|
            "png"|"jpg"|"mp4"|"workflow_json"|...
  roles: ("model"|"lora"|"workflow"|"reference"|"output"|"reusable")[]  // 多选
  name: string
  locations: [{path, root_id, primary}]  // 同一文件可有多处路径
  path: string              // 主路径缓存（= primary location）
  root_id: string
  size: number
  mime: string
  created_at / modified_at / indexed_at
  thumbnail: string         // 缩略图缓存键；视频为首帧
  media_meta?: {duration, fps, width, height}   // 仅 image/video
  lineage: {
    derived_from: asset_id | null   // 由哪条资产加工/生成而来
    used_as_input: asset_id[]       // 本资产生成时用了哪些输入资产
    used_in: string[]               // 被哪些工作流/提示词/镜头/项目引用
  }
  tags: string[]            // 统一标签体系
  color: string | null      // 颜色标记
  rating: 0..5
  favorite: boolean
  notes: string
  versions: Version[]       // 文件版本 / 迭代记录
  model_meta?: {            // 仅 model / lora
    base_model: "SD1.5"|"SDXL"|"Flux"|"Illustrious"|"Qwen"|"H3"|...
    trigger_words: string[]
    civitai_id: string | null
    air: string | null
    license: string | null
    local_header: object    // safetensors 头部 __metadata__
    used_by_count: number
    last_used_at: string | null
  }
  generation?: {            // 从 ComfyUI 输出文件反解
    prompt: string
    negative_prompt: string
    seed / sampler / steps / cfg / width / height
    models: [{name, hash, weight}]
    loras: [{name, hash, weight}]
    workflow_ref: string    // 关联工作流 Asset.id
    prompt_id: string
  }
}

Version {
  id / label / file_path / sha256 / size / changed_at / changelog
}

Prompt {                    // 结构化文本对象，与 Asset 多对多关联，不并入文件表
  id / title / positive / negative / tags[] / params{sampler,steps,cfg,seed,size}
  linked_assets: asset_id[] // 关联模型 / 参考图 / 生成图 / 工作流；为空时界面标「无资产」
  auto_from_comfy: boolean  // 是否由 /history 自动归档
  comfy_prompt_id: string | null
  created_at / updated_at / favorite
}

TrashItem {                 // 回收站：软删除，不直接硬删
  id / type: "asset"|"prompt" / data: Asset|Prompt / deleted_at
}

IndexRoot {
  id / label / path / type: "local"|"network"|"comfyui_models"|"comfyui_output"
  enabled / last_scan_at / asset_count / online
}

ComfyInstance {
  id / name / base_url / models_root / output_dir / last_ok_at
}
```

### 5.2 存储与同步约定

- **桌面版**：SQLite（WAL 模式）+ FTS5 全文索引 + `thumbnails/<hash[:2]>/<hash>.webp`；原文件只读，不写 sidecar（可选兼容读取 `<name>.preview.png` / `<name>.txt`）。
- **同步包**：`assetvault-sync-YYYYMMDD.vault.json` = 元数据 + 缩略图 base64（可选）+ 根目录相对映射 + 授权签名；另一台电脑导入时按新根目录重绑定路径，缺失文件灰显并列出清单。
- **安全**：删除原文件永不触及，只从索引移除；同步包不含绝对路径明文（可选项）。

---

## 六、ComfyUI 接入方案（三层，按需启用）

### 第 1 层：文件与元数据解析（离线、首选，零失败）

1. **自动发现模型目录**：扫描 `ComfyUI/models/{checkpoints,loras,vae,controlnet,upscale_models,diffusion_models,text_encoders,embeddings}`；
   解析 `extra_model_paths.yaml`（桌面版为 `%APPDATA%\ComfyUI\extra_models_config.yaml`）里的 `base_path` + 各类型子目录，支持多路径与 `|` 多行写法。
2. **读取 safetensors 头部**：前 8 字节 little-endian uint64 = header 长度，紧随其后是 JSON；从 `__metadata__` 取 `ss_base_model_version` 等字段。**不加载权重**，几十 GB 文件毫秒级解析。
3. **反解生成图**：PNG 的 `tEXt` 块 / 动画 WebP 的 EXIF / MP4 容器标签里读 `workflow`（画布还原）与 `prompt`（API 执行图），提取提示词、seed、sampler、steps、CFG、模型与 LoRA 权重，自动建立 Asset 与 Model 的关联。注意 `--disable-metadata` 或二次转码会丢失该字段，界面要明确标注「无嵌入元数据」。

### 第 2 层：HTTP API 联动（在线增强）

| 路由 | 用途 |
|---|---|
| `GET /system_stats` | 连接测试，读取设备/显存信息 |
| `GET /models`、`GET /models/{folder}` | 拉取当前实例可见模型列表，与本地库交叉核对「库里有但 ComfyUI 看不到」 |
| `GET /object_info` | 枚举节点输入选项，核对模型文件与自定义节点状态 |
| `GET /history`、`GET /history/{prompt_id}` | 发现新生成任务与输出文件 |
| `GET /view?filename=&subfolder=&type=output` | 拉取输出图并入库 |
| `POST /prompt` | 将选中的提示词 + 工作流模板提交到队列 |
| `POST /upload/image` | 参考图上传为输入图 |
| `WS /ws` | 实时进度（V2） |

**自动归档流程（`/history` 轮询，可开关 + 手动立即同步）**：

1. 读取 `/history` 中尚未归档的 `prompt_id`（用 `imported_prompt_ids` 去重）。
2. 从 `history[prompt_id].prompt`（API 执行图）提取 `CLIPTextEncode` 的正/负向文本、`KSampler` 的 seed/sampler/steps/CFG、`EmptyLatentImage` 尺寸、`CheckpointLoaderSimple`/`LoraLoader` 的模型与权重、`LoadImage` 的输入参考图。
3. 从 `history[prompt_id].outputs` 取输出文件名，用 `GET /view` 拉取图片并生成缩略图，建 `Asset`（`roles:["output"]`，附 `generation` 元数据，`lineage.derived_from` 指向输入参考图）。
4. 创建 `Prompt`（`auto_from_comfy: true`），`linked_assets` 同时包含输出资产、输入参考图与模型/LoRA；资产侧 `used_in` 回填该提示词标题，实现双向关联。
5. 无输出或元数据缺失时仍保存提示词，并标「无资产」。桌面版改为监听 `WS /ws` 实时归档，轮询仅作为兜底。

> HTML 原型阶段直接 fetch 这些接口；浏览器直连可能遇到 ComfyUI 未开启 CORS，界面会给出明确诊断（提示在 ComfyUI 启动参数加 `--enable-cors` 或使用桌面版代理），**不会伪造「连接成功」**。

### 第 3 层：工作流 JSON 解析与送回

- 导入 `workflow.json` 时解析 `nodes[].type` 与 `inputs`：识别 `CheckpointLoaderSimple.ckpt_name`、`LoraLoader.lora_name / strength`、`VAELoader.vae_name`、`UNETLoader.unet_name`、`LoadImage.image` 等字段，生成「依赖清单」，与本地资产库按文件名/哈希比对，标绿「已拥有」/ 标红「缺失」。
- 选中「提示词 + 模型 + 工作流」后，可用 `POST /prompt` 提交执行（原型里提供「复制到剪贴板 / 提交到 ComfyUI」双路径）。

---

## 七、界面信息架构（对应 `asset-vault.html`）

```
┌────────────┬──────────────────────────────────────────────────────────────┐
│ 资产库      │ 顶栏：全局搜索(#标签 @类型) | 智能文件夹 | 排序 | 视图 | 导入 │
│  全部素材   ├──────────────────────────────────────────────────────────────┤
│   └ 图片    │ 筛选行：媒介 chips · 角色 chips · 标签云 · 根目录 · 收藏      │
│   └ 视频    ├──────────────────────────────────────────────────────────────┤
│   └ 音频    │  资产卡片（缩略图 / 主类型徽标 / IMG·VIDEO·AUDIO / 多角色 /   │
│  模型权重   │              名称 / 标签 / 版本 / 星标）或紧凑列表             │
│  LoRA      │                                           ┌────────────────┐│
│  工作流     │                                           │ 右侧详情抽屉    ││
│ 默认标签    │                                           │ 预览·音频播放   ││
│  人物/环境/ │                                           │ 角色勾选(多选)  ││
│  音色       │                                           │ 默认标签快选    ││
│ 角色视图*   │                                           │ 多处路径管理    ││
│  参考与输入 │                                           │ 血缘·版本时间线 ││
│  生成输出   │                                           │ 关联·ComfyUI动作││
│ ─────────  │                                           └────────────────┘│
│ 提示词库    │  批量模式：卡片勾选 · 全选当前结果 · 批量移入回收站             │
│ ComfyUI    │                                                              │
│ 索引与同步  │                                                              │
│ 回收站      │                                                              │
│ *视图可叠加 │                                                              │
└────────────┴──────────────────────────────────────────────────────────────┘
```

**交互约定**：
- `/` 聚焦搜索；`Esc` 关闭抽屉/弹窗；点击卡片开详情抽屉；双击卡片执行默认动作（打开路径 / 复制节点）。
- 提示词卡片：有资产直接显示缩略图条，点击缩略图跳转资产详情；无资产只显示「无资产」。
- 资产页与提示词页均可通过「批量选择」进入多选，支持全选当前筛选结果、批量移入回收站；回收站可逐项恢复/彻底删除或清空。
- 详情抽屉一键「设为参考 / 设为输出」切换角色；同一资产同时出现在多个角色视图，不新增记录。
- 搜索语法：`#仙侠` 按标签、`@lora` 按类型、`@reference` 按角色、`path:D:\AI` 按路径、普通词匹配名称/备注/提示词。
- 所有导入、编辑、标签、版本、提示词增删改均落 `localStorage`，刷新不丢；支持导出/导入整库 JSON 与「恢复示例数据」。
- Pro 功能在界面中带「PRO」角标，点击弹出升级说明，不隐藏入口（先让用户看见价值）。

---

## 八、技术演进路线（成本敏感版）

| 阶段 | 形态 | 技术栈 | 状态 | 交付价值 |
|---|---|---|---|---|
| **P0** | 单文件 HTML 原型 | 原生 HTML/CSS/JS + localStorage + File API | 已完成 | 验证信息架构、交互手感；可直接拖拽导入本地文件、离线解析 safetensors 头、连本机 ComfyUI |
| **P1（已交付）** | 本地服务桌面程序 | Python 3.11（FastAPI + uvicorn + SQLite WAL/FTS5 + Pillow + httpx）本地服务打包 PyInstaller onedir exe，**前端 100% 复用 P0** | 已完成，可执行 | 真·本地目录递归扫描与增量索引、SHA256 归并多路径、缩略图与视频抽帧、ComfyUI 代理与 `/history` 自动归档、同步包导出/导入重绑定、一键启动 |
| **P1.5（可选）** | Tauri 2 重写后端 | Rust（SQLite + rayon + image）+ 同一份前端与同一套 `/api/*` 契约 | 可选 | 体积从 114MB 降到 ~15MB、启动更快、原生目录选择；API 契约不变可平滑替换 |
| **P2** | Skill 封装 | `SKILL.md` + Python 脚本（调用桌面版本地 HTTP API `/api/search` 或直接读索引库） | 待做 | 让 AI Agent 用自然语言「找 FLUX 写实 LoRA」「把这张图的提示词调出来」 |
| **P3** | ComfyUI 可选插件 | 自定义节点 + `WEB_DIRECTORY` 侧边栏 | 视用户反馈决定 | 画布内一键入库 / 从库拖模型进节点 |

> **关键取舍**：P1 之所以先用「Python 本地服务 + 复用 P0 前端」而不是直接上 Tauri：数据层只换 HTTP 契约（`GET/PUT /api/state` + `/api/scan` 等），前端 DOM/CSS/交互一行结构不改，1 天内就能从原型变成能扫真实磁盘、能连本机 ComfyUI、能打包分发的程序。Rust 重写不是当前瓶颈，等有体积/启动速度诉求再做，前端和 API 契约都不浪费。

---

## 九、风险与应对

| 风险 | 应对 |
|---|---|
| 文件在两个盘有重名同大小 | 全量 SHA256 复核；快速哈希仅作初筛，结果标「疑似重复」 |
| ComfyUI 输出图没有嵌入元数据 | 详情抽屉显式标注「无嵌入 workflow/prompt」，支持手动补录并关联 |
| SQLite + 网盘同步导致索引损坏 | 同步走导出包，不直接把运行中的 DB 放同步盘；原子写入 + 备份按钮 |
| 浏览器直连 ComfyUI 被 CORS 拦 | 界面给出精确诊断与启动参数建议；桌面版由 Rust 侧代理转发 |
| 模型体积巨大导致导入慢 | 只读文件头（毫秒级）做类型/底模识别，全量哈希放后台队列 |
| 与 Eagle / LoRA Manager 用户迁移成本 | 支持导入目录结构与 `.preview.png` / `.txt` 旁挂文件，兼容而非强搬 |

---

## 十、验收清单（P0 HTML 原型）

- [x] 全部素材（仅图片/视频/音频，含子菜单图片/视频/音频）+ 模型权重/LoRA/工作流 + 默认标签（人物/环境/音色）+ 角色视图（参考/输出可重叠），卡片显示多角色徽标
- [x] 角色勾选、默认标签快选、多处路径管理、血缘（衍生自 / 被引用）、视频抽帧与音频参数/播放
- [x] 搜索语法 `#标签` `@类型` `@角色` 与多维筛选、智能文件夹
- [x] 详情抽屉：元数据、标签编辑、版本时间线增删改、关联提示词
- [x] 真实拖拽/选择本地文件导入：图片生成缩略图、`.safetensors` 读取头部 JSON、`workflow.json` 解析节点依赖
- [x] 提示词库独立管理（增改删、复制、关联素材、发送到 ComfyUI）
- [x] ComfyUI `/history` 自动归档（开关 + 手动同步）：提示词与输出图自动入库并双向关联，有资产显示缩略图、无资产标「无资产」
- [x] 资产与提示词批量选择、批量移入回收站，回收站恢复 / 彻底删除 / 清空
- [x] ComfyUI 实例配置与真实连接测试、`/models` 自动发现、工作流依赖核对
- [x] 根目录管理、重复检测、同步包导出/导入（JSON）
- [x] 全量 `localStorage` 持久化 + 整库导出/导入 + 恢复示例数据
- [x] 单文件、零外部依赖、离线可开、响应式

---

## 十一、P1 本地程序实现说明（已交付）

### 11.1 启动方式

| 方式 | 操作 | 说明 |
|---|---|---|
| 可执行程序（推荐） | 双击 `asset-vault/dist/AssetVault/AssetVault.exe`，或双击 `asset-vault/启动 AssetVault.bat` | 启动本地服务（默认 `http://127.0.0.1:8765`，端口被占自动 +1）并自动打开浏览器；控制台窗口关闭即停止服务 |
| 源码运行 | `D:\Python\Python311\python.exe asset-vault\server.py` | 需要 Python 3.11 + fastapi / uvicorn / pillow / httpx；`--no-browser` 不开浏览器 |
| 环境变量 | `ASSETVAULT_PORT` 指定端口、`ASSETVAULT_DATA` 指定数据目录 | 便携部署 / 测试隔离 |

用户数据全部在程序同级 `data/` 目录（`assetvault.db`、`thumbs/`、`archived/`、`imports/`、`exports/`），搬走整个文件夹即迁移。

### 11.2 目录结构

```
asset-vault/
├─ server.py            FastAPI 路由：状态持久化、扫描、导入、打开文件、ComfyUI 代理/归档、同步包、FTS 检索
├─ scanner.py           递归扫描、分类、SHA256 归并、safetensors 头、PNG tEXt/iTXt、工作流 JSON、ffmpeg 抽帧与 ffprobe
├─ comfy.py             ComfyUI HTTP 转发、/history 解析归档（提示词 + 输出文件落盘 + 缩略图 + 双向关联）
├─ web/index.html       P1 前端（由 P0 原型改造：数据层接 /api/state，操作接后端 API）
├─ 启动 AssetVault.bat
├─ dist/AssetVault/     PyInstaller onedir 产物（AssetVault.exe + _internal，约 114MB）
└─ data/                运行时生成：SQLite、缩略图缓存、ComfyUI 归档、上传导入、同步包导出
```

### 11.3 后端 API 契约

| 路由 | 用途 |
|---|---|
| `GET/PUT /api/state` | 整库读取 / 原子保存（SQLite `state_store` + `assets` + `assets_fts` 同事务重建）；首次启动返回 `_fresh: true` |
| `POST /api/roots` | 添加索引根目录（校验目录存在，去重） |
| `POST /api/scan` | 真实扫描：按 `rootId` / `path` / 全部根目录；增量（路径 + 大小 + mtime 未变跳过），返回统计与最新 state |
| `POST /api/import` | 拖拽/选择文件上传到 `data/imports/<date>/` 后入库（后端解析元数据） |
| `GET /api/thumb/{sha}` | 缩略图缓存（webp，`data/thumbs/<xx>/<sha>.webp`） |
| `GET /api/media/{assetId}` | 返回原文件（支持 Range，视频可直接播放） |
| `POST /api/open` | `os.startfile` 打开原文件，或 `explorer /select` 定位 |
| `POST /api/pick-folder` | 系统目录选择框（tkinter，不可用时前端回退手输路径） |
| `POST /api/comfy/ping` `/models` `/proxy` `/send` | ComfyUI 全部经后端转发，浏览器不再受 CORS 限制 |
| `POST /api/comfy/archive` | 拉 `/history` 归档：下载输出到 `data/archived/<YYYYMMDD>/`、建资产与提示词、回填 `linked` 与 `lineage`；`limit` 可用于限量同步 |
| `POST /api/sync/export` `/import` | 导出同步包（相对路径映射 + 缩略图键）到 `data/exports/`；导入按根目录重绑定路径，找不到标 `missing` |
| `GET /api/search?q=` | SQLite FTS5（trigram，中文子串可搜）检索资产名 / 标签 / 备注 / 提示词 |
| `GET /api/health` | 版本、数据目录、是否打包运行 |

### 11.4 扫描器已实现的真实解析

- **分类**：safetensors / ckpt / pth / pt / gguf / bin → checkpoint / lora / vae / controlnet / upscale / diffusion / text_encoder；png / jpg / webp → 图片；mp4 / mov / webm / mkv → 视频；mp3 / wav / flac / m4a / ogg / aac / opus / wma / aiff → 音频；json → 工作流。
- **哈希与归并**：≤600MB 全量 SHA256，更大文件用「体积 + 头尾各 4MB」指纹；哈希相同的多个路径自动归并为同一条资产的 `locations[]`（主 + 副），不新建记录。
- **safetensors**：读前 8 字节头长度 + JSON 头（不加载权重），取 `__metadata__` 的底模版本、张量数量、触发词；同名 `.preview.png` 作为预览、`.txt` 作为备注。
- **PNG 元数据**：解析 `tEXt` / `iTXt`（含未压缩与压缩）里的 `prompt`（API 图）与 `workflow`（UI 图），提取正/负向提示词、seed、sampler、steps、cfg、尺寸、Checkpoint / LoRA 权重、`LoadImage` 输入图；兼容标准 `CLIPTextEncode.text` 与 `TextEncodeQwenImage2x` 的 `prompt / negative_prompt` 字段；带这些元数据的图自动挂 `output + reference` 角色。
- **工作流 JSON**：同时支持 UI 格式 `nodes[].widgets_values` 与 API 格式，输出依赖清单（模型 / LoRA / 输入图）。
- **视频**：`ffprobe` 读时长 / 帧率 / 分辨率，`ffmpeg` 抽帧做缩略图。
- **音频**：`ffprobe` 读时长 / 编码 / 采样率 / 声道，卡片显示 AUDIO 徽标与时长，详情页内置播放器。
- **血缘**：扫描结束第二轮按文件名把所有 `inputImages` 匹配到库内资产，回填 `lineage.usedAsInput`，不依赖扫描顺序。
- **缩略图**：Pillow 生成 440×268 webp，落盘缓存并返回 `/api/thumb/<sha>`，不把 base64 塞进数据库。

### 11.5 P1 验收结果

- [x] 首次启动空库引导（选择本地目录 / 先加载示例数据），`_fresh` 判断准确
- [x] 添加目录 → 真实递归扫描：7 个合成素材全部入库（2 个 LoRA、1 个 checkpoint、1 个带元数据 PNG、1 个普通 PNG + 1 个副本、1 个 mp4、1 个 workflow JSON）
- [x] 同哈希副本归并为同一资产 2 处路径（`merged: 1`）；重复扫描全部 `skipped`（增量生效）
- [x] PNG 元数据解析出正/负向提示词、seed=20261224、steps=24、cfg=3.5、模型、LoRA 权重 0.8、输入图 `竹林参考.png`；血缘自动指向对应参考图资产
- [x] 视频元数据 `1.2s / 25fps / 320×240`，首帧缩略图生成成功；缩略图与原文件接口均 200
- [x] SQLite 落盘，重启后资产、标签、提示词、回收站完整保留；FTS 检索「竹林」「ink wash」「水墨」命中
- [x] ComfyUI 经后端代理连接成功（RTX 5060 Ti · VRAM 15.9GB），无需给 ComfyUI 开 CORS
- [x] 真实 `/history` 归档：Qwen 图生图工作流的 `prompt` 文本正确解析为正/负向，输出图下载到 `data/archived/`，提示词与输出资产双向关联，重复归档不新增
- [x] 同步包导出（相对路径 + 缩略图键）与导入（本机重绑 0 缺失）通过
- [x] PyInstaller onedir 打包后真机启动验证：`frozen: true`、页面加载、扫描、缩略图、检索、ComfyUI 连接全部正常
