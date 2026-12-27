# -*- coding: utf-8 -*-
"""GPU 显存状态与可安全释放的本地 AI 进程管理（严格白名单）。"""
import os
import subprocess
import time
import psutil

# 只识别明确属于本机 AI 工作流的进程，其余一律不暴露、不操作
_KINDS = {
    "comfyui": "ComfyUI",
    "studio": "H3 Desktop / Studio worker",
    "tela_serve": "tela 引擎服务",
    "local_llm": "本地提示词模型",
}


def _gpu_mem():
    info = {"name": "", "totalMB": 0, "usedMB": 0, "freeMB": 0}
    try:
        cp = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        parts = [x.strip() for x in (cp.stdout or "").splitlines()[0].split(",")]
        if len(parts) >= 4:
            info["name"] = parts[0]
            info["totalMB"], info["usedMB"], info["freeMB"] = (
                int(float(parts[1])), int(float(parts[2])), int(float(parts[3]))
            )
    except Exception:
        pass
    return info


def _proc_vram():
    """单进程显存占用；无管理员权限时 nvidia-smi 返回 N/A，返回空字典。"""
    out = {}
    try:
        cp = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid,used_gpu_memory",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        for line in (cp.stdout or "").splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) >= 2 and parts[0].isdigit():
                try:
                    out[int(parts[0])] = int(float(parts[1]))
                except ValueError:
                    pass
    except Exception:
        pass
    return out


def _classify(pid, name, cmdline):
    """返回 (kind, label) 或 None；AssetVault 自身与无关进程永远返回 None。"""
    if not pid or pid == os.getpid():
        return None
    cl = (cmdline or "").lower()
    nm = (name or "").lower()
    if not cl:
        return None
    # 保护 AssetVault 主服务
    if "asset-vault" in cl and "server.py" in cl:
        return None
    if "comfyui\\main.py" in cl or "comfyui/main.py" in cl or "run_nvidia_gpu.bat" in cl \
            or ("python_embeded" in cl and "comfyui" in cl):
        return "comfyui", _KINDS["comfyui"]
    if nm == "tela.exe" and " serve" in cl:
        return "tela_serve", _KINDS["tela_serve"]
    if "run_tela.py" in cl or "tela-h3-studio" in cl:
        return "studio", _KINDS["studio"]
    if "llm_server.py" in cl or ("llama" in cl and "8090" in cl):
        return "local_llm", _KINDS["local_llm"]
    return None


def _targets():
    vram = _proc_vram()
    items = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            info = p.info
            pid = info["pid"]
            cl = " ".join(info.get("cmdline") or [])
            hit = _classify(pid, info.get("name") or "", cl)
            if not hit:
                continue
            kind, label = hit
            cmd = " ".join((info.get("cmdline") or [])[1:]) or cl
            items.append({
                "pid": pid, "kind": kind, "label": label,
                "name": info.get("name") or "", "cmd": cmd[:220],
                "vramMB": vram.get(pid, 0),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    items.sort(key=lambda x: (x["kind"] != "comfyui", x["pid"]))
    return items


def status():
    return {"ok": True, "gpu": _gpu_mem(), "processes": _targets()}


def release(pids):
    """只释放当前白名单内且调用方显式指定的 PID，返回释放明细与显存变化。"""
    before = _gpu_mem()
    allowed = {p["pid"]: p for p in _targets()}
    released, failed = [], []
    for raw in pids or []:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        p = allowed.get(pid)
        if not p:
            failed.append({"pid": pid, "error": "不在可安全释放名单中"})
            continue
        try:
            proc = psutil.Process(pid)
            # 二次校验，防止进程退出后被系统复用同一 PID
            hit = _classify(pid, proc.name(), " ".join(proc.cmdline()))
            if not hit or hit[0] != p["kind"]:
                failed.append({"pid": pid, "error": "进程已变化，已跳过"})
                continue
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except psutil.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
            released.append({"pid": pid, "kind": p["kind"], "label": p["label"]})
        except psutil.NoSuchProcess:
            released.append({"pid": pid, "kind": p["kind"], "label": p["label"]})
        except Exception as e:
            failed.append({"pid": pid, "error": str(e)[:120]})
    time.sleep(1.2)
    after = _gpu_mem()
    if any(x["kind"] == "tela_serve" for x in released):
        try:
            import tela_video
            tela_video._proc = None
            tela_video._base_cache.update(base="", time=0)
            tela_video._auto_start["time"] = 0
        except Exception:
            pass
    return {
        "ok": True, "released": released, "failed": failed,
        "before": before, "after": after,
        "freedMB": max(0, after["freeMB"] - before["freeMB"]),
    }
