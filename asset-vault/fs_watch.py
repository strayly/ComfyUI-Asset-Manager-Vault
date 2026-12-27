"""Windows 实时文件系统监听（ReadDirectoryChangesW，无第三方依赖）。

事件回调 on_event(paths)：
  - paths 为受影响的绝对路径列表
  - paths 为 None 表示缓冲区溢出或目录变动，需要全量重比
"""
import ctypes
from ctypes import wintypes
import os
import struct
import threading

FILE_LIST_DIRECTORY = 0x0001
FILE_SHARE = 0x0007
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

FILE_NOTIFY_CHANGE_FILE_NAME = 0x00000001
FILE_NOTIFY_CHANGE_DIR_NAME = 0x00000002
FILE_NOTIFY_CHANGE_SIZE = 0x00000008
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x00000010
FILE_NOTIFY_CHANGE_CREATION = 0x00000040
NOTIFY_FILTER = (
    FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_DIR_NAME |
    FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE |
    FILE_NOTIFY_CHANGE_CREATION
)

ACTION_ADDED = 1
ACTION_REMOVED = 2
ACTION_MODIFIED = 3
ACTION_RENAMED_OLD = 4
ACTION_RENAMED_NEW = 5

ERROR_NOTIFY_ENUM_DIR = 1022
ERROR_OPERATION_ABORTED = 995
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
]
_kernel32.CreateFileW.restype = wintypes.HANDLE
_kernel32.ReadDirectoryChangesW.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, ctypes.c_void_p,
]
_kernel32.ReadDirectoryChangesW.restype = wintypes.BOOL
_kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
_kernel32.CancelIoEx.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL

BUFFER_SIZE = 64 * 1024


def _parse_events(buf, nbytes, root):
    """返回 (paths, need_full)。事件名是相对 root 的完整路径，含子目录。"""
    paths = []
    need_full = False
    off = 0
    while off + 12 <= nbytes:
        next_off, action, name_len = struct.unpack_from("III", buf, off)
        try:
            name = buf[off + 12: off + 12 + name_len].decode("utf-16-le", "ignore").rstrip("\x00")
        except Exception:
            name = ""
            need_full = True
        if name and action in (
            ACTION_ADDED, ACTION_REMOVED, ACTION_MODIFIED,
            ACTION_RENAMED_OLD, ACTION_RENAMED_NEW,
        ):
            paths.append(os.path.join(root, name))
        elif not name:
            need_full = True
        if next_off == 0:
            break
        if next_off < 12 or off + next_off > nbytes:
            break
        off += next_off
    return paths, need_full


class _DirWatcher:
    def __init__(self, root, on_event):
        self.root = root
        self.on_event = on_event
        self.stop_flag = threading.Event()
        self.handle = None
        self.thread = threading.Thread(target=self._run, name="fs-watch-" + root[:40], daemon=True)

    def start(self):
        h = _kernel32.CreateFileW(
            self.root, FILE_LIST_DIRECTORY, FILE_SHARE, None,
            OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None,
        )
        if h in (None, INVALID_HANDLE_VALUE, 0):
            return False
        self.handle = h
        self.thread.start()
        return True

    def stop(self):
        self.stop_flag.set()
        if self.handle:
            _kernel32.CancelIoEx(self.handle, None)
            try:
                self.thread.join(timeout=2)
            except Exception:
                pass
            _kernel32.CloseHandle(self.handle)
            self.handle = None

    def _run(self):
        buf = ctypes.create_string_buffer(BUFFER_SIZE)
        returned = wintypes.DWORD()
        while not self.stop_flag.is_set():
            ok = _kernel32.ReadDirectoryChangesW(
                self.handle, buf, BUFFER_SIZE, True, NOTIFY_FILTER,
                ctypes.byref(returned), None, None,
            )
            if not ok:
                err = ctypes.get_last_error()
                if err in (ERROR_OPERATION_ABORTED, ERROR_NOTIFY_ENUM_DIR):
                    if err == ERROR_NOTIFY_ENUM_DIR:
                        self.on_event(None)
                    break
                break
            n = returned.value
            if not n:
                continue
            try:
                paths, need_full = _parse_events(buf.raw[:n], n, self.root)
                if need_full or not paths:
                    self.on_event(None)
                else:
                    self.on_event(paths)
            except Exception:
                self.on_event(None)


class FsWatcher:
    """按当前索引根集合维护多个递归目录监听线程，根目录变化时自动增删。"""

    def __init__(self, on_event):
        self.on_event = on_event
        self._lock = threading.Lock()
        self._watchers = {}
        self._last_sig = None

    def sync(self, roots):
        """roots: 可迭代的目录绝对路径。"""
        keys = []
        for r in roots or []:
            if r and os.path.isdir(r):
                k = os.path.normcase(os.path.abspath(r))
                if k not in keys:
                    keys.append(k)
        sig = tuple(keys)
        if sig == self._last_sig:
            return
        with self._lock:
            for k in list(self._watchers):
                if k not in keys:
                    try:
                        self._watchers.pop(k).stop()
                    except Exception:
                        pass
            for k in keys:
                if k in self._watchers:
                    continue
                # 保持原始大小写路径用于拼接事件文件名
                orig = next(r for r in roots if os.path.normcase(os.path.abspath(r)) == k)
                w = _DirWatcher(os.path.abspath(orig), self.on_event)
                try:
                    if w.start():
                        self._watchers[k] = w
                except Exception:
                    pass
            self._last_sig = sig

    def close(self):
        with self._lock:
            for w in self._watchers.values():
                try:
                    w.stop()
                except Exception:
                    pass
            self._watchers.clear()
        self._last_sig = None
