# -*- coding: utf-8 -*-
"""AssetVault 视频工具：视频切分 / 高清放大 / 人脸修复 / 视频桥接。

复用本机 ComfyUI(8188)、H3 Desktop 优化接口(8787)与 ffmpeg，输出统一归档到
AssetVault 的 archived 目录并自动建索引、关联提示词。
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx

import scanner
import video_models

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
COMFY_BASE = "http://127.0.0.1:8188"
H3_BASE = "http://127.0.0.1:8787"
DEFAULT_COMFY_ROOT = Path("E:/soft/ComfyUI_windows_portable/ComfyUI")
WF_FACE = "人物修脸工作流.json"
WF_BRIDGE = "Tela桥接_双钉版.json"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_lock = threading.RLock()
_JOB = {"running": False, "tool": "", "phase": "idle", "progress": 0, "title": "",
        "error": "", "assetIds": [], "startedAt": 0, "elapsed": 0, "detail": ""}
_proc = None
_oi_cache = {"time": 0, "data": {}}
_skip_types = {"MarkdownNote", "Note", "Reroute", "PrimitiveNode"}


def ffmpeg():
    return shutil.which("ffmpeg") or ""


def ffprobe():
    return shutil.which("ffprobe") or ""


def comfy_root(state=None):
    """从 ComfyUI 实例配置推断 ComfyUI 根目录，兜底默认便携版路径。"""
    try:
        for ins in (state or {}).get("instances") or []:
            p = str(ins.get("comfyuiPath") or ins.get("comfyPath") or ins.get("path") or "").strip()
            if p and Path(p).is_dir() and (Path(p) / "input").is_dir():
                return Path(p)
    except Exception:
        pass
    return DEFAULT_COMFY_ROOT


def object_info(force=False):
    now = time.time()
    if not force and _oi_cache["data"] and now - _oi_cache["time"] < 60:
        return _oi_cache["data"]
    r = httpx.get(COMFY_BASE + "/object_info", timeout=25.0)
    r.raise_for_status()
    _oi_cache.update(data=r.json(), time=now)
    return _oi_cache["data"]


def probe_video(path):
    exe = ffprobe()
    if not exe:
        return {}
    try:
        r = subprocess.run([exe, "-v", "error", "-show_entries",
                            "format=duration,size:stream=width,height,r_frame_rate,codec_type",
                            "-of", "json", str(path)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        return json.loads(r.stdout or "{}")
    except Exception:
        return {}


def video_duration(path):
    d = probe_video(path)
    try:
        return float((d.get("format") or {}).get("duration") or 0)
    except Exception:
        return 0.0


def status(state=None):
    """供前端轮询：引擎 capability + 当前任务状态。"""
    ffmpeg_ok = bool(ffmpeg())
    comfy_ok = False
    try:
        httpx.get(COMFY_BASE + "/system_stats", timeout=2.0).raise_for_status()
        comfy_ok = True
    except Exception:
        pass
    h3_ok, h3_engines = False, []
    try:
        r = httpx.get(H3_BASE + "/api/video/opt/engines", timeout=2.5)
        if r.status_code == 200:
            h3_ok = True
            h3_engines = (r.json() or {}).get("engines") or []
    except Exception:
        pass
    root = comfy_root(state)
    up_models = []
    ud = root / "models" / "upscale_models"
    if ud.is_dir():
        up_models = sorted(f.name for f in ud.iterdir() if f.is_file() and f.suffix.lower() in (".pth", ".pt", ".safetensors"))
    with _lock:
        job = dict(_JOB)
    if job["running"]:
        job["elapsed"] = int(time.time() - job["startedAt"])
    return {
        "ok": True, "tool": job, "ffmpeg": ffmpeg_ok, "comfy": comfy_ok,
        "h3Desktop": h3_ok, "h3Engines": [e.get("id") for e in h3_engines],
        "upscaleModels": up_models,
        "comfyRoot": str(root),
        "modelCheck": video_models.check(root),
        "workflows": {
            "face": (root / "user" / "default" / "workflows" / WF_FACE).is_file(),
            "bridge": (root / "user" / "default" / "workflows" / WF_BRIDGE).is_file(),
        },
    }


def stop():
    """停止当前任务：终止 ffmpeg 子进程并通知 ComfyUI 中断。"""
    global _proc
    with _lock:
        p = _proc
        was = _JOB["running"]
    if p and p.poll() is None:
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
    try:
        httpx.post(COMFY_BASE + "/interrupt", timeout=3.0)
    except Exception:
        pass
    with _lock:
        _proc = None
        if was:
            _JOB.update(running=False, phase="stopped")
    return {"ok": True, "status": status()}


def _begin(tool, title):
    global _proc
    with _lock:
        _proc = None
        _JOB.update(running=True, tool=tool, phase="running", progress=0, title=title,
                    error="", assetIds=[], startedAt=time.time(), elapsed=0, detail="")


def _set(**kw):
    with _lock:
        _JOB.update(kw)


def _finish(phase="done", error="", asset_ids=None):
    with _lock:
        _JOB.update(running=False, phase=phase, error=str(error)[:400],
                    assetIds=asset_ids or [], progress=100 if phase == "done" else _JOB["progress"],
                    elapsed=int(time.time() - _JOB["startedAt"]) if _JOB["startedAt"] else 0)


def _copy_to_comfy_input(src, root=None):
    """把本地素材复制到 ComfyUI input 目录，使用 ASCII 文件名避免中文路径问题。"""
    root = root or comfy_root()
    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError(str(src))
    inp = root / "input"
    inp.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", src.stem).strip("_")[:28] or "asset"
    name = "av_%s_%s%s" % (stem, scanner.uid()[:10], src.suffix.lower() or ".mp4")
    dst = inp / name
    shutil.copy2(str(src), str(dst))
    return name


def _comfy_post(graph, client_id="assetvault_tools"):
    r = httpx.post(COMFY_BASE + "/prompt", json={"prompt": graph, "client_id": client_id}, timeout=30.0)
    j = r.json()
    if r.status_code >= 400 or not j.get("prompt_id"):
        err = j.get("error") or {}
        node_errors = j.get("node_errors") or {}
        msg = err.get("message") if isinstance(err, dict) else str(err)
        if not msg and node_errors:
            msg = "节点错误：" + json.dumps(node_errors, ensure_ascii=False)[:300]
        raise RuntimeError(msg or "ComfyUI 提交失败")
    if j.get("node_errors"):
        raise RuntimeError("ComfyUI 节点校验失败：" + json.dumps(j["node_errors"], ensure_ascii=False)[:300])
    return j["prompt_id"]


def _comfy_wait(prompt_id, timeout=3600, phases=(0, 92)):
    """轮询 ComfyUI /history，返回 history entry；中断或失败抛异常。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if _JOB.get("stopRequested"):
            raise InterruptedError("已停止")
        try:
            r = httpx.get(COMFY_BASE + "/history/" + prompt_id, timeout=10.0)
            entry = (r.json() or {}).get(prompt_id)
            if entry:
                st = entry.get("status") or {}
                msgs = st.get("messages") or []
                if st.get("status_str") == "error" or any(
                        isinstance(m, list) and m and m[0] == "execution_error" for m in msgs):
                    detail = ""
                    for m in msgs:
                        if isinstance(m, list) and m and m[0] == "execution_error" and len(m) > 1:
                            detail = str((m[1] or {}).get("exception_message") or m[1])[:300]
                            break
                    raise RuntimeError("ComfyUI 执行失败：" + (detail or "未知错误"))
                _set(progress=phases[1], detail="ComfyUI 渲染中")
                return entry
        except (httpx.HTTPError, ValueError):
            pass
        pct = phases[0] + (phases[1] - phases[0]) * min(1.0, (time.time() - t0) / max(60.0, timeout * 0.6))
        _set(progress=int(pct), elapsed=int(time.time() - _JOB["startedAt"]))
        time.sleep(2.0)
    raise TimeoutError("ComfyUI 执行超时")


