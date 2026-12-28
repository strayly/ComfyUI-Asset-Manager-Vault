"""AssetVault 本地扫描与元数据解析。只读原文件，不搬动、不修改。"""
import os
import re
import io
import json
import struct
import hashlib
import subprocess
import mimetypes
from pathlib import Path
from datetime import datetime

SKIP_DIRS = {
    ".git", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "System Volume Information", "$RECYCLE.BIN", "Recovery", "thumbnails",
    ".cache", "AppData", "Windows", "Program Files", "Program Files (x86)",
}
MODEL_EXTS = {"safetensors", "ckpt", "pth", "pt", "gguf", "bin", "onnx"}
IMAGE_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp", "avif", "tif", "tiff"}
VIDEO_EXTS = {"mp4", "mov", "webm", "mkv", "avi", "m4v", "flv"}
AUDIO_EXTS = {"mp3", "wav", "flac", "m4a", "ogg", "aac", "opus", "wma", "aiff", "aif"}
MAX_SCAN_BYTES = 40 * 1024 * 1024 * 1024  # 单文件 40GB 上限，防止误扫镜像

HUE = {"model": 238, "lora": 275, "reference": 158, "workflow": 214, "output": 28}


def iso(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else __import__("time").time()).isoformat(timespec="seconds")


def uid():
    return datetime.now().strftime("%y%m%d%H%M%S") + hashlib.md5(os.urandom(8)).hexdigest()[:7]


def classify(path):
    name = os.path.basename(path)
    p = path.replace("\\", "/").lower()
    ext = (name.rsplit(".", 1)[-1] if "." in name else "").lower()
    if ext in MODEL_EXTS:
        if re.search(r"vae|ae\.", name, re.I):
            return "model", "model", "vae", ["model"]
        if re.search(r"upscal|esrgan|ultrasharp|swinir|vsr", name, re.I):
            return "model", "model", "upscale", ["model"]
        if re.search(r"controlnet|control_", name, re.I):
            return "model", "model", "controlnet", ["model"]
        if re.search(r"lora|lycoris", name, re.I) or re.search(r"[/_]loras[/_]", p):
            return "lora", "model", "lora", ["lora"]
        if re.search(r"unet|diffusion_model", name, re.I):
            return "model", "model", "diffusion", ["model"]
        if re.search(r"text_encoder|clip|t5", name, re.I):
            return "model", "model", "text_encoder", ["model"]
        return "model", "model", "checkpoint", ["model"]
    if ext == "json":
        return "workflow", "workflow", "workflow_json", ["workflow"]
    if ext in IMAGE_EXTS:
        return "reference", "image", ext, ["reference"]
    if ext in VIDEO_EXTS:
        return "reference", "video", ext, ["reference"]
    if ext in AUDIO_EXTS:
        return "reference", "audio", ext, ["reference"]
    return "reference", "other", ext or "file", ["reference"]


def file_hash(path, size):
    """<=600MB 全量 SHA256；更大文件用头尾各 4MB + 体积快速指纹，避免卡死。"""
    h = hashlib.sha256()
    try:
        if size <= 600 * 1024 * 1024:
            with open(path, "rb") as f:
                while True:
                    b = f.read(4 * 1024 * 1024)
                    if not b:
                        break
                    h.update(b)
            return h.hexdigest()
        with open(path, "rb") as f:
            h.update(str(size).encode())
            h.update(f.read(4 * 1024 * 1024))
            f.seek(-4 * 1024 * 1024, os.SEEK_END)
            h.update(f.read(4 * 1024 * 1024))
        return "fh-" + h.hexdigest()
    except OSError:
        return ""


def safetensors_header(path):
    try:
        with open(path, "rb") as f:
            raw = f.read(8)
            if len(raw) < 8:
                return None
            n = struct.unpack("<Q", raw)[0]
            if n <= 0 or n > 64 * 1024 * 1024:
                return None
            data = f.read(n)
        obj = json.loads(data.decode("utf-8", "replace"))
        meta = obj.get("__metadata__") or {}
        keys = [k for k in obj.keys() if k != "__metadata__"]
        return {"__metadata__": meta, "_tensor_count": len(keys)}
    except Exception:
        return None


