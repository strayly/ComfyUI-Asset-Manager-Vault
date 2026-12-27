"""本地 ComfyUI 生图（默认 Qwen Image 2.1）+ 模型依赖检测与海外源一键下载。

参考本机 H3 Desktop 的 model_profiles.build_image_graph：
- Qwen Image 2.1 用 UNETLoader + CLIPLoader(qwen3vl_8b_int8_convrot, qwen_image)
  + VAELoader(qwen_image_2.1_vae_bf16) + TextEncodeQwenImage21
- 参考图走 TextEncodeQwenImage21 的平铺键 images.image_N（不是 VAEEncode 重绘）
- 官方推荐 steps=25 / cfg=1.0 / euler / simple / denoise=1.0
模型下载全部走海外源 huggingface.co 官方直链；失败时明确报出文件名与目标目录。
"""
import os
import re
import time
import json
import threading
from pathlib import Path

import httpx

import comfy
import scanner

HF = "https://huggingface.co"
QWEN_REPO = "Comfy-Org/Qwen-Image-2.1"

DEFAULT_MODEL = "qwen_image_2.1_int8_convrot.safetensors"
DEFAULT_CLIP = "qwen3vl_8b_int8_convrot.safetensors"
DEFAULT_VAE = "qwen_image_2.1_vae_bf16.safetensors"

# 官方 Comfy-Org 仓库的三个公开权重，全部走海外 HF 直链
MODEL_FILES = {
    "qwen_image_2.1_int8_convrot.safetensors": {
        "folder": "diffusion_models", "sizeGB": 6.8, "label": "Qwen Image 2.1 · INT8 ConvRot",
        "url": f"{HF}/{QWEN_REPO}/resolve/main/diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
    },
    "qwen_image_2.1_bf16.safetensors": {
        "folder": "diffusion_models", "sizeGB": 14.2, "label": "Qwen Image 2.1 · BF16",
        "url": f"{HF}/{QWEN_REPO}/resolve/main/diffusion_models/qwen_image_2.1_bf16.safetensors",
    },
    "qwen3vl_8b_int8_convrot.safetensors": {
        "folder": "text_encoders", "sizeGB": 8.8, "label": "Qwen3-VL 8B · INT8 ConvRot 编码器",
        "url": f"{HF}/{QWEN_REPO}/resolve/main/text_encoders/qwen3vl_8b_int8_convrot.safetensors",
    },
    "qwen3vl_8b_bf16.safetensors": {
        "folder": "text_encoders", "sizeGB": 16.0, "label": "Qwen3-VL 8B · BF16 编码器",
        "url": f"{HF}/{QWEN_REPO}/resolve/main/text_encoders/qwen3vl_8b_bf16.safetensors",
    },
    "qwen_image_2.1_vae_bf16.safetensors": {
        "folder": "vae", "sizeGB": 0.63, "label": "Qwen Image 2.1 · VAE BF16",
        "url": f"{HF}/{QWEN_REPO}/resolve/main/vae/qwen_image_2.1_vae_bf16.safetensors",
    },
}

MODEL_PRESETS = [
    {"id": "qwen21_int8", "label": "Qwen Image 2.1 · INT8 ConvRot（默认，6.8G）",
     "file": DEFAULT_MODEL, "clip": DEFAULT_CLIP, "vae": DEFAULT_VAE,
     "steps": 25, "cfg": 1.0, "note": "中文语义与文字渲染最强，12G+ 显存推荐；官方配置 CFG 1.0 / 25 步"},
    {"id": "qwen21_bf16", "label": "Qwen Image 2.1 · BF16（高显存，14.2G）",
     "file": "qwen_image_2.1_bf16.safetensors", "clip": DEFAULT_CLIP, "vae": DEFAULT_VAE,
     "steps": 25, "cfg": 1.0, "note": "无损精度，24G+ 显存推荐"},
]

