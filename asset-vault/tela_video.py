"""tela.exe 直连视频生成桥接（完全脱离 Tela H3 Studio）。

- 常规模式：按需拉起 `tela.exe serve --allow-local-paths`，走 OpenAI 风格 `/v1/videos`。
- 长视频模式：serve 不支持多镜 shots，改走 `tela.exe render --shots @storyboard.json`，
  提交前用 `/free` 释放常驻显存，用完 serve 会在下次请求时自动重载。
- 成片统一归档进 AssetVault，并自动生成提示词记录。
"""
import os
import re
import json
import math
import time
import shutil
import zipfile
import threading
import struct
import zlib
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import httpx

import scanner

HERE = Path(__file__).resolve().parent
PORT = 17860
PORT_RANGE = range(17860, 17870)
DEFAULT_INSTALL_DIR = r"E:\soft\Tela-H3-Studio"
DEFAULT_MODELS_DIR = r"E:\soft\ComfyUI_windows_portable\ComfyUI\models"
TELA_API = "https://api.github.com/repos/sfumato-ai/tela/releases/latest"
ENGINE_ASSET = "tela-windows-x86_64-cu134.zip"
MIRRORS = ["", "https://edgeone.gh-proxy.com/", "https://gh-proxy.org/",
           "https://gh-proxy.com/", "https://ghfast.top/", "https://gh-proxy.net/"]
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_PVIDEO_STATE = {"running": False, "taskId": None, "phase": "idle", "error": "", "assetIds": [],
                 "elapsed": 0, "progress": 0, "stopRequested": False, "title": "", "mode": "serve",
                 "finishedAt": 0}
_INSTALL_STATE = {"running": False, "kind": "", "phase": "idle", "percent": 0, "detail": "",
                  "proxy": "", "error": "", "done": [], "updated": False}
_lock = threading.RLock()
_srv_lock = threading.RLock()
_proc = None
_cli_proc = None
_starting = False
_ver_cache = {"version": "", "time": 0}
_base_cache = {"base": "", "time": 0}
_det_cache = {"key": "", "time": 0, "data": {}}
_doc_cache = {"key": "", "time": 0, "data": {}}
_latest_cache = {"version": "", "time": 0, "pending": False}
_serve_error = ""


def _cfg(state):
    t = (state or {}).get("telaSettings") or {}
    g = (state or {}).get("genSettings") or {}
    base = str(t.get("base") or g.get("telaBase") or "").strip().rstrip("/")
    install_dir = str(t.get("installDir") or DEFAULT_INSTALL_DIR).strip().rstrip("\\/")
    models_dir = str(t.get("modelsDir") or os.environ.get("TELA_MODELS") or "").strip().rstrip("\\/")
    if not models_dir and g.get("root"):
        c = Path(g["root"]) / "models"
        if c.is_dir():
            models_dir = str(c)
    if not models_dir and Path(DEFAULT_MODELS_DIR).is_dir():
        models_dir = DEFAULT_MODELS_DIR
    output_dir = str(t.get("outputDir") or "").strip().rstrip("\\/")
    return {"base": base, "installDir": install_dir, "modelsDir": models_dir, "outputDir": output_dir}


def archive_dir(state, default):
    """用户配置了 tela 输出目录时优先使用，否则回退到 AssetVault 内置归档目录。"""
    out = _cfg(state).get("outputDir") or ""
    if out:
        try:
            p = Path(out)
            p.mkdir(parents=True, exist_ok=True)
            return str(p.resolve())
        except Exception:
            pass
    return str(default)


def _exe(install_dir):
    p = Path(install_dir or DEFAULT_INSTALL_DIR) / "bin" / "tela.exe"
    if p.is_file():
        return p
    fb = Path(DEFAULT_INSTALL_DIR) / "bin" / "tela.exe"
    return fb if fb.is_file() else p


def _url(base, path):
    return (base or ("http://127.0.0.1:%d" % PORT)).rstrip("/") + (path if path.startswith("/") else "/" + path)


def _get(base, path, timeout=6.0):
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.get(_url(base, path))
            r.raise_for_status()
            return r.json()
    except Exception as e:
        return {"ok": False, "error": str(e)[:180]}


def _post(base, path, body=None, timeout=30.0):
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.post(_url(base, path), json=body if body is not None else {})
            try:
                j = r.json()
            except ValueError:
                j = {"ok": False, "error": r.text[:300]}
            if r.status_code >= 400 or (isinstance(j, dict) and j.get("error")):
                detail = j.get("detail") if isinstance(j, dict) else ""
                err = (j.get("error") or {}) if isinstance(j, dict) else {}
                msg = err.get("message") if isinstance(err, dict) else err
                return {"ok": False, "status": r.status_code, "error": str(detail or msg or j)[:300]}
            return j if isinstance(j, dict) else {"ok": True, "data": j}
    except Exception as e:
        return {"ok": False, "error": str(e)[:180]}


def _delete(base, path, timeout=15.0):
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.delete(_url(base, path))
            r.raise_for_status()
            return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)[:180]}


def _local_engine_version(install_dir):
    now = time.time()
    if _ver_cache["version"] and now - _ver_cache["time"] < 60:
        return _ver_cache["version"]
    exe = _exe(install_dir)
    ver = ""
    vf = exe.parent / "tela.version"
    if vf.is_file():
        ver = vf.read_text(encoding="utf-8", errors="ignore").strip()
    if not ver and exe.is_file():
        try:
            out = subprocess.run([str(exe), "--version"], capture_output=True, text=True,
                                 timeout=12, creationflags=CREATE_NO_WINDOW)
            m = re.search(r"(\d+\.\d+\.\d+)", (out.stdout or "") + (out.stderr or ""))
            if m:
                ver = m.group(1)
        except Exception:
            pass
    _ver_cache.update(version=ver, time=now)
    return ver


def _check_serve(base, timeout=2.5):
    b = "http://127.0.0.1:%d" % base if isinstance(base, int) else base
    try:
        with httpx.Client(timeout=timeout) as c:
            r = c.get(b.rstrip("/") + "/health")
        if r.status_code == 200:
            j = r.json()
            if isinstance(j, dict) and j.get("version"):
                return b.rstrip("/")
    except Exception:
        pass
    return ""


