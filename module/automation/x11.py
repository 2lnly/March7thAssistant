"""Linux 的 X11 接口边界：查找 Wine 游戏窗口、截图和发送键鼠。

游戏通常运行在 gamescope 自带的 Xwayland 里，与桌面的显示不是同一个，所以显示名称取自游戏进程的环境变量，
不使用小助手自己的 DISPLAY。只访问 X 服务器，不读写游戏进程。
"""
from contextlib import contextmanager
import ctypes
import ctypes.util
from dataclasses import dataclass
import os
from pathlib import Path
import threading

import psutil
from PIL import Image


_Z_PIXMAP = 2
_ALL_PLANES = 0xFFFFFFFF
# 滚轮在 X11 中是按键 4（上）和 5（下）。
BUTTON_LEFT, BUTTON_WHEEL_UP, BUTTON_WHEEL_DOWN = 1, 4, 5

# 小助手使用的按键名（与 pyautogui 相同） -> X11 keysym 名
_KEYSYM_NAMES = {
    "esc": "Escape", "escape": "Escape", "enter": "Return", "return": "Return", "space": "space", " ": "space",
    "tab": "Tab", "backspace": "BackSpace", "delete": "Delete",
    "shift": "Shift_L", "shiftleft": "Shift_L", "shiftright": "Shift_R",
    "ctrl": "Control_L", "ctrlleft": "Control_L", "ctrlright": "Control_R",
    "alt": "Alt_L", "altleft": "Alt_L", "altright": "Alt_R",
    "win": "Super_L", "winleft": "Super_L", "winright": "Super_R",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    **{f"f{index}": f"F{index}" for index in range(1, 13)},
}


class X11Error(RuntimeError):
    """无法连接 X 服务器，或缺少截图、输入所需的扩展。"""


@dataclass(frozen=True)
class GameProcess:
    pid: int
    display: str
    xauthority: str | None
    # gamescope 的 Vulkan 层会绕过 X 窗口直接提交画面，启用时从窗口只能截到黑屏。
    bypasses_window: bool
    pids: frozenset = frozenset()


@dataclass(frozen=True)
class GameWindow:
    id: int
    width: int
    height: int


def _process_ids(pid):
    """进程在各层 PID 命名空间里的编号。Flatpak 里的 Wine 只知道沙盒内的编号。"""
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return frozenset({pid})
    values = next((line.split()[1:] for line in status.splitlines() if line.startswith("NSpid:")), ())
    return frozenset({pid, *map(int, values)})


def _is_game_window(window_class, window_pid, names, pids):
    """普通 Wine 用可执行文件名作为窗口类名；基于 Proton 的 Wine 统一写成 steam_proton 等名称，再按进程编号确认。"""
    classes = {part.lower() for part in window_class or ()}
    if classes & names:
        return True
    return window_pid in pids and any(name == "steam_proton" or name.startswith("steam_app_") for name in classes)


def find_game_processes(names):
    """返回当前用户正在运行、并且能读到显示名称的游戏进程。names 为小写进程名。"""
    found = []
    uid = os.getuid()
    for process in psutil.process_iter(["name", "uids"]):
        uids = process.info["uids"]
        if (process.info["name"] or "").lower() not in names or uids is None or uids.real != uid:
            continue
        try:
            env = process.environ()
        except (psutil.Error, OSError):
            continue
        if env.get("DISPLAY"):
            found.append(GameProcess(process.pid, env["DISPLAY"], env.get("XAUTHORITY"),
                                     env.get("ENABLE_GAMESCOPE_WSI") == "1", _process_ids(process.pid)))
    return found


_connect_lock = threading.Lock()


@contextmanager
def _xauthority(path):
    """连接期间使用游戏进程的授权文件。

    Wayland 桌面经常没有 ~/.Xauthority，Xlib 找不到文件时会直接报错，此时按无授权连接。
    """
    from Xlib.support import unix_connect

    path = path or os.environ.get("XAUTHORITY") or str(Path.home() / ".Xauthority")
    exists = os.path.isfile(path)
    with _connect_lock:
        previous, get_auth = os.environ.get("XAUTHORITY"), unix_connect.get_auth
        os.environ["XAUTHORITY"] = path if exists else os.devnull
        if not exists:
            unix_connect.get_auth = lambda *_args: ("", "")
        try:
            yield
        finally:
            unix_connect.get_auth = get_auth
            if previous is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = previous


class _Cookie(ctypes.Structure):
    _fields_ = [("sequence", ctypes.c_uint)]