def png_text_chunks(path):
    """只解析 PNG 的 tEXt / iTXt 块，遇 IDAT 数据直接 seek，毫秒级。"""
    out = {}
    try:
        with open(path, "rb") as f:
            sig = f.read(8)
            if sig != b"\x89PNG\r\n\x1a\n":
                return out
            while True:
                raw = f.read(8)
                if len(raw) < 8:
                    break
                length, ctype = struct.unpack(">I4s", raw)
                if length > 64 * 1024 * 1024:
                    break
                if ctype in (b"tEXt", b"iTXt", b"zTXt"):
                    data = f.read(length)
                    f.read(4)
                    try:
                        if ctype == b"tEXt":
                            k, v = data.split(b"\x00", 1)
                            out[k.decode("latin1")] = v.decode("utf-8", "replace")
                        elif ctype == b"iTXt":
                            i = data.find(b"\x00")
                            if i > 0 and len(data) > i + 4:
                                k = data[:i].decode("latin1")
                                rest = data[i + 1:]
                                flag = rest[0]
                                rest = rest[2:]
                                j = rest.find(b"\x00")          # language tag end
                                if j >= 0:
                                    rest = rest[j + 1:]
                                    m = rest.find(b"\x00")      # translated keyword end
                                    if m >= 0:
                                        txt = rest[m + 1:]
                                        if flag == 1:
                                            import zlib
                                            txt = zlib.decompress(txt)
                                        out[k] = txt.decode("utf-8", "replace")
                    except Exception:
                        pass
                elif ctype == b"IDAT":
                    f.seek(length + 4, os.SEEK_CUR)
                else:
                    f.seek(length + 4, os.SEEK_CUR)
                if ctype == b"IEND":
                    break
    except OSError:
        pass
    return out


def _load_json(s):
    try:
        return json.loads(s) if isinstance(s, str) else s
    except Exception:
        return None


def _num(v):
    if isinstance(v, (int, float)):
        return v
    try:
        return int(str(v))
    except Exception:
        try:
            return float(str(v))
        except Exception:
            return v


def _txt(v):
    return v.strip() if isinstance(v, str) and v.strip() else ""


