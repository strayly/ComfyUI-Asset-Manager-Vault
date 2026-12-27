# -*- coding: utf-8 -*-
"""本机 ComfyUI 与 tela 引擎服务的启动 / 终止 / 重启（严格白名单，异步任务 + 状态查询）。"""
import os
import re
import time
import copy
import socket
import shutil
import threading
import subprocess
from pathlib import Path

import httpx
import psutil

import gpu
import comfy
import generate
import tela_video

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
LOCK = threading.RLock()
_JOBS = {}
_COMFY_PROC = None
_MANUAL_STOP = {"tela": False, "comfy": False}


def is_manual_stop(kind):
    return bool(_MANUAL_STOP.get(kind))


def clear_manual_stop(kind):
    _MANUAL_STOP[kind] = False


def _job_public(job):
    if not job:
        return None
    return {"kind": job["kind"], "action": job["action"], "running": job["running"],
            "phase": job["phase"], "detail": job["detail"], "error": job["error"],
            "elapsed": int(time.time() - job["t0"])}


def _proc_info(pid):
    try:
        p = psutil.Process(pid)
        return {"pid": pid, "started": int(p.create_time()),
                "cmd": " ".join(p.cmdline())[:260]}
    except Exception:
        return {"pid": pid, "started": 0, "cmd": ""}


def _kill_pid(pid):
    try:
        p = psutil.Process(pid)
        p.terminate()
        try:
            p.wait(timeout=3)
        except psutil.TimeoutExpired:
            p.kill()
            p.wait(timeout=2)
        return True
    except psutil.NoSuchProcess:
        return True
    except Exception:
        return False


def _comfy_cmd(state):
    """由 genSettings.root 推导 ComfyUI 启动命令；返回 (cmd, cwd, log)。"""
    cfg = generate._cfg_from_state(state or {})
    raw_root = str(cfg.get("root") or "").strip().strip('"').rstrip("\\/")
    root = Path(raw_root) if raw_root else None
    if root is None:
        return None, None, ""
    if (root / "main.py").is_file():
        cwd = root.parent
        main_rel = "ComfyUI/main.py"
    elif (root / "ComfyUI" / "main.py").is_file():
        cwd = root
        main_rel = "ComfyUI/main.py"
    else:
        return None, None, ""
    py = cwd / "python_embeded" / "python.exe"
    if not py.is_file():
        py = shutil.which("python") or shutil.which("python3")
    if not py:
        return None, None, ""
    # 与本机 run_nvidia_gpu.bat 的关键参数保持一致
    cmd = [str(py), "-s", main_rel, "--windows-standalone-build",
           "--disable-xformers", "--reserve-vram", "1"]
    return cmd, str(cwd), str(cwd / "ComfyUI" / "main.py")


def _comfy_ping(base):
    try:
        with httpx.Client(timeout=2.0) as c:
            r = c.get((base or "http://127.0.0.1:8188").rstrip("/") + "/system_stats")
            if r.status_code == 200:
                j = r.json()
                return j if isinstance(j, dict) else {"ok": True}
    except Exception:
        pass
    return None


def _tela_ping(base):
    try:
        with httpx.Client(timeout=2.0) as c:
            r = c.get((base or "http://127.0.0.1:17860").rstrip("/") + "/health")
            if r.status_code == 200:
                j = r.json()
                if isinstance(j, dict) and j.get("status") == "ok":
                    return j
    except Exception:
        pass
    return None


def _log_tail(path, n=10):
    try:
        return "\n".join(Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[-n:])
    except Exception:
        return ""


def status():
    targets = gpu._targets()
    tela_procs = [p for p in targets if p["kind"] == "tela_serve"]
    comfy_procs = [p for p in targets if p["kind"] == "comfyui"]
    tela_base = ""
    tela_health = _tela_ping(tela_video._base_cache.get("base") or "http://127.0.0.1:17860")
    if tela_health:
        tela_base = tela_video._base_cache.get("base") or "http://127.0.0.1:17860"
    else:
        for host in ("http://127.0.0.1:17860", "http://127.0.0.1:17861", "http://127.0.0.1:17862"):
            tela_health = _tela_ping(host)
            if tela_health:
                tela_base = host
                break
    comfy_health = _comfy_ping("http://127.0.0.1:8188")
    with LOCK:
        jobs = {k: _job_public(v) for k, v in _JOBS.items()}
    tp = _proc_info(tela_procs[0]["pid"]) if tela_procs else {}
    cp = _proc_info(comfy_procs[0]["pid"]) if comfy_procs else {}
    if not tela_health and tela_procs:
        m = re.search(r"127\.0\.0\.1:(\d+)", tela_procs[0].get("cmd") or "")
        if m:
            host = "http://127.0.0.1:" + m.group(1)
            tela_health = _tela_ping(host)
            if tela_health:
                tela_base = host
    return {
        "ok": True,
        "tela": {
            "kind": "tela",
            "running": bool(tela_procs or tela_health),
            "ready": bool(tela_health and tela_health.get("ready")),
            "pid": tp.get("pid"),
            "base": tela_base,
            "version": str(tela_health.get("version") or "") if tela_health else "",
            "started": tp.get("started", 0),
            "manualStop": is_manual_stop("tela"),
        },
        "comfy": {
            "kind": "comfy",
            "running": bool(comfy_procs or comfy_health),
            "ready": bool(comfy_health),
            "pid": cp.get("pid"),
            "base": "http://127.0.0.1:8188" if comfy_health else "",
            "version": str(((comfy_health or {}).get("system") or {}).get("comfyui_version") or ""),
            "started": cp.get("started", 0),
            "manualStop": is_manual_stop("comfy"),
        },
        "jobs": jobs,
    }