SIZE_PRESETS = [
    {"label": "1024 × 1024 · 方形", "w": 1024, "h": 1024},
    {"label": "1328 × 1328 · 方形高清", "w": 1328, "h": 1328},
    {"label": "1536 × 1024 · 横图 3:2", "w": 1536, "h": 1024},
    {"label": "1024 × 1536 · 竖图 2:3", "w": 1024, "h": 1536},
    {"label": "1664 × 928 · 宽屏 16:9", "w": 1664, "h": 928},
    {"label": "928 × 1664 · 竖屏 9:16", "w": 928, "h": 1664},
    {"label": "2048 × 2048 · 原生 2K", "w": 2048, "h": 2048},
]

DEFAULT_NEGATIVE = (
    "低质量, 模糊, 畸形, 坏手, 多余手指, 多余肢体, 变形, 扭曲, 水印, 文字错误, "
    "low quality, blurry, bad anatomy, bad hands, extra fingers, watermark"
)

# 后台任务状态
_DL_STATE = {"running": False, "current": "", "done": 0, "total": 0, "results": [], "errors": []}
_GEN_STATE = {"running": False, "phase": "idle", "promptId": None, "error": "", "assetIds": [], "elapsed": 0,
              "stopRequested": False, "label": ""}
_lock = threading.RLock()


def busy_status(state):
    """探测 ComfyUI 是否正在生成（含外部页面/其他程序提交的任务），供前端锁定开始按钮。"""
    cfg = _cfg_from_state(state)
    q = comfy.queue_state(cfg["base"]) if cfg["base"] else {
        "ok": False, "running": False, "runningCount": 0, "pendingCount": 0, "error": "尚未设置 ComfyUI"}
    with _lock:
        local = dict(_GEN_STATE, assetIds=list(_GEN_STATE["assetIds"]))
    local_running = bool(local.get("running"))
    q_running = bool(q.get("running"))
    busy = local_running or q_running
    return {
        "busy": busy, "running": busy,
        "source": "comfy" if q_running else ("local" if local_running else ""),
        "phase": local.get("phase") if local_running else ("running" if q_running else local.get("phase")),
        "promptId": (q.get("promptIds") or [None])[0] if q_running else local.get("promptId"),
        "queueRunning": max(int(q.get("runningCount") or 0), 1 if local_running else 0),
        "queuePending": int(q.get("pendingCount") or 0),
        "elapsed": local.get("elapsed") if local_running else 0,
        "label": local.get("label") or "",
        "localRunning": local_running,
        "comfyOk": bool(q.get("ok")),
        "error": q.get("error") or "",
    }


def stop_generation(state):
    """停止当前生成：中断 ComfyUI 执行，并清掉本程序提交的待执行任务。"""
    cfg = _cfg_from_state(state)
    if not cfg["base"]:
        return {"ok": False, "error": "尚未设置 ComfyUI"}
    with _lock:
        pid = _GEN_STATE.get("promptId")
        was_local = bool(_GEN_STATE.get("running"))
        _GEN_STATE["stopRequested"] = True
        if was_local:
            _GEN_STATE["phase"] = "stopping"
    r = comfy.interrupt(cfg["base"])
    if was_local and pid:
        comfy.proxy_json(cfg["base"], "/queue", method="POST", body={"delete": [pid]}, timeout=5.0)
    if was_local:
        with _lock:
            _GEN_STATE.update(running=False, phase="stopped", elapsed=0)
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error") or "停止失败"}
    return {"ok": True, "stoppedLocal": was_local, "busy": busy_status(state)}


def _cfg_from_state(state):
    gs = (state or {}).get("genSettings") or {}
    inst = next(iter((state or {}).get("instances") or []), {}) or {}
    base = str(gs.get("base") or inst.get("baseUrl") or "").strip().rstrip("/")
    root = str(gs.get("root") or "").strip().rstrip("\\/")
    if not root:
        for key in ("modelsRoot", "outputDir", "inputDir"):
            v = inst.get(key)
            if not v:
                continue
            p = Path(v)
            cand = p.parent if key == "modelsRoot" else p.parent.parent
            if (cand / "folder_paths.py").is_file() or (cand / "main.py").is_file():
                root = str(cand)
                break
    return {"base": base, "root": root, "configured": bool(gs.get("configured") or (base and root))}