def _find_video_output(entry, prefer=None):
    """从 history entry 找到输出视频：优先 TelaConcat 路径字符串，其次 videos 数组。"""
    if not entry:
        return None
    outputs = entry.get("outputs") or {}
    paths = []
    for node in outputs.values():
        for key in ("text", "string"):
            for it in node.get(key) or []:
                s = str(it.get("text") if isinstance(it, dict) else it or "").strip()
                if s.lower().endswith((".mp4", ".webm", ".mov", ".mkv")):
                    paths.append(s)
    for p in paths:
        if Path(p).is_file():
            return p
    cands = []
    for nid, node in outputs.items():
        for key in ("videos", "gifs"):
            for it in node.get(key) or []:
                if isinstance(it, dict) and it.get("filename"):
                    fn = it["filename"]
                    if not fn.lower().endswith((".mp4", ".webm", ".mov", ".mkv")):
                        continue
                    base = DEFAULT_COMFY_ROOT
                    typ = it.get("type", "output")
                    p = (base / ("input" if typ == "input" else "output") /
                         (it.get("subfolder") or "") / fn)
                    score = 0
                    if prefer and prefer.lower() in fn.lower():
                        score += 100
                    if "FaceRefinedWF" in fn:
                        score += 50
                    if "_audio" in fn:
                        score += 5
                    cands.append((score, str(p.resolve())))
    cands.sort(reverse=True)
    return cands[0][1] if cands else (paths[0] if paths else None)