def _resolve_base(state, force=False):
    cfg = _cfg(state)
    port = PORT
    m = re.search(r":(\d+)\s*$", cfg["base"])
    if m:
        port = int(m.group(1))
    primary = cfg["base"] or ("http://127.0.0.1:%d" % port)
    found = _check_serve(primary, 1.2)
    if found:
        _base_cache.update(base=found, time=time.time(), miss=0)
        return found
    now = time.time()
    if not force and _base_cache["base"] and now - _base_cache["time"] < 6:
        cached = _check_serve(_base_cache["base"], 0.8)
        if cached:
            return cached
    if not force and _base_cache.get("miss") and now - _base_cache["miss"] < 4:
        return ""
    found = _check_serve(port, 0.8)
    if not found:
        with ThreadPoolExecutor(max_workers=8) as ex:
            found = next((b for b in ex.map(lambda p: _check_serve(p, 0.5),
                                            [p for p in PORT_RANGE if p != port]) if b), "")
    _base_cache.update(base=found, time=now, miss=0 if found else now)
    return found


def _doctor(exe, models_dir):
    """调用 tela doctor --json 读取模型/GPU 能力，5 分钟缓存。"""
    key = str(exe) + "|" + str(models_dir)
    now = time.time()
    if _doc_cache["key"] == key and now - _doc_cache["time"] < 300 and _doc_cache["data"]:
        return dict(_doc_cache["data"])
    try:
        env = dict(os.environ)
        if models_dir:
            env["TELA_MODELS"] = str(models_dir)
        out = subprocess.run([str(exe), "doctor", "--json"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=90, env=env,
                             creationflags=CREATE_NO_WINDOW)
        d = json.loads(out.stdout)
        _doc_cache.update(key=key, time=now, data=d)
        return d
    except Exception:
        return {}


def ensure_server(state, force=False):
    """按需拉起 tela.exe serve；已有实例则直接复用。"""
    global _proc, _starting
    cfg = _cfg(state)
    exe = _exe(cfg["installDir"])
    if not exe.is_file():
        return {"ok": False, "error": "未找到 tela.exe（预期 %s），请一键下载最新引擎" % exe}
    if not force and _starting:
        return {"ok": False, "starting": True, "error": "tela 引擎正在启动中"}
    if not force:
        base = _resolve_base(state)
        if base:
            return {"ok": True, "base": base}
    with _srv_lock:
        if not force:
            if _starting:
                return {"ok": False, "starting": True, "error": "tela 引擎正在启动中"}
            base = _resolve_base(state, force=True)
            if base:
                return {"ok": True, "base": base}
        _starting = True
        try:
            return _start_server_locked(cfg, exe, force)
        finally:
            _starting = False


def _free_vram_gb():
    """返回空闲显存 GiB（多卡取最大值）；拿不到则返回 None。"""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, creationflags=CREATE_NO_WINDOW)
        vals = [float(x.strip()) for x in (out.stdout or "").splitlines() if x.strip()]
        if vals:
            return max(vals) / 1024.0
    except Exception:
        pass
    return None


def _clean_serve_error(tail):
    lines = [x.strip() for x in (tail or "").splitlines() if x.strip()]
    hit = next((x for x in lines if "out of memory" in x.lower() or "preflight" in x.lower()), None)
    if not hit:
        hit = next((x for x in lines if any(k in x.lower() for k in ("error", "failed", "cannot", "no space"))), None)
    return (hit or (lines[-1] if lines else "tela 引擎服务启动失败"))[:240]


def _start_server_locked(cfg, exe, force):
    global _proc, _serve_error
    _serve_error = ""
    # 停掉本进程管理的旧服务（升级或重启）
    if _proc and _proc.poll() is None:
        _proc.terminate()
        try:
            _proc.wait(timeout=6)
        except Exception:
            _proc.kill()
    _proc = None
    port = PORT
    m = re.search(r":(\d+)\s*$", cfg["base"])
    if m:
        port = int(m.group(1))
    import socket
    for p in [port] + [x for x in PORT_RANGE if x != port]:
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", p))
            port = p
            break
        except OSError:
            continue
    base = "http://127.0.0.1:%d" % port
    free = _free_vram_gb()
    if free is not None and free < 3.0:
        _serve_error = ("显存不足：当前仅剩 %.1f GiB 空闲（tela serve 至少需约 3 GiB），"
                        "请关闭 ComfyUI / H3 Desktop 等占用显存的程序后重试。" % free)
        return {"ok": False, "error": _serve_error}
    cmd = [str(exe), "serve", "--listen", "127.0.0.1:%d" % port, "--allow-local-paths"]
    if free is not None:
        cmd += ["--vram-budget", "%dgb" % min(12, max(3, int(free - 0.4)))]
    if cfg["modelsDir"]:
        cmd += ["--models", cfg["modelsDir"]]
    log = HERE / "data" / "tela_serve.log"
    log.parent.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    try:
        with open(log, "ab") as lf:
            lf.write(("\n=== START %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S")).encode())
            _proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env,
                                     cwd=str(HERE), creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        _serve_error = "启动 tela.exe serve 失败：%s" % e
        return {"ok": False, "error": _serve_error}
    t0 = time.time()
    while time.time() - t0 < 180:
        if _proc.poll() is not None:
            tail = ""
            try:
                tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:])
            except Exception:
                pass
            _serve_error = _clean_serve_error(tail)
            return {"ok": False, "error": "tela 引擎服务退出：" + tail[-500:]}
        h = _get(base, "/health", timeout=1.5)
        if h.get("status") == "ok" and h.get("ready"):
            _serve_error = ""
            _base_cache.update(base=base, time=time.time())
            return {"ok": True, "base": base, "elapsed": round(time.time() - t0, 1)}
        time.sleep(0.6)
    _serve_error = "tela 引擎加载超时（180 秒），请查看 data/tela_serve.log"
    return {"ok": False, "error": _serve_error}


_auto_start = {"time": 0}


def auto_start(state):
    """状态探测时若 tela.exe 存在但未启动，自动后台拉起 serve（30 秒节流）。"""
    try:
        import services
        if services.is_manual_stop("tela"):
            return
    except Exception:
        pass
    now = time.time()
    if now - _auto_start["time"] < 30:
        return
    _auto_start["time"] = now
    if _resolve_base(state):
        return
    if not _exe(_cfg(state)["installDir"]).is_file():
        return
    threading.Thread(target=ensure_server, args=(state,), daemon=True).start()


def stop_server():
    global _proc
    with _srv_lock:
        if _proc and _proc.poll() is None:
            _proc.terminate()
            try:
                _proc.wait(timeout=6)
            except Exception:
                _proc.kill()
        _proc = None
    _base_cache["time"] = 0
    return {"ok": True}


def _latest_engine_version():
    """返回已缓存的最新引擎版本；首次由后台线程拉取，不阻塞页面探测。"""
    now = time.time()
    if not _latest_cache["pending"] and now - _latest_cache["time"] > 6 * 3600:
        _latest_cache["pending"] = True
        def _fetch():
            try:
                rel, _ = _github_latest(TELA_API)
                if rel and rel.get("tag_name"):
                    _latest_cache.update(version=str(rel["tag_name"]).lstrip("vV"), time=time.time())
                else:
                    _latest_cache["time"] = time.time()
            except Exception:
                pass
            finally:
                _latest_cache["pending"] = False
        threading.Thread(target=_fetch, daemon=True).start()
    return _latest_cache["version"]


