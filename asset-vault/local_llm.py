"""本地 GGUF 大模型提示词引擎（复用 ComfyUI 内置 Python + llama_cpp）。

对外提供 OpenAI 兼容端点 http://127.0.0.1:8090/v1，
AssetVault 与本机的 H3 Desktop 都可直接接入。
"""
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
PORT = 8090
BASE = "http://127.0.0.1:%d" % PORT
FALLBACK_COMFY = Path(r"E:\soft\ComfyUI_windows_portable\ComfyUI")
SYS_IMAGE = (
    "你是 AI 绘画提示词工程师。把用户想法扩写成专业绘图提示词。\n"
    "只输出纯文本，禁止 Markdown 代码块、禁止解释和客套话。\n"
    "第一行：【正向提示词】主体外观、动作、场景、镜头、光线、质感、氛围，逗号分隔短语连成一段，中文。\n"
    "第二行：【负面提示词】低画质、模糊、畸变、多余肢体、文字、水印等，逗号分隔。\n"
    "输出语言：简体中文，专业摄影/光影术语可保留英文。参考画风：%s。不要生成其他标题。"
)
SYS_SHEET = (
    "你是角色设定图提示词工程师。把角色描述扩写成三视图/四视图设定图提示词。\n"
    "只输出纯文本，禁止 Markdown 代码块、禁止解释。\n"
    "第一行：【正向提示词】包含正面/侧面/背面视图约束、统一角色特征、服装配饰细节、中性站姿、纯色背景、全身构图。\n"
    "第二行：【负面提示词】畸变、五官不一致、多头、多余肢体、文字、水印、复杂背景。\n"
    "视图数：%d 视图。中文输出。"
)
_lock = threading.RLock()
_proc = None


def _comfy_root(state=None):
    gs = (state or {}).get("genSettings") or {}
    root = gs.get("root") or ""
    if root and (Path(root) / "models" / "LLM").is_dir():
        return Path(root)
    return FALLBACK_COMFY if (FALLBACK_COMFY / "models" / "LLM").is_dir() else None


def detect(state=None):
    root = _comfy_root(state)
    models = []
    if root:
        models = sorted(str(p) for p in (root / "models" / "LLM").glob("*.gguf"))
    py = ""
    if root:
        for cand in (root.parent / "python_embeded" / "python.exe",
                     root.parent / "python_embedded" / "python.exe"):
            if cand.is_file():
                py = str(cand)
                break
    health = {}
    try:
        r = httpx.get(BASE + "/health", timeout=0.8)
        if r.status_code == 200:
            health = r.json()
    except Exception:
        pass
    return {
        "available": bool(models and py),
        "models": models,
        "defaultModel": models[0] if models else "",
        "embeddedPython": py,
        "base": BASE + "/v1",
        "running": bool(health.get("ok")),
        "loadedModel": health.get("model") or "",
        "serverScript": str(HERE / "llm_server.py"),
        "pid": _proc.pid if _proc and _proc.poll() is None else 0,
    }


def start(state=None, model="", n_gpu_layers=99, n_ctx=8192):
    d = detect(state)
    if d["running"]:
        return {"ok": True, "already": True, "detect": d}
    if not d["available"]:
        return {"ok": False, "error": "未找到 ComfyUI 内置 Python 或 models/LLM/*.gguf 模型", "detect": d}
    mp = model or d["defaultModel"]
    if not Path(mp).is_file():
        return {"ok": False, "error": "模型文件不存在: " + mp, "detect": d}
    with _lock:
        global _proc
        if _proc and _proc.poll() is None:
            _proc.terminate()
            _proc = None
        log = HERE / "data" / "local_llm.log"
        log.parent.mkdir(exist_ok=True)
        cmd = [d["embeddedPython"], str(HERE / "llm_server.py"),
               "--model", mp, "--port", str(PORT),
               "--n-gpu-layers", str(n_gpu_layers), "--n-ctx", str(n_ctx)]
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            with open(log, "ab") as lf:
                lf.write(("\n=== START %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S")).encode())
                _proc = subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env,
                                         creationflags=0x08000000)
        except Exception as e:
            return {"ok": False, "error": "启动失败: %s" % e, "detect": d}
        t0 = time.time()
        while time.time() - t0 < 90:
            if _proc.poll() is not None:
                tail = ""
                try:
                    tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]
                    tail = "\n".join(tail)
                except Exception:
                    pass
                return {"ok": False, "error": "本地模型进程退出: " + tail[-600:], "detect": d}
            try:
                r = httpx.get(BASE + "/health", timeout=0.6)
                if r.status_code == 200 and r.json().get("ok"):
                    return {"ok": True, "elapsed": round(time.time() - t0, 1), "detect": detect(state)}
            except Exception:
                pass
            time.sleep(0.4)
        return {"ok": False, "error": "模型加载超时（90 秒），请查看 data/local_llm.log", "detect": d}


def _listening_pid():
    """查找占用 8090 端口的进程（兼容服务重启后遗留的孤立模型进程）。"""
    try:
        out = subprocess.check_output(["netstat", "-ano", "-p", "TCP"],
                                      text=True, errors="replace", timeout=5)
    except Exception:
        return 0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[1].endswith(":%d" % PORT) and parts[3].upper() == "LISTENING":
            try:
                pid = int(parts[4])
                return 0 if pid == os.getpid() else pid
            except ValueError:
                pass
    return 0


def stop():
    global _proc
    with _lock:
        if _proc and _proc.poll() is None:
            _proc.terminate()
            try:
                _proc.wait(timeout=5)
            except Exception:
                _proc.kill()
        _proc = None
        pid = _listening_pid()
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    return {"ok": True, "detect": detect()}


def chat(messages, max_tokens=768, temperature=0.7):
    try:
        r = httpx.post(BASE + "/v1/chat/completions",
                       json={"messages": messages, "max_tokens": max_tokens,
                             "temperature": temperature, "enable_thinking": False},
                       timeout=180.0)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]
    except Exception as e:
        raise RuntimeError("本地模型调用失败: %s" % e)


def _split_pos_neg(text):
    text = re.sub(r"^```(?:text|markdown)?\s*|\s*```$", "", text.strip()).strip()
    pos, neg = text, ""
    m = re.search(r"【负面提示词】|负面提示词[:：]|Negative\s*[:：]", text, re.I)
    if m:
        pos = text[:m.start()]
        neg = text[m.end():]
        neg = re.sub(r"^[\s\n]+", "", neg)
    pos = re.sub(r"^【正向提示词】|正向提示词[:：]|Positive\s*[:：]", "", pos.strip(), flags=re.I).strip()
    neg = re.split(r"【(?:视图数|中文输出|输出语言|参考画风)】", neg)[0].strip(" ，,。\n")
    return pos.strip(), neg.strip()


def generate_prompt(text, kind="image", style="写实电影", views=3):
    system = (SYS_SHEET % views) if kind == "sheet" else (SYS_IMAGE % style)
    out = chat([{"role": "system", "content": system},
                {"role": "user", "content": text}], max_tokens=640, temperature=0.7)
    pos, neg = _split_pos_neg(out)
    if not pos:
        raise RuntimeError("本地模型返回空提示词")
    return {"ok": True, "prompt": pos, "negative_prompt": neg,
            "engine": "本地 Qwen3.5-9B (llama.cpp)", "offline": False, "local": True}
