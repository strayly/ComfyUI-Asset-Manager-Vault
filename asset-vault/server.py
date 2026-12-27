"""AssetVault 本地服务：SQLite 持久化 + 本地磁盘扫描 + 缩略图 + ComfyUI 代理/归档。"""
import os
import sys
import asyncio
import json
import time
import sqlite3
import socket
import subprocess
import threading
import webbrowser
import mimetypes
import hashlib
import uuid
import re
from pathlib import Path
from datetime import datetime

from fastapi import FastAPI, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse, FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn
import httpx

import scanner
import comfy
import generate
import tela_video
import local_llm
import file_ops
import video_tools
import gpu
import services
import fs_watch

APP_VERSION = "1.0.0"
IS_FROZEN = getattr(sys, "frozen", False)


def resource_dir():
    if IS_FROZEN:
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def data_root():
    env = os.environ.get("ASSETVAULT_DATA")
    if env:
        base = Path(env)
        for sub in ("thumbs", "archived", "imports", "exports"):
            (base / sub).mkdir(parents=True, exist_ok=True)
        return base
    base = (Path(sys.executable).parent if IS_FROZEN else Path(__file__).resolve().parent) / "data"
    try:
        base.mkdir(parents=True, exist_ok=True)
        probe = base / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AssetVault" / "data"
        base.mkdir(parents=True, exist_ok=True)
    for sub in ("thumbs", "archived", "imports", "exports"):
        (base / sub).mkdir(exist_ok=True)
    return base


DATA = data_root()
THUMBS = DATA / "thumbs"
ARCHIVE = DATA / "archived"
IMPORTS = DATA / "imports"
EXPORTS = DATA / "exports"
DB_PATH = DATA / "assetvault.db"

_lock = threading.RLock()
_scan_state = {"running": False, "index": 0, "total": 0, "current": "", "phase": "idle"}


def root_asset_count(state, rid):
    """与前端筛选口径一致：主根或任一路径归属该根目录的资产都计入。"""
    return sum(1 for a in state.get("assets") or []
               if a.get("rootId") == rid or any(l.get("rootId") == rid for l in (a.get("locations") or [])))