def _archive_output(src, state, archive_dir, thumbs_dir, meta, tool, label, out_ref=None):
    """零复制优先登记工具产出的视频，必要时才归档并建索引/关联提示词。"""
    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError("输出文件不存在：" + str(src))

    def _in_roots(p):
        lp = os.path.normcase(os.path.abspath(str(p)))
        for r in state.get("roots") or []:
            for base in (r.get("paths") or [r.get("path")]):
                if not base:
                    continue
                bp = os.path.normcase(os.path.abspath(str(base))).rstrip("\\/") + os.sep
                if lp.startswith(bp):
                    return True
        return False

    dest = src
    if not _in_roots(src):
        sha = scanner.file_hash(str(src), src.stat().st_size)
        existing = next((a for a in state.get("assets") or []
                         if sha and a.get("sha256") == sha and os.path.isfile(a.get("path") or "")), None)
        if existing:
            dest = Path(existing["path"])
            locs = existing.setdefault("locations", [])
            if not any(os.path.normcase(l.get("path") or "") == os.path.normcase(str(src)) for l in locs):
                locs.append({"path": str(src), "rootId": existing.get("rootId", ""), "primary": False})
        else:
            out_dir = Path(archive_dir) / datetime.now().strftime("%Y%m%d")
            out_dir.mkdir(parents=True, exist_ok=True)
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", src.stem).strip("_")[:28] or "video"
            dest = out_dir / ("vt_%s_%s_%s%s" % (tool, stem, scanner.uid()[:6], src.suffix.lower() or ".mp4"))
            if src.resolve() != dest.resolve():
                shutil.copy2(str(src), str(dest))
    scanner.scan_paths([str(dest)], state, Path(thumbs_dir))
    aid = ""
    for a in state.get("assets", []):
        if os.path.normcase(a.get("path", "")) == os.path.normcase(str(dest)):
            a["generation"] = {**{k: v for k, v in meta.items() if k != "prompt"},
                               "engine": "video_tools:" + tool, "tool": label,
                               "prompt": meta.get("prompt", "")}
            if label not in a.setdefault("tags", []):
                a["tags"].append(label)
            aid = a["id"]
            break
    if meta.get("prompt"):
        state.setdefault("prompts", []).insert(0, {
            "id": scanner.uid(), "title": "%s · %s" % (label, str(meta["prompt"])[:32].replace("\n", " ")),
            "positive": str(meta["prompt"]), "negative": "", "tags": ["#视频工具"],
            "favorite": False, "linked": [dest.name], "autoFromComfy": True,
            "params": {"tool": label, "size": meta.get("size", "")},
            "createdAt": scanner.iso(), "updatedAt": scanner.iso(),
        })
    if out_ref is not None:
        out_ref.update(dest=str(dest), aid=aid)
    return str(dest)


# ---------- 1. 视频切分 ----------

