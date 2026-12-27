"""受控文件删除：只处理已登记在资产索引中的路径，走 Windows 系统回收站。"""
import ctypes
import os
import shutil
from ctypes import wintypes
from pathlib import Path

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400

_FORBIDDEN = ("windows", "program files", "program files (x86)", "appdata",
              "system32", "$recycle.bin", "programdata")


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _safe(path):
    try:
        p = Path(os.path.abspath(path))
    except Exception:
        return None
    if len(p.parts) <= 2:  # 盘符根或其下一级不允许
        return None
    low = str(p).lower()
    if any(("\\" + x + "\\") in low or low.endswith("\\" + x) for x in _FORBIDDEN):
        return None
    return p


INTERNAL_DIRS = ("thumbs", "archived", "tela_jobs", "tela_refs")


def internal_allowed(data_root):
    """AssetVault 自身生成的衍生文件白名单（仅缩略图/归档/中间文件/参考图）。"""
    out = set()
    root = Path(data_root)
    for sub in INTERNAL_DIRS:
        d = root / sub
        if not d.is_dir():
            continue
        for f in d.rglob("*"):
            if f.is_file():
                sp = _safe(f)
                if sp:
                    out.add(os.path.normcase(str(sp)))
    return out


def allowed_paths(state, data_root=None):
    """收集当前资产与回收站中登记过的全部路径，以及程序内部衍生文件，作为删除白名单。"""
    out = set()
    for a in (state.get("assets") or []) + [t.get("data") for t in (state.get("trash") or []) if isinstance(t.get("data"), dict)]:
        for p in ([a.get("path")] if a.get("path") else []) + [l.get("path") for l in (a.get("locations") or []) if l.get("path")]:
            sp = _safe(p)
            if sp:
                out.add(os.path.normcase(str(sp)))
    if data_root:
        out |= internal_allowed(data_root)
    return out


def _shell_recycle(items):
    """一次 SHFileOperationW 批量把多个文件移到系统回收站，返回仍存在的路径。"""
    if not items:
        return []
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = "\0".join(str(p) for p in items) + "\0\0"
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return [p for p in items if p.exists()]


def recycle(paths, state, data_root=None, extra_allowed=None):
    """把白名单内的文件移到系统回收站（可恢复）；批量调用系统接口，返回逐项结果。"""
    allow = allowed_paths(state, data_root)
    if extra_allowed:
        allow |= set(extra_allowed)
    ok, failed = [], []
    todo, seen = [], set()
    for raw in paths or []:
        sp = _safe(raw)
        key = os.path.normcase(str(sp)) if sp else ""
        if not sp or key not in allow:
            failed.append({"path": str(raw), "error": "路径不在资产索引中或不允许删除"})
            continue
        if key in seen:
            continue
        seen.add(key)
        if not sp.exists():
            ok.append(str(sp))
        else:
            todo.append(sp)
    # 一次 Shell 调用处理一批（双 null 结尾的多路径格式），失败项再逐个重试以定位原因
    for i in range(0, len(todo), 64):
        chunk = todo[i:i + 64]
        left = _shell_recycle(chunk)
        ok.extend(str(p) for p in chunk if p not in left)
        for sp in left:
            still = _shell_recycle([sp])
            if not still:
                ok.append(str(sp))
            else:
                failed.append({"path": str(sp), "error": "系统回收站操作失败"})
    return {"ok": not failed, "recycled": ok, "failed": failed}


def recycle_dir(path):
    """把整个文件夹（含所有子目录与空目录）移到系统回收站。"""
    sp = _safe(path)
    if not sp or not sp.is_dir():
        return {"ok": False, "error": "目录不存在或不允许删除"}
    left = _shell_recycle([sp])
    if left:
        return {"ok": False, "error": "系统回收站操作失败"}
    return {"ok": True, "recycled": str(sp)}


def move_into_dir(src, dst_dir):
    """把单个文件移入目标文件夹，重名自动加序号；返回最终路径。"""
    src = Path(os.path.abspath(str(src)))
    dst_dir = Path(os.path.abspath(str(dst_dir)))
    if not src.is_file():
        raise FileNotFoundError("文件不存在：" + str(src))
    dst_dir.mkdir(parents=True, exist_ok=True)
    target = dst_dir / src.name
    if target.resolve() == src.resolve():
        return str(target)
    n = 1
    while target.exists():
        target = dst_dir / ("%s_%d%s" % (src.stem, n, src.suffix))
        n += 1
    shutil.move(str(src), str(target))
    return str(target)
