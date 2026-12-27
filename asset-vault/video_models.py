# -*- coding: utf-8 -*-
"""视频工具依赖模型：自动检测、一键下载安装、海外官方源 / 镜像自动适配。

下载优先级：huggingface.co 官方直链 → hf-mirror.com 镜像；GitHub Release 模型
（RealESRGAN）走官方直链。首次成功后会记住当前可用源，后续文件优先走该源，
失败时自动切回其它源。全部失败时明确报出文件名、目标目录与逐源失败原因。
"""
import re
import threading
import time
from pathlib import Path

import httpx

HF = "https://huggingface.co"
MIRROR = "https://hf-mirror.com"
GITHUB = "https://github.com"

_lock = threading.RLock()
_cache = {"time": 0, "root": "", "data": None}
_preferred = {"prefix": ""}
_DL = {"running": False, "current": "", "done": 0, "total": 0,
       "currentBytes": 0, "currentSize": 0, "source": "", "results": [], "errors": []}


def _hf(repo, path):
    """hf 路径同时生成官方直链与镜像直链。"""
    rel = "%s/resolve/main/%s" % (repo, path)
    return [HF + "/" + rel, MIRROR + "/" + rel]


def _src_label(url):
    if url.startswith(MIRROR):
        return "HF-Mirror 镜像"
    if url.startswith(GITHUB):
        return "GitHub Release"
    if url.startswith(HF):
        return "HuggingFace 官方源"
    return url.split("/")[2]


MODEL_SPECS = {
    # ---- 高清放大 ----
    "relayvsr_x2_lightx2v_int8_convrot.safetensors": {
        "label": "RelayVSR ×2 超分主模型", "folder": "diffusion_models", "sizeGB": 4.81,
        "alt": ["relayvsr_x2_int8_convrot.safetensors"],
        "sources": _hf("Comfy-Org/RelayVSR", "diffusion_models/relayvsr_x2_lightx2v_int8_convrot.safetensors"),
    },
    "relayvsr_flash_vae_x2_fp32.safetensors": {
        "label": "RelayVSR ×2 Flash VAE", "folder": "vae", "sizeGB": 0.12,
        "sources": _hf("Comfy-Org/RelayVSR", "vae/relayvsr_flash_vae_x2_fp32.safetensors"),
    },
    "RealESRGAN_x2plus.pth": {
        "label": "RealESRGAN x2plus", "folder": "upscale_models", "sizeGB": 0.06,
        "sources": [GITHUB + "/xinntao/Real-ESRGAN/releases/download/v0.2.1/RealESRGAN_x2plus.pth"]
                   + _hf("nateraw/real-esrgan", "RealESRGAN_x2plus.pth"),
    },
    "RealESRGAN_x4plus.pth": {
        "label": "RealESRGAN x4plus", "folder": "upscale_models", "sizeGB": 0.06,
        "sources": [GITHUB + "/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth"]
                   + _hf("nateraw/real-esrgan", "RealESRGAN_x4plus.pth"),
    },
    "4x-UltraSharp.pth": {
        "label": "4x-UltraSharp", "folder": "upscale_models", "sizeGB": 0.06,
        "sources": _hf("uwg/upscaler", "ESRGAN/4x-UltraSharp.pth"),
    },
    # ---- 人脸修复（人物修脸工作流.json）----
    "Minimax-h3_Singularity_ref2va_v3_pruned_int8.safetensors": {
        "label": "MiniMax-H3 Singularity V3 主模型", "folder": "diffusion_models", "sizeGB": 21.0,
        "sources": _hf("DataifyResearch/Minimax-h3_Singularity_V3", "Minimax-h3_Singularity_ref2va_v3_pruned_int8.safetensors"),
    },
    "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors": {
        "label": "Qwen3-VL 32B H3 文本编码器", "folder": "text_encoders", "sizeGB": 15.69,
        "sources": _hf("Comfy-Org/MiniMax-H3", "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"),
    },
    "minimax_h3_video_vae_fp16.safetensors": {
        "label": "MiniMax-H3 视频 VAE FP16", "folder": "vae", "sizeGB": 4.8,
        "sources": _hf("Comfy-Org/MiniMax-H3", "vae/minimax_h3_video_vae_fp16.safetensors"),
    },
    "minimax_h3_audio_vae_fp32.safetensors": {
        "label": "MiniMax-H3 音频 VAE FP32", "folder": "vae", "sizeGB": 0.5,
        "sources": _hf("Comfy-Org/MiniMax-H3", "vae/minimax_h3_audio_vae_fp32.safetensors"),
    },
    "pika_h3_flex_ref2va_v1_bf16.safetensors": {
        "label": "Pika H3 Flex LoRA", "folder": "loras", "sizeGB": 1.96,
        "sources": _hf("Comfy-Org/MiniMax-H3", "loras/pika_h3_flex_ref2va_v1_bf16.safetensors"),
    },
    "sam3.1_multiplex_fp16.safetensors": {
        "label": "SAM3.1 追踪模型", "folder": "checkpoints", "sizeGB": 1.7,
        "sources": _hf("Comfy-Org/sam3.1", "checkpoints/sam3.1_multiplex_fp16.safetensors"),
    },
    "face_yolov8m.pt": {
        "label": "人脸检测 YOLOv8m", "folder": "ultralytics/bbox", "sizeGB": 0.05,
        "sources": _hf("obitobosna/face_yolov8m.pt", "face_yolov8m.pt"),
    },
    # ---- 视频桥接（Tela桥接_双钉版.json）----
    "minimax_h3_ref2va_pruned_int8_convrot.safetensors": {
        "label": "MiniMax-H3 Ref2VA INT8 主模型", "folder": "diffusion_models", "sizeGB": 21.0,
        "sources": _hf("Comfy-Org/MiniMax-H3", "diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors"),
    },
    "minimax_h3_video_vae_int8_convrot.safetensors": {
        "label": "MiniMax-H3 视频 VAE INT8", "folder": "vae", "sizeGB": 2.4,
        "sources": _hf("Comfy-Org/MiniMax-H3", "vae/minimax_h3_video_vae_int8_convrot.safetensors"),
    },
}