class _WindowCapture:
    """通过 libxcb 读取窗口像素。

    Xlib 的 Python 实现读取一帧 1080p 需要约 0.3 秒；libxcb 快得多，
    而且窗口消失时只返回错误，不会像 libX11 那样终止进程。
    """

    def __init__(self, display):
        try:
            self._xcb = xcb = ctypes.CDLL(ctypes.util.find_library("xcb") or "libxcb.so.1")
            self._libc = ctypes.CDLL(None)
        except OSError as error:
            raise X11Error(f"缺少 libxcb：{error}") from error
        xcb.xcb_connect.restype = ctypes.c_void_p
        xcb.xcb_connect.argtypes = (ctypes.c_char_p, ctypes.c_void_p)
        xcb.xcb_connection_has_error.argtypes = (ctypes.c_void_p,)
        xcb.xcb_disconnect.argtypes = (ctypes.c_void_p,)
        xcb.xcb_disconnect.restype = None
        xcb.xcb_get_image.restype = _Cookie
        xcb.xcb_get_image.argtypes = (ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint32, ctypes.c_int16, ctypes.c_int16,
                                      ctypes.c_uint16, ctypes.c_uint16, ctypes.c_uint32)
        xcb.xcb_get_image_reply.restype = ctypes.c_void_p
        xcb.xcb_get_image_reply.argtypes = (ctypes.c_void_p, _Cookie, ctypes.POINTER(ctypes.c_void_p))
        xcb.xcb_get_image_data.restype = ctypes.c_void_p
        xcb.xcb_get_image_data.argtypes = (ctypes.c_void_p,)
        xcb.xcb_get_image_data_length.argtypes = (ctypes.c_void_p,)
        self._libc.free.argtypes = (ctypes.c_void_p,)
        self._libc.free.restype = None
        self._connection = xcb.xcb_connect(display.encode(), None)
        if xcb.xcb_connection_has_error(self._connection):
            self.close()
            raise X11Error(f"无法连接 X 显示 {display}")

    def grab(self, window, x, y, width, height):
        """读取窗口内的一块区域。窗口已关闭、未显示或尺寸已变化时返回 None。"""
        cookie = self._xcb.xcb_get_image(self._connection, _Z_PIXMAP, window, x, y, width, height, _ALL_PLANES)
        error = ctypes.c_void_p()
        reply = self._xcb.xcb_get_image_reply(self._connection, cookie, ctypes.byref(error))
        if not reply:
            self._libc.free(error)
            if self._xcb.xcb_connection_has_error(self._connection):
                raise X11Error("与 X 服务器的连接已断开")
            return None
        try:
            length = self._xcb.xcb_get_image_data_length(reply)
            if length != width * height * 4:
                raise X11Error("不支持的窗口色深，需要 24 位或 32 位")
            data = ctypes.string_at(self._xcb.xcb_get_image_data(reply), length)
        finally:
            self._libc.free(reply)
        return Image.frombuffer("RGB", (width, height), data, "raw", "BGRX", 0, 1)

    def close(self):
        if self._connection:
            self._xcb.xcb_disconnect(self._connection)
            self._connection = None