def _run_split(body, state, archive_dir, thumbs_dir, state_saver):
    src = str(body.get("path") or "")
    if not src or not Path(src).is_file():
        raise FileNotFoundError("源视频不存在：" + src)
    exe = ffmpeg()
    if not exe:
        raise RuntimeError("未找到 ffmpeg")
    mode = str(body.get("mode") or "duration")
    reencode = bool(body.get("reencode", True))
    dur = video_duration(src)
    if not dur or dur <= 0:
        raise RuntimeError("无法读取源视频时长，请确认文件是有效视频")
    out_dir = Path(archive_dir) / datetime.now().strftime("%Y%m%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(src).stem).strip("_")[:24] or "video"
    pat = out_dir / ("split_%s_%%03d.mp4" % stem)
    enc = ["-c:v", "libx264", "-crf", str(body.get("crf") or 18), "-preset", "veryfast", "-c:a", "aac"] if reencode else ["-c", "copy"]
    cmd = [exe, "-y", "-i", src]
    if mode == "count":
        n = max(2, min(100, int(body.get("count") or 2)))
        step = dur / n
        segs = []
        for i in range(n):
            dest = out_dir / ("split_%s_%03d.mp4" % (stem, i + 1))
            segs.append([exe, "-y", "-ss", "%.3f" % (i * step), "-i", src, "-t", "%.3f" % step,
                         *enc, "-avoid_negative_ts", "make_zero", str(dest)])
    elif mode == "times":
        ts = [float(x) for x in re.split(r"[,，\s]+", str(body.get("times") or "").strip()) if x]
        ts = sorted(set([0.0] + [t for t in ts if 0 < t < dur] + [dur]))
        if len(ts) < 3:
            raise RuntimeError("请填写至少一个位于时长内的切分时间点（秒）")
        segs = []
        for i in range(len(ts) - 1):
            dest = out_dir / ("split_%s_%03d.mp4" % (stem, i + 1))
            segs.append([exe, "-y", "-ss", "%.3f" % ts[i], "-i", src, "-t", "%.3f" % (ts[i + 1] - ts[i]),
                         *enc, "-avoid_negative_ts", "make_zero", str(dest)])
    elif mode == "frames":
        n = max(1, int(body.get("frames") or 120))
        cmd += ["-f", "segment", "-segment_frames", str(n), "-reset_timestamps", "1", *enc, str(pat)]
        segs = [cmd]
    else:
        n = max(0.5, float(body.get("seconds") or 5))
        total = int(dur // n) + (1 if dur % n > 0.05 else 0)
        segs = []
        for i in range(max(1, total)):
            dest = out_dir / ("split_%s_%03d.mp4" % (stem, i + 1))
            segs.append([exe, "-y", "-ss", "%.3f" % (i * n), "-i", src,
                         "-t", "%.3f" % min(n, dur - i * n), *enc,
                         "-avoid_negative_ts", "make_zero", str(dest)])
    if not body.get("keepAudio", True) and reencode:
        for c in segs:
            c[c.index("-c:a"):c.index("-c:a") + 2] = ["-an"]

    existed = {p.name for p in out_dir.glob("split_%s_*.mp4" % stem)}
    for i, c in enumerate(segs):
        if _JOB.get("stopRequested"):
            raise InterruptedError("已停止")
        with _lock:
            _proc = subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                     creationflags=CREATE_NO_WINDOW)
        _, err = _proc.communicate()
        rc = _proc.returncode
        with _lock:
            _proc = None
        if rc != 0:
            raise RuntimeError("ffmpeg 切分失败：" + err.decode("utf-8", "replace")[-300:])
        _set(progress=int(5 + 85 * (i + 1) / len(segs)), detail="已切出 %d/%d 段" % (i + 1, len(segs)))
    created = sorted([p for p in out_dir.glob("split_%s_*.mp4" % stem) if p.name not in existed],
                     key=lambda p: p.stat().st_mtime)
    if not created:
        raise RuntimeError("未生成任何切片")
    meta = {"prompt": "视频切分 · %s / %s" % (mode, body.get("seconds") or body.get("count") or body.get("times") or body.get("frames") or ""),
            "source": src, "mode": mode, "segmentCount": len(created)}
    ids = []
    for p in created:
        ref = {}
        state_saver(lambda s, f=p, m=dict(meta), r=ref: _archive_output(
            f, s, archive_dir, thumbs_dir, m, "split", "视频切分", r))
        if ref.get("aid") and ref["aid"] not in ids:
            ids.append(ref["aid"])
    return ids


# ---------- 2. 高清放大 ----------

def _comfy_upscale_graph(src_path, model, fps, prefix):
    if model not in ("RealESRGAN_x2plus.pth", "4x-UltraSharp.pth", "RealESRGAN_x4plus.pth"):
        model = "RealESRGAN_x2plus.pth"
    return {
        "1": {"class_type": "VHS_LoadVideoPath", "inputs": {
            "video": str(src_path), "force_rate": 0, "custom_width": 0, "custom_height": 0,
            "frame_load_cap": 0, "skip_first_frames": 0, "select_every_nth": 1, "format": "None"}},
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": model}},
        "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
        "4": {"class_type": "VHS_VideoCombine", "inputs": {
            "images": ["3", 0], "frame_rate": fps, "loop_count": 0,
            "filename_prefix": prefix, "format": "video/h264-mp4",
            "pingpong": False, "save_output": True, "audio": ["1", 2], "crf": 14}},
    }


def _run_upscale(body, state, archive_dir, thumbs_dir, state_saver):
    src = str(body.get("path") or "")
    if not src or not Path(src).is_file():
        raise FileNotFoundError("源视频不存在：" + src)
    engine = str(body.get("engine") or "relay")
    mode = str(body.get("mode") or "upscale")
    quality = str(body.get("quality") or "ULTRA")
    model = str(body.get("model") or "RealESRGAN_x2plus.pth")
    d = probe_video(src)
    try:
        fps = float(((d.get("streams") or [{}])[0].get("r_frame_rate") or "24/1").split("/")[0]) / \
              float(((d.get("streams") or [{}])[0].get("r_frame_rate") or "24/1").split("/")[1])
    except Exception:
        fps = 24.0
    out = None
    # 优先复用本机 H3 Desktop 的 RelayVSR / RTX VSR 引擎
    if httpx.get(H3_BASE + "/api/video/opt/engines", timeout=3.0).status_code == 200:
        _set(detail="调用本机视频优化引擎")
        r = httpx.post(H3_BASE + "/api/video/opt", json={
            "path": src, "engine": engine, "mode": mode, "quality": quality,
            "scale": float(body.get("scale") or 2.0)}, timeout=600.0)
        j = r.json()
        if r.status_code == 200 and j.get("ok") and j.get("path") and Path(j["path"]).is_file():
            out = j["path"]
        elif engine == "relay":
            raise RuntimeError((j or {}).get("detail") or "视频优化失败")
    if not out:
        _set(detail="ComfyUI 超分渲染中")
        pid = _comfy_post(_comfy_upscale_graph(src, model, fps, "AssetVault/VideoUpscaled"), "assetvault_upscale")
        entry = _comfy_wait(pid, timeout=3600, phases=(10, 90))
        out = _find_video_output(entry, "VideoUpscaled")
    meta = {"prompt": "高清放大 · %s / %s" % (engine, mode), "source": src,
            "engine": engine, "mode": mode, "quality": quality, "model": model}
    ref = {}
    state_saver(lambda s: _archive_output(out, s, archive_dir, thumbs_dir, meta, "upscale", "高清放大", ref))
    return [ref["aid"]] if ref.get("aid") else []


# ---------- UI 工作流 → API prompt ----------

def ui_to_api(ui, oi):
    """Convert ComfyUI UI workflow JSON to API prompt graph."""
    nodes = {str(n["id"]): n for n in ui.get("nodes") or []}
    links = {l[0]: l for l in ui.get("links") or []}
    graph = {}
    for nid, node in nodes.items():
        ct = node.get("type")
        if not ct or ct in _skip_types:
            continue
        if ct == "SetNode":
            ct = "DehypnoticSetNode"
        elif ct == "GetNode":
            ct = "DehypnoticGetNode"
        specs = oi.get(ct, {}).get("input", {})
        all_specs = {**specs.get("required", {}), **specs.get("optional", {})}
        wv = node.get("widgets_values", [])
        flat = {}
        for inp in node.get("inputs") or []:
            lid = inp.get("link")
            if lid is not None and lid in links:
                l = links[lid]
                flat[inp["name"]] = [str(l[1]), l[2]]
        widgets = {}
        if isinstance(wv, dict):
            widgets = dict(wv)
        elif isinstance(wv, list):
            worder = [i["name"] for i in (node.get("inputs") or []) if i.get("widget") is not None]
            wi = 0
            for name in worder:
                if wi >= len(wv):
                    break
                widgets[name] = wv[wi]
                wi += 1
                spec = all_specs.get(name)
                if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[1], dict):
                    if spec[1].get("control_after_generate") and wi < len(wv):
                        wi += 1
        merged = dict(widgets)
        merged.update(flat)
        inputs = {}
        for k, v in merged.items():
            if "." in k:
                top, sub = k.split(".", 1)
                if top in all_specs:
                    inputs.setdefault(top, {})
                    if isinstance(inputs[top], dict):
                        inputs[top][sub] = v
                else:
                    inputs[k] = v
            else:
                inputs[k] = v
        for name, spec in all_specs.items():
            if name in inputs:
                continue
            if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[1], dict) and "default" in spec[1]:
                inputs[name] = spec[1]["default"]
        graph[nid] = {"class_type": ct, "inputs": inputs}
    return graph, ui, links