def parse_api_prompt(prompt):
    """解析 ComfyUI API 执行图（history[pid].prompt 或 PNG tEXt prompt）。
    兼容 CLIPTextEncode 的 text 字段、TextEncodeQwenImage2x 的 prompt / negative_prompt 字段等。"""
    if not isinstance(prompt, dict):
        return None
    nodes = prompt
    pos, neg = "", ""
    models, loras, inputs = [], [], []
    seed, sampler, steps, cfg, size = None, None, None, None, None
    neg_ids, pos_ids = set(), set()
    for n in nodes.values():
        if not isinstance(n, dict):
            continue
        ct = n.get("class_type", "")
        inp = n.get("inputs", {}) or {}
        if "KSampler" in ct or "SamplerCustom" in ct:
            if "seed" in inp:
                seed = inp.get("seed", seed)
            if "noise_seed" in inp and seed is None:
                seed = inp.get("noise_seed")
            if "sampler_name" in inp:
                sampler = inp.get("sampler_name")
            if "steps" in inp:
                steps = inp.get("steps")
            if "cfg" in inp:
                cfg = inp.get("cfg")
            if isinstance(inp.get("negative"), list):
                neg_ids.add(str(inp["negative"][0]))
            if isinstance(inp.get("positive"), list):
                pos_ids.add(str(inp["positive"][0]))
        if "EmptyLatentImage" in ct or "LatentImage" in ct or "EmptySD3LatentImage" in ct:
            if "width" in inp and "height" in inp:
                size = f"{inp['width']}x{inp['height']}"
    for nid, n in nodes.items():
        if not isinstance(n, dict):
            continue
        ct = n.get("class_type", "")
        inp = n.get("inputs", {}) or {}
        if "TextEncode" in ct or "CLIPTextEncode" in ct or "CLIPText" in ct:
            # 节点自身带 negative 字段（如 TextEncodeQwenImage21 的 prompt + negative_prompt）时自成一对；
            # 普通 CLIPTextEncode 只有 text，需要看 KSampler.negative 指向哪个节点来判负向。
            dual = ("negative_prompt" in inp) or ("negative" in inp)
            main_txt = _txt(inp.get("text")) or _txt(inp.get("prompt")) or _txt(inp.get("positive"))
            extra_neg = _txt(inp.get("negative_prompt")) or _txt(inp.get("negative"))
            if main_txt:
                only_neg = str(nid) in neg_ids and str(nid) not in pos_ids
                if (not dual) and only_neg:
                    if main_txt not in neg:
                        neg = (neg + "\n" + main_txt).strip() if neg else main_txt
                elif main_txt not in pos:
                    pos = (pos + "\n" + main_txt).strip() if pos else main_txt
            if extra_neg and extra_neg not in neg:
                neg = (neg + "\n" + extra_neg).strip() if neg else extra_neg
        if "CheckpointLoader" in ct or "UNETLoader" in ct:
            m = inp.get("ckpt_name") or inp.get("unet_name")
            if m and m not in models:
                models.append(m)
        if "LoraLoader" in ct:
            m = inp.get("lora_name")
            if m:
                loras.append({"name": m, "weight": inp.get("strength_model")})
        if "LoadImage" in ct and inp.get("image"):
            if inp["image"] not in inputs:
                inputs.append(inp["image"])
    return {
        "prompt": pos, "negative": neg,
        "seed": _num(seed) if seed is not None else None,
        "sampler": sampler,
        "steps": _num(steps) if steps is not None else None,
        "cfg": _num(cfg) if cfg is not None else None,
        "size": size, "models": models, "loras": loras, "inputImages": inputs,
        "hasWorkflow": bool(pos or models or loras),
    }


def parse_workflow_deps(obj):
    """解析工作流 JSON（UI 格式或 API 格式）里的模型/图像依赖。"""
    if not isinstance(obj, dict):
        return [], False
    deps = []
    is_api = "nodes" not in obj and all(isinstance(v, dict) and "class_type" in v for v in obj.values())
    if is_api:
        g = parse_api_prompt(obj) or {}
        deps = list(g.get("models") or []) + [x["name"] for x in (g.get("loras") or [])] + list(g.get("inputImages") or [])
        return list(dict.fromkeys(deps)), True
    nodes = obj.get("nodes") or []
    for n in nodes:
        if not isinstance(n, dict):
            continue
        ct = str(n.get("type", ""))
        inp = n.get("inputs") or {}
        widgets = n.get("widgets_values") or []
        for k in ("ckpt_name", "unet_name", "lora_name", "vae_name", "control_net_name", "model_name"):
            if k in inp:
                deps.append(str(inp[k]))
        if "CheckpointLoader" in ct and widgets:
            deps.append(str(widgets[0]))
        if "LoraLoader" in ct and len(widgets) > 1:
            deps.append(str(widgets[0]))
        if "LoadImage" in ct:
            if "image" in inp:
                deps.append(str(inp["image"]))
            elif widgets:
                deps.append(str(widgets[0]))
    return list(dict.fromkeys(x for x in deps if x)), False


def _run(cmd, timeout=12):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def video_meta(path):
    out = _run(["ffprobe", "-v", "error", "-show_entries",
                "format=duration:stream=width,height,r_frame_rate,codec_type",
                "-of", "json", path])
    d = _load_json(out) or {}
    streams = d.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    fr = v.get("r_frame_rate", "")
    fps = None
    if "/" in fr:
        try:
            a, b = fr.split("/", 1)
            fps = round(float(a) / float(b), 2) if float(b) else None
        except Exception:
            pass
    try:
        dur = round(float(d.get("format", {}).get("duration", 0)), 2)
    except Exception:
        dur = None
    return {"duration": dur, "fps": fps, "width": v.get("width"), "height": v.get("height")}