def detect(state):
    """探测 tela.exe 与 tela serve 是否可用、模型是否就绪、有无新版本。"""
    global _serve_error
    cfg = _cfg(state)
    exe = _exe(cfg["installDir"])
    installed = exe.is_file()
    key = cfg["base"] + "|" + cfg["installDir"] + "|" + cfg["modelsDir"]
    now = time.time()
    if _det_cache["key"] == key and now - _det_cache["time"] < 4 and _det_cache["data"]:
        return dict(_det_cache["data"])
    base = _resolve_base(state)
    health = _get(base, "/health", timeout=3.0) if base else {}
    ver = str(health.get("version") or "")
    ready = bool(health.get("ready") and health.get("status") == "ok")
    if ready:
        _serve_error = ""
    jobs = _get(base, "/v1/videos?limit=20", timeout=3.0) if base else {}
    job_list = jobs.get("data") if isinstance(jobs.get("data"), list) else []
    active = next((j for j in job_list if str(j.get("status")) == "in_progress"), None)
    refmods = _get(base, "/v1/refmods", timeout=3.0) if base else {}
    doc = _doctor(exe, cfg["modelsDir"]) if installed else {}
    models = doc.get("models") or {}
    ckpts = [x.get("name") for x in (models.get("checkpoints") or []) if isinstance(x, dict) and x.get("name")]
    loras = [x if isinstance(x, str) else x.get("name") for x in (models.get("loras") or [])
             if (isinstance(x, str) and x) or (isinstance(x, dict) and x.get("name"))]
    video_ckpts = [x.get("name") for x in (models.get("checkpoints") or [])
                   if isinstance(x, dict) and (x.get("capabilities") or {}).get("video") and x.get("name")]
    ready_for_video = ready and bool(video_ckpts)
    latest = _latest_engine_version()
    local_ver = ver or _local_engine_version(cfg["installDir"])
    def _vt(s):
        try:
            return tuple(int(x) for x in re.findall(r"\d+", s))
        except Exception:
            return ()
    queue_active = None
    if active:
        queue_active = {"id": active.get("id"), "status": active.get("status"),
                        "progress": active.get("progress"), "prompt": active.get("prompt")}
    with _lock:
        cli_running = bool(_PVIDEO_STATE.get("running") and _PVIDEO_STATE.get("mode") == "cli")
    result = {
        "ok": bool(installed and ready),
        "installed": installed,
        "running": bool(base and ready),
        "base": base or cfg["base"],
        "version": ver,
        "engineVersion": local_ver,
        "latestEngine": latest,
        "updateAvailable": bool(latest and local_ver and _vt(latest) > _vt(local_ver)),
        "readyForVideo": ready_for_video,
        "coreReady": bool(video_ckpts),
        "loras": loras,
        "refmods": [x.get("id") for x in (refmods.get("data") or []) if isinstance(x, dict) and x.get("id")],
        "dits": ckpts,
        "videoSizeMap": {},
        "busy": bool(cli_running or (health.get("jobs_in_progress") or 0) > 0 or (health.get("jobs_queued") or 0) > 0),
        "queueActive": queue_active,
        "queuePending": int(health.get("jobs_queued") or 0),
        "installDir": str(Path(cfg["installDir"])),
        "modelsDir": cfg["modelsDir"],
        "outputDir": cfg["outputDir"],
        "exe": str(exe),
        "serveError": _serve_error,
        "error": "" if (installed and ready) else (_serve_error or ("未检测到 tela.exe，请一键下载最新引擎" if not installed else "tela 引擎服务未启动")),
    }
    _det_cache.update(key=key, time=now, data=result)
    return dict(result)


def video_status(state):
    d = detect(state)
    with _lock:
        local = dict(_PVIDEO_STATE, assetIds=list(_PVIDEO_STATE["assetIds"]))
    busy = d["busy"] or local["running"]
    active = d.get("queueActive") or {}
    phase = local["phase"] if local["running"] else (active.get("status") or "idle")
    if not local["running"] and local["phase"] in ("done", "error", "stopped"):
        if not local.get("finishedAt"):
            with _lock:
                _PVIDEO_STATE["finishedAt"] = time.time()
            local["finishedAt"] = time.time()
        if time.time() - local["finishedAt"] < 30:
            phase = local["phase"]
    return {
        "busy": busy, "running": busy, "phase": phase,
        "progress": local.get("progress", 0) if local["running"] else int(active.get("progress") or 0),
        "taskId": active.get("id") or local.get("taskId"),
        "title": active.get("prompt") or local.get("title") or "",
        "pending": d["queuePending"], "elapsed": local["elapsed"] if local["running"] else 0,
        "error": local.get("error") or "", "assetIds": local["assetIds"],
        "detect": d,
    }


def upload_ref(state, filename, content):
    """保存参考素材到程序数据目录，返回本地绝对路径（供 --allow-local-paths 使用）。"""
    safe = re.sub(r"[^\w.\-]+", "_", os.path.basename(filename or "ref.png"))[:80] or "ref.png"
    folder = HERE / "data" / "tela_refs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (scanner.uid() + "_" + safe)
    path.write_bytes(content)
    return {"ok": True, "path": str(path), "name": filename or safe}


def _align32(n):
    return max(256, int(round(float(n) / 32.0)) * 32)


def _grid_size(aspect, mp):
    """按画幅与 MP 计算 32 对齐的 WxH（与 tela CLI 约束一致）。"""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*", str(aspect or "16:9"))
    ratio = (float(m.group(1)) / float(m.group(2))) if m and float(m.group(2)) > 0 else 16.0 / 9.0
    ratio = max(0.1, min(10.0, ratio))
    try:
        px = max(300000.0, min(4000000.0, float(mp or 0.98) * 1000000.0))
    except Exception:
        px = 980000.0
    w0, h0 = _align32(math.sqrt(px * ratio)), _align32(math.sqrt(px / ratio))
    best = None
    for dw in (-32, 0, 32):
        for dh in (-32, 0, 32):
            w, h = w0 + dw, h0 + dh
            if w < 256 or h < 256 or w * h > 4000000:
                continue
            score = abs((w / float(h)) - ratio) / ratio + 0.35 * abs(w * h - px) / px
            if best is None or score < best[0]:
                best = (score, w, h)
    return (best[1], best[2]) if best else (w0, h0)