# 各工具 / 引擎所需模型键；split 仅需 ffmpeg，不依赖模型
TOOL_REQUIREMENTS = {
    "split": {"*": []},
    "upscale": {
        "relay": ["relayvsr_x2_lightx2v_int8_convrot.safetensors", "relayvsr_flash_vae_x2_fp32.safetensors"],
        "esrgan": ["RealESRGAN_x2plus.pth"],
        "ultra": ["4x-UltraSharp.pth"],
        "*": ["relayvsr_x2_lightx2v_int8_convrot.safetensors", "relayvsr_flash_vae_x2_fp32.safetensors",
              "RealESRGAN_x2plus.pth", "4x-UltraSharp.pth"],
    },
    "facerefine": {
        "workflow": ["Minimax-h3_Singularity_ref2va_v3_pruned_int8.safetensors",
                     "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
                     "minimax_h3_video_vae_fp16.safetensors",
                     "minimax_h3_audio_vae_fp32.safetensors",
                     "pika_h3_flex_ref2va_v1_bf16.safetensors",
                     "sam3.1_multiplex_fp16.safetensors", "face_yolov8m.pt"],
        "fast": ["relayvsr_x2_lightx2v_int8_convrot.safetensors", "relayvsr_flash_vae_x2_fp32.safetensors"],
    },
    "bridge": {
        "*": ["minimax_h3_ref2va_pruned_int8_convrot.safetensors",
              "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
              "minimax_h3_video_vae_int8_convrot.safetensors",
              "minimax_h3_audio_vae_fp32.safetensors"],
    },
}


def required_keys(tool, mode=None, engine=None):
    groups = TOOL_REQUIREMENTS.get(tool) or {}
    sel = engine if tool == "upscale" else mode
    return list(groups.get(sel) or groups.get("*") or [])


def _ordered_sources(urls):
    """把当前实测可用的源提到最前，其余保留作自动回退。"""
    pref = _preferred.get("prefix") or ""
    if not pref:
        return list(urls)
    return sorted(urls, key=lambda u: 0 if u.startswith(pref) else 1)