def audio_meta(path):
    out = _run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                "format=duration:stream=codec_name,sample_rate,channels",
                "-of", "json", path])
    d = _load_json(out) or {}
    streams = d.get("streams") or []
    a = next((s for s in streams if s.get("codec_type") == "audio"), streams[0] if streams else {})
    try:
        dur = round(float(d.get("format", {}).get("duration", 0)), 2)
    except Exception:
        dur = None
    return {"duration": dur, "codec": a.get("codec_name"), "sampleRate": a.get("sample_rate"), "channels": a.get("channels")}


def make_thumb(path, modality, thumbs_dir, sha, max_w=440, max_h=268):
    """生成 webp 缩略图到 data/thumbs/xx/<sha>.webp，返回相对 URL。"""
    if modality not in ("image", "video"):
        return None
    sub = thumbs_dir / sha[:2]
    sub.mkdir(parents=True, exist_ok=True)
    dest = sub / (sha + ".webp")
    if dest.exists() and dest.stat().st_size > 0:
        return "/api/thumb/" + sha
    for old in dest.parent.glob(sha + ".*"):
        try:
            old.unlink()
        except OSError:
            pass
    try:
        if modality == "video":
            tmp = sub / (sha + ".jpg")
            _run(["ffmpeg", "-y", "-v", "error", "-ss", "0.2", "-i", path,
                  "-frames:v", "1", "-vf", f"scale='min({max_w},iw)':-2", str(tmp)], timeout=20)
            if not tmp.exists():
                return None
            src = tmp
        else:
            src = Path(path)
        from PIL import Image, ImageOps
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
            im.save(dest, "WEBP", quality=82, method=4)
        if modality == "video":
            try:
                (sub / (sha + ".jpg")).unlink(missing_ok=True)
            except BaseException:
                pass
        return "/api/thumb/" + sha
    except Exception:
        return None


def extract_meta(path, kind, sub_type, modality, sha, thumbs_dir):
    """返回需合并进资产的解析结果。"""
    res = {}
    name = os.path.basename(path)
    if kind in ("model", "lora") and sub_type != "other":
        h = safetensors_header(path)
        if h:
            md = h.get("__metadata__") or {}
            res["modelMeta"] = {
                "baseModel": md.get("ss_base_model_version") or md.get("base_model") or "未标注",
                "triggerWords": [],
                "localHeader": md if len(md) <= 30 else {"__metadata__": {k: md[k] for k in list(md)[:20]}},
                "tensorCount": h.get("_tensor_count", 0),
                "usedByCount": 0, "lastUsedAt": None,
            }
            if md.get("ss_base_model_version"):
                res["_extraTags"] = [md["ss_base_model_version"]]
        peer = os.path.splitext(path)[0] + ".preview.png"
        if os.path.exists(peer):
            sub = thumbs_dir / sha[:2]
            sub.mkdir(parents=True, exist_ok=True)
            try:
                from PIL import Image
                with Image.open(peer) as im:
                    im = im.convert("RGB")
                    im.thumbnail((440, 268), Image.Resampling.LANCZOS)
                    im.save(sub / (sha + ".webp"), "WEBP", quality=82, method=4)
                res["thumb"] = "/api/thumb/" + sha
            except Exception:
                pass
        txt = os.path.splitext(path)[0] + ".txt"
        if os.path.exists(txt) and not res.get("modelMeta"):
            try:
                res["notes"] = Path(txt).read_text(encoding="utf-8", errors="replace")[:2000]
            except OSError:
                pass
    elif modality == "image" and sub_type in ("png", "webp"):
        if sub_type == "png":
            meta = png_text_chunks(path)
        else:
            meta = {}
        pr = _load_json(meta.get("prompt"))
        wf = _load_json(meta.get("workflow"))
        gen = parse_api_prompt(pr) if pr else None
        if gen or wf:
            gen = gen or {"prompt": "", "negative": "", "models": [], "loras": [], "inputImages": []}
            gen["hasWorkflow"] = bool(wf)
            gen["workflowNodes"] = len(wf.get("nodes") or []) if isinstance(wf, dict) else 0
            gen["promptId"] = None
            res["generation"] = gen
            res["_extraTags"] = ["ComfyUI输出"]
            res["_roles"] = ["output", "reference"]
            res["_isOutput"] = True
        elif meta.get("parameters"):
            res["notes"] = meta["parameters"][:2000]
    elif modality == "video":
        res["mediaMeta"] = video_meta(path)
    elif modality == "audio":
        res["mediaMeta"] = audio_meta(path)
    elif kind == "workflow":
        try:
            obj = json.loads(Path(path).read_text(encoding="utf-8", errors="replace")[:20 * 1024 * 1024])
            deps, is_api = parse_workflow_deps(obj)
            res["workflowDeps"] = deps
            res["apiPrompt"] = obj if is_api else None
            res["_extraTags"] = ["工作流"]
        except Exception:
            pass
    res["thumb"] = res.get("thumb") or make_thumb(path, modality, thumbs_dir, sha)
    return res