def _serve_payload(body):
    p = {"prompt": str(body.get("prompt") or "").strip()}
    if str(body.get("prompt_neg") or "").strip():
        p["prompt_neg"] = str(body["prompt_neg"]).strip()
    ck = str(body.get("checkpoint") or "auto").strip()
    if ck and ck != "auto":
        p["model"] = ck
    lo = str(body.get("lora") or "auto").strip()
    if lo and lo != "auto":
        p["lora"] = lo
    w, h = _grid_size(body.get("aspect"), body.get("mp"))
    p["size"] = "%dx%d" % (w, h)
    try:
        p["frames"] = max(1, min(720, int(round(float(body.get("seconds") or 5.0) * 24.0))))
    except Exception:
        p["frames"] = 120
    try:
        seed = int(body.get("seed"))
        if seed >= 0:
            p["seed"] = seed
    except (TypeError, ValueError):
        pass
    audio = str(body.get("audio_mode") or "generate")
    if audio == "custom_file" and body.get("audio_file"):
        p["audio"] = str(body["audio_file"])
    elif audio in ("generate", "forced", "none"):
        p["audio"] = audio
    sub = str(body.get("video_submode") or "standard")
    refs = []
    if sub != "fl2va":
        if body.get("ref_image"):
            refs.append(str(body["ref_image"]))
        for x in (body.get("ref_items") or []):
            if isinstance(x, str) and x and x not in refs:
                refs.append(x)
        if refs:
            p["refs"] = refs
    for src, dst in (("first_frame", "first_frame"), ("last_frame", "last_frame"),
                     ("extend_clip", "extend"), ("dub_video", "dub")):
        v = str(body.get(src) or "").strip()
        if v:
            p[dst] = v
    rmods = body.get("refmods") or []
    if isinstance(rmods, str):
        rmods = [rmods] if rmods else []
    if isinstance(rmods, list) and rmods:
        p["refmod"] = str(rmods[0])
    for k in ("steps", "crf"):
        if body.get(k) not in (None, ""):
            try:
                p[k] = int(body[k])
            except (TypeError, ValueError):
                pass
    if body.get("cfg") not in (None, ""):
        try:
            p["cfg"] = float(body["cfg"])
        except (TypeError, ValueError):
            pass
    return p


def _cli_payload(body):
    """长视频模式：把前端镜头数据整理成 tela render --shots @storyboard.json 所需结构。"""
    jobs = HERE / "data" / "tela_jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    tag = scanner.uid()[:10]
    shots = []
    for i, s in enumerate(body.get("shots") or [], 1):
        if not isinstance(s, dict) or not str(s.get("prompt") or "").strip():
            continue
        obj = {}
        # 中文 GBK Windows 下把非 ASCII prompt 写进 @ascii 文件，避免 tela.exe 路径探测报错
        pf = jobs / ("%s_shot%d_prompt.txt" % (tag, i))
        pf.write_text(str(s["prompt"]).strip(), encoding="utf-8")
        obj["prompt"] = "@" + str(pf)
        try:
            obj["frames"] = max(1, min(720, int(round(float(s.get("seconds") or 5.0) * 24.0))))
        except Exception:
            obj["frames"] = 120
        try:
            sv = int(s.get("seed"))
            if sv >= 0:
                obj["seed"] = sv
        except (TypeError, ValueError):
            pass
        rmods = s.get("refmod") or []
        if isinstance(rmods, str):
            rmods = [rmods] if rmods else []
        if rmods:
            obj["refmod"] = list(rmods)
        refs = s.get("refs") or []
        if isinstance(refs, str):
            refs = [refs] if refs else []
        if refs:
            obj["ref"] = list(refs)
        for k in ("first_frame", "last_frame"):
            if s.get(k):
                obj[k] = str(s[k])
        shots.append(obj)
    if not shots:
        return None
    sf = jobs / ("%s_shots.json" % tag)
    sf.write_text(json.dumps({"shots": shots}, ensure_ascii=True, indent=2), encoding="utf-8", newline="\n")
    out = jobs / ("tela_cli_%s.mp4" % tag)
    return {"shots_file": sf, "out": out, "count": len(shots)}


def _cmd_for_cli(body, info, cfg, exe):
    w, h = _grid_size(body.get("aspect"), body.get("mp"))
    cmd = [str(exe), "render", "--shots", "@" + str(info["shots_file"]), "--size", "%dx%d" % (w, h)]
    ck = str(body.get("checkpoint") or "auto").strip()
    if ck and ck != "auto":
        cmd += ["--checkpoint", ck]
    lo = str(body.get("lora") or "auto").strip()
    if lo and lo != "auto":
        cmd += ["--lora", lo]
    try:
        seed = int(body.get("seed"))
        if seed >= 0:
            cmd += ["--seed", str(seed)]
    except (TypeError, ValueError):
        pass
    audio = str(body.get("audio_mode") or "generate")
    if audio == "custom_file" and body.get("audio_file"):
        cmd += ["--audio", str(body["audio_file"])]
    elif audio in ("generate", "forced", "none"):
        cmd += ["--audio", audio]
    if body.get("prompt_neg"):
        neg = info["shots_file"].parent / (info["shots_file"].stem + "_neg.txt")
        neg.write_text(str(body["prompt_neg"]).strip(), encoding="utf-8")
        cmd += ["--prompt-neg", "@" + str(neg)]
    if body.get("audio_file") and audio != "custom_file":
        cmd += ["--audio", str(body["audio_file"])]
    if body.get("global_refs"):
        for x in body["global_refs"]:
            if isinstance(x, str) and x:
                cmd += ["--ref", x]
    # serve 请求转 CLI 时补齐参考片段与常用采样参数
    for src, flag in (("extend_clip", "--extend"), ("dub_video", "--dub")):
        v = str(body.get(src) or "").strip()
        if v:
            cmd += [flag, v]
    for k, flag in (("steps", "--steps"), ("crf", "--crf")):
        if body.get(k) not in (None, ""):
            try:
                cmd += [flag, str(int(body[k]))]
            except (TypeError, ValueError):
                pass
    if body.get("cfg") not in (None, ""):
        try:
            cmd += ["--cfg", str(float(body["cfg"]))]
        except (TypeError, ValueError):
            pass
    cmd += ["-o", str(info["out"])]
    env = dict(os.environ)
    if cfg["modelsDir"]:
        env["TELA_MODELS"] = cfg["modelsDir"]
    return cmd, env


def _has_ref_media(p):
    """请求是否携带图片/视频参考（0.6.1 serve 已知回归 bug 的触发条件）。"""
    return bool(p.get("refs") or p.get("first_frame") or p.get("last_frame")
                or p.get("extend") or p.get("dub"))