def db():
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def init_db():
    con = db()
    try:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS state_store (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS assets (
          id TEXT PRIMARY KEY, name TEXT, kind TEXT, modality TEXT, roles TEXT,
          path TEXT, sha256 TEXT, size INTEGER, modified_at TEXT, indexed_at TEXT, tags TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_assets_sha ON assets(sha256);
        CREATE INDEX IF NOT EXISTS idx_assets_path ON assets(path);
        """)
        try:
            con.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
                id UNINDEXED, name, tags, notes, prompt, tokenize='trigram')""")
        except sqlite3.OperationalError:
            con.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
                id UNINDEXED, name, tags, notes, prompt)""")
        con.commit()
    finally:
        con.close()


def load_state():
    con = db()
    try:
        row = con.execute("SELECT value FROM state_store WHERE key='library'").fetchone()
        if row:
            s = json.loads(row[0])
            if isinstance(s, dict) and isinstance(s.get("assets"), list):
                return s
    except Exception:
        pass
    finally:
        con.close()
    return None


def save_state(s):
    s["_rev"] = int(s.get("_rev") or 0) + 1
    now = datetime.now().isoformat(timespec="seconds")
    con = db()
    try:
        with con:
            con.execute("INSERT INTO state_store(key,value,updated_at) VALUES('library',?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (json.dumps(s, ensure_ascii=False), now))
            con.execute("DELETE FROM assets")
            con.execute("DELETE FROM assets_fts")
            rows, fts = [], []
            for a in s.get("assets") or []:
                roles = ",".join(a.get("roles") or [])
                tags = ",".join(a.get("tags") or [])
                rows.append((a.get("id"), a.get("name"), a.get("kind"), a.get("modality"), roles,
                             a.get("path"), a.get("sha256"), a.get("size") or 0,
                             a.get("modifiedAt"), a.get("indexedAt"), tags))
                prompt = ((a.get("generation") or {}).get("prompt") or "")
                fts.append((a.get("id"), a.get("name") or "", tags, a.get("notes") or "", prompt))
            con.executemany("INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            con.executemany("INSERT INTO assets_fts(id,name,tags,notes,prompt) VALUES (?,?,?,?,?)", fts)
    finally:
        con.close()


def parse_tags(raw):
    if isinstance(raw, str):
        raw = re.split(r"[,，、\s]+", raw)
    out = []
    for x in (raw or []):
        t = str(x).strip().lstrip("#")
        if t and t not in out:
            out.append(t)
    return out


def norm_dir(p):
    return os.path.normcase(os.path.abspath(str(p or "")).rstrip("\\/"))


def under_dir(p, base):
    np, nb = norm_dir(p), norm_dir(base)
    return bool(nb) and (np == nb or np.startswith(nb + os.sep))


def root_effective_paths(r):
    """根目录实际参与扫描/监听的路径：配置了 paths 时以 paths 为准，否则用 path。"""
    ps = [str(x).strip() for x in (r.get("paths") or []) if str(x).strip()]
    raw = ps if ps else ([r.get("path", "")] if str(r.get("path") or "").strip() else [])
    return [os.path.abspath(x) for x in raw]


def cover_info(p, roots):
    """返回覆盖 p 的最具体 (根, 覆盖路径, 路径深度)；无覆盖返回 None。"""
    best = None
    for r in roots or []:
        if not r.get("enabled", True):
            continue
        for b in root_effective_paths(r):
            if under_dir(p, b):
                depth = len(norm_dir(b))
                if best is None or depth > best[2]:
                    best = (r, b, depth)
    return best


def dedup_roots(s):
    """消除索引目录的包含关系：已被父目录覆盖的子目录路径自动移除。"""
    roots = s.setdefault("roots", [])
    items = [(i, p) for i, r in enumerate(roots) for p in root_effective_paths(r)]
    dropped = set()
    for i, p in items:
        np = norm_dir(p)
        for j, q in items:
            nq = norm_dir(q)
            if i == j and p == q:
                continue
            if nq == np:
                if j < i:
                    dropped.add((i, p))
                    break
                continue
            if under_dir(p, q):
                dropped.add((i, p))
                break
    removed = []
    for i in range(len(roots) - 1, -1, -1):
        r = roots[i]
        if r.get("paths"):
            keep = [p for p in r["paths"] if (i, os.path.abspath(str(p).strip())) not in dropped]
            if keep:
                r["paths"] = keep
            else:
                removed.append(roots.pop(i))
        elif (i, os.path.abspath(str(r.get("path") or ""))) in dropped:
            removed.append(roots.pop(i))
    return removed


def relink_removed_roots(s, removed):
    """被去重的索引根移除后，把资产归属改挂到覆盖它的父索引根。"""
    if not removed:
        return
    roots = s.get("roots") or []
    for old in removed:
        cov = cover_info(old.get("path"), roots)
        if not cov:
            continue
        tid = cov[0]["id"]
        for a in s.get("assets") or []:
            if a.get("rootId") == old.get("id"):
                a["rootId"] = tid
            for l in a.get("locations") or []:
                if l.get("rootId") == old.get("id"):
                    l["rootId"] = tid


def comfy_label(p):
    name = os.path.basename(os.path.normpath(p)) or p
    return "ComfyUI · " + name


def make_root(path, label=None, typ="local", tags=None, comfy=False, **extra):
    r = {"id": scanner.uid(), "label": label or os.path.basename(str(path).rstrip("\\/")) or path,
         "path": os.path.abspath(path), "type": typ, "enabled": True,
         "lastScan": None, "assetCount": 0, "tags": list(tags or [])}
    if comfy:
        r["comfyDetected"] = True
    r.update(extra)
    return r


def relink_assets_to(s, old_id, mapping):
    """把旧索引根下的资产改挂到 mapping 中路径最具体的新根。"""
    if not mapping:
        return
    def pick(p):
        best = None
        for path, nid in mapping:
            if under_dir(p, path):
                if best is None or len(norm_dir(path)) > len(norm_dir(best[0])):
                    best = (path, nid)
        return best[1] if best else mapping[0][1]
    for a in s.get("assets") or []:
        if a.get("rootId") == old_id:
            a["rootId"] = pick(a.get("path") or "")
        for l in a.get("locations") or []:
            if l.get("rootId") == old_id:
                l["rootId"] = pick(l.get("path") or "")


def split_comfy_roots(s):
    """把旧版合并的 ComfyUI 多路径根拆为独立索引根（input/output/models/workflows 分开）。"""
    roots = s.setdefault("roots", [])
    changed = False
    for r in list(roots):
        if not r.get("paths"):
            continue
        detected = scanner.detect_comfy_dirs(r.get("path") or "")
        if not (r.get("comfyDetected") or detected.get("isComfy")):
            continue
        paths = root_effective_paths(r)
        if len(paths) < 2:
            continue
        mapping = [(p, scanner.uid()) for p in paths]
        relink_assets_to(s, r["id"], mapping)
        idx = roots.index(r)
        roots.remove(r)
        for i, (p, nid) in enumerate(mapping):
            new = make_root(p, comfy_label(p), "comfy", r.get("tags"), True, lastScan=r.get("lastScan"), comfyChild=True)
            new["id"] = nid
            if r.get("assetDirs"):
                new["assetDirs"] = r["assetDirs"]
            roots.insert(idx + i, new)
        changed = True
    return changed


def ensure_output_setting(s):
    """默认输出目录独立存于 state.outputDir，并确保它已被某个索引目录覆盖。"""
    roots = s.setdefault("roots", [])
    legacy = [r for r in roots if r.get("type") == "default_output" or r.get("locked")]
    if legacy and not s.get("outputDir"):
        s["outputDir"] = legacy[0].get("path") or str(ARCHIVE)
    for r in legacy:
        roots.remove(r)
    split_comfy_roots(s)
    out = str(s.get("outputDir") or ARCHIVE).strip().strip('"')
    if not os.path.isabs(out):
        out = str(ARCHIVE)
    s["outputDir"] = os.path.abspath(out)
    relink_removed_roots(s, dedup_roots(s))
    cov = cover_info(s["outputDir"], roots)
    if not cov:
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        try:
            os.makedirs(s["outputDir"], exist_ok=True)
        except OSError:
            s["outputDir"] = str(ARCHIVE)
        new = {"id": "default_output", "label": "素材输出", "path": s["outputDir"],
               "type": "output", "enabled": True, "lastScan": None, "assetCount": 0,
               "tags": [], "autoForOutput": True}
        roots.insert(0, new)
        cov = (new, s["outputDir"], len(norm_dir(s["outputDir"])))
    elif cov[0].get("id") != "default_output":
        target = cov[0]["id"]
        for a in s.get("assets") or []:
            if a.get("rootId") == "default_output":
                a["rootId"] = target
            for l in a.get("locations") or []:
                if l.get("rootId") == "default_output":
                    l["rootId"] = target
    return s["outputDir"], cov


def output_dir(state=None):
    """默认素材输出目录：独立设置 state.outputDir，缺省回退 data/archived。"""
    s = state if state is not None else get_state()
    p = s.get("outputDir") or str(ARCHIVE)
    try:
        path = Path(os.path.abspath(p))
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        return ARCHIVE


def get_state():
    s = load_state()
    fresh = s is None
    if fresh:
        s = scanner.default_state()
    for k, v in scanner.default_state().items():
        s.setdefault(k, v)
    ensure_output_setting(s)
    if fresh:
        s["_fresh"] = True
    return s


app = FastAPI(title="AssetVault", version=APP_VERSION)
WEB = resource_dir() / "web"
if (WEB / "index.html").exists():
    app.mount("/static", StaticFiles(directory=str(WEB)), name="static")


@app.get("/")
def index():
    f = WEB / "index.html"
    if not f.exists():
        return Response("<h1>AssetVault</h1><p>web/index.html 缺失</p>", media_type="text/html")
    return FileResponse(str(f), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/api/health")
def health():
    with _lock:
        out = str(output_dir(get_state()))
    return {"ok": True, "version": APP_VERSION, "dataDir": str(DATA),
            "archiveDir": str(ARCHIVE), "outputDir": out, "thumbsDir": str(THUMBS), "frozen": IS_FROZEN}


@app.get("/api/state")
def api_state():
    with _lock:
        return get_state()


@app.put("/api/state")
async def api_put_state(req: Request):
    from starlette.requests import ClientDisconnect
    try:
        body = await req.json()
    except ClientDisconnect:
        return {"ok": False, "disconnected": True}
    if not isinstance(body, dict) or not isinstance(body.get("assets"), list):
        return JSONResponse({"ok": False, "error": "invalid state"}, status_code=400)
    with _lock:
        cur = get_state()
        cur_rev = int(cur.get("_rev") or 0)
        bref = body.get("_rev")
        if cur_rev and (bref is None or int(bref or 0) < cur_rev):
            return JSONResponse({"ok": False, "stale": True, "state": cur}, status_code=409)
        body["_rev"] = cur.get("_rev") or 0
        if not body.get("outputDir") and cur.get("outputDir"):
            body["outputDir"] = cur["outputDir"]
        ensure_output_setting(body)
        save_state(body)
    return {"ok": True, "rev": body["_rev"]}


H3DESKTOP_LIBRARY = r"D:\work\WorkBuddy\spaces\2026_11_17_10-08-36\h3desktop\prompt_library.json"


def _h3_template_title(text, mode=""):
    """从 H3 Desktop 的长提示词提取可读标题；未命中规则时取首行截断。"""
    t = (text or "").strip()
    rules = [
        ("<Picutre 2>的人物头发", "换发换脸 · 半身照（i2i）"),
        ("Exactly 8 panels", "8 宫格角色设定（4×2）"),
        ("3 列 2 行的六宫格", "六宫格头部参考图"),
        ("<Picture 1> 是主角人物身材", "换装 · 江边公园全身照"),
        ("<Picture 1> 是主角人物身份", "古风街景 · 全身照"),
        ("character design sheet", "角色三视图 / 设计表"),
        ("年轻东亚女生，圆润杏眼", "直播唱歌 · 清爽人像"),
        ("真实人像摄影，一位年轻成年东亚女性", "写实人像 · 白黑穿搭"),
        ("极具电影感和高级魅惑氛围", "电影感 · 沙发人像"),
        ("<Picture 1> 是人物身份", "公园草坪 · 全身照"),
    ]
    for needle, title in rules:
        if needle in t:
            return title
    first = (t.splitlines() or [""])[0].strip() or "H3 Desktop 模板"
    if len(first) > 36:
        first = first[:36] + "…"
    return first + (" · " + mode.upper() if mode else "")


@app.post("/api/import/h3desktop-prompts")
async def api_import_h3desktop_prompts(req: Request):
    """把 H3 Desktop 手动保存的 prompt_library.json 合并进 AssetVault 提示词库（幂等）。"""
    try:
        body = await req.json()
    except Exception:
        body = {}
    src = Path(str(body.get("path") or H3DESKTOP_LIBRARY)).expanduser()
    if not src.is_file():
        return JSONResponse({"ok": False, "error": "找不到 H3 Desktop 提示词库：" + str(src)}, status_code=404)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
        records = data.get("records") if isinstance(data, dict) else data
        if not isinstance(records, list):
            raise ValueError("records 不是数组")
    except Exception as e:
        return JSONResponse({"ok": False, "error": "解析失败：" + str(e)}, status_code=400)

    with _lock:
        s = get_state()
        prompts = list(s.get("prompts") or [])
        seen_src = {p.get("sourceId") for p in prompts if p.get("sourceId")}
        seen_text = {(p.get("positive") or "").strip() for p in prompts}
        converted = []
        skipped = 0
        for rec in records:
            if not isinstance(rec, dict) or not (rec.get("prompt") or "").strip():
                continue
            rid = str(rec.get("id") or "")
            sid = "h3desktop:" + rid if rid else ""
            pos = str(rec.get("prompt") or "").strip()
            if (sid and sid in seen_src) or pos in seen_text:
                skipped += 1
                continue
            prm = rec.get("params") or {}
            w, h = prm.get("width"), prm.get("height")
            mode = str(rec.get("mode") or "")
            family = str(rec.get("family") or "")
            tags = ["H3Desktop"] + [x for x in (mode, family) if x]
            ts = rec.get("ts")
            try:
                updated = datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
            except Exception:
                updated = datetime.now().isoformat(timespec="seconds")
            item = {
                "id": "h3dt_" + (rid or uuid.uuid4().hex[:12]),
                "sourceId": sid,
                "title": _h3_template_title(pos, mode),
                "positive": pos,
                "negative": str(rec.get("negative_prompt") or "").strip(),
                "tags": tags,
                "params": {
                    "sampler": "",
                    "steps": prm.get("steps", ""),
                    "cfg": prm.get("cfg", ""),
                    "size": ("%sx%s" % (w, h)) if w and h else "",
                    "seed": prm.get("seed", ""),
                    "model": str(prm.get("model") or ""),
                },
                "linked": [],
                "favorite": False,
                "updatedAt": updated,
            }
            converted.append(item)
            if sid:
                seen_src.add(sid)
            seen_text.add(pos)
        if converted:
            s["prompts"] = converted + prompts
            save_state(s)
    return {"ok": True, "imported": len(converted), "skipped": skipped,
            "total": len(records), "source": str(src),
            "titles": [p["title"] for p in converted]}


@app.get("/api/scan/status")
def api_scan_status():
    return _scan_state


@app.post("/api/comfy-dirs")
async def api_comfy_dirs(req: Request):
    """检测是否为 ComfyUI 安装目录，并返回其配置的模型/输出/用户工作流目录。"""
    body = await req.json()
    path = (body.get("path") or "").strip().strip('"')
    return scanner.detect_comfy_dirs(path)


@app.post("/api/roots")
async def api_add_root(req: Request):
    body = await req.json()
    label = (body.get("label") or "").strip()
    path = (body.get("path") or "").strip().strip('"')
    paths = [os.path.abspath(str(x).strip().strip('"')) for x in (body.get("paths") or []) if str(x).strip()]
    paths = [p for p in dict.fromkeys(paths) if os.path.isdir(p)]
    tags = parse_tags(body.get("tags"))
    if not path or not os.path.isdir(path):
        return JSONResponse({"ok": False, "error": "目录不存在：" + path}, status_code=400)
    targets = paths or [path]
    with _lock:
        s = get_state()
        covers = [cover_info(p, s["roots"]) for p in targets]
        uncovered = [p for p, c in zip(targets, covers) if not c]
        if not uncovered:
            names = sorted(set((c[0].get("label") or c[0].get("path") or "") for c in covers if c))
            return {"ok": True, "skipped": True, "root": covers[0][0],
                    "message": "该目录已被父索引目录「%s」覆盖，无需重复添加" % "、".join(names)}
        detected = scanner.detect_comfy_dirs(path)
        created = []
        if paths and detected.get("isComfy"):
            # ComfyUI 的 input / output / models / workflows 各自作为独立索引目录
            asset_dirs = {g["key"]: g["paths"] for g in detected.get("groups") or []}
            for p in uncovered:
                nr = make_root(p, comfy_label(p), "comfy", tags, True, assetDirs=asset_dirs, comfyChild=True)
                s["roots"].append(nr)
                created.append(nr)
        else:
            exist = next((r for r in s["roots"] if os.path.normcase(os.path.abspath(r["path"])) == os.path.normcase(os.path.abspath(path))), None)
            if exist:
                root = exist
                if "tags" in body:
                    root["tags"] = tags
            else:
                root = make_root(path, label or None, "local", tags, False)
                s["roots"].append(root)
            created.append(root)
        if detected.get("isComfy"):
            inst = next((x for x in (s.get("instances") or []) if x.get("id") == "c1"), None)
            if inst:
                by_key = {g["key"]: g["paths"][0] for g in detected.get("groups") or [] if g.get("paths")}
                if detected.get("modelsRoot"):
                    inst["modelsRoot"] = detected["modelsRoot"]
                if detected.get("outputDir"):
                    inst["outputDir"] = detected["outputDir"]
                if detected.get("inputDir"):
                    inst["inputDir"] = detected["inputDir"]
                if by_key.get("workflows"):
                    inst["workflowsDir"] = by_key["workflows"]
        relink_removed_roots(s, dedup_roots(s))
        ensure_output_setting(s)
        roots_out = []
        for p in uncovered:
            c = cover_info(p, s["roots"])
            if c and c[0] not in roots_out:
                roots_out.append(c[0])
        save_state(s)
    return {"ok": True, "roots": roots_out, "root": roots_out[0] if roots_out else created[0], "state": s}


@app.post("/api/roots/output")
async def api_set_output_root(req: Request):
    """修改默认素材输出目录（独立设置）；自动确保该目录已被索引目录覆盖。"""
    body = await req.json()
    path = str(body.get("path") or "").strip().strip('"')
    if not path:
        return JSONResponse({"ok": False, "error": "请填写输出目录路径"}, status_code=400)
    path = os.path.abspath(path)
    if len(path) < 4 or os.path.normcase(path.rstrip("\\/")) in (os.path.normcase(os.path.dirname(path)),):
        return JSONResponse({"ok": False, "error": "输出目录不能是盘符根目录或系统根"}, status_code=400)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return JSONResponse({"ok": False, "error": "无法创建目录 %s：%s" % (path, e)}, status_code=400)
    with _lock:
        s = get_state()
        for r in s["roots"]:
            if r.get("autoForOutput") and norm_dir(r.get("path")) != norm_dir(path):
                r.pop("autoForOutput", None)
                r["label"] = os.path.basename(r["path"].rstrip("\\/")) or r["path"]
        s["outputDir"] = path
        out, cov = ensure_output_setting(s)
        r = cov[0]
        r["lastScan"] = None
        save_state(s)
    scanning = False
    if not _scan_state.get("running"):
        _scan_state.update(running=True, index=0, total=0, current="", phase="scan")
        scanning = True
        threading.Thread(target=_scan_worker, args=([(r["id"], cov[1])], False), daemon=True).start()
    return {"ok": True, "path": out, "root": r, "state": s, "scanning": scanning}


@app.post("/api/comfy/normalize")
async def api_comfy_normalize(req: Request):
    """把旧版整目录扫描的 ComfyUI 根目录，自动收敛到配置/默认资产目录（素材=input+output）。"""
    try:
        body = await req.json()
    except Exception:
        body = {}
    rid = (body or {}).get("rootId")
    force = bool((body or {}).get("force"))
    with _lock:
        s = get_state()
        changed = []
        for r in list(s.get("roots") or []):
            if rid and r["id"] != rid:
                continue
            if r.get("paths") and not force:
                continue
            detected = scanner.detect_comfy_dirs(r.get("path") or "")
            if not detected.get("isComfy"):
                continue
            picked = [p for g in detected.get("groups") or [] if g.get("default") for p in g.get("paths") or []]
            if not picked:
                continue
            idx = (s["roots"]).index(r)
            s["roots"].remove(r)
            mapping = [(p, scanner.uid()) for p in picked]
            relink_assets_to(s, r["id"], mapping)
            asset_dirs = {g["key"]: g["paths"] for g in detected.get("groups") or []}
            for i, (p, nid) in enumerate(mapping):
                nr = make_root(p, comfy_label(p), "comfy", r.get("tags"), True, assetDirs=asset_dirs, comfyChild=True)
                nr["id"] = nid
                s["roots"].insert(idx + i, nr)
                changed.append(nid)
            inst = next((x for x in (s.get("instances") or []) if x.get("id") == "c1"), None)
            if inst:
                if detected.get("modelsRoot"):
                    inst["modelsRoot"] = detected["modelsRoot"]
                if detected.get("outputDir"):
                    inst["outputDir"] = detected["outputDir"]
                if detected.get("inputDir"):
                    inst["inputDir"] = detected["inputDir"]
        if changed:
            relink_removed_roots(s, dedup_roots(s))
            ensure_output_setting(s)
            save_state(s)
        return {"ok": True, "changed": changed, "state": s}


@app.post("/api/roots/tags")
async def api_root_tags(req: Request):
    """设置根目录标签，并为该目录下已有资产补打标签（不删除原有标签）。"""
    body = await req.json()
    rid = body.get("rootId")
    tags = parse_tags(body.get("tags"))
    with _lock:
        s = get_state()
        r = next((x for x in s.get("roots") or [] if x["id"] == rid), None)
        if not r:
            return JSONResponse({"ok": False, "error": "根目录不存在"}, status_code=404)
        r["tags"] = tags
        paths = [os.path.abspath(p) for p in (r.get("paths") or [r.get("path") or ""]) if p]
        bases = [os.path.normcase(p.rstrip("\\/")) + os.sep for p in paths]
        touched = 0
        for a in s.get("assets") or []:
            locs = [a.get("path") or ""] + [l.get("path") or "" for l in (a.get("locations") or [])]
            hit = a.get("rootId") == rid or any(
                any(os.path.normcase(os.path.abspath(p)).startswith(b) for b in bases) for p in locs if p)
            if not hit:
                continue
            changed = False
            for t in tags:
                if t not in a.setdefault("tags", []):
                    a["tags"].append(t)
                    changed = True
            if changed:
                touched += 1
        save_state(s)
    return {"ok": True, "tagged": touched, "tags": tags, "state": s}


_WATCH_INTERVAL = 3          # 无事件时的兜底全量比对
_FS_DEBOUNCE = 0.35          # 事件去抖，合并批量拷贝/删除
_watch_snap = {}
_watch_roots_sig = None
_watch_state = {"lastCheck": None, "lastEvent": None, "added": 0, "removed": 0, "lastFiles": [], "mode": "realtime"}
_pending_changes = set()
_pending_full = False
_wake = threading.Event()
_pending_lock = threading.Lock()


def _watch_exts():
    return scanner.MODEL_EXTS | scanner.IMAGE_EXTS | scanner.VIDEO_EXTS | scanner.AUDIO_EXTS | {"json"}


def _roots_sig(s):
    return tuple(
        (r.get("id"), r.get("path"), tuple(r.get("paths") or []), r.get("enabled", True))
        for r in (s.get("roots") or [])
    )


def _watch_root_dirs(s):
    out = []
    for r in (s.get("roots") or []):
        if not r.get("enabled", True):
            continue
        for c in root_effective_paths(r):
            if os.path.isdir(c):
                out.append(c)
    return out


def _snap_file(p):
    """记录受支持文件的 (绝对路径, mtime_ns, size)，不读内容不哈希。"""
    try:
        st = os.stat(p)
        if not os.path.isfile(p) or st.st_size == 0 or st.st_size > scanner.MAX_SCAN_BYTES:
            return None
        ext = p.rsplit(".", 1)[-1].lower() if "." in p else ""
        if ext not in _watch_exts():
            return None
        ap = os.path.abspath(p)
        return (ap, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _snapshot_tree(p, out=None, exts=None):
    """对单个文件或整个目录树做轻量快照。"""
    out = {} if out is None else out
    exts = exts or _watch_exts()
    if os.path.isfile(p):
        s = _snap_file(p)
        if s:
            out[os.path.normcase(s[0])] = s
        return out
    if not os.path.isdir(p):
        return out
    for dp, dns, fns in os.walk(p, followlinks=False):
        dns[:] = [d for d in dns if d not in scanner.SKIP_DIRS and not d.startswith("~$")]
        for fn in fns:
            if fn.startswith(".") or fn.startswith("~$"):
                continue
            ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
            if ext not in exts:
                continue
            s = _snap_file(os.path.join(dp, fn))
            if s:
                out[os.path.normcase(s[0])] = s
    return out


def _snapshot_roots(s):
    snap = {}
    exts = _watch_exts()
    for c in _watch_root_dirs(s):
        _snapshot_tree(c, snap, exts)
    return snap


def _indexed_paths(s):
    out = set()
    for a in (s.get("assets") or []) + [t.get("data") for t in (s.get("trash") or []) if isinstance(t.get("data"), dict)]:
        for p in ([a.get("path")] if a.get("path") else []) + [l.get("path") for l in (a.get("locations") or []) if l.get("path")]:
            try:
                out.add(os.path.normcase(os.path.abspath(p)))
            except Exception:
                pass
    return out


def _remove_missing_assets(s, gone):
    """外部手动删除磁盘文件后，从资产列表实时移除（软件自身删进回收站的不重复处理）。"""
    gone = set(gone)
    if not gone:
        return 0
    assets = s.get("assets") or []
    trashed = [t.get("data") for t in (s.get("trash") or []) if isinstance(t.get("data"), dict)]
    trashed_ids = {str(t.get("id") or "") for t in trashed}
    removed = 0
    for a in list(assets):
        if str(a.get("id") or "") in trashed_ids:
            continue
        raw_locs = a.get("locations") or ([{"path": a.get("path", ""), "rootId": a.get("rootId", "")}] if a.get("path") else [])
        kept = [
            l for l in raw_locs
            if l.get("path") and os.path.normcase(os.path.abspath(l["path"])) not in gone
            and os.path.isfile(l["path"])
        ]
        if kept:
            if len(kept) != len(a.get("locations") or []):
                a["locations"] = kept
                p = next((l for l in kept if l.get("primary")), kept[0])
                a["path"] = p["path"]
                a["rootId"] = p.get("rootId", "")
                a["missing"] = False
            continue
        try:
            assets.remove(a)
            removed += 1
        except ValueError:
            pass
    return removed


def _on_fs_event(paths):
    global _pending_full
    if paths is None:
        _pending_full = True
    else:
        with _pending_lock:
            _pending_changes.update(paths)
    _wake.set()


_fs_watcher = fs_watch.FsWatcher(_on_fs_event)


def _reconcile(full=False):
    """把磁盘变化同步到状态并落盘。full=True 时做全量基线补齐。"""
    global _watch_snap, _watch_roots_sig
    if _scan_state.get("running"):
        return
    with _lock:
        s = get_state()
    sig = _roots_sig(s)
    try:
        _fs_watcher.sync(_watch_root_dirs(s))
        _watch_state["watching"] = len(_fs_watcher._watchers)
    except Exception:
        pass
    if full or sig != _watch_roots_sig or not _watch_snap:
        snap = _snapshot_roots(s)
        with _lock:
            s = get_state()
            known = _indexed_paths(s)
            missing = [snap[p][0] for p in snap if p not in known]
            if missing:
                scanner.scan_paths(missing, s, THUMBS)
            gone = [p for p in _watch_snap if p not in snap and p not in _indexed_paths(s)]
            removed = _remove_missing_assets(s, gone)
            before_counts = [r.get("assetCount") for r in (s.get("roots") or [])]
            for r in (s.get("roots") or []):
                r["assetCount"] = root_asset_count(s, r["id"])
            counts_changed = before_counts != [r.get("assetCount") for r in (s.get("roots") or [])]
            if missing or removed or counts_changed:
                save_state(s)
        _watch_roots_sig, _watch_snap = sig, snap
        _watch_state.update(lastCheck=scanner.iso(), added=len(missing), removed=removed,
                            lastFiles=[os.path.basename(p) for p in missing[:8]])
        return
    with _pending_lock:
        paths = list(_pending_changes)
        _pending_changes.clear()
    cur = {}
    touched = set()
    exts = _watch_exts()
    for p in paths:
        ap = os.path.abspath(p)
        parent = os.path.dirname(ap)
        _snapshot_tree(ap, cur, exts)
        if parent and parent != ap:
            _snapshot_tree(parent, cur, exts)
            touched.add(os.path.normcase(parent))
        touched.add(os.path.normcase(ap))
    if not touched:
        _watch_state["lastCheck"] = scanner.iso()
        return
    changed_keys = [k for k, v in cur.items() if _watch_snap.get(k) != v]
    gone_keys = [
        k for k in _watch_snap
        if k not in cur and any(k == d or k.startswith(d + os.sep) for d in touched)
    ]
    changed = [cur[k][0] for k in changed_keys]
    removed = 0
    if changed or gone_keys:
        with _lock:
            s = get_state()
            if changed:
                scanner.scan_paths(changed, s, THUMBS)
            if gone_keys:
                removed = _remove_missing_assets(s, gone_keys)
            for r in (s.get("roots") or []):
                r["assetCount"] = root_asset_count(s, r["id"])
            save_state(s)
    for k in changed_keys:
        _watch_snap[k] = cur[k]
    for k in gone_keys:
        _watch_snap.pop(k, None)
    _watch_state.update(
        lastCheck=scanner.iso(), added=len(changed), removed=removed,
        lastFiles=[os.path.basename(p) for p in changed[:8]],
    )


def _watch_worker():
    """目录为准：文件系统事件实时触发，无事件时 3 秒兜底全量比对。"""
    global _pending_full
    while True:
        try:
            _wake.wait(timeout=_WATCH_INTERVAL)
            _wake.clear()
            time.sleep(_FS_DEBOUNCE)
            with _pending_lock:
                has_events = bool(_pending_changes)
            full = _pending_full or not has_events
            _pending_full = False
            if full:
                with _pending_lock:
                    _pending_changes.clear()
            _reconcile(full=full)
            _watch_state["lastEvent"] = scanner.iso()
        except Exception:
            pass


@app.get("/api/watch/status")
def api_watch_status():
    return _watch_state


@app.get("/api/state/rev")
def api_state_rev():
    with _lock:
        s = get_state()
    return {
        "rev": int(s.get("_rev") or 0),
        "assets": len(s.get("assets") or []),
        "trash": len(s.get("trash") or []),
    }


_dirs_cache = {"ts": 0.0, "data": {}}


@app.get("/api/dirs")
def api_dirs():
    """枚举所有索引根下的真实子目录（含空目录），按根 id 返回相对路径列表。"""
    import time
    now = time.time()
    if now - _dirs_cache.get("ts", 0) < 1.0:
        return _dirs_cache["data"]
    with _lock:
        s = get_state()
    out = {}
    skip = {"$RECYCLE.BIN", "System Volume Information"}
    for r in s.get("roots") or []:
        if not r.get("enabled", True):
            continue
        dirs = set()
        for base in root_effective_paths(r):
            if not os.path.isdir(base):
                continue
            try:
                for cur, ds, _fs in os.walk(base):
                    ds[:] = [d for d in ds if d not in skip]
                    for d in ds:
                        rel = os.path.relpath(os.path.join(cur, d), base).replace("\\", "/")
                        dirs.add(rel)
            except OSError:
                pass
        out[r["id"]] = sorted(dirs)
    data = {"ok": True, "dirs": out}
    _dirs_cache.update(ts=now, data=data)
    return data


def _scan_worker(targets, force=False):
    """后台递归扫描目标目录（含所有子目录），合并进最新状态并落盘。"""
    def _progress(i, total, name):
        _scan_state.update(running=True, index=i, total=total, current=name, phase="scan")

    _scan_state.update(running=True, index=0, total=0, current="", phase="scan")
    total_stats = {"added": 0, "updated": 0, "merged": 0, "skipped": 0, "relinked": 0, "errors": 0, "newAssets": []}
    try:
        with _lock:
            s = get_state()
        for rid, p in targets:
            if not os.path.isdir(p):
                continue
            st = scanner.scan_paths([p], s, THUMBS, on_progress=_progress, force=force)
            for k in ("added", "updated", "merged", "skipped", "relinked", "errors"):
                total_stats[k] += st[k]
            total_stats["newAssets"] += st["newAssets"]
            for r in s.get("roots") or []:
                r["assetCount"] = root_asset_count(s, r["id"])
                if r["id"] == rid:
                    r["lastScan"] = scanner.iso()
        with _lock:
            save_state(s)
            global _watch_snap, _watch_roots_sig, _pending_full
            _watch_roots_sig = _roots_sig(s)
            _watch_snap = _snapshot_roots(s)
            _pending_full = False
            with _pending_lock:
                _pending_changes.clear()
    finally:
        _scan_state.update(running=False, phase="idle", current="",
                           added=total_stats["added"], merged=total_stats["merged"], errors=total_stats["errors"])
    return {"ok": True, "stats": {k: v for k, v in total_stats.items() if k != "newAssets"}, "state": s}


@app.post("/api/scan")
async def api_scan(req: Request):
    body = await req.json()
    root_id = body.get("rootId")
    path = body.get("path")
    force = bool(body.get("force"))
    with _lock:
        s = get_state()
        roots = s.get("roots") or []
        targets = []
        if root_id:
            r = next((x for x in roots if x["id"] == root_id), None)
            if not r:
                return JSONResponse({"ok": False, "error": "根目录不存在"}, status_code=404)
            if not os.path.isdir(r["path"]):
                return JSONResponse({"ok": False, "error": "路径无法访问：" + r["path"]}, status_code=400)
            targets = [(r["id"], p) for p in (r.get("paths") or [r["path"]]) if os.path.isdir(p)]
        elif path:
            if not os.path.isdir(path):
                return JSONResponse({"ok": False, "error": "路径无法访问：" + path}, status_code=400)
            matched = next((r for r in roots if os.path.normcase(os.path.abspath(r["path"])) == os.path.normcase(os.path.abspath(path))), None)
            targets = [(matched["id"] if matched else "", path)]
        else:
            targets = [(r["id"], r["path"]) for r in roots if os.path.isdir(r.get("path", ""))]
            if not targets:
                return JSONResponse({"ok": False, "error": "尚未添加任何根目录"}, status_code=400)

    if _scan_state.get("running"):
        return JSONResponse({"ok": False, "error": "已有扫描任务进行中"}, status_code=409)

    return await asyncio.to_thread(_scan_worker, targets, force)


@app.post("/api/import")
async def api_import(files: list[UploadFile] = File(default=[])):
    """拖拽导入：文件落到 data/imports/<date>/ 后入库（原文件不移动）。"""
    day = datetime.now().strftime("%Y%m%d")
    dest = IMPORTS / day
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in files or []:
        name = os.path.basename(f.filename or "file")
        if not name or name.startswith("."):
            continue
        p = dest / name
        if p.exists():
            p = dest / (p.stem + "_" + datetime.now().strftime("%H%M%S") + p.suffix)
        with open(p, "wb") as out:
            while True:
                chunk = await f.read(4 * 1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        saved.append(str(p))
    if not saved:
        return {"ok": False, "error": "没有收到文件"}
    with _lock:
        s = get_state()
        if not s["roots"]:
            s["roots"].append({"id": "imports", "label": "拖拽导入", "path": str(IMPORTS),
                               "type": "local", "enabled": True, "lastScan": scanner.iso(), "assetCount": 0})
        st = scanner.scan_paths(saved, s, THUMBS)
        save_state(s)
    return {"ok": True, "stats": {k: st[k] for k in ("added", "updated", "merged", "skipped", "errors")}, "state": s}


def _find_thumb(key):
    key = key.replace("/", "").replace("\\", "").replace("..", "")
    for ext in (".webp", ".jpg", ".png"):
        p = THUMBS / key[:2] / (key + ext)
        if p.exists():
            return p
    return None


@app.get("/api/thumb/{key}")
def api_thumb(key: str):
    p = _find_thumb(key)
    if not p:
        return Response(status_code=404)
    media = "image/webp" if p.suffix == ".webp" else ("image/jpeg" if p.suffix == ".jpg" else "image/png")
    return FileResponse(str(p), media_type=media, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/media/{aid}")
def api_media(aid: str, request: Request):
    with _lock:
        s = get_state()
        a = next((x for x in s["assets"] if x["id"] == aid), None)
    if not a:
        return Response(status_code=404)
    p = Path(a.get("path") or "")
    if not p.exists():
        for loc in a.get("locations") or []:
            q = Path(loc.get("path") or "")
            if q.exists():
                p = q
                break
    if not p.exists() or not p.is_file():
        return Response(status_code=404)
    size = p.stat().st_size
    media = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    rng = request.headers.get("range")
    if rng:
        m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
        if m:
            start = int(m.group(1)) if m.group(1) else 0
            end = int(m.group(2)) if m.group(2) else size - 1
            if start >= size or end < start:
                return Response(status_code=416, headers={"Content-Range": "bytes */%d" % size})
            end = min(end, size - 1)
            def _chunks():
                with open(p, "rb") as f:
                    f.seek(start)
                    rem = end - start + 1
                    while rem > 0:
                        b = f.read(min(65536, rem))
                        if not b:
                            break
                        rem -= len(b)
                        yield b
            return StreamingResponse(_chunks(), status_code=206, media_type=media, headers={
                "Content-Range": "bytes %d-%d/%d" % (start, end, size),
                "Accept-Ranges": "bytes", "Content-Length": str(end - start + 1),
            })
    return FileResponse(str(p), media_type=media, headers={"Accept-Ranges": "bytes"})


@app.post("/api/open")
async def api_open(req: Request):
    body = await req.json()
    path = body.get("path") or ""
    aid = body.get("id")
    reveal = bool(body.get("reveal"))
    if aid:
        with _lock:
            s = get_state()
            a = next((x for x in s["assets"] if x["id"] == aid), None)
        if not a:
            return {"ok": False, "error": "资产不存在"}
        path = a.get("path") or ""
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "文件不存在或已被移动"}
    try:
        if os.name == "nt":
            if reveal or os.path.isdir(path):
                os.system('explorer /select,"%s"' % path.replace('"', ""))
            else:
                os.startfile(path)  # type: ignore
        else:
            import subprocess
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


_PICK_CODE = r'''
import sys, ctypes, tkinter as tk
from tkinter import filedialog
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
r = tk.Tk()
r.withdraw()
for fn in (lambda: r.attributes("-topmost", True), lambda: r.lift(), lambda: r.focus_force()):
    try:
        fn()
    except Exception:
        pass
def _front():
    u = ctypes.windll.user32
    CB = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(h, l):
        c = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(h, c, 256)
        if c.value == "#32770":
            u.ShowWindow(h, 9)
            u.SetForegroundWindow(h)
        return True
    u.EnumWindows(CB(cb), 0)
r.after(200, _front)
r.after(900, _front)
kind = sys.argv[1] if len(sys.argv) > 1 else "folder"
title = sys.argv[2] if len(sys.argv) > 2 else "选择"
if kind == "video":
    p = filedialog.askopenfilename(title=title, filetypes=[("视频文件", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v *.flv *.wmv *.ts *.mts"), ("所有文件", "*.*")])
elif kind == "image":
    p = filedialog.askopenfilename(title=title, filetypes=[("图片文件", "*.png *.jpg *.jpeg *.webp *.bmp *.tif *.tiff"), ("所有文件", "*.*")])
else:
    p = filedialog.askdirectory(title=title)
r.destroy()
sys.stdout.write("RESULT:" + (p or ""))
sys.stdout.flush()
'''

_PICK = {"busy": False, "result": None, "error": None, "cancelled": False}
_PICK_FILE = {"busy": False, "result": None, "error": None, "cancelled": False}


def _pick_worker(state, kind="folder", title="选择要索引的素材目录"):
    try:
        kwargs = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 600}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        cp = subprocess.run([sys.executable, "-c", _PICK_CODE, kind, title], **kwargs)
        line = next((x.strip() for x in (cp.stdout or "").splitlines() if x.startswith("RESULT:")), "")
        path = line[len("RESULT:"):].strip() if line else ""
        if path:
            state["result"] = os.path.abspath(path)
        elif cp.returncode == 0:
            state["cancelled"] = True
        else:
            state["error"] = "无法打开系统选择框：%s" % ((cp.stderr or "").strip()[:120] or "退出码 %d" % cp.returncode)
    except Exception as e:
        state["error"] = "无法打开系统选择框：%s" % str(e)[:120]
    finally:
        state["busy"] = False


def _pick_start(state, kind, title, busy_msg):
    if state["busy"]:
        return {"ok": False, "error": busy_msg}
    state.update(busy=True, result=None, error=None, cancelled=False)
    threading.Thread(target=_pick_worker, args=(state, kind, title), daemon=True).start()
    return {"ok": True, "started": True}


def _pick_result(state):
    if state["busy"]:
        return {"ok": False, "done": False}
    res = {"ok": bool(state["result"]), "done": True, "path": state["result"],
           "cancelled": state["cancelled"], "error": state["error"]}
    state.update(result=None, error=None, cancelled=False)
    return res


@app.post("/api/pick-folder")
def api_pick_folder():
    """启动独立进程弹出系统目录选择框，避免长连接导致浏览器超时；结果通过 /api/pick-folder/result 轮询。"""
    return _pick_start(_PICK, "folder", "选择要索引的素材目录", "目录选择框已打开")


@app.get("/api/pick-folder/result")
def api_pick_folder_result():
    return _pick_result(_PICK)


@app.post("/api/pick-file")
async def api_pick_file(req: Request):
    """启动独立进程弹出系统文件选择框（视频 / 图片）；结果通过 /api/pick-file/result 轮询。"""
    try:
        body = await req.json()
    except Exception:
        body = {}
    kind = body.get("kind") if body.get("kind") in ("video", "image") else "video"
    title = "选择视频文件" if kind == "video" else "选择图片文件"
    return _pick_start(_PICK_FILE, kind, title, "文件选择框已打开")


@app.get("/api/pick-file/result")
def api_pick_file_result():
    return _pick_result(_PICK_FILE)


# ---------- ComfyUI ----------

@app.post("/api/comfy/ping")
async def api_comfy_ping(req: Request):
    body = await req.json()
    return comfy.ping(body.get("base") or "")


@app.post("/api/comfy/models")
async def api_comfy_models(req: Request):
    body = await req.json()
    base = body.get("base") or ""
    res = comfy.models(base)
    if not res.get("ok"):
        return res
    types = res["types"]
    arr = types if isinstance(types, list) else list(types.keys())
    out = {}
    for t in arr[:16]:
        r = comfy.proxy_json(base, "/models/" + t, timeout=10.0)
        out[t] = r.get("data") if r.get("ok") else []
    return {"ok": True, "types": arr, "list": out}


@app.post("/api/comfy/proxy")
async def api_comfy_proxy(req: Request):
    body = await req.json()
    method = (body.get("method") or "GET").upper()
    if method not in ("GET", "POST"):
        method = "GET"
    p = body.get("path") or "/"
    if not p.startswith("/"):
        p = "/" + p
    return comfy.proxy_json(body.get("base") or "", p, method=method, body=body.get("body"))


@app.post("/api/comfy/archive")
async def api_comfy_archive(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
        base = body.get("base") or ((s.get("instances") or [{}])[0].get("baseUrl")) or "http://127.0.0.1:8188"
        inst = (s.get("instances") or [{}])[0]
        inst["baseUrl"] = base
        st = comfy.archive(base, s, output_dir(s), THUMBS, limit=body.get("limit"))
        if st.get("ok"):
            for r in s.get("roots") or []:
                if r["id"] == "archive":
                    r["lastScan"] = scanner.iso()
                    r["assetCount"] = root_asset_count(s, "archive")
            s["lastComfySync"] = scanner.iso()
            save_state(s)
    if not st.get("ok"):
        return {"ok": False, "error": st.get("error")}
    return {"ok": True, "stats": {k: st[k] for k in ("newPrompts", "newAssets", "checked", "errors")}, "state": s}


@app.post("/api/comfy/send")
async def api_comfy_send(req: Request):
    body = await req.json()
    base = body.get("base") or ""
    graph = body.get("graph")
    if not isinstance(graph, dict):
        return {"ok": False, "error": "缺少工作流图"}
    return comfy.submit(base, graph)


# ---------- 生成图片（本地 ComfyUI / Qwen Image 2.1） ----------

def _mutate_state(fn):
    with _lock:
        s = get_state()
        fn(s)
        save_state(s)
        return s


H3_BASE = "http://127.0.0.1:8787"


async def _h3_request(method, path, *, json_body=None, files=None, params=None, timeout=120):
    """轻量代理本机 H3 Desktop 的提示词助手 / 三视图 / 图片反推能力。"""
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.request(method, H3_BASE + path, json=json_body, files=files, params=params)
            try:
                obj = r.json()
                if r.status_code >= 400 and isinstance(obj, dict) and "detail" in obj and "error" not in obj:
                    obj["error"] = str(obj["detail"])
                return JSONResponse(status_code=r.status_code, content=obj)
            except ValueError:
                return JSONResponse(status_code=r.status_code, content={"ok": False, "error": r.text[:400]})
    except Exception as e:
        return JSONResponse({"ok": False, "error": "H3 Desktop 未运行或不可达（127.0.0.1:8787）：" + str(e)[:180]}, status_code=502)


@app.get("/api/helper/status")
def api_helper_status():
    try:
        r = httpx.get(H3_BASE + "/api/reverse/status", timeout=3)
        return {"ok": True, "h3": True, "reverse": r.json() if r.status_code == 200 else {}}
    except Exception:
        return {"ok": True, "h3": False, "error": "H3 Desktop 未运行（127.0.0.1:8787）"}


@app.get("/api/helper/styles")
async def api_helper_styles():
    return await _h3_request("GET", "/api/prompt/image/styles")


def _related_paths(s, paths, ids, preview=False):
    """返回 (衍生文件路径集合, 额外允许删除的路径集合)。preview=True 时跳过全量哈希以秒开弹窗。"""
    keys = {os.path.normcase(os.path.abspath(p)) for p in paths}
    assets = list(s.get("assets") or [])
    trashed = [t.get("data") for t in (s.get("trash") or []) if isinstance(t.get("data"), dict)]
    matched = []
    for a in assets + trashed:
        allp = ([a.get("path")] if a.get("path") else []) + [l.get("path") for l in (a.get("locations") or []) if l.get("path")]
        if a.get("id") in ids or any(os.path.normcase(os.path.abspath(p)) in keys for p in allp):
            matched.append(a)
    if not matched:
        return set(), set()
    shas = {a.get("sha256") for a in matched if a.get("sha256")}
    tids = {str((a.get("generation") or {}).get("promptId") or "") for a in matched}
    tids.discard("")
    out, extra_allow = set(), set()
    for a in matched:
        th = str(a.get("thumb") or "")
        m = re.search(r"/api/thumb/([0-9a-f]{64})", th)
        sh = m.group(1) if m else (a.get("sha256") or "")
        if sh:
            out.add(os.path.normcase(str(THUMBS / sh[:2] / (sh + ".webp"))))
    if not preview:
        for sub in ("archived", "tela_jobs", "tela_refs"):
            d = DATA / sub
            if not d.is_dir():
                continue
            for f in d.rglob("*"):
                if not f.is_file():
                    continue
                try:
                    h = hashlib.sha256()
                    with open(f, "rb") as fp:
                        for chunk in iter(lambda: fp.read(1 << 20), b""):
                            h.update(chunk)
                    if h.hexdigest() in shas:
                        out.add(os.path.normcase(str(f)))
                except OSError:
                    pass
    jobs = DATA / "tela_jobs"
    if jobs.is_dir() and tids:
        tags = {tid.split("_")[-1] for tid in tids}
        for f in jobs.iterdir():
            if not f.is_file():
                continue
            if any(tid in f.name for tid in tids) or any(f.name.startswith(tag + "_") for tag in tags):
                out.add(os.path.normcase(str(f)))
    # 素材输出目录中同名同内容的原生副本（历史重复归档残留）
    out_root = output_dir(s)
    names = {os.path.basename(str(a.get("path") or "")) for a in matched}
    names.discard("")
    if shas and names and out_root.is_dir():
        for f in out_root.rglob("*"):
            if not f.is_file() or f.name not in names:
                continue
            sp = file_ops._safe(f)
            if not sp:
                continue
            key = os.path.normcase(str(sp))
            if preview:
                out.add(key)
                extra_allow.add(key)
                continue
            try:
                if hashlib.sha256(f.read_bytes()).hexdigest() in shas:
                    out.add(key)
                    extra_allow.add(key)
            except OSError:
                pass
    # 不删仍被其他保留资产（或本资产剩余拷贝）引用的缩略图
    keep = set()
    matched_ids = {id(a) for a in matched}

    def _all_paths(x):
        return [p for p in ([x.get("path")] + [l.get("path") for l in (x.get("locations") or [])]) if p]

    for a in assets:
        if id(a) in matched_ids:
            if not any(os.path.normcase(os.path.abspath(p)) not in keys for p in _all_paths(a)):
                continue
        m = re.search(r"/api/thumb/([0-9a-f]{64})", str(a.get("thumb") or ""))
        if m:
            keep.add(os.path.normcase(str(THUMBS / m.group(1)[:2] / (m.group(1) + ".webp"))))
    out -= keep
    out -= keys
    return out, extra_allow


@app.post("/api/files/related")
async def api_files_related(req: Request):
    """查找待删资产在 AssetVault 内部的所有衍生文件（缩略图/归档副本/中间文件/参考图）。"""
    body = await req.json()
    paths = [str(x) for x in (body.get("paths") or []) if x]
    ids = {str(x) for x in (body.get("assetIds") or []) if x}
    with _lock:
        s = get_state()
    out, _extra = _related_paths(s, paths, ids, preview=bool(body.get("preview")))
    return {"ok": True, "paths": sorted(out), "count": len(out)}


@app.post("/api/files/delete")
async def api_files_delete(req: Request):
    """一次请求完成衍生文件定位 + 批量移入系统回收站，避免前端串行多次扫描。"""
    body = await req.json()
    paths = [str(x) for x in (body.get("paths") or []) if x]
    ids = {str(x) for x in (body.get("assetIds") or []) if x}
    with _lock:
        s = get_state()
    extra, extra_allow = _related_paths(s, paths, ids)
    allp = list(dict.fromkeys(paths + sorted(extra)))
    r = file_ops.recycle(allp, s, DATA, extra_allow)
    r["relatedCount"] = len(extra)
    return r


@app.post("/api/files/recycle")
async def api_files_recycle(req: Request):
    body = await req.json()
    paths = body.get("paths") or []
    if not isinstance(paths, list):
        return JSONResponse({"ok": False, "error": "paths 必须为数组"}, status_code=400)
    with _lock:
        s = get_state()
    extra = set()
    out_root = output_dir(s)
    names = {os.path.basename(str(x)) for x in paths}
    if out_root.is_dir() and names:
        for f in out_root.rglob("*"):
            if f.is_file() and f.name in names:
                sp = file_ops._safe(f)
                if sp:
                    extra.add(os.path.normcase(str(sp)))
    return file_ops.recycle(paths, s, DATA, extra)


def _target_in_roots(state, path):
    """路径（允许尚不存在）是否等于或位于某个索引目录内。"""
    lp = os.path.normcase(os.path.abspath(str(path))).rstrip("\\/")
    for r in state.get("roots") or []:
        for b in (r.get("paths") or [r.get("path")]):
            if not b:
                continue
            bp = os.path.normcase(os.path.abspath(str(b))).rstrip("\\/")
            if lp == bp or lp.startswith(bp + os.sep):
                return r
    return None


@app.post("/api/folder/delete")
async def api_folder_delete(req: Request):
    """把索引根内的子文件夹连同全部文件/子目录一起移到系统回收站。"""
    body = await req.json()
    root_id = str(body.get("rootId") or "")
    rel = str(body.get("rel") or "").strip().strip("\\/")
    with _lock:
        s = get_state()
    root = next((r for r in s.get("roots") or [] if r.get("id") == root_id), None)
    if not root or not rel:
        return JSONResponse({"ok": False, "error": "只能删除索引目录内的子文件夹"}, status_code=400)
    target = os.path.abspath(os.path.join(os.path.abspath(str(root["path"])), *rel.split("/")))
    if not _target_in_roots(s, target) or not file_ops._safe(target):
        return JSONResponse({"ok": False, "error": "目录不在允许的索引范围内"}, status_code=400)
    p = Path(target)
    if not p.is_dir():
        return JSONResponse({"ok": False, "error": "目录不存在"}, status_code=404)
    # 不允许删除索引根本身
    roots_norm = {os.path.normcase(os.path.abspath(str(r.get("path")))).rstrip("\\/")
                  for r in s.get("roots") or [] if r.get("path")}
    if os.path.normcase(str(p)).rstrip("\\/") in roots_norm:
        return JSONResponse({"ok": False, "error": "不能删除索引根目录本身，请先在设置里移除索引"}, status_code=400)
    files = [str(f) for f in p.rglob("*") if f.is_file()]
    r = file_ops.recycle_dir(str(p))
    if r.get("ok"):
        r["deletedFiles"] = files
    return r


@app.post("/api/files/move")
async def api_files_move(req: Request):
    """把文件移动到索引目录内的目标文件夹（同名自动加序号）。"""
    body = await req.json()
    paths = [str(x) for x in (body.get("paths") or []) if x]
    target = str(body.get("targetDir") or "").strip().strip('"')
    with _lock:
        s = get_state()
    if not target or not file_ops._safe(target) or not _target_in_roots(s, target):
        return JSONResponse({"ok": False, "error": "目标文件夹不在索引目录内"}, status_code=400)
    moved, failed = [], []
    for raw in paths:
        sp = file_ops._safe(raw)
        if not sp or not _target_in_roots(s, str(sp)):
            failed.append({"path": raw, "error": "源文件不在索引目录内"})
            continue
        try:
            to = file_ops.move_into_dir(str(sp), target)
            moved.append({"from": str(sp), "to": to})
        except Exception as e:
            failed.append({"path": raw, "error": str(e)[:160]})
    return {"ok": not failed, "moved": moved, "failed": failed}


@app.post("/api/folder/merge")
async def api_folder_merge(req: Request):
    """把源文件夹的全部内容按相对路径合并进目标文件夹，再把空源目录移入回收站。"""
    body = await req.json()
    src = str(body.get("src") or "").strip().strip('"')
    dst = str(body.get("dst") or "").strip().strip('"')
    with _lock:
        s = get_state()
    if not src or not dst or not file_ops._safe(src) or not file_ops._safe(dst):
        return JSONResponse({"ok": False, "error": "源目录或目标目录不合法"}, status_code=400)
    sp, dp = Path(os.path.abspath(src)), Path(os.path.abspath(dst))
    if not _target_in_roots(s, str(sp)) or not _target_in_roots(s, str(dst)):
        return JSONResponse({"ok": False, "error": "目录必须在索引目录内"}, status_code=400)
    if not sp.is_dir():
        return JSONResponse({"ok": False, "error": "源文件夹不存在"}, status_code=404)
    skey, dkey = os.path.normcase(str(sp)).rstrip("\\/"), os.path.normcase(str(dp)).rstrip("\\/")
    if skey == dkey or dkey.startswith(skey + os.sep):
        return JSONResponse({"ok": False, "error": "不能把文件夹合并到自身或它的子目录"}, status_code=400)
    moved, failed = [], []
    for f in sorted(sp.rglob("*")):
        if not f.is_file():
            continue
        try:
            out_dir = dp / f.relative_to(sp).parent
            out_dir.mkdir(parents=True, exist_ok=True)
            to = file_ops.move_into_dir(str(f), str(out_dir))
            moved.append({"from": str(f), "to": to})
        except Exception as e:
            failed.append({"path": str(f), "error": str(e)[:160]})
    removed = file_ops.recycle_dir(str(sp))
    return {"ok": not failed and bool(removed.get("ok")), "moved": moved,
            "removedDir": str(sp), "failed": failed, "dirError": removed.get("error")}


@app.get("/api/video/tools/status")
def api_video_tools_status():
    with _lock:
        s = get_state()
    return video_tools.status(s)


@app.post("/api/video/tools/start")
async def api_video_tools_start(req: Request):
    body = await req.json()
    tool = str(body.get("tool") or "")
    with _lock:
        s = get_state()
    return video_tools.launch(tool, body, s, output_dir(s), THUMBS, _mutate_state)


@app.post("/api/video/tools/stop")
def api_video_tools_stop():
    return video_tools.stop()


@app.get("/api/video/tools/models")
def api_video_tools_models():
    with _lock:
        s = get_state()
    return video_tools.video_models.check(video_tools.comfy_root(s), force=True)


@app.post("/api/video/tools/models/download")
async def api_video_tools_models_download(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return video_tools.video_models.download(video_tools.comfy_root(s), body.get("keys") or [])


@app.get("/api/video/tools/models/download/status")
def api_video_tools_models_download_status():
    return video_tools.video_models.download_status()


@app.get("/api/llm/status")
def api_llm_status():
    return {**local_llm.detect(get_state()), "ok": True}


@app.post("/api/llm/start")
async def api_llm_start(req: Request):
    body = await req.json()
    return await asyncio.to_thread(local_llm.start, get_state(), body.get("model") or "",
                                   int(body.get("nGpuLayers") or 99), int(body.get("nCtx") or 8192))


@app.post("/api/llm/stop")
def api_llm_stop():
    return local_llm.stop()


@app.post("/api/helper/prompt")
async def api_helper_prompt(req: Request):
    body = await req.json()
    kind = body.get("kind") or "image"
    if kind not in ("image", "sheet"):
        return JSONResponse({"ok": False, "error": "invalid kind"}, status_code=400)
    if body.get("useLocal"):
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "请先填写描述"}, status_code=400)
        d = local_llm.detect(get_state())
        if not d["running"]:
            started = await asyncio.to_thread(local_llm.start, get_state(), body.get("model") or "")
            if not started.get("ok"):
                return JSONResponse({"ok": False, "error": started.get("error") or "本地模型启动失败",
                                     "detect": started.get("detect")}, status_code=400)
        try:
            return await asyncio.to_thread(local_llm.generate_prompt, text, kind,
                                           str(body.get("style") or "写实电影"), int(body.get("views") or 3))
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    payload = {k: v for k, v in body.items() if k not in ("kind", "useLocal", "model")}
    return await _h3_request("POST", "/api/prompt/" + kind, json_body=payload)


@app.get("/api/helper/reverse/status")
async def api_helper_reverse_status():
    return await _h3_request("GET", "/api/reverse/status")


@app.post("/api/helper/reverse")
async def api_helper_reverse(req: Request):
    form = await req.form()
    f = form.get("file")
    if not f or not hasattr(f, "read"):
        return JSONResponse({"ok": False, "error": "缺少图片文件"}, status_code=400)
    data = await f.read()
    mode = str(form.get("mode") or "cinema")
    return await _h3_request("POST", "/api/reverse",
                             files={"file": (f.filename or "image.png", data, f.content_type or "image/png")},
                             params={"mode": mode}, timeout=180)


@app.get("/api/gen/status")
def api_gen_status():
    return generate.check_status(get_state())


@app.post("/api/gen/settings")
async def api_gen_settings(req: Request):
    body = await req.json()
    base = str(body.get("base") or "").strip().rstrip("/")
    root = str(body.get("root") or "").strip().rstrip("\\/")
    if not base:
        return {"ok": False, "error": "请填写 ComfyUI 地址"}
    if not re.match(r"^https?://", base):
        base = "http://" + base
    ping = comfy.ping(base)
    with _lock:
        s = get_state()
        s["genSettings"] = {"configured": True, "base": base, "root": root}
        inst = next((x for x in (s.get("instances") or []) if x.get("id") == "c1"), None)
        if not inst:
            inst = {"id": "c1", "name": "本机 ComfyUI"}
            s.setdefault("instances", []).append(inst)
        inst["baseUrl"] = base
        inst["status"] = "ok" if ping.get("ok") else "err"
        if root and Path(root).is_dir():
            inst["modelsRoot"] = str(Path(root) / "models")
            inst["outputDir"] = str(Path(root) / "output")
            inst["inputDir"] = str(Path(root) / "input")
        save_state(s)
    return {"ok": True, "ping": ping, "settings": s["genSettings"], "state": s}


@app.post("/api/gen/models")
async def api_gen_models(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return generate.model_status(s, model=body.get("model"), clip=body.get("clip"), vae=body.get("vae"))


@app.post("/api/gen/models/download")
async def api_gen_models_download(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return generate.download_models(s, body.get("keys") or body.get("items") or [])


@app.get("/api/gen/models/download/status")
def api_gen_models_download_status():
    return generate.download_status()


@app.post("/api/gen/upload-ref")
async def api_gen_upload_ref(image: UploadFile = File(...)):
    data = await image.read()
    if not data:
        return {"ok": False, "error": "空文件"}
    if len(data) > 40 * 1024 * 1024:
        return {"ok": False, "error": "参考图不能超过 40MB"}
    with _lock:
        s = get_state()
    return generate.upload_ref(s, image.filename or "ref.png", data)


@app.post("/api/gen/image")
async def api_gen_image(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return generate.generate(s, body, output_dir(s), THUMBS, _mutate_state)


@app.get("/api/gen/image/status")
def api_gen_image_status():
    st = generate.generate_status()
    with _lock:
        s = get_state()
    st["busy"] = generate.busy_status(s)
    if st.get("phase") == "done":
        st["state"] = s
    return st


@app.get("/api/gen/busy")
def api_gen_busy():
    with _lock:
        s = get_state()
    return generate.busy_status(s)


@app.post("/api/gen/stop")
def api_gen_stop():
    with _lock:
        s = get_state()
    return generate.stop_generation(s)


# ---------- GPU 资源快捷释放 ----------

@app.get("/api/gpu/status")
async def api_gpu_status():
    return await asyncio.to_thread(gpu.status)


@app.post("/api/gpu/release")
async def api_gpu_release(req: Request):
    body = await req.json()
    pids = body.get("pids") if isinstance(body, dict) else []
    return await asyncio.to_thread(gpu.release, pids or [])


# ---------- 本机服务控制（ComfyUI / tela 启动·终止·重启） ----------

@app.get("/api/service/status")
def api_service_status():
    return services.status()


@app.post("/api/service/control")
async def api_service_control(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return services.control(s, str(body.get("kind") or ""), str(body.get("action") or ""))


# ---------- 生成视频（tela 引擎直连） ----------

@app.post("/api/gen/video/retry")
def api_gen_video_retry():
    """手动重试拉起 tela.exe serve（先清掉本进程管理的失败实例）。"""
    with _lock:
        s = get_state()
    services.clear_manual_stop("tela")
    tela_video.stop_server()
    tela_video._auto_start["time"] = 0
    tela_video.auto_start(s)
    return {"ok": True, "state": s}


@app.get("/api/gen/video/status")
def api_gen_video_status():
    with _lock:
        s = get_state()
    tela_video.auto_start(s)
    st = tela_video.video_status(s)
    st["install"] = tela_video.install_status()
    return st


@app.post("/api/gen/video/settings")
async def api_gen_video_settings(req: Request):
    body = await req.json()
    base = str(body.get("base") or "").strip().rstrip("/")
    install_dir = str(body.get("installDir") or "").strip().rstrip("\\/")
    models_dir = str(body.get("modelsDir") or "").strip().strip('"').rstrip("\\/")
    output_dir = str(body.get("outputDir") or "").strip().strip('"').rstrip("\\/")
    with _lock:
        s = get_state()
        t = s.setdefault("telaSettings", {})
        if "base" in body:
            t["base"] = base
        if install_dir:
            t["installDir"] = install_dir
        if "modelsDir" in body:
            t["modelsDir"] = models_dir
        if "outputDir" in body:
            t["outputDir"] = output_dir
            roots = s.setdefault("roots", [])
            old = next((r for r in roots if r.get("type") == "tela_output"), None)
            if output_dir:
                try:
                    os.makedirs(output_dir, exist_ok=True)
                except Exception:
                    pass
                ap = os.path.abspath(output_dir)
                if old:
                    old.update(path=ap, label="tela 输出", enabled=True, paths=[ap])
                    root = old
                else:
                    root = {"id": scanner.uid(), "label": "tela 输出", "path": ap,
                            "type": "tela_output", "enabled": True, "lastScan": None,
                            "assetCount": 0, "tags": []}
                    roots.append(root)
            elif old:
                roots.remove(old)
                root = None
        save_state(s)
    if "outputDir" in body and output_dir and os.path.isdir(output_dir):
        ap = os.path.abspath(output_dir)
        try:
            def _index_output(st):
                scanner.scan_paths([ap], st, THUMBS)
                for r in st.get("roots") or []:
                    if r.get("type") == "tela_output":
                        r["lastScan"] = scanner.iso()
                        r["assetCount"] = root_asset_count(st, r["id"])
            s = _mutate_state(_index_output)
        except Exception as e:
            print("tela output index error:", e)
    tela_video._auto_start["time"] = 0
    tela_video.auto_start(s)
    d = tela_video.detect(s)
    return {"ok": True, "detect": d, "state": s}


@app.post("/api/gen/video/upload")
async def api_gen_video_upload(file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        return {"ok": False, "error": "空文件"}
    if len(data) > 80 * 1024 * 1024:
        return {"ok": False, "error": "参考文件不能超过 80MB"}
    with _lock:
        s = get_state()
    return tela_video.upload_ref(s, file.filename or "ref.png", data)


@app.post("/api/gen/video")
async def api_gen_video(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return tela_video.submit(s, body, tela_video.archive_dir(s, output_dir(s)), THUMBS, _mutate_state)


@app.post("/api/gen/video/stop")
def api_gen_video_stop():
    with _lock:
        s = get_state()
    return tela_video.stop(s)


@app.get("/api/gen/video/install/status")
def api_gen_video_install_status():
    return tela_video.install_status()


@app.post("/api/gen/video/install")
async def api_gen_video_install(req: Request):
    body = await req.json()
    with _lock:
        s = get_state()
    return tela_video.install_latest(s, body.get("kind") or "engine", bool(body.get("restart")))


# ---------- 同步包 / 检索 ----------

@app.post("/api/sync/export")
async def api_sync_export(req: Request):
    body = await req.json()
    embed = bool(body.get("embedThumbs"))
    with _lock:
        s = get_state()
        roots = {r["id"]: r for r in s.get("roots") or []}
        assets = []
        for a in s.get("assets") or []:
            b = dict(a)
            locs = []
            for loc in a.get("locations") or [{"path": a.get("path"), "primary": True}]:
                r = roots.get(loc.get("rootId"))
                rel = None
                if r:
                    try:
                        rel = os.path.relpath(loc["path"], r["path"]).replace("\\", "/")
                        if rel.startswith(".."):
                            rel = None
                    except Exception:
                        rel = None
                locs.append({"rootId": loc.get("rootId"), "relPath": rel, "primary": loc.get("primary", False)})
            b["locations"] = locs
            b.pop("path", None)
            if not embed:
                t = b.get("thumb") or ""
                b["thumbKey"] = t.rsplit("/", 1)[-1] if t.startswith("/api/thumb/") else None
                b.pop("thumb", None)
            assets.append(b)
        pack = {
            "format": "assetvault-sync-v1", "version": APP_VERSION,
            "exportedAt": datetime.now().isoformat(timespec="seconds"),
            "roots": [{"id": r["id"], "label": r["label"], "type": r.get("type", "local")} for r in s.get("roots") or []],
            "assets": assets, "prompts": s.get("prompts") or [],
            "folders": s.get("folders") or [],
        }
    name = "assetvault-sync-%s.vault.json" % datetime.now().strftime("%Y%m%d-%H%M")
    out = EXPORTS / name
    out.write_text(json.dumps(pack, ensure_ascii=False), encoding="utf-8")
    return {"ok": True, "path": str(out), "name": name, "size": out.stat().st_size,
            "assetCount": len(assets), "promptCount": len(pack["prompts"])}


@app.post("/api/sync/import")
async def api_sync_import(req: Request):
    """导入同步包：按 rootId 映射到本机根目录重绑定路径，找不到标 missing。"""
    body = await req.json()
    pack = body.get("pack")
    mapping = body.get("mapping") or {}  # {oldRootId: newRootPath}
    if not isinstance(pack, dict) or pack.get("format") != "assetvault-sync-v1":
        return JSONResponse({"ok": False, "error": "不是有效的 AssetVault 同步包"}, status_code=400)
    with _lock:
        s = get_state()
        roots = {r["id"]: r for r in s.get("roots") or []}
        for rid, p in mapping.items():
            if p and os.path.isdir(p):
                if rid in roots:
                    roots[rid]["path"] = os.path.abspath(p)
                else:
                    r = {"id": rid, "label": next((x["label"] for x in pack.get("roots") or [] if x["id"] == rid), "同步目录"),
                         "path": os.path.abspath(p), "type": "local", "enabled": True, "lastScan": None, "assetCount": 0}
                    s["roots"].append(r)
                    roots[rid] = r
        for pr in pack.get("roots") or []:
            if pr.get("id") in roots:
                continue
            hit = next((r for r in s["roots"] if r.get("label") == pr.get("label")), None)
            if not hit and len(s["roots"]) == 1 and len(pack.get("roots") or []) == 1:
                hit = s["roots"][0]
            if hit:
                roots[pr["id"]] = hit
        existing_sha = {a.get("sha256"): a for a in s["assets"] if a.get("sha256")}
        added = rebound = missing = 0
        for b in pack.get("assets") or []:
            locs = []
            for loc in b.get("locations") or []:
                rid = loc.get("rootId")
                r = roots.get(rid)
                np = None
                if r and loc.get("relPath"):
                    cand = os.path.join(r["path"], loc["relPath"].replace("/", os.sep))
                    if os.path.isfile(cand):
                        np = os.path.abspath(cand)
                if np:
                    locs.append({"path": np, "rootId": rid, "primary": loc.get("primary", False)})
            if not locs:
                missing += 1
            b["locations"] = locs
            b["path"] = locs[0]["path"] if locs else ""
            b["missing"] = not locs
            tk = b.pop("thumbKey", None)
            if not b.get("thumb") and tk:
                b["thumb"] = "/api/thumb/" + tk
            old = existing_sha.get(b.get("sha256"))
            if old:
                have = {os.path.normcase(l["path"]) for l in old.get("locations") or []}
                for l in locs:
                    if os.path.normcase(l["path"]) not in have:
                        old.setdefault("locations", []).append(l)
                        rebound += 1
                for k in ("generation", "modelMeta", "workflowDeps"):
                    if b.get(k) and not old.get(k):
                        old[k] = b[k]
            else:
                b.setdefault("lineage", {"derivedFrom": None, "usedAsInput": [], "usedIn": []})
                s["assets"].append(b)
                existing_sha[b.get("sha256")] = b
                added += 1
        have_p = {(p.get("comfyPromptId"), p.get("title")) for p in s["prompts"]}
        for p in pack.get("prompts") or []:
            k = (p.get("comfyPromptId"), p.get("title"))
            if k not in have_p:
                s["prompts"].append(p)
                have_p.add(k)
        have_f = {f.get("name") for f in s.get("folders") or []}
        for f in pack.get("folders") or []:
            if f.get("name") not in have_f:
                s.setdefault("folders", []).append(f)
        save_state(s)
    return {"ok": True, "added": added, "rebound": rebound, "missing": missing, "state": s}


@app.get("/api/search")
def api_search(q: str = "", limit: int = 60):
    """FTS5 检索（trigram，支持中文子串）。供 UI 之后接入或 Skill 调用。"""
    q = (q or "").strip()
    if not q:
        return {"ok": True, "items": []}
    con = db()
    try:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        rows = con.execute("""
            SELECT a.id, a.name, a.kind, a.modality, a.roles, a.path, a.modified_at, a.tags
            FROM assets_fts f JOIN assets a ON a.id = f.id
            WHERE f.name LIKE ? OR f.tags LIKE ? OR f.notes LIKE ? OR f.prompt LIKE ?
            ORDER BY a.modified_at DESC LIMIT ?""", (like, like, like, like, max(1, min(limit, 200)))).fetchall()
        return {"ok": True, "items": [
            {"id": r[0], "name": r[1], "kind": r[2], "modality": r[3], "roles": r[4].split(",") if r[4] else [],
             "path": r[5], "modifiedAt": r[6], "tags": r[7].split(",") if r[7] else []} for r in rows]}
    finally:
        con.close()


def _pick_port(preferred=8765):
    for p in range(preferred, preferred + 30):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    return 0


def main():
    init_db()
    try:
        _fs_watcher.sync(_watch_root_dirs(get_state()))
    except Exception:
        pass
    threading.Thread(target=_watch_worker, daemon=True).start()
    port = int(os.environ.get("ASSETVAULT_PORT") or _pick_port(8765))
    url = "http://127.0.0.1:%d" % port
    no_browser = "--no-browser" in sys.argv or os.environ.get("ASSETVAULT_NO_BROWSER") == "1"
    print("AssetVault %s" % APP_VERSION)
    print("数据目录：%s" % DATA)
    print("打开地址：%s" % url)
    if not no_browser:
        def _open():
            time.sleep(1.0)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