def _shortcut_setget(graph, ui, links):
    """短接旧 SetNode/GetNode 无线链并删除它们。"""
    set_map, get_map = {}, {}
    for n in ui.get("nodes") or []:
        if n.get("type") == "SetNode":
            lid = (n.get("inputs") or [{}])[0].get("link")
            wv = n.get("widgets_values") or []
            if lid in links and wv:
                set_map[str(wv[0])] = [str(links[lid][1]), links[lid][2]]
        elif n.get("type") == "GetNode":
            wv = n.get("widgets_values") or []
            if wv:
                get_map[str(n["id"])] = str(wv[0])

    def redirect(v):
        if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and v[0] in get_map:
            return set_map.get(get_map[v[0]], v)
        if isinstance(v, dict):
            return {k: redirect(x) for k, x in v.items()}
        if isinstance(v, list):
            return [redirect(x) for x in v]
        return v

    out = {}
    for nid, node in graph.items():
        if node["class_type"] in ("DehypnoticSetNode", "DehypnoticGetNode"):
            continue
        out[nid] = {"class_type": node["class_type"],
                    "inputs": {k: redirect(v) for k, v in node["inputs"].items()}}
    return out


def _fix_dynamic_combos(graph, oi):
    """补齐 COMFY_DYNAMICCOMBO_V3 展开字段（扁平 key.sub 形式）。"""
    for nid, node in graph.items():
        specs = oi.get(node["class_type"], {}).get("input", {})
        all_specs = {**specs.get("required", {}), **specs.get("optional", {})}
        for k, v in list(node["inputs"].items()):
            spec = all_specs.get(k)
            if not (isinstance(spec, list) and len(spec) == 2 and
                    isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list)):
                continue
            opts = spec[1]["options"]
            chosen = next((o for o in opts if isinstance(o, dict) and o.get("key") == v), None)
            if not chosen:
                continue
            req = ((chosen.get("inputs") or {}).get("required") or {})
            for sub, s in req.items():
                field = k + "." + sub
                if field in node["inputs"]:
                    continue
                if isinstance(s, list) and len(s) == 2 and isinstance(s[1], dict) and "default" in s[1]:
                    node["inputs"][field] = s[1]["default"]
        # 删除 object_info 不认识的 UI 残留字段（保留 dynamic combo 展开字段）
        valid = set(all_specs)
        dynamic = set()
        for k, spec in all_specs.items():
            if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[1], dict) and isinstance(spec[1].get("options"), list):
                for o in spec[1]["options"]:
                    if isinstance(o, dict):
                        for sub in ((o.get("inputs") or {}).get("required") or {}):
                            dynamic.add(k + "." + sub)
        node["inputs"] = {k: v for k, v in node["inputs"].items() if k in valid or k in dynamic}
    return graph