def _shots_body_from_payload(body, p):
    """把单镜头 serve 请求转成 shots CLI 请求，用于绕开 0.6.1 serve 参考图缺陷。"""
    shot = {"prompt": p.get("prompt") or "", "seconds": (p.get("frames") or 120) / 24.0}
    if p.get("seed") is not None:
        shot["seed"] = p["seed"]
    if p.get("refs"):
        shot["refs"] = list(p["refs"])
    for k in ("first_frame", "last_frame"):
        if p.get(k):
            shot[k] = p[k]
    if p.get("refmod"):
        shot["refmod"] = p["refmod"]
    out = dict(body)
    out["shots"] = [shot]
    out["global_refs"] = []
    return out


def submit(state, body, archive_dir, thumbs_dir, state_saver):
    """提交视频生成任务（serve 或 CLI 长视频），后台等待并归档。"""
    global _cli_proc
    cfg = _cfg(state)
    d = detect(state)
    sub = str(body.get("video_submode") or "standard")
    if sub == "shots":
        return _submit_cli(state, body, archive_dir, thumbs_dir, state_saver, d)
    p = _serve_payload(body)
    if not (p["prompt"] or p.get("refs")):
        return {"ok": False, "error": "请填写视频描述或提供参考素材"}
    # tela 0.6.1 serve 带任意图/视频参考会触发官方回归 #562（cannot upgrade shared ledger gate）
    # 该缺陷只影响 serve，tela render CLI 不受影响；自动切到 CLI 通道。
    ver = _local_engine_version(cfg["installDir"])
    need_cli = _has_ref_media(p) and ver == "0.6.1"
    if not need_cli:
        if not d["running"]:
            r = ensure_server(state)
            if not r.get("ok"):
                return {"ok": False, "needTela": True, "error": r.get("error") or "tela 引擎未启动"}
            d = detect(state)
        if not d["running"]:
            return {"ok": False, "needTela": True, "error": "tela 引擎未就绪"}
        if d["busy"]:
            return {"ok": False, "busy": True, "error": "tela 正在生成视频，请等待完成或点击「停止生成」"}
        r = _post(d["base"], "/v1/videos", p, timeout=60.0)
        if not r.get("id"):
            if _has_ref_media(p) and "shared ledger gate" in str(r.get("error") or ""):
                need_cli = True
            else:
                return {"ok": False, "error": r.get("error") or "tela 拒绝生成任务"}
    if need_cli:
        return _submit_cli(state, _shots_body_from_payload(body, p),
                           archive_dir, thumbs_dir, state_saver, d)
    tid = str(r["id"])
    tid = str(r["id"])
    base = d["base"]
    with _lock:
        _PVIDEO_STATE.update(running=True, taskId=tid, phase="queued", mode="serve", error="",
                             assetIds=[], elapsed=0, progress=0, stopRequested=False, finishedAt=0,
                             title=(p["prompt"] or "tela 视频")[:60])

    def watcher():
        t0 = time.time()
        try:
            with httpx.Client(timeout=15.0) as c:
                while time.time() - t0 < 7200:
                    with _lock:
                        if _PVIDEO_STATE.get("stopRequested"):
                            _PVIDEO_STATE.update(running=False, phase="stopped", elapsed=int(time.time() - t0))
                            return
                        _PVIDEO_STATE["elapsed"] = int(time.time() - t0)
                    j = c.get(base + "/v1/videos/" + tid)
                    if j.status_code == 404:
                        raise RuntimeError("tela 任务已丢失（可能被取消或服务重启）")
                    task = j.json() if j.status_code == 200 else {}
                    status = str(task.get("status") or "")
                    with _lock:
                        _PVIDEO_STATE["progress"] = int(task.get("progress") or 0)
                        _PVIDEO_STATE["phase"] = "running" if status == "in_progress" else status
                    if status in ("completed", "succeeded", "success", "done"):
                        with _lock:
                            _PVIDEO_STATE["phase"] = "archiving"
                        content = c.get(base + "/v1/videos/" + tid + "/content", timeout=300.0)
                        content.raise_for_status()
                        jdir = HERE / "data" / "tela_jobs"
                        jdir.mkdir(parents=True, exist_ok=True)
                        out = jdir / ("tela_%s.mp4" % tid.replace("/", "_"))
                        out.write_bytes(content.content)
                        st = state_saver(lambda s: _archive(s, out, {"id": tid, "prompt": p["prompt"]},
                                                            p, archive_dir, thumbs_dir))
                        try:
                            out.unlink(missing_ok=True)
                        except OSError:
                            pass
                        ids = [a["id"] for a in st.get("assets", [])
                               if (a.get("generation") or {}).get("promptId") == tid]
                        with _lock:
                            _PVIDEO_STATE.update(running=False, phase="done", progress=100,
                                                 assetIds=ids, elapsed=int(time.time() - t0))
                        return
                    if status in ("failed", "cancelled", "canceled", "error"):
                        err = str(task.get("error") or "tela 生成失败")
                        with _lock:
                            _PVIDEO_STATE.update(running=False,
                                                 phase="stopped" if _PVIDEO_STATE.get("stopRequested") else "error",
                                                 error=err[:250], elapsed=int(time.time() - t0))
                        return
                    time.sleep(1.5)
            raise TimeoutError("等待 tela 完成超时（2 小时）")
        except Exception as e:
            with _lock:
                if _PVIDEO_STATE.get("stopRequested"):
                    _PVIDEO_STATE.update(running=False, phase="stopped")
                else:
                    _PVIDEO_STATE.update(running=False, phase="error", error=str(e)[:250])

    threading.Thread(target=watcher, daemon=True).start()
    return {"ok": True, "taskId": tid, "queued": 1, "mode": "serve"}