def check_status(state):
    cfg = _cfg_from_state(state)
    ping = comfy.ping(cfg["base"]) if cfg["base"] else {"ok": False, "error": "尚未设置 ComfyUI 地址"}
    return {
        "configured": cfg["configured"],
        "base": cfg["base"],
        "root": cfg["root"],
        "ping": ping,
        "presets": MODEL_PRESETS,
        "sizes": SIZE_PRESETS,
        "defaultModel": DEFAULT_MODEL,
        "defaultNegative": DEFAULT_NEGATIVE,
    }


def _models_dir(root, folder):
    return Path(root) / "models" / folder if root else None


def _file_installed(root, folder, name, api_names=None):
    d = _models_dir(root, folder)
    if d and (d / name).is_file():
        return True
    if api_names is not None:
        return name in api_names
    return False


def _api_model_names(base, comfy_type):
    r = comfy.proxy_json(base, "/models/" + comfy_type, timeout=8.0)
    if not r.get("ok"):
        return []
    d = r.get("data")
    return d if isinstance(d, list) else []


def model_status(state, model=None, clip=None, vae=None):
    """检测默认 Qwen Image 2.1 三件套是否齐备，并列出本机可用的扩散模型。"""
    cfg = _cfg_from_state(state)
    model = model or DEFAULT_MODEL
    preset = next((p for p in MODEL_PRESETS if p["file"] == model), MODEL_PRESETS[0])
    clip = clip or preset["clip"]
    vae = vae or preset["vae"]

    # 有 ComfyUI 安装目录时，直接以磁盘文件为准（快，且不受 ComfyUI 缓存影响）；
    # 没有目录时才回退到 /models API 查询。
    api_unet = _api_model_names(cfg["base"], "diffusion_models") if (cfg["base"] and not cfg["root"]) else []
    api_clip = _api_model_names(cfg["base"], "text_encoders") if (cfg["base"] and not cfg["root"]) else []
    api_vae = _api_model_names(cfg["base"], "vae") if (cfg["base"] and not cfg["root"]) else []

    def dep(key, folder, name, api_names, label):
        meta = MODEL_FILES.get(name) or {}
        target_dir = _models_dir(cfg["root"], folder)
        installed = _file_installed(cfg["root"], folder, name, api_names if not cfg["root"] else None)
        return {
            "key": key, "folder": folder, "file": name, "label": label,
            "installed": installed,
            "targetDir": str(target_dir) if target_dir else "",
            "target": str(target_dir / name) if target_dir else "",
            "url": meta.get("url") or "",
            "sizeGB": meta.get("sizeGB"),
            "needRestart": False,
        }

    deps = [
        dep("unet", "diffusion_models", model, api_unet, "扩散主模型"),
        dep("clip", "text_encoders", clip, api_clip, "文本编码器"),
        dep("vae", "vae", vae, api_vae, "VAE"),
    ]
    # 本机可用的 Qwen 扩散模型（磁盘优先，API 兜底）
    local = []
    d = _models_dir(cfg["root"], "diffusion_models")
    if d and d.is_dir():
        local = sorted(p.name for p in d.iterdir() if p.is_file() and p.suffix.lower() in (".safetensors", ".gguf") and "qwen" in p.name.lower())
    if not local:
        local = sorted(x for x in api_unet if "qwen" in str(x).lower())
    # 本机可用 LoRA（磁盘优先，API 兜底）
    loras = []
    ld = _models_dir(cfg["root"], "loras")
    if ld and ld.is_dir():
        loras = [{"name": p.name, "sizeMB": round(p.stat().st_size / 1048576, 1)}
                 for p in sorted(ld.iterdir(), key=lambda x: x.name.lower())
                 if p.is_file() and p.suffix.lower() in (".safetensors", ".gguf")]
    else:
        api_loras = _api_model_names(cfg["base"], "loras") if cfg["base"] else []
        loras = [{"name": str(x), "sizeMB": None} for x in api_loras]
    missing = [x for x in deps if not x["installed"]]
    return {
        "ok": True, "configured": cfg["configured"], "base": cfg["base"], "root": cfg["root"],
        "model": model, "clip": clip, "vae": vae,
        "ready": not missing, "deps": deps, "missing": missing,
        "localQwenModels": local, "localLoras": loras,
        "needRestart": any(x["needRestart"] for x in deps),
    }


