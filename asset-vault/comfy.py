"""ComfyUI HTTP 代理与 /history 自动归档。后端转发，彻底绕开浏览器 CORS。"""
import os
import re
import json
import time
import hashlib
import mimetypes
from pathlib import Path
from datetime import datetime

import httpx

from scanner import classify, make_thumb, parse_api_prompt, iso, uid, _guess_root


def _base(base):
    return (base or "http://127.0.0.1:8188").rstrip("/")


def _hint(exc):
    s = str(exc)
    if "connect" in s.lower() or "refused" in s.lower() or "timeout" in s.lower() or "ConnectError" in s:
        return "未连上 ComfyUI：确认已启动且地址正确（默认 http://127.0.0.1:8188）"
    return s[:200]


def ping(base):
    try:
        with httpx.Client(timeout=5.0) as c:
            r = c.get(_base(base) + "/system_stats")
            r.raise_for_status()
            j = r.json()
            dev = (j.get("devices") or [{}])[0]
            return {"ok": True, "stats": j,
                    "summary": "%s · VRAM %.1fGB" % (dev.get("name", "ComfyUI"), (dev.get("vram_total") or 0) / 1073741824.0)}
    except Exception as e:
        return {"ok": False, "error": _hint(e)}


def models(base):
    try:
        with httpx.Client(timeout=8.0) as c:
            r = c.get(_base(base) + "/models")
            r.raise_for_status()
            return {"ok": True, "types": r.json()}
    except Exception as e:
        return {"ok": False, "error": _hint(e)}


def proxy_json(base, path, method="GET", body=None, timeout=15.0):
    url = _base(base) + (path if path.startswith("/") else "/" + path)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as c:
            if method.upper() == "POST":
                r = c.post(url, json=body)
            else:
                r = c.request(method.upper(), url)
            ctype = r.headers.get("content-type", "")
            if r.status_code >= 400:
                return {"ok": False, "status": r.status_code, "error": "HTTP %d" % r.status_code}
            if "json" in ctype:
                return {"ok": True, "status": r.status_code, "data": r.json()}
            return {"ok": True, "status": r.status_code, "data": r.text[:2000]}
    except Exception as e:
        return {"ok": False, "status": 0, "error": _hint(e)}


def view_bytes(base, filename, subfolder="", type_="output"):
    url = _base(base) + "/view"
    with httpx.Client(timeout=45.0) as c:
        r = c.get(url, params={"filename": filename, "subfolder": subfolder or "", "type": type_ or "output"})
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "")


def queue_state(base):
    """探测 ComfyUI 当前运行/排队任务（不区分由谁提交）。"""
    try:
        with httpx.Client(timeout=4.0) as c:
            r = c.get(_base(base) + "/queue")
            r.raise_for_status()
            j = r.json() or {}
            running = j.get("queue_running") or []
            pending = j.get("queue_pending") or []

            def _pid(item):
                try:
                    return str(item[1]) if len(item) > 1 else ""
                except Exception:
                    return ""

            return {
                "ok": True,
                "running": len(running) > 0,
                "runningCount": len(running),
                "pendingCount": len(pending),
                "promptIds": [_pid(x) for x in running if _pid(x)],
            }
    except Exception as e:
        return {"ok": False, "running": False, "runningCount": 0, "pendingCount": 0, "error": _hint(e)}


def interrupt(base):
    """中断 ComfyUI 当前正在执行的任务（等价 ComfyUI 的 Cancel）。"""
    try:
        with httpx.Client(timeout=8.0) as c:
            r = c.post(_base(base) + "/interrupt")
            r.raise_for_status()
            return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": _hint(e)}


def submit(base, graph):
    try:
        with httpx.Client(timeout=15.0) as c:
            r = c.post(_base(base) + "/prompt", json={"prompt": graph})
            if r.status_code >= 400:
                detail = ""
                try:
                    detail = str(r.json().get("error", ""))[:160]
                except Exception:
                    pass
                return {"ok": False, "error": "ComfyUI 拒绝（HTTP %d）%s" % (r.status_code, detail)}
            j = r.json()
            return {"ok": True, "prompt_id": j.get("prompt_id"), "number": j.get("number")}
    except Exception as e:
        return {"ok": False, "error": _hint(e)}


def _safe_name(s):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s)[:120]