def _submit_cli(state, body, archive_dir, thumbs_dir, state_saver, d):
    global _cli_proc
    cfg = _cfg(state)
    exe = _exe(cfg["installDir"])
    if not exe.is_file():
        return {"ok": False, "needTela": True, "error": "未找到 tela.exe，请一键下载最新引擎"}
    if d["busy"]:
        return {"ok": False, "busy": True, "error": "tela 正在生成视频，请等待完成或点击「停止生成」"}
    info = _cli_payload(body)
    if not info:
        return {"ok": False, "error": "请填写至少一个镜头的描述"}
    # 释放常驻 serve 的显存，进程保留；下次请求时自动重载
    if d["base"]:
        _post(d["base"], "/free", {}, timeout=30.0)
    cmd, env = _cmd_for_cli(body, info, cfg, exe)
    log = HERE / "data" / "tela_cli.log"
    log.parent.mkdir(exist_ok=True)
    try:
        with open(log, "ab") as lf:
            lf.write(("\n=== START %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S")).encode())
            _cli_proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env,
                                         cwd=str(HERE), creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        return {"ok": False, "error": "启动 tela render 失败：%s" % e}
    tid = "shots_" + info["shots_file"].stem.split("_")[0]
    with _lock:
        _PVIDEO_STATE.update(running=True, taskId=tid, phase="queued", mode="cli", error="",
                             assetIds=[], elapsed=0, progress=0, stopRequested=False, finishedAt=0,
                             title=(body.get("prompt") or " / ".join(
                                 str(s.get("prompt") or "").strip() for s in (body.get("shots") or [])
                                 if str(s.get("prompt") or "").strip()) or "长视频视频")[:60])

    def watcher():
        t0 = time.time()
        proc = _cli_proc
        try:
            while proc.poll() is None:
                with _lock:
                    if _PVIDEO_STATE.get("stopRequested"):
                        proc.terminate()
                        try:
                            proc.wait(timeout=6)
                        except Exception:
                            proc.kill()
                        _PVIDEO_STATE.update(running=False, phase="stopped", elapsed=int(time.time() - t0))
                        return
                    _PVIDEO_STATE["elapsed"] = int(time.time() - t0)
                    _PVIDEO_STATE["phase"] = "running"
                    _PVIDEO_STATE["progress"] = min(95, int(5 + (time.time() - t0) / max(60.0, info["count"] * 60.0) * 90))
                time.sleep(1.0)
            rc = proc.returncode
            if rc != 0 or not info["out"].is_file():
                tail = ""
                try:
                    tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:])
                except Exception:
                    pass
                raise RuntimeError("tela 长视频渲染失败 (code=%s)：%s" % (rc, tail[-300:]))
            with _lock:
                _PVIDEO_STATE["phase"] = "archiving"
            prompt = " / ".join(str(s.get("prompt") or "").strip() for s in (body.get("shots") or [])
                               if str(s.get("prompt") or "").strip())
            payload = _serve_payload(body)
            if not payload.get("prompt"):
                payload["prompt"] = prompt
            st = state_saver(lambda s: _archive(s, info["out"], {"id": tid, "prompt": prompt},
                                                payload, archive_dir, thumbs_dir))
            job_tag = info["shots_file"].stem.split("_")[0]
            try:
                for f in (HERE / "data" / "tela_jobs").glob(job_tag + "_*"):
                    if f.is_file():
                        f.unlink(missing_ok=True)
            except OSError:
                pass
            ids = [a["id"] for a in st.get("assets", [])
                   if (a.get("generation") or {}).get("promptId") == tid]
            with _lock:
                _PVIDEO_STATE.update(running=False, phase="done", progress=100,
                                     assetIds=ids, elapsed=int(time.time() - t0))
        except Exception as e:
            with _lock:
                if _PVIDEO_STATE.get("stopRequested"):
                    _PVIDEO_STATE.update(running=False, phase="stopped")
                else:
                    _PVIDEO_STATE.update(running=False, phase="error", error=str(e)[:250])

    threading.Thread(target=watcher, daemon=True).start()
    return {"ok": True, "taskId": tid, "queued": 1, "mode": "cli"}


def _archive(state, src, task, payload, archive_dir, thumbs_dir):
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

    # 零复制优先：原生输出已在索引目录内就直接登记；同内容已有资产则挂副路径，不再复制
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
            day = datetime.now().strftime("%Y%m%d")
            dest_dir = Path(archive_dir) / day
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / ("tela_%s%s" % (str(task.get("id") or scanner.uid())[:8], src.suffix.lower() or ".mp4"))
            if src.resolve() != dest.resolve():
                shutil.copy2(str(src), str(dest))
    scanner.scan_paths([str(dest)], state, Path(thumbs_dir))
    tid = str(task.get("id") or "")
    prompt = str(payload.get("prompt") or task.get("prompt") or "")
    ss = [x.get("prompt") for x in (payload.get("shots") or []) if x.get("prompt")]
    full_prompt = prompt or ("\n".join("镜头%d：%s" % (i + 1, s) for i, s in enumerate(ss)))
    for a in state.get("assets", []):
        if os.path.normcase(a.get("path", "")) == os.path.normcase(str(dest)):
            a["generation"] = {"promptId": tid, "prompt": full_prompt, "engine": "tela",
                               "aspect": payload.get("aspect"), "seconds": payload.get("seconds"),
                               "lora": payload.get("lora"), "videoSubmode": payload.get("video_submode")}
            if "Tela自动归档" not in a.setdefault("tags", []):
                a["tags"].append("Tela自动归档")
            break
    state.setdefault("prompts", []).insert(0, {
        "id": scanner.uid(), "title": "Tela 自动归档 · " + full_prompt[:32].replace("\n", " "),
        "positive": full_prompt, "negative": payload.get("prompt_neg", ""),
        "tags": ["#自动归档"], "favorite": False, "linked": [dest.name],
        "autoFromComfy": True, "params": {"sampler": "tela", "steps": payload.get("steps", 0),
                                          "cfg": payload.get("cfg", 1.0), "size": payload.get("aspect", "")},
        "createdAt": scanner.iso(), "updatedAt": scanner.iso(),
    })
    return state


def stop(state):
    global _cli_proc
    with _lock:
        tid = _PVIDEO_STATE.get("taskId")
        was_local = bool(_PVIDEO_STATE.get("running"))
        mode = _PVIDEO_STATE.get("mode")
        _PVIDEO_STATE["stopRequested"] = True
    ok, err = True, ""
    base = _resolve_base(state)
    if base:
        jobs = _get(base, "/v1/videos?limit=50", timeout=5.0)
        for j in (jobs.get("data") or []):
            if str(j.get("status")) in ("queued", "in_progress"):
                r = _delete(base, "/v1/videos/" + str(j.get("id")), timeout=15.0)
                if not r.get("ok"):
                    ok, err = False, r.get("error") or err
        if tid and mode != "cli":
            _delete(base, "/v1/videos/" + tid, timeout=10.0)
    if mode == "cli" and _cli_proc and _cli_proc.poll() is None:
        _cli_proc.terminate()
        try:
            _cli_proc.wait(timeout=6)
        except Exception:
            _cli_proc.kill()
    if was_local:
        with _lock:
            _PVIDEO_STATE.update(running=False, phase="stopped", elapsed=0)
    _det_cache["time"] = 0
    _base_cache["time"] = 0
    return {"ok": ok, "error": err, "status": video_status(state)}


# ---------- 最新 tela 引擎一键下载（测速选最快通道 + 增量升级） ----------

def _mirrored_url(url, mirror):
    if not mirror:
        return url
    if url.startswith("https://github.com/"):
        return mirror.rstrip("/") + "/" + url
    return url


def _mirror_tag(m):
    return m or "海外直连"


def _github_latest(api_url):
    for m in MIRRORS:
        u = _mirrored_url(api_url, m)
        try:
            with httpx.Client(timeout=12.0, follow_redirects=True) as c:
                r = c.get(u)
                if r.status_code == 200 and isinstance(r.json(), dict) and r.json().get("tag_name"):
                    return r.json(), _mirror_tag(m)
        except Exception:
            continue
    return None, ""