def validate_graph(graph, oi):
    problems = []
    for nid, node in graph.items():
        specs = oi.get(node["class_type"], {}).get("input", {})
        for name in specs.get("required", {}):
            if name not in node["inputs"]:
                problems.append("%s.%s 缺 %s" % (nid, node["class_type"], name))
    return problems


# ---------- 3. 人脸修复 ----------

def _run_facerefine(body, state, archive_dir, thumbs_dir, state_saver):
    src = str(body.get("path") or "")
    if not src or not Path(src).is_file():
        raise FileNotFoundError("源视频不存在：" + src)
    ref = str(body.get("refImage") or "")
    if not ref or not Path(ref).is_file():
        raise FileNotFoundError("请选择清晰参考图（完整工作流建议 6 格多角度拼图）")
    mode = str(body.get("mode") or "workflow")
    root = comfy_root(state)
    wf = root / "user" / "default" / "workflows" / WF_FACE
    prompt = str(body.get("prompt") or "")
    src_name = _copy_to_comfy_input(src, root)
    ref_name = _copy_to_comfy_input(ref, root)

    if mode == "fast":
        _set(detail="调用 H3 快速精修")
        h3_ok = False
        try:
            if httpx.get(H3_BASE + "/api/facerefine/h3/compat", timeout=4.0).status_code == 200:
                h3_ok = True
        except Exception:
            pass
        if not h3_ok:
            raise RuntimeError("本机 H3 精修服务未就绪（8787）")
        r = httpx.post(H3_BASE + "/api/facerefine/h3", json={
            "path": src, "ref_image": ref_name, "client_id": "assetvault_facerefine"}, timeout=30.0)
        j = r.json()
        if r.status_code >= 400 or not j.get("prompt_id"):
            raise RuntimeError(str(j.get("detail") or j)[:300])
        entry = _comfy_wait(j["prompt_id"], timeout=3600, phases=(10, 90))
        out = _find_video_output(entry, "FaceRefinedH3")
        meta = {"prompt": prompt or "H3 快速人脸修复", "source": src, "refImage": ref, "mode": "fast"}
        ref = {}
        state_saver(lambda s: _archive_output(out, s, archive_dir, thumbs_dir, meta, "facerefine", "人脸修复", ref))
        return [ref["aid"]] if ref.get("aid") else []

    if not wf.is_file():
        raise FileNotFoundError("未找到修脸工作流：" + str(wf))
    _set(detail="转换修脸工作流")
    oi = object_info(force=True)
    ui = json.loads(wf.read_text(encoding="utf-8"))
    graph, ui, links = ui_to_api(ui, oi)
    graph = _shortcut_setget(graph, ui, links)
    graph = _fix_dynamic_combos(graph, oi)
    problems = validate_graph(graph, oi)
    if problems:
        raise RuntimeError("修脸工作流校验失败：" + "; ".join(problems[:5]))
    # 注入素材与输出
    if "291" in graph:
        graph["291"]["inputs"]["image"] = ref_name
    if "261" in graph:
        graph["261"]["inputs"]["video"] = src_name
    if "300" in graph:
        graph["300"]["inputs"]["filename_prefix"] = "AssetVault/FaceRefinedWF"
    if prompt and "164" in graph:
        graph["164"]["inputs"]["prompt"] = prompt
    if body.get("dryRun"):
        return []
    _set(detail="SAM3 追踪 + H3 逐帧修脸（约 10–15 分钟）")
    pid = _comfy_post(graph, "assetvault_facerefine")
    entry = _comfy_wait(pid, timeout=7200, phases=(3, 92))
    out = _find_video_output(entry, "FaceRefinedWF")
    meta = {"prompt": prompt or "人物修脸工作流 · 参考图锁脸", "source": src,
            "refImage": ref, "mode": "workflow", "workflow": WF_FACE}
    ref = {}
    state_saver(lambda s: _archive_output(out, s, archive_dir, thumbs_dir, meta, "facerefine", "人脸修复", ref))
    return [ref["aid"]] if ref.get("aid") else []


# ---------- 4. 视频桥接（Tela桥接_双钉版） ----------