def build_graph(prompt, negative, model, clip, vae, w, h, seed, steps, cfg, ref_images=None, prefix="AssetVault/gen", loras=None):
    """构造 Qwen Image 2.1 ComfyUI API 图。ref_images 为已上传到 ComfyUI input 的文件名列表。"""
    g = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": model, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": clip, "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "6": {"class_type": "EmptyLatentImage", "inputs": {"width": int(w), "height": int(h), "batch_size": 1}},
        "8": {"class_type": "KSampler", "inputs": {
            "model": ["1", 0], "seed": int(seed), "steps": int(steps), "cfg": float(cfg),
            "sampler_name": "euler", "scheduler": "simple",
            "positive": ["4", 0], "negative": ["4", 1], "latent_image": ["6", 0], "denoise": 1.0,
        }},
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": prefix}},
    }
    enc = {
        "clip": ["2", 0], "prompt": prompt or "", "negative_prompt": negative or "",
        "resolution": 0 if ref_images else int(w), "vae": ["3", 0],
    }
    for idx, fn in enumerate((ref_images or [])[:16], 1):
        nid = str(20 + idx)
        g[nid] = {"class_type": "LoadImage", "inputs": {"image": fn}}
        # ComfyUI Autogrow 输入必须平铺成 images.image_N，嵌套 dict 会被静默忽略
        enc[f"images.image_{idx}"] = [nid, 0]
    g["4"] = {"class_type": "TextEncodeQwenImage21", "inputs": enc}
    # LoRA 串联在主模型输出之后（Qwen Image 2.1 使用 LoraLoaderModelOnly，仅作用 diffusion model）
    model_ref = ["1", 0]
    for i, l in enumerate(loras or []):
        name = str((l or {}).get("name") or "").strip()
        if not name:
            continue
        nid = str(30 + i)
        strength = max(-2.0, min(2.0, float((l or {}).get("strength", 0.8) or 0)))
        g[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": model_ref, "lora_name": name, "strength_model": strength,
        }}
        model_ref = [nid, 0]
    g["8"]["inputs"]["model"] = model_ref
    return g


def upload_ref(state, filename, content):
    """把参考图上传到 ComfyUI input 目录，返回 ComfyUI 可见的文件名。"""
    cfg = _cfg_from_state(state)
    if not cfg["base"]:
        return {"ok": False, "error": "尚未设置 ComfyUI"}
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename or "ref.png")[:120]
    try:
        with httpx.Client(timeout=60.0) as c:
            r = c.post(comfy._base(cfg["base"]) + "/upload/image",
                       files={"image": (safe, content, "image/png")},
                       data={"type": "input", "overwrite": "false"})
            r.raise_for_status()
            name = r.json().get("name") or safe
            return {"ok": True, "name": name}
    except Exception as e:
        return {"ok": False, "error": "上传参考图失败：%s" % comfy._hint(e)}


def _download_one(url, folder, filename, root):
    """从海外 HF 直链下载单个模型到 ComfyUI/models/<folder>/<filename>。"""
    if folder not in {"diffusion_models", "checkpoints", "text_encoders", "vae", "loras", "clip", "unet"}:
        raise ValueError("目标目录不合法: " + folder)
    if not root:
        raise ValueError("尚未设置 ComfyUI 安装目录，无法定位模型存放位置")
    safe = re.sub(r"[^\w.\-]", "_", filename or "") or "model.safetensors"
    dest_dir = Path(root) / "models" / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / safe
    tmp = target.with_suffix(target.suffix + ".part")
    if target.is_file() and target.stat().st_size > 1024:
        return str(target), round(target.stat().st_size / 1048576, 1)
    with httpx.Client(timeout=60.0, follow_redirects=True) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
    tmp.replace(target)
    return str(target), round(target.stat().st_size / 1048576, 1)