def _probe_mirrors(url, sample=96 * 1024, timeout=6.0):
    """并发用 Range 探测各通道实际速度，按快到慢排序；全部失败时回退全量顺序。"""
    def probe(m):
        u = _mirrored_url(url, m)
        t = time.time()
        got = 0
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as c:
                with c.stream("GET", u, headers={"Range": "bytes=0-%d" % (sample - 1)}) as r:
                    if r.status_code != 206:
                        return (m, -1.0)
                    for ch in r.iter_bytes(chunk_size=65536):
                        got += len(ch)
        except Exception:
            return (m, -1.0)
        dt = max(0.01, time.time() - t)
        return (m, got / dt if got > 0 else -1.0)

    with ThreadPoolExecutor(max_workers=len(MIRRORS)) as ex:
        res = list(ex.map(probe, MIRRORS))
    good = sorted([x for x in res if x[1] > 0], key=lambda x: -x[1])
    good_m = {m for m, _ in good}
    return [m for m, _ in good] + [m for m in MIRRORS if m not in good_m]


def _range_stream(url, mirrors, start, end, on_chunk=None, collect=False):
    """带多通道断点续传的 Range 下载；collect=True 时返回已收字节内容，否则返回字节数。"""
    got = 0
    parts = []
    tried = []
    for m in mirrors:
        if got >= end - start + 1:
            break
        u = _mirrored_url(url, m)
        try:
            with httpx.Client(timeout=25.0, follow_redirects=True) as c:
                with c.stream("GET", u, headers={"Range": "bytes=%d-%d" % (start + got, end)}) as r:
                    if r.status_code != 206:
                        raise RuntimeError("HTTP %d（不支持断点）" % r.status_code)
                    for ch in r.iter_bytes(chunk_size=262144):
                        if not ch:
                            continue
                        if got + len(ch) > end - start + 1:
                            ch = ch[:end - start + 1 - got]
                        got += len(ch)
                        if on_chunk:
                            on_chunk(ch)
                        if collect:
                            parts.append(ch)
            return b"".join(parts) if collect else got
        except Exception as e:
            tried.append("%s: %s" % (_mirror_tag(m), str(e)[:80]))
    raise RuntimeError("Range 下载失败 %d-%d；已尝试 %s" % (start, end, " | ".join(tried)))


def _remote_zip_entries(url, mirrors, total):
    """并发通过 HTTP Range 读取远端 ZIP 中央目录（仅几十 KB），谁先成功用谁。"""
    from concurrent.futures import as_completed

    def read_one(m):
        u = _mirrored_url(url, m)
        with httpx.Client(timeout=15.0, follow_redirects=True) as c:
            tail_from = max(0, total - 32768)
            t = c.get(u, headers={"Range": "bytes=%d-%d" % (tail_from, total - 1)}, timeout=15.0)
            if t.status_code != 206:
                raise RuntimeError("读取 ZIP 尾段失败 HTTP %d" % t.status_code)
            data = t.content
            pos = data.rfind(b"PK\x05\x06")
            if pos < 0:
                raise RuntimeError("未找到 ZIP 中央目录结尾")
            cd_size, cd_off = struct.unpack("<II", data[pos + 12:pos + 20])
            cd = c.get(u, headers={"Range": "bytes=%d-%d" % (cd_off, cd_off + cd_size - 1)}, timeout=15.0)
            if cd.status_code != 206:
                raise RuntimeError("读取 ZIP 中央目录失败 HTTP %d" % cd.status_code)
        entries = []
        buf = cd.content
        i = 0
        while i + 46 <= len(buf) and buf[i:i + 4] == b"PK\x01\x02":
            method = struct.unpack("<H", buf[i + 10:i + 12])[0]
            crc, csize, usize, nlen, elen, clen = struct.unpack("<IIIHHH", buf[i + 16:i + 34])
            lho = struct.unpack("<I", buf[i + 42:i + 46])[0]
            name = buf[i + 46:i + 46 + nlen].decode("utf-8", "replace")
            entries.append({"name": name, "method": method, "crc": crc,
                            "csize": csize, "usize": usize, "local_off": lho,
                            "nlen": nlen, "elen": elen})
            i += 46 + nlen + elen + clen
        if not entries:
            raise RuntimeError("ZIP 中央目录为空")
        return entries, _mirror_tag(m)

    last_err = None
    with ThreadPoolExecutor(max_workers=len(mirrors)) as ex:
        futs = [ex.submit(read_one, m) for m in mirrors]
        for f in as_completed(futs):
            try:
                return f.result()
            except Exception as e:
                last_err = e
    raise RuntimeError("无法读取远端包目录：%s" % last_err)


def _local_file_ok(path, ent):
    """按大小 + CRC32 判断本地文件是否已与发行版一致。"""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size != ent["usize"]:
            return False
        if ent["method"] not in (0, 8):
            return False
        crc = 0
        with open(p, "rb") as f:
            while True:
                b = f.read(1024 * 1024)
                if not b:
                    break
                crc = zlib.crc32(b, crc)
        return (crc & 0xFFFFFFFF) == ent["crc"]
    except Exception:
        return False


def install_status():
    with _lock:
        return dict(_INSTALL_STATE, done=list(_INSTALL_STATE["done"]))


def _stop_installed_tela(bin_dir):
    """升级前结束由本安装目录启动的 tela.exe，释放 exe/dll 文件锁。"""
    try:
        import psutil
        target = (Path(bin_dir) / "tela.exe").resolve()
        for p in psutil.process_iter(["pid", "exe"]):
            try:
                exe = p.info.get("exe")
                if exe and Path(exe).resolve() == target:
                    p.terminate()
                    try:
                        p.wait(timeout=5)
                    except Exception:
                        p.kill()
            except Exception:
                pass
    except Exception:
        pass


def install_latest(state, kind="engine", restart=False):
    """后台下载并安装最新 tela 引擎（仅引擎，不依赖 Studio）。"""
    with _lock:
        if _INSTALL_STATE["running"]:
            return {"ok": False, "error": "已有下载任务进行中"}
        _INSTALL_STATE.update(running=True, kind="engine", phase="running", percent=0,
                              detail="正在查询海外官方最新发行版…", proxy="", error="", done=[], updated=False)
    cfg = _cfg(state)
    install_dir = cfg["installDir"] or DEFAULT_INSTALL_DIR

    def runner():
        try:
            stop_server()
            _stop_installed_tela(Path(install_dir) / "bin")
            _install_engine(install_dir)
            if restart:
                ensure_server(state, force=True)
            _ver_cache["time"] = 0
            _latest_cache["time"] = 0
            with _lock:
                _INSTALL_STATE.update(running=False, phase="done", percent=100, detail="最新 tela 引擎已就绪", updated=True)
        except Exception as e:
            with _lock:
                _INSTALL_STATE.update(running=False, phase="error", error=str(e)[:500], detail="下载或安装失败")
        finally:
            _base_cache["time"] = 0
            _det_cache["time"] = 0

    threading.Thread(target=runner, daemon=True).start()
    return {"ok": True, "state": install_status()}