def _save_output(blob, dest_dir, filename):
    dest_dir.mkdir(parents=True, exist_ok=True)
    p = dest_dir / _safe_name(filename)
    if p.exists():
        if p.stat().st_size == len(blob):
            return p, True
        p = dest_dir / (p.stem + "_" + hashlib.md5(blob).hexdigest()[:6] + p.suffix)
    p.write_bytes(blob)
    return p, False


def _comfy_output_dir(state):
    """由 genSettings.root 推导 ComfyUI 原生 output 目录。"""
    gs = (state or {}).get("genSettings") or {}
    root = str(gs.get("root") or "").strip().strip('"').rstrip("\\/")
    if not root:
        return None
    p = Path(root)
    for c in (p / "output", p.parent / "output"):
        if c.is_dir():
            return c
    return None


def _under(path, parent):
    try:
        return os.path.normcase(os.path.abspath(path)).startswith(
            os.path.normcase(os.path.abspath(parent)) + os.sep)
    except Exception:
        return False


def _attach_location(a, path):
    """把同一生成物的另一份磁盘位置并入资产 locations，确保删除时一并清理。"""
    ap = os.path.abspath(path)
    key = os.path.normcase(ap)
    locs = a.setdefault("locations", [])
    if not locs and a.get("path"):
        locs.append({"path": a.get("path"), "rootId": a.get("rootId", "archive"), "primary": True})
    if not any(os.path.normcase(os.path.abspath(l.get("path") or "")) == key for l in locs):
        locs.append({"path": ap, "rootId": a.get("rootId", "archive"), "primary": False})