def _stop_tela(job):
    _MANUAL_STOP["tela"] = True
    tela_video._auto_start["time"] = 0
    killed = []
    try:
        tela_video.stop_server()
    except Exception:
        pass
    for p in gpu._targets():
        if p["kind"] == "tela_serve" and _kill_pid(p["pid"]):
            killed.append(p["pid"])
    tela_video._base_cache.update(base="", time=0, miss=0)
    tela_video._det_cache.update(key="", time=0, data={})
    tela_video._serve_error = ""
    time.sleep(0.8)
    job["detail"] = "已终止 tela 引擎服务" + ("（PID %s）" % ", ".join(map(str, killed)) if killed else "")
    return {"ok": True, "killed": killed}


def _start_tela(state, job):
    global _MANUAL_STOP
    _MANUAL_STOP["tela"] = False
    tela_video._auto_start["time"] = 0
    job["detail"] = "正在拉起 tela.exe serve…"
    r = tela_video.ensure_server(state, force=False)
    if not r.get("ok"):
        return r
    tela_video._auto_start["time"] = time.time()
    job["detail"] = "tela 引擎服务已就绪：" + str(r.get("base") or "")
    return r


def _stop_comfy(job):
    global _COMFY_PROC
    _MANUAL_STOP["comfy"] = True
    killed = []
    for p in gpu._targets():
        if p["kind"] == "comfyui" and _kill_pid(p["pid"]):
            killed.append(p["pid"])
    if _COMFY_PROC is not None:
        try:
            if _COMFY_PROC.poll() is None:
                _COMFY_PROC.terminate()
        except Exception:
            pass
        _COMFY_PROC = None
    time.sleep(1.0)
    job["detail"] = "已终止 ComfyUI" + ("（PID %s）" % ", ".join(map(str, killed)) if killed else "")
    return {"ok": True, "killed": killed}


def _start_comfy(state, job):
    global _COMFY_PROC
    cfg = generate._cfg_from_state(state or {})
    base = cfg.get("base") or "http://127.0.0.1:8188"
    cmd, cwd, main_path = _comfy_cmd(state)
    if not cmd:
        return {"ok": False, "error": "未找到 ComfyUI 启动程序，请在「ComfyUI 桥接」填写正确的安装目录（含 ComfyUI/main.py）"}
    if _comfy_ping(base):
        _MANUAL_STOP["comfy"] = False
        job["detail"] = "ComfyUI 已在运行，直接复用"
        return {"ok": True, "base": base}
    log = HERE / "data" / "comfyui_start.log"
    log.parent.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    job["detail"] = "正在启动 ComfyUI（首次加载模型可能需要 30-120 秒）…"
    try:
        with open(log, "ab") as lf:
            lf.write(("\n=== START %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S")).encode())
            _COMFY_PROC = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT,
                                           cwd=cwd, env=env, creationflags=CREATE_NO_WINDOW)
    except Exception as e:
        return {"ok": False, "error": "启动 ComfyUI 失败：%s" % e}
    t0 = time.time()
    while time.time() - t0 < 240:
        if _COMFY_PROC.poll() is not None:
            tail = _log_tail(log, 14)
            return {"ok": False, "error": "ComfyUI 进程退出：" + (tail or "未知错误")[-600:]}
        h = _comfy_ping(base)
        if h:
            _MANUAL_STOP["comfy"] = False
            job["detail"] = "ComfyUI 已就绪：" + base
            return {"ok": True, "base": base, "elapsed": round(time.time() - t0, 1)}
        time.sleep(1.0)
    return {"ok": False, "error": "ComfyUI 启动超时（240 秒），请查看 data/comfyui_start.log"}


def _runner(kind, action, state):
    job = _JOBS.get(kind)
    if not job:
        return
    try:
        if action == "stop":
            r = _stop_tela(job) if kind == "tela" else _stop_comfy(job)
        elif action == "start":
            r = _start_tela(state, job) if kind == "tela" else _start_comfy(state, job)
        else:  # restart
            job["detail"] = "正在终止当前服务…"
            r = _stop_tela(job) if kind == "tela" else _stop_comfy(job)
            if not r.get("ok"):
                raise RuntimeError(r.get("error") or "终止服务失败")
            job["detail"] = "正在重新启动服务…"
            r = _start_tela(state, job) if kind == "tela" else _start_comfy(state, job)
        if not r.get("ok"):
            job["error"] = str(r.get("error") or "操作失败")
            job["phase"] = "error"
            job["detail"] = job["error"]
        else:
            job["phase"] = "done"
    except Exception as e:
        job["error"] = str(e)[:400]
        job["phase"] = "error"
        job["detail"] = job["error"]
    finally:
        job["running"] = False


def control(state, kind, action):
    if kind not in ("tela", "comfy"):
        return {"ok": False, "error": "未知服务类型"}
    if action not in ("start", "stop", "restart"):
        return {"ok": False, "error": "未知操作"}
    with LOCK:
        cur = _JOBS.get(kind)
        if cur and cur["running"]:
            return {"ok": False, "error": "%s 正在执行操作，请稍候" % ("tela" if kind == "tela" else "ComfyUI")}
        verb = {"start": "启动", "stop": "终止", "restart": "重启"}[action]
        job = {"kind": kind, "action": action, "running": True,
               "phase": "running", "detail": "准备%s服务…" % verb, "error": "", "t0": time.time()}
        _JOBS[kind] = job
        snap = copy.deepcopy(state or {})
    threading.Thread(target=_runner, args=(kind, action, snap), daemon=True).start()
    return {"ok": True, "job": _job_public(job)}