def download_models(state, keys):
    """后台启动模型下载，返回当前进度快照。"""
    cfg = _cfg_from_state(state)
    if not cfg["root"]:
        return {"ok": False, "error": "尚未设置 ComfyUI 安装目录，无法一键下载模型"}
    items = []
    for k in keys:
        if isinstance(k, dict):
            name = k.get("file") or ""
            folder = k.get("folder") or ""
        else:
            name = str(k)
            folder = ""
        meta = MODEL_FILES.get(name)
        if not meta:
            return {"ok": False, "error": "未知模型文件：%s" % name}
        items.append({"file": name, "folder": folder or meta["folder"], "url": meta["url"], "sizeGB": meta.get("sizeGB"),
                      "targetDir": str(Path(cfg["root"]) / "models" / (folder or meta["folder"]))})
    if not items:
        return {"ok": False, "error": "没有需要下载的模型"}
    with _lock:
        if _DL_STATE["running"]:
            return {"ok": False, "error": "已有模型下载在进行中"}
        _DL_STATE.update(running=True, current=items[0]["file"], done=0, total=len(items), results=[], errors=[])
    root = cfg["root"]

    def runner():
        for it in items:
            with _lock:
                _DL_STATE["current"] = it["file"]
            try:
                target, mb = _download_one(it["url"], it["folder"], it["file"], root)
                with _lock:
                    _DL_STATE["results"].append({"ok": True, "file": it["file"], "target": target, "sizeMB": mb})
            except Exception as e:
                err = "下载失败：%s → %s，原因：%s" % (it["file"], it["targetDir"], comfy._hint(e))
                with _lock:
                    _DL_STATE["errors"].append(err)
                    _DL_STATE["results"].append({"ok": False, "file": it["file"], "targetDir": it["targetDir"], "error": err})
            with _lock:
                _DL_STATE["done"] += 1
        with _lock:
            _DL_STATE["running"] = False
            _DL_STATE["current"] = ""

    threading.Thread(target=runner, daemon=True).start()
    return {"ok": True, "total": len(items), "state": download_status()}


def download_status():
    with _lock:
        return dict(_DL_STATE, results=list(_DL_STATE["results"]), errors=list(_DL_STATE["errors"]))