def build_bridge_graph(body, oi, video_a, video_b=""):
    """按 Tela桥接_双钉版.json 的连线构造 API graph（长视频挖洞 / 前后两段衔接）。"""
    wf_path = comfy_root() / "user" / "default" / "workflows" / WF_BRIDGE
    ui = json.loads(wf_path.read_text(encoding="utf-8")) if wf_path.is_file() else {}
    ui_nodes = {str(n["id"]): n for n in ui.get("nodes") or []}

    def wv(nid, idx, default=None):
        n = ui_nodes.get(nid) or {}
        v = n.get("widgets_values") or []
        return v[idx] if idx < len(v) and v[idx] is not None else default

    mode = str(body.get("mode") or "long")
    prompt = str(body.get("prompt") or wv("12", 0) or "")
    # 1 模型（沿用用户工作流调好的版本）
    models = {
        "checkpoint": wv("1", 0, "minimax_h3_ref2va_pruned_int8_convrot.safetensors"),
        "text_encoder": wv("1", 1, "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"),
        "video_vae": wv("1", 2, "minimax_h3_video_vae_int8_convrot.safetensors"),
        "audio_vae": wv("1", 3, "minimax_h3_audio_vae_fp32.safetensors"),
    }
    # COMBO 值若不在当前选项中则取首项，避免因环境模型变化整图被拒
    for k, v in list(models.items()):
        spec = oi.get("MieTelaH3Models", {}).get("input", {}).get("required", {}).get(k)
        opts = spec[1].get("options") if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[1], dict) else None
        if opts and v not in opts:
            models[k] = opts[0]
    g = {"1": {"class_type": "MieTelaH3Models", "inputs": models}}
    g["2"] = {"class_type": "LoadVideo", "inputs": {"file": video_a}}
    common_sampler = {
        "start_from": body.get("startFrom") or "empty latent",
        "seed": int(body.get("seed") or wv("23", 1, 20261218)),
        "steps": int(body.get("steps") or wv("23", 3, 6)),
        "sampler": body.get("sampler") or wv("23", 4, "pika_6"),
        "scheduler": body.get("scheduler") or wv("23", 5, "default"),
        "denoise": float(body.get("denoise") or wv("23", 6, 1.0)),
        "video_shift": float(wv("23", 7, 12)),
        "audio_shift": float(wv("23", 8, 3)),
    }
    persona = str(body.get("personaPack") or wv("22", 0) or "")
    audio_map = {"沿用原片音频": "keep_source_audio", "模型生成音频（对口型）": "model_audio",
                 "静音": "silent", "keep_source_audio": "keep_source_audio",
                 "model_audio": "model_audio", "silent": "silent"}
    ab_audio = audio_map.get(str(body.get("abAudio") or wv("24", 4, "keep_source_audio")), "keep_source_audio")
    mid_audio = audio_map.get(str(body.get("middleAudio") or wv("24", 5, "模型生成音频（对口型）")), "model_audio")
    if mode == "two_clip":
        if video_b:
            g["30"] = {"class_type": "LoadVideo", "inputs": {"file": video_b}}
        g["4"] = {"class_type": "TelaBridgeTwoClip", "inputs": {
            "front_video": ["2", 0],
            "regen_seconds": float(body.get("regenSeconds") or wv("20", 0, 4.5)),
            "guide_frames": int(body.get("guideFrames") or wv("20", 1, 12)),
            "output_fps": int(body.get("outputFps") or wv("20", 2, 0)),
            "front_trim_seconds": float(body.get("frontTrimSeconds") if body.get("frontTrimSeconds") is not None else 0),
            "back_skip_seconds": float(body.get("backSkipSeconds") if body.get("backSkipSeconds") is not None else wv("20", 4, 0)),
        }}
        if video_b:
            g["4"]["inputs"]["back_video"] = ["30", 0]
        pins = "4"
        split = "5"
        refs = "6"
        samp = "7"
        concat = "8"
    else:
        g["4"] = {"class_type": "TelaBridgeLongSegment", "inputs": {
            "video": ["2", 0],
            "start_seconds": float(body.get("startSeconds") if body.get("startSeconds") is not None else wv("13", 0, 6)),
            "end_seconds": float(body.get("endSeconds") if body.get("endSeconds") is not None else wv("13", 1, 10)),
            "regen_seconds": float(body.get("regenSeconds") if body.get("regenSeconds") is not None else wv("13", 2, 0)),
            "guide_frames": int(body.get("guideFrames") or wv("13", 3, 5)),
            "output_fps": int(body.get("outputFps") or wv("13", 4, 0)),
            "output_subfolder": str(body.get("outputSubfolder") or wv("13", 5, "_split")),
            "dry_run": bool(body.get("dryRun")),
        }}
        pins = "4"
        split = "5"
        refs = "6"
        samp = "7"
        concat = "8"
    g[split] = {"class_type": "EmptyMiniMaxH3LatentAV", "inputs": {
        "width": [pins, 0], "height": [pins, 1], "length": [pins, 2]}}
    ref_inputs = {
        "frame_pins": [pins, 5 if mode == "long" else 4],
        "lock_first_frame": [pins, 7 if mode == "long" else 6],
        "lock_last_frame": [pins, 8 if mode == "long" else 7],
    }
    if persona:
        ref_inputs["persona_pack"] = persona
    g[refs] = {"class_type": "MieTelaRef2VAReferences", "inputs": ref_inputs}
    g[samp] = {"class_type": "MieTelaRef2VASamplerV2", "inputs": {
        "model": ["1", 0], "prompt": prompt, "samples": [split, 0],
        "references": [refs, 0], **common_sampler}}
    g[concat] = {"class_type": "TelaConcat", "inputs": {
        "images": [samp, 2], "bridge_pack": [pins, 6 if mode == "long" else 5],
        "audio": [samp, 1], "output_subfolder": "telabridge",
        "filename": "", "save_middle": bool(body.get("saveMiddle", False)),
        "make_demo": False, "ab_audio": ab_audio, "middle_audio": mid_audio}}
    # TelaConcat 的 middle_audio 中文选项若不在当前 combo 里取首项
    spec = oi.get("TelaConcat", {}).get("input", {}).get("required", {}).get("middle_audio")
    opts = spec[1] if isinstance(spec, list) and len(spec) == 2 and isinstance(spec[1], list) else None
    if opts and g[concat]["inputs"]["middle_audio"] not in opts:
        g[concat]["inputs"]["middle_audio"] = opts[0]
    return g