def iter_files(root):
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("~$")]
        for fn in filenames:
            if fn.startswith(".") or fn.startswith("~$"):
                continue
            p = os.path.join(dirpath, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or st.st_size == 0 or st.st_size > MAX_SCAN_BYTES:
                continue
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            if ext not in MODEL_EXTS | IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | {"json"}:
                continue
            yield p, st


def default_state():
    return {
        "assets": [], "prompts": [], "roots": [], "instances": [
            {"id": "c1", "name": "ComfyUI 0.5", "baseUrl": "http://127.0.0.1:8188", "modelsRoot": "", "outputDir": ""}
        ],
        "folders": [], "trash": [], "importedPromptIds": [], "comfyAuto": False, "lastComfySync": None,
        "smart": "", "view": "grid", "sort": "updated",
        "filters": {"kind": "all", "media": "all", "role": "all", "tags": [], "root": "all", "fav": False},
        "comfyModels": {}, "ui": {},
        "genSettings": {"configured": False, "base": "", "root": ""},
        "telaSettings": {"base": "", "installDir": "E:\\soft\\Tela-H3-Studio", "modelsDir": "", "outputDir": ""},
    }


def scan_paths(paths, state, thumbs_dir, on_progress=None, force=False):
    """扫描给定文件/目录列表，合并进 state。返回统计。"""
    stats = {"added": 0, "updated": 0, "merged": 0, "skipped": 0, "relinked": 0, "errors": 0, "newAssets": []}
    assets = state.setdefault("assets", [])
    root_tags = {r.get("id"): (r.get("tags") or []) for r in state.get("roots") or []}

    def _apply_root_tags(a, rid):
        for t in root_tags.get(rid) or []:
            if t and t not in a.setdefault("tags", []):
                a["tags"].append(t)

    def _link_root(a, ap, rid):
        """把当前路径关联到最具体的索引根目录（重叠索引时归属更具体的一个）。"""
        if not rid:
            return
        locs = a.get("locations")
        if not locs:
            locs = [{"path": a.get("path", ""), "rootId": a.get("rootId", ""), "primary": True}]
            a["locations"] = locs
        nk = os.path.normcase(ap)
        for l in locs:
            if os.path.normcase(l.get("path", "")) == nk:
                if l.get("rootId") != rid:
                    l["rootId"] = rid
                if l.get("primary") or os.path.normcase(a.get("path", "")) == nk:
                    a["rootId"] = rid
                return
        locs.append({"path": ap, "rootId": rid, "primary": False})

    by_loc = {}
    by_sha = {}
    for a in assets:
        for loc in a.get("locations") or ([{"path": a.get("path", ""), "primary": True}] if a.get("path") else []):
            by_loc[os.path.normcase(os.path.abspath(loc["path"]))] = a
        if a.get("sha256"):
            by_sha[a["sha256"]] = a

    files = []
    for p in paths:
        if os.path.isfile(p):
            try:
                files.append((p, os.stat(p)))
            except OSError:
                pass
        elif os.path.isdir(p):
            files.extend(iter_files(p))
    total = len(files)
    for idx, (path, st) in enumerate(files):
        if on_progress and idx % 10 == 0:
            on_progress(idx, total, os.path.basename(path))
        ap = os.path.abspath(path)
        key = os.path.normcase(ap)
        mtime = iso(st.st_mtime)
        old = by_loc.get(key)
        rid = _guess_root(ap, state)
        if old and not force and old.get("indexedAt") and old.get("_mtime") == mtime and old.get("size") == st.st_size:
            # 已入库但被新增的重叠索引目录覆盖：仍要补标签与归属，否则新目录显示 0 项
            _apply_root_tags(old, rid or "")
            _link_root(old, ap, rid)
            stats["relinked"] += 1
            by_loc[key] = old
            stats["skipped"] += 1
            continue
        kind, modality, sub_type, roles = classify(ap)
        sha = file_hash(ap, st.st_size)
        if not sha:
            stats["errors"] += 1
            continue
        # 同哈希已有资产 → 归并为多处路径，不新建记录
        dup = by_sha.get(sha)
        if dup and dup is not old:
            dup["missing"] = False
            dup["indexedAt"] = iso()
            _link_root(dup, ap, rid or dup.get("rootId") or "")
            _apply_root_tags(dup, rid or dup.get("rootId") or "")
            stats["merged"] += 1
            if old:
                by_loc[key] = dup
            continue
        meta = extract_meta(ap, kind, sub_type, modality, sha, thumbs_dir)
        root_id = rid or (old.get("rootId") if old else "")
        now = iso()
        if old:
            a = old
            stats["updated"] += 1
        else:
            a = {
                "id": uid(), "createdAt": iso(st.st_ctime), "rating": 0, "favorite": False,
                "notes": "", "color": None, "versions": [], "tags": [],
                "lineage": {"derivedFrom": None, "usedAsInput": [], "usedIn": []},
                "roles": [], "rolesEdited": False,
            }
            assets.insert(0, a)
            stats["added"] += 1
            stats["newAssets"].append(a["id"])
        a.update({
            "name": os.path.basename(ap), "kind": kind, "subType": sub_type,
            "modality": modality, "path": ap, "rootId": root_id,
            "size": st.st_size,
            "mime": mimetypes.guess_type(ap)[0] or "",
            "modifiedAt": iso(st.st_mtime), "indexedAt": now, "_mtime": mtime,
            "sha256": sha, "missing": False,
        })
        _link_root(a, ap, root_id)
        for l in a.get("locations") or []:
            l["primary"] = os.path.normcase(l.get("path", "")) == key
        if not a.get("rolesEdited"):
            a["roles"] = meta.get("_roles") or roles
        for k in ("modelMeta", "generation", "workflowDeps", "apiPrompt", "mediaMeta", "thumb"):
            if k in meta and meta[k] is not None:
                a[k] = meta[k]
        if meta.get("notes") and not a.get("notes"):
            a["notes"] = meta["notes"]
        for t in (meta.get("_extraTags") or []):
            if t not in a.setdefault("tags", []):
                a["tags"].append(t)
        _apply_root_tags(a, root_id)
        by_loc[key] = a
        by_sha[sha] = a
        # 自动补全血缘：输入参考图名匹配
        gen = a.get("generation") or {}
        if gen.get("inputImages"):
            ins = []
            for im in gen["inputImages"]:
                base = os.path.basename(str(im))
                for cand in assets:
                    if cand is not a and cand.get("name") == base:
                        if cand["id"] not in ins:
                            ins.append(cand["id"])
                        break
            if ins:
                a["lineage"]["usedAsInput"] = ins
    # 第二轮：按文件名匹配输入参考图回填血缘，不依赖扫描顺序
    by_name = {}
    for a in assets:
        by_name.setdefault(a.get("name"), a)
    for a in assets:
        gen = a.get("generation") or {}
        ins_names = gen.get("inputImages") or []
        if not ins_names:
            continue
        lin = a.setdefault("lineage", {"derivedFrom": None, "usedAsInput": [], "usedIn": []})
        ins = lin.setdefault("usedAsInput", [])
        for im in ins_names:
            cand = by_name.get(os.path.basename(str(im)))
            if cand and cand is not a and cand["id"] not in ins:
                ins.append(cand["id"])
    if on_progress:
        on_progress(total, total, "完成")
    return stats


def _guess_root(path, state):
    np = os.path.normcase(os.path.abspath(path))
    best, best_len = None, -1
    for r in state.get("roots") or []:
        cands = [r.get("path", "")] + list(r.get("paths") or [])
        for c in cands:
            rp = os.path.normcase(os.path.abspath(c or ""))
            if rp and np.startswith(rp) and len(rp) > best_len:
                best, best_len = r["id"], len(rp)
    return best or (state.get("roots") or [{}])[0].get("id", "")


def detect_comfy_dirs(path):
    """识别 ComfyUI 安装目录，按配置或默认返回素材(input/output)、模型、工作流目录。"""
    p = Path(path)
    if not p.is_dir():
        return {"isComfy": False, "groups": []}
    is_comfy = (p / "folder_paths.py").is_file() or ((p / "main.py").is_file() and (p / "models").is_dir())
    if not is_comfy:
        return {"isComfy": False, "groups": []}

    seen = set()
    model_paths, input_paths, output_paths = [], [], []

    def _add(lst, d):
        try:
            r = str(Path(d).resolve())
        except OSError:
            return
        if r not in seen and Path(r).is_dir():
            seen.add(r)
            lst.append(r)

    _add(model_paths, p / "models")
    for cfg in (p / "extra_model_paths.yaml", p.parent / "extra_model_paths.yaml",
                p / "user" / "extra_model_paths.yaml", p / "comfy_config" / "extra_model_paths.yaml"):
        if not cfg.is_file():
            continue
        try:
            try:
                import yaml
                data = yaml.safe_load(cfg.read_text(encoding="utf-8", errors="replace")) or {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                continue
            for _name, sec in data.items():
                if not isinstance(sec, dict):
                    continue
                base = Path(sec.get("base_path") or ".")
                if not base.is_absolute():
                    base = p / base
                for k, v in sec.items():
                    if k in ("base_path", "is_default", "custom_nodes", "datasets", "configs"):
                        continue
                    if not isinstance(v, str):
                        continue
                    lk = k.lower()
                    if lk in ("input", "input_directory", "output", "output_directory"):
                        target = input_paths if "input" in lk else output_paths
                        for line in v.splitlines():
                            line = line.strip()
                            if line and not line.startswith("#"):
                                _add(target, base / line)
                        continue
                    for line in v.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#"):
                            _add(model_paths, base / line)
        except Exception:
            pass

    # 启动脚本里的 --input-directory / --output-directory 覆盖（优先级最高）
    for bat in sorted(set(list(p.parent.glob("*.bat")) + list(p.glob("*.bat")))):
        try:
            txt = bat.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for flag, lst in (("--input-directory", input_paths), ("--output-directory", output_paths)):
            m = re.search(re.escape(flag) + r"\s+[\"']?([^\"'\r\n]+)", txt, re.I)
            if m:
                d = Path(m.group(1).strip().strip('"'))
                if not d.is_absolute():
                    d = p.parent / d
                _add(lst, d)

    # 默认目录兜底：ComfyUI 的 input / output
    _add(input_paths, p / "input")
    _add(output_paths, p / "output")

    groups = []
    media_paths = input_paths + output_paths
    if media_paths:
        groups.append({"key": "media", "label": "素材（图片/视频/音频）", "paths": media_paths, "default": True})
    if model_paths:
        groups.append({"key": "models", "label": "模型目录", "paths": model_paths, "default": True})
    wf = []
    for c in (p / "user" / "default" / "workflows", p / "user" / "workflows"):
        _add(wf, c)
    if wf:
        groups.append({"key": "workflows", "label": "用户工作流", "paths": wf, "default": True})
    return {"isComfy": True, "root": str(p.resolve()), "groups": groups,
            "inputDir": input_paths[0] if input_paths else None,
            "outputDir": output_paths[0] if output_paths else None,
            "modelsRoot": model_paths[0] if model_paths else None}