def _install_engine(install_dir):
    """增量升级：按 CRC32 跳过本地已一致的组件（如 355MB 的 cuBLAS），只拉变化文件。"""
    latest, _ = _github_latest(TELA_API)
    if not latest:
        raise RuntimeError("无法获取 tela 引擎最新版本（GitHub API 与代理均失败）")
    assets = latest.get("assets") or []
    asset = next((a for a in assets if a.get("name") == ENGINE_ASSET), None) \
        or next((a for a in assets if "windows-x86_64-cu134" in str(a.get("name", "")) and str(a.get("name", "")).endswith(".zip")), None) \
        or next((a for a in assets if "windows-x86_64" in str(a.get("name", "")) and str(a.get("name", "")).endswith(".zip")), None)
    if not asset:
        raise RuntimeError("tela 发行版中未找到 Windows x86_64 引擎包")
    url = asset["browser_download_url"]
    label = asset["name"]
    with _lock:
        _INSTALL_STATE["detail"] = "测速选择最快下载通道…"
    mirrors = _probe_mirrors(url)
    with _lock:
        _INSTALL_STATE["detail"] = "读取远端包目录… · " + _mirror_tag(mirrors[0])
    total_size = int(asset.get("size") or 0)
    if total_size < 1024:
        raise RuntimeError("远端包大小未知")
    entries, probe_tag = _remote_zip_entries(url, mirrors, total_size)
    root = Path(install_dir)
    bin_dir = root / "bin"
    todo = [e for e in entries if not e["name"].endswith("/") and not _local_file_ok(root / e["name"], e)]
    need_total = sum(e["csize"] for e in todo)
    skip_mb = (sum(e["csize"] for e in entries) - need_total) / 1048576
    with _lock:
        _INSTALL_STATE["detail"] = "增量升级 · 跳过已缓存 %.1f MB · %s" % (skip_mb, probe_tag)

    exe = bin_dir / "tela.exe"
    backup = bin_dir / "tela.exe.bak"
    if exe.is_file() and not backup.is_file():
        shutil.copy2(str(exe), str(backup))
    if need_total > 0:
        got = [0]
        g_lock = threading.Lock()

        def progress(delta):
            with g_lock:
                got[0] += delta
                with _lock:
                    _INSTALL_STATE["percent"] = min(99, int(got[0] * 100 / need_total))
                    _INSTALL_STATE["detail"] = "增量升级 · %s · %.1f/%.1f MB · %s（跳过 %.0f MB）" % (
                        label, got[0] / 1048576, need_total / 1048576, probe_tag, skip_mb)

        def fetch_entry(ent):
            name = ent["name"]
            if name.startswith("/") or "\\" in name or ".." in name.split("/"):
                raise RuntimeError("非法包内路径：" + name)
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            lho = ent["local_off"]
            lh_end = min(total_size - 1, lho + 30 + ent["nlen"] + ent["elen"] + 256)
            lh = _range_stream(url, mirrors, lho, lh_end, collect=True)
            if lh[:4] != b"PK\x03\x04":
                raise RuntimeError("压缩包本地头损坏：" + name)
            ln, le = struct.unpack("<HH", lh[26:30])
            data_off = lho + 30 + ln + le
            csize = ent["csize"]
            comp_tmp = target.with_name(target.name + ".avcomp")
            map_tmp = comp_tmp.with_name(comp_tmp.name + ".map")
            done = set()
            if comp_tmp.is_file() and comp_tmp.stat().st_size == csize and map_tmp.is_file():
                try:
                    done = set(json.loads(map_tmp.read_text(encoding="utf-8")))
                except Exception:
                    done = set()
            else:
                with open(comp_tmp, "wb") as f:
                    f.truncate(csize)
                done = set()
            blk = 2 * 1024 * 1024
            blocks = []
            pos = data_off
            idx = 0
            while pos < data_off + csize:
                end = min(data_off + csize - 1, pos + blk - 1)
                if idx not in done:
                    blocks.append((idx, pos, end))
                pos = end + 1
                idx += 1
            map_lock = threading.Lock()

            def get_block(item):
                idx, s, e = item
                want = e - s + 1
                order = mirrors[idx % len(mirrors):] + mirrors[:idx % len(mirrors)]
                data = b""
                for _ in range(2):
                    try:
                        data = _range_stream(url, order, s, e, collect=True)
                        if len(data) == want:
                            break
                    except Exception:
                        pass
                if len(data) != want:
                    raise RuntimeError("分块下载失败：%s @%d" % (name, s))
                with open(comp_tmp, "r+b") as f:
                    f.seek(s - data_off)
                    f.write(data)
                progress(len(data))
                with map_lock:
                    done.add(idx)
                    map_tmp.write_text(json.dumps(sorted(done)), encoding="utf-8")

            if blocks:
                with ThreadPoolExecutor(max_workers=8) as ex:
                    list(ex.map(get_block, blocks))
            tmp = target.with_name(target.name + ".avtmp")
            crc = 0
            size = 0
            dec = zlib.decompressobj(-15) if ent["method"] == 8 else None
            try:
                with open(comp_tmp, "rb") as src, open(tmp, "wb") as out:
                    while True:
                        ch = src.read(262144)
                        if not ch:
                            break
                        res = dec.decompress(ch) if dec else ch
                        if res:
                            out.write(res)
                            crc = zlib.crc32(res, crc)
                            size += len(res)
                    if dec:
                        res = dec.flush()
                        if res:
                            out.write(res)
                            crc = zlib.crc32(res, crc)
                            size += len(res)
                if size != ent["usize"] or (crc & 0xFFFFFFFF) != ent["crc"]:
                    raise RuntimeError("文件校验失败：" + name)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink()
                for p in (comp_tmp, map_tmp):
                    if p.exists():
                        p.unlink()

        with ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(fetch_entry, todo))
    (bin_dir / "tela.version").write_text(str(latest.get("tag_name") or "").lstrip("vV"), encoding="utf-8")
    with _lock:
        _INSTALL_STATE["proxy"] = "增量 · " + probe_tag
        _INSTALL_STATE["done"].append("tela 引擎 %s → %s（跳过 %.0f MB）" % (
            latest.get("tag_name"), bin_dir, skip_mb))