def _run_bridge(body, state, archive_dir, thumbs_dir, state_saver):
    va = str(body.get("videoA") or body.get("path") or "")
    if not va or not Path(va).is_file():
        raise FileNotFoundError("请选择前段/长视频")
    vb = str(body.get("videoB") or "")
    if body.get("mode") == "two_clip" and vb and not Path(vb).is_file():
        raise FileNotFoundError("后段视频不存在：" + vb)
    root = comfy_root(state)
    wf = root / "user" / "default" / "workflows" / WF_BRIDGE
    if not wf.is_file():
        raise FileNotFoundError("未找到视频桥接工作流：" + str(wf))
    _set(detail="上传素材并构造桥接工作流")
    oi = object_info(force=True)
    a_name = _copy_to_comfy_input(va, root)
    b_name = _copy_to_comfy_input(vb, root) if vb else ""
    graph = build_bridge_graph(body, oi, a_name, b_name)
    problems = validate_graph(graph, oi)
    if problems:
        raise RuntimeError("桥接工作流校验失败：" + "; ".join(problems[:5]))
    if body.get("dryRun"):
        return []
    _set(detail="Tela 桥接重绘中（约 3–10 分钟）")
    pid = _comfy_post(graph, "assetvault_bridge")
    entry = _comfy_wait(pid, timeout=7200, phases=(3, 92))
    out = _find_video_output(entry, "telabridge")
    if not out:
        raise RuntimeError("桥接完成但未找到输出视频，请检查 ComfyUI output/telabridge")
    meta = {"prompt": str(graph["7"]["inputs"].get("prompt") or "")[:2000], "source": va,
            "videoB": vb, "mode": body.get("mode") or "long", "workflow": WF_BRIDGE}
    ref = {}
    state_saver(lambda s: _archive_output(out, s, archive_dir, thumbs_dir, meta, "bridge", "视频桥接", ref))
    return [ref["aid"]] if ref.get("aid") else []


# ---------- 统一入口 ----------

def launch(tool, body, state, archive_dir, thumbs_dir, state_saver):
    """启动后台任务；same-time 只允许一个视频工具任务。"""
    with _lock:
        if _JOB["running"]:
            return {"ok": False, "error": "已有视频工具任务在执行，请等待完成或先停止"}
    handlers = {"split": _run_split, "upscale": _run_upscale,
                "facerefine": _run_facerefine, "bridge": _run_bridge}
    fn = handlers.get(tool)
    if not fn:
        return {"ok": False, "error": "未知工具：" + str(tool)}
    labels = {"split": "视频切分", "upscale": "高清放大",
              "facerefine": "人脸修复", "bridge": "视频桥接"}
    mc = video_models.check(comfy_root(state), force=True)
    miss = [k for k in video_models.required_keys(tool, body.get("mode"), body.get("engine"))
            if not mc["models"].get(k, {}).get("ok")]
    if miss:
        return {"ok": False, "needModels": True, "missing": miss,
                "error": "缺少 %d 个模型文件，请点「一键下载并安装」：%s" % (len(miss), "、".join(miss))}
    _begin(tool, labels[tool])
    with _lock:
        _JOB["stopRequested"] = False

    def worker():
        try:
            ids = fn(body, state, archive_dir, thumbs_dir, state_saver)
            _finish("done", asset_ids=ids)
        except InterruptedError:
            _finish("stopped", "已停止")
        except Exception as e:
            _finish("error", str(e))

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "tool": tool, "status": status(state)}