def archive(base, state, archive_dir, thumbs_dir, hist=None, limit=None):
    """拉取 /history，归档未处理的生成记录。直接改 state 并返回统计。"""
    stats = {"ok": True, "newPrompts": 0, "newAssets": 0, "errors": [], "checked": 0}
    if hist is None:
        try:
            with httpx.Client(timeout=12.0) as c:
                r = c.get(_base(base) + "/history", params={"max_items": 200})
                r.raise_for_status()
                hist = r.json()
        except Exception as e:
            stats["ok"] = False
            stats["error"] = _hint(e)
            return stats

    assets = state.setdefault("assets", [])
    prompts = state.setdefault("prompts", [])
    done = state.setdefault("importedPromptIds", [])
    comfy_out = _comfy_output_dir(state)
    archive_root = Path(os.path.abspath(archive_dir)) if archive_dir else None
    items = list((hist or {}).items())
    items.sort(key=lambda kv: (kv[1].get("prompt") or [0])[0] if isinstance(kv[1].get("prompt"), list) else 0)
    if limit:
        items = items[-int(limit):]

    for pid, item in items:
        if pid in done:
            continue
        stats["checked"] += 1
        g = item.get("prompt")
        if isinstance(g, list) and len(g) >= 3:
            graph = g[2]
        elif isinstance(g, dict):
            graph = g
        else:
            graph = {}
        info = parse_api_prompt(graph) or {}
        positive = info.get("prompt") or ""
        negative = info.get("negative") or ""
        seed = info.get("seed")
        sampler = info.get("sampler")
        steps = info.get("steps")
        cfg = info.get("cfg")
        size = info.get("size")
        models_ = info.get("models") or []
        loras = info.get("loras") or []
        input_imgs = info.get("inputImages") or []
        input_asset = next((a for a in assets if a.get("name") == input_imgs[0]), None) if input_imgs else None

        files = []
        for node_out in (item.get("outputs") or {}).values():
            for k in ("images", "gifs", "videos", "audio"):
                for f in (node_out.get(k) or []):
                    if isinstance(f, dict) and f.get("filename"):
                        files.append(f)
        # 去重同一文件名
        seen_fn = set()
        files = [f for f in files if not (f["filename"] in seen_fn or seen_fn.add(f["filename"]))]

        brief = re.sub(r"\s+", " ", positive).strip()
        if len(brief) > 22:
            brief = brief[:22] + "…"
        title = "自动归档 · " + (brief or "无提示词") + " · " + pid[:4]

        def _ensure_done():
            if pid not in done:
                done.append(pid)

        if not positive and not files:
            _ensure_done()
            continue

        linked_names = []
        if input_asset:
            linked_names.append(input_asset["name"])
        if models_:
            linked_names.append(models_[0])
        for l in loras:
            if l.get("name"):
                linked_names.append(l["name"])

        out_names = []
        day = datetime.now().strftime("%Y%m%d")
        for fi in files:
            fn = fi["filename"]
            sub = fi.get("subfolder") or ""
            tp = fi.get("type") or "output"
            native = None
            if comfy_out:
                cand = comfy_out / (sub or "") / fn
                if cand.is_file():
                    native = cand
            try:
                blob = native.read_bytes() if native else view_bytes(base, fn, sub, tp)[0]
            except Exception as e:
                stats["errors"].append("读取 %s 失败：%s" % (fn, _hint(e)))
                continue
            sha = hashlib.sha256(blob).hexdigest()
            # 按内容 SHA256 归并：同内容只保留一份资产记录，不重复复制文件
            existing = next((a for a in assets if a.get("sha256") == sha), None)
            if existing:
                if native:
                    _attach_location(existing, str(native))
                out_names.append(existing["name"])
                lin = existing.setdefault("lineage", {"derivedFrom": None, "usedAsInput": [], "usedIn": []})
                if title not in lin.setdefault("usedIn", []):
                    lin["usedIn"].append(title)
                continue
            # 以目录为准：ComfyUI 原生输出存在就直接登记原文件，永不复制一份
            if native:
                dest = native
            else:
                dest, _existed = _save_output(blob, archive_dir / day, fn)
            root_id = _guess_root(str(dest), state) or "archive"
            try:
                mtime = iso(dest.stat().st_mtime)
            except OSError:
                mtime = iso()
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else "png"
            is_vid = ext in ("mp4", "webm", "mov", "mkv", "avi")
            is_audio = ext in ("mp3", "wav", "flac")
            modality = "video" if is_vid else ("audio" if is_audio else "image")
            kind = "reference" if is_vid or is_audio else "output"
            thumbs_dir.mkdir(parents=True, exist_ok=True)
            thumb = make_thumb(str(dest), modality, thumbs_dir, sha) if not is_audio else None
            now = iso()
            a = {
                "id": uid(), "name": fn, "kind": kind, "subType": ext, "modality": modality,
                "roles": ["output"] + (["reference"] if is_vid else []),
                "rolesEdited": False,
                "path": str(dest), "rootId": root_id,
                "locations": [{"path": str(dest), "rootId": root_id, "primary": True}],
                "lineage": {"derivedFrom": input_asset["id"] if input_asset else None,
                            "usedAsInput": [input_asset["id"]] if input_asset else [], "usedIn": [title]},
                "size": len(blob), "mime": mimetypes.guess_type(fn)[0] or ("video/mp4" if is_vid else "image/png"),
                "createdAt": now, "modifiedAt": now, "indexedAt": now, "_mtime": mtime,
                "thumb": thumb, "tags": ["ComfyUI自动归档"],
                "color": None, "rating": 0, "favorite": False, "notes": "", "versions": [],
                "sha256": sha,
                "missing": False,
                "generation": {
                    "prompt": positive, "negative": negative, "seed": seed, "sampler": sampler,
                    "steps": steps, "cfg": cfg, "width": None, "height": None,
                    "models": models_, "loras": loras, "promptId": pid, "hasWorkflow": False,
                },
            }
            if size:
                try:
                    a["generation"]["width"], a["generation"]["height"] = [int(x) for x in size.split("x")]
                except Exception:
                    pass
            if native and os.path.normcase(os.path.abspath(str(native))) != os.path.normcase(os.path.abspath(str(dest))):
                _attach_location(a, str(native))
            assets.insert(0, a)
            out_names.append(fn)
            stats["newAssets"] += 1
            if "archive" not in [r.get("id") for r in state.get("roots") or []]:
                state.setdefault("roots", []).append({
                    "id": "archive", "label": "ComfyUI 归档", "path": str(archive_dir),
                    "type": "local", "enabled": True, "assetCount": 0, "lastScan": now,
                })

        linked_names.extend(out_names)
        if not any(p.get("comfyPromptId") == pid for p in prompts):
            prompts.insert(0, {
                "id": uid(), "title": title, "positive": positive or "（无提示词文本）", "negative": negative,
                "tags": ["自动归档"] + (input_asset.get("tags", [])[:2] if input_asset else []),
                "params": {"sampler": sampler or "", "steps": steps or "", "cfg": cfg if cfg is not None else "",
                           "seed": seed if seed is not None else "", "size": size or ""},
                "linked": list(dict.fromkeys(linked_names)),
                "autoFromComfy": True, "comfyPromptId": pid, "favorite": False,
                "updatedAt": iso(),
            })
            stats["newPrompts"] += 1
        _ensure_done()

    state["lastComfySync"] = iso()
    return stats
