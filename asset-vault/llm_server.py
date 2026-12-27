"""本地 GGUF 模型的 OpenAI 兼容端点（用 ComfyUI 内置 python 运行）。

只依赖 llama_cpp / fastapi / uvicorn，均在 ComfyUI 内置环境中已有。
Qwen3.5 默认输出 <think> 思考块，通过 assistant_prefill 注入空 think 块关闭，
保证提示词结果干净、不浪费 token。
"""
import argparse
import json
import re
import sys
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import uvicorn

from llama_cpp import Llama

app = FastAPI()
MODEL = None
MODEL_PATH = ""
MODEL_NAME = ""

SYSTEM_DEFAULT = (
    "你是 AI 绘画与视频生成的资深提示词工程师。根据用户想法输出可直接用于生成的专业提示词。\n"
    "规则：\n"
    "1. 只输出纯文本，禁止 Markdown 代码块、禁止解释、禁止客套话。\n"
    "2. 第一行写【正向提示词】：主体外观、动作、场景、镜头、光线、质感、氛围，用逗号分隔的短语连成一段，中文即可。\n"
    "3. 第二行写【负面提示词】：低画质、模糊、畸变、多余肢体、文字、水印等，逗号分隔。\n"
    "4. 强调真实物理质感与电影级光影，不要生成方括号标签以外的新标题。"
)


def _strip_think(s):
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S)
    s = re.sub(r"^\s*Thinking Process:.*?(?=\S)", "", s, flags=re.S)
    return s.strip()


def _chat(messages, max_tokens=768, temperature=0.7, disable_thinking=True):
    msgs = [{"role": m.get("role", "user"), "content": m.get("content", "")} for m in messages]
    prefill = False
    if disable_thinking:
        # Qwen3.5 chat_template: enable_thinking=false 时插入 <think>\n\n</think>\n\n
        msgs.append({"role": "assistant", "content": "<think>\n\n</think>\n\n"})
        prefill = True
    r = MODEL.create_chat_completion(
        messages=msgs,
        max_tokens=max_tokens,
        temperature=temperature,
        stop=["<|im_end|>"],
        assistant_prefill=prefill,
    )
    return _strip_think(r["choices"][0]["message"]["content"])


@app.get("/health")
def health():
    return {"ok": MODEL is not None, "model": MODEL_NAME, "path": MODEL_PATH}


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": MODEL_NAME, "object": "model", "owned_by": "local"}]}


@app.post("/v1/chat/completions")
async def chat_completions(req: dict):
    if MODEL is None:
        return JSONResponse({"error": "模型未加载"}, status_code=503)
    messages = req.get("messages") or []
    if not messages:
        return JSONResponse({"error": "messages 不能为空"}, status_code=400)
    if messages[0].get("role") != "system":
        messages = [{"role": "system", "content": SYSTEM_DEFAULT}] + messages
    # 默认关闭思考；仅显式 enable_thinking=True 才允许输出 <think>
    disable = req.get("enable_thinking", False) is not True
    # H3 Desktop 的 prompt_engine 不传 enable_thinking，默认关闭思考以避免污染结构
    content = _chat(
        messages,
        max_tokens=int(req.get("max_tokens") or 768),
        temperature=float(req.get("temperature") if req.get("temperature") is not None else 0.7),
        disable_thinking=disable,
    )
    return {
        "id": "chatcmpl-local",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.get("model") or MODEL_NAME,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {},
    }


def main():
    global MODEL, MODEL_PATH, MODEL_NAME
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--n-gpu-layers", type=int, default=99)
    ap.add_argument("--n-ctx", type=int, default=8192)
    a = ap.parse_args()
    MODEL_PATH = a.model
    MODEL_NAME = a.model.split("\\")[-1].split("/")[-1]
    t0 = time.time()
    MODEL = Llama(model_path=a.model, n_ctx=a.n_ctx, n_gpu_layers=a.n_gpu_layers, verbose=False)
    print("LOCAL_LLM_READY model=%s sec=%.1f" % (MODEL_NAME, time.time() - t0), flush=True)
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