def check(root, force=False):
    """扫描模型目录，返回每个依赖模型的状态与缺失清单（10 秒缓存）。"""
    root = str(root or "")
    now = time.time()
    if not force and _cache["data"] and _cache["root"] == root and now - _cache["time"] < 10:
        return _cache["data"]
    mroot = Path(root) / "models" if root else Path(".")
    # 按文件名建立索引，兼容用户把模型放在其它子目录
    found = {}
    try:
        if mroot.is_dir():
            for p in mroot.rglob("*"):
                if p.is_file():
                    found.setdefault(p.name.lower(), p)
    except Exception:
        pass
    models = {}
    missing = []
    for key, spec in MODEL_SPECS.items():
        target = mroot / spec["folder"] / key
        hit = target if target.is_file() else None
        if not hit:
            for alt in [key] + list(spec.get("alt") or []):
                hit = found.get(alt.lower())
                if hit:
                    break
        ok = bool(hit and hit.stat().st_size > 1024)
        models[key] = {
            "ok": ok, "label": spec["label"], "folder": spec["folder"],
            "sizeGB": spec.get("sizeGB"), "target": str(target),
            "path": str(hit) if ok else "",
            "sizeMB": round(hit.stat().st_size / 1048576, 1) if ok else 0,
            "sourceCount": len(spec["sources"]),
        }
        if not ok:
            missing.append(key)
    data = {"ok": True, "root": root, "models": models, "missing": missing,
            "requirements": TOOL_REQUIREMENTS,
            "preferredSource": _src_label(_preferred["prefix"] + "/") if _preferred["prefix"] else "自动适配"}
    _cache.update(time=now, root=root, data=data)
    return data


def _download_one(url, dest, dl):
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass
    timeout = httpx.Timeout(connect=8.0, read=60.0, write=30.0, pool=8.0)
    with httpx.Client(timeout=timeout, follow_redirects=True) as c:
        with c.stream("GET", url) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length") or 0)
            with _lock:
                dl["currentSize"] = total
                dl["currentBytes"] = 0
            got = 0
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        got += len(chunk)
                        with _lock:
                            dl["currentBytes"] = got
    if got < 1024:
        raise RuntimeError("下载内容过小（%d bytes）" % got)
    tmp.replace(dest)
    return got


def download_status():
    with _lock:
        return dict(_DL, results=list(_DL["results"]), errors=list(_DL["errors"]))


def download(root, keys):
    """后台下载并安装到 ComfyUI/models/<folder>/<filename>，自动适配镜像。"""
    keys = [k for k in (keys or []) if k in MODEL_SPECS]
    if not keys:
        return {"ok": False, "error": "没有可下载的模型"}
    if not root:
        return {"ok": False, "error": "尚未设置 ComfyUI 安装目录，无法定位模型保存位置"}
    with _lock:
        if _DL["running"]:
            return {"ok": False, "error": "已有模型下载在进行中"}
        _DL.update(running=True, current="", done=0, total=len(keys),
                   currentBytes=0, currentSize=0, source="", results=[], errors=[])
    mroot = Path(root) / "models"

    def runner():
        for key in keys:
            spec = MODEL_SPECS[key]
            dest = mroot / spec["folder"] / key
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                err = "无法创建模型目录：%s → %s（%s）" % (key, dest.parent, e)
                with _lock:
                    _DL["errors"].append(err)
                    _DL["results"].append({"ok": False, "file": key, "target": str(dest.parent), "error": err})
                    _DL["done"] += 1
                continue
            with _lock:
                _DL["current"] = key
                _DL["currentBytes"] = 0
                _DL["currentSize"] = 0
            urls = _ordered_sources(spec["sources"])
            errors, ok = [], False
            for url in urls:
                label = _src_label(url)
                with _lock:
                    _DL["source"] = label
                try:
                    size = _download_one(url, dest, _DL)
                    _preferred["prefix"] = url.split("/resolve/")[0]
                    with _lock:
                        _cache["time"] = 0  # 下载完成立即失效检测缓存
                        _DL["results"].append({"ok": True, "file": key, "label": spec["label"],
                                               "target": str(dest), "sizeMB": round(size / 1048576, 1), "source": label})
                    ok = True
                    break
                except Exception as e:
                    errors.append("%s：%s" % (label, str(e)[:120]))
            if not ok:
                err = "下载失败：%s → %s（已尝试 %s）；%s" % (
                    key, dest.parent, " / ".join(_src_label(u) for u in urls), " | ".join(errors))
                with _lock:
                    _DL["errors"].append(err)
                    _DL["results"].append({"ok": False, "file": key, "target": str(dest.parent), "error": err})
            with _lock:
                _DL["done"] += 1
        with _lock:
            _DL["running"] = False
            _DL["current"] = ""
            _DL["currentBytes"] = 0
            _DL["currentSize"] = 0

    threading.Thread(target=runner, daemon=True).start()
    return {"ok": True, "total": len(keys), "state": download_status()}