class X11Session:
    """与游戏所在 X 显示的连接。坐标均相对于游戏窗口左上角。"""

    def __init__(self, display, xauthority=None):
        from Xlib import display as xdisplay
        from Xlib.error import DisplayError, XauthError

        self.name = display
        self._lock = threading.RLock()
        with _xauthority(xauthority):
            try:
                self._display = xdisplay.Display(display)
            except (DisplayError, XauthError, OSError) as error:
                raise X11Error(f"无法连接 X 显示 {display}：{error}") from error
            try:
                if not self._display.query_extension("XTEST"):
                    raise X11Error(f"X 显示 {display} 不支持 XTEST，无法发送键鼠操作")
                self._capture = _WindowCapture(display)
            except BaseException:
                self._display.close()
                raise
        self._root = self._display.screen().root

    @contextmanager
    def _request(self):
        """串行访问连接，并把连接断开统一为 X11Error。窗口消失等协议错误由调用方处理。"""
        from Xlib.error import ConnectionClosedError

        with self._lock:
            try:
                yield
            except (ConnectionClosedError, OSError, TypeError) as error:
                # 连接断开时 python3-xlib 按 Python 2 的写法读取 error[0]，实际抛出 TypeError。
                raise X11Error(f"与 X 显示 {self.name} 的连接已断开：{error}") from error

    def close(self):
        with self._lock:
            self._capture.close()
            try:
                self._display.close()
            except Exception:
                pass  # X 服务器已随 gamescope 退出

    def _windows(self, parent):
        from Xlib.error import XError

        try:
            children = parent.query_tree().children
        except XError:
            return
        for child in children:
            yield child
            yield from self._windows(child)

    def find_window(self, names, pids=frozenset()):
        """查找游戏正在显示的最大窗口。pids 为游戏进程的编号。"""
        from Xlib import X, Xatom
        from Xlib.error import XError

        best = None
        with self._request():
            pid_atom = self._display.intern_atom("_NET_WM_PID")
            for window in self._windows(self._root):
                try:
                    window_class = window.get_wm_class()
                    if not window_class:
                        continue
                    window_pid = window.get_full_property(pid_atom, Xatom.CARDINAL)
                    if not _is_game_window(window_class, window_pid.value[0] if window_pid and window_pid.value else None,
                                           names, pids):
                        continue
                    if window.get_attributes().map_state != X.IsViewable:
                        continue
                    geometry = window.get_geometry()
                except XError:
                    continue  # 遍历期间窗口已关闭
                if best is None or geometry.width * geometry.height > best.width * best.height:
                    best = GameWindow(window.id, geometry.width, geometry.height)
        return best

    def grab(self, window, x, y, width, height):
        with self._lock:
            return self._capture.grab(window.id, x, y, width, height)

    def is_gamescope(self):
        """gamescope 会让游戏在自己的显示里始终保持焦点，不受桌面当前窗口影响。"""
        with self._request():
            atom = self._display.intern_atom("GAMESCOPE_FOCUSED_WINDOW")
            return self._root.get_full_property(atom, 0) is not None

    def has_focus(self, window):
        from Xlib.error import XError

        with self._request():
            focus = self._display.get_input_focus().focus
            while not isinstance(focus, int):
                if focus.id == window.id:
                    return True
                try:
                    focus = focus.query_tree().parent
                except XError:
                    return False
                if not focus:
                    return False
            return False

    def activate(self, window):
        """请求桌面把窗口切到前台（_NET_ACTIVE_WINDOW）。桌面可以拒绝，调用方须再确认焦点。"""
        from Xlib import X
        from Xlib.protocol import event

        with self._request():
            message = event.ClientMessage(
                window=self._display.create_resource_object("window", window.id),
                client_type=self._display.intern_atom("_NET_ACTIVE_WINDOW"), data=(32, [2, X.CurrentTime, 0, 0, 0]))
            self._root.send_event(message, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
            self._display.sync()

    # ---------- 键鼠 ----------

    def _fake(self, kind, detail=0, **options):
        from Xlib.ext import xtest

        xtest.fake_input(self._display, kind, detail, **options)
        self._display.sync()

    def move(self, window, x, y):
        from Xlib import X
        from Xlib.error import XError

        with self._request():
            try:
                origin = self._display.create_resource_object("window", window.id).translate_coords(self._root, 0, 0)
            except XError as error:
                raise X11Error("游戏窗口已关闭") from error
            # translate_coords 返回根窗口原点在游戏窗口内的坐标，取负得到窗口在屏幕上的位置。
            self._fake(X.MotionNotify, x=round(x) - origin.x, y=round(y) - origin.y)

    def move_relative(self, dx, dy):
        from Xlib import X

        with self._request():
            self._fake(X.MotionNotify, 1, x=round(dx), y=round(dy))

    def button(self, button, pressed):
        from Xlib import X

        with self._request():
            self._fake(X.ButtonPress if pressed else X.ButtonRelease, button)

    def keycode(self, key):
        """返回 (键码, 是否需要 Shift)，当前键盘布局没有该按键时返回 None。"""
        from Xlib import XK

        name = str(key)
        if len(name) == 1 and name != " ":
            # ASCII 字符的 keysym 等于字符编码。
            keysym = ord(name) if name.isascii() and name.isprintable() else 0
        else:
            keysym = XK.string_to_keysym(_KEYSYM_NAMES.get(name.lower(), ""))
        if not keysym:
            return None
        with self._request():
            candidates = [(code, index) for code, index in self._display.keysym_to_keycodes(keysym) if index in (0, 1)]
        if not candidates:
            return None
        code, index = min(candidates, key=lambda item: item[1])
        return code, index == 1

    def key(self, code, pressed):
        from Xlib import X

        with self._request():
            self._fake(X.KeyPress if pressed else X.KeyRelease, code)