def generate(state, body, archive_dir, thumbs_dir, state_saver):
    """提交生图任务并后台等待、归档。"""
    cfg = _cfg_from_state(state)
    if not cfg["configured"] or not cfg["base"]:
        return {"ok": False, "needSetup": True, "error": "尚未设置 ComfyUI，请先点击「设置 ComfyUI」"}
    ping = comfy.ping(cfg["base"])
    if not ping.get("ok"):
        return {"ok": False, "error": ping.get("error") or "未连上 ComfyUI"}
    q = comfy.queue_state(cfg["base"])
    if q.get("running"):
        return {"ok": False, "busy": True, "error": "ComfyUI 正在生成，请等待完成或点击「停止生成」"}
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "error": "请填写描述提示词"}
    preset = next((p for p in MODEL_PRESETS if p["id"] == body.get("preset")), MODEL_PRESETS[0])
    model = str(body.get("model") or preset["file"])
    ms = model_status(state, model=model, clip=body.get("clip"), vae=body.get("vae"))
    if not ms["ready"]:
        return {"ok": False, "needModels": True, "error": "缺少必需模型：" + "、".join(x["file"] for x in ms["missing"]),
                "models": ms}
    try:
        w = int(body.get("width") or 1024)
        h = int(body.get("height") or 1024)
    except Exception:
        return {"ok": False, "error": "图片尺寸不合法"}
    w = max(256, min(4096, w - w % 16))
    h = max(256, min(4096, h - h % 16))
    seed = int(body.get("seed") or 0) or int(time.time() * 1000) % 2147483647
    steps = max(1, min(60, int(body.get("steps") or preset["steps"])))
    cfg_scale = max(0.1, min(20.0, float(body.get("cfg") or preset["cfg"])))
    refs = [str(x) for x in (body.get("refImages") or []) if str(x).strip()][:16]
    known_loras = {x["name"] for x in ms.get("localLoras") or []}
    loras = []
    for item in (body.get("loras") or [])[:8]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if known_loras and name not in known_loras:
            return {"ok": False, "error": "未找到 LoRA：" + name}
        try:
            strength = max(-2.0, min(2.0, float(item.get("strength", 0.8))))
        except Exception:
            return {"ok": False, "error": "LoRA 强度不合法：" + name}
        loras.append({"name": name, "strength": strength})
    prefix = "AssetVault/" + scanner.iso()[:10].replace("-", "")
    graph = build_graph(prompt, str(body.get("negative") or DEFAULT_NEGATIVE),
                        model, ms["clip"], ms["vae"], w, h, seed, steps, cfg_scale,
                        ref_images=refs, prefix=prefix, loras=loras)
    sub = comfy.submit(cfg["base"], graph)
    if not sub.get("ok"):
        return sub
    pid = sub.get("prompt_id")
    with _lock:
        _GEN_STATE.update(running=True, phase="queued", promptId=pid, error="", assetIds=[], elapsed=0,
                          stopRequested=False, label=str(prompt)[:60])

    def watcher():
        t0 = time.time()
        try:
            with httpx.Client(timeout=15.0) as c:
                while time.time() - t0 < 1800:
                    with _lock:
                        if _GEN_STATE.get("stopRequested"):
                            _GEN_STATE.update(running=False, phase="stopped", elapsed=int(time.time() - t0))
                            return
                        _GEN_STATE["elapsed"] = int(time.time() - t0)
                    r = c.get(comfy._base(cfg["base"]) + "/history/" + str(pid))
                    r.raise_for_status()
                    hist = r.json() or {}
                    item = hist.get(pid)
                    if item and (item.get("outputs") or item.get("status", {}).get("status_str") == "error"):
                        status_str = (item.get("status") or {}).get("status_str")
                        if status_str == "error":
                            raise RuntimeError("ComfyUI 执行失败：" + json.dumps(item.get("status") or {}, ensure_ascii=False)[:300])
                        with _lock:
                            _GEN_STATE["phase"] = "archiving"
                        st = state_saver(lambda s: comfy.archive(cfg["base"], s, archive_dir, thumbs_dir, hist={pid: item}))
                        new_ids = [a["id"] for a in st.get("assets", []) if (a.get("generation") or {}).get("promptId") == pid]
                        with _lock:
                            _GEN_STATE.update(running=False, phase="done", assetIds=new_ids, elapsed=int(time.time() - t0))
                        return
                    with _lock:
                        if _GEN_STATE.get("stopRequested"):
                            _GEN_STATE.update(running=False, phase="stopped", elapsed=int(time.time() - t0))
                            return
                        _GEN_STATE["phase"] = "running"
                    time.sleep(1.5)
            raise TimeoutError("等待 ComfyUI 完成超时（30 分钟）")
        except Exception as e:
            with _lock:
                if _GEN_STATE.get("stopRequested"):
                    _GEN_STATE.update(running=False, phase="stopped")
                else:
                    _GEN_STATE.update(running=False, phase="error", error=comfy._hint(e))

    threading.Thread(target=watcher, daemon=True).start()
    return {"ok": True, "promptId": pid, "number": sub.get("number")}


def generate_status():
    with _lock:
        return dict(_GEN_STATE, assetIds=list(_GEN_STATE["assetIds"]))
