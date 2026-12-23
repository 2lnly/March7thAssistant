"""Linux 本地客户端：由第三方启动器在 Wine 中运行 PC 版游戏，小助手通过 X11 截图和发送键鼠。

默认把启动器放进 gamescope 运行。gamescope 固定提供 1920×1080 的画面和独立的鼠标键盘，
任务运行时可以照常使用电脑。小助手不读写游戏进程，也不处理启动器的下载、更新和 Wine 配置。
"""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from threading import RLock
import time

import psutil

from module.game.base import FrameCapture
from module.game.local import LocalGameController
from utils import clipboard, paths


RESOLUTION = (1920, 1080)
GAMESCOPE_MODES = ("window", "headless", "off")
# 未填写启动命令时依次查找的启动器：(用于判断是否安装的程序, 命令)
_KNOWN_LAUNCHERS = (
    ("the-honkers-railway-launcher", ("the-honkers-railway-launcher", "--run-game")),
)
_FLATPAK_LAUNCHER = "moe.launcher.the-honkers-railway-launcher"
_ACTIVATE_SECONDS = 1.0
_LAUNCH_LOG_NAME = "linux_game.log"
# 小助手启动的 gamescope 都带有这段子命令，据此与用户自己的 gamescope（包括 Steam Deck 桌面会话）区分。
# ENABLE_GAMESCOPE_WSI：gamescope 的 Vulkan 层会绕过 X 窗口提交画面，只能截到黑屏，必须对游戏关闭。
_CHILD_PREFIX = ("env", "-u", "WAYLAND_DISPLAY", "ENABLE_GAMESCOPE_WSI=0")
# 游戏退出后可能残留的 Wine 服务和 gamescope 自身的辅助进程，只剩这些时说明游戏已经结束。
_BACKGROUND_PROCESSES = frozenset({
    "gamescopereaper", "xwayland", "wineserver", "wineserver64", "winedevice.exe", "services.exe", "plugplay.exe",
    "svchost.exe", "rpcss.exe", "explorer.exe", "tabtip.exe", "conhost.exe",
})
# 游戏退出后留给启动器收尾的时间。
_LAUNCHER_EXIT_SECONDS = 10.0
# 启动器运行这么久仍没有游戏进程时，提示用户查看启动器。
_LAUNCHER_WAITING_SECONDS = 45.0
_PROCESS_EXIT_SECONDS = 3.0

_SYSTEM_COMMANDS = {
    "Shutdown": ("systemctl", "poweroff"),
    "Sleep": ("systemctl", "suspend"),
    "Hibernate": ("systemctl", "hibernate"),
    "Restart": ("systemctl", "reboot"),
}


def _flatpak_installed(app_id):
    roots = (Path.home() / ".local/share/flatpak", Path("/var/lib/flatpak"))
    return shutil.which("flatpak") is not None and any((root / "app" / app_id).is_dir() for root in roots)


def launcher_command(configured):
    """返回启动游戏的命令。未填写时使用已安装的已知启动器，找不到时返回 None。"""
    if configured and str(configured).strip():
        return shlex.split(str(configured))
    for program, command in _KNOWN_LAUNCHERS:
        if shutil.which(program):
            return list(command)
    if _flatpak_installed(_FLATPAK_LAUNCHER):
        return ["flatpak", "run", _FLATPAK_LAUNCHER, "--run-game"]
    return None


def gamescope_command(command, mode):
    """把启动命令放进 1920×1080 的 gamescope。mode 为 off 时原样返回。"""
    if mode == "off":
        return list(command)
    width, height = map(str, RESOLUTION)
    backend = ["--backend", "headless"] if mode == "headless" else []
    if command[:2] == ["flatpak", "run"]:
        # Flatpak 不会把这个变量带进沙盒。
        command = [*command[:2], "--env=ENABLE_GAMESCOPE_WSI=0", *command[2:]]
    return ["gamescope", *backend, "-w", width, "-h", height, "-W", width, "-H", height, "--", *_CHILD_PREFIX, *command]


def _own_gamescopes():
    """当前用户由小助手启动的 gamescope 进程。"""
    found = []
    uid = os.getuid()
    for process in psutil.process_iter(["name", "uids", "cmdline"]):
        command, uids = process.info["cmdline"] or [], process.info["uids"]
        if uids is None or uids.real != uid or os.path.basename(command[0] if command else "") != "gamescope":
            continue
        if "--" in command and tuple(command[command.index("--") + 1:][:len(_CHILD_PREFIX)]) == _CHILD_PREFIX:
            found.append(process)
    return found


def _descendants(process):
    try:
        return process.children(recursive=True)
    except psutil.Error:
        return []


def _launch_in_progress(gamescope):
    """gamescope 里是否还有启动器或游戏，而不只是残留的后台服务。"""
    names = {}
    for process in _descendants(gamescope):
        try:
            names[process] = process.name().lower()
        except psutil.Error:
            continue
    # 启动命令都在 gamescopereaper 下运行；窗口模式的 gamescope 另有常驻的图标加载进程（bwrap、glycin-svg）。
    reapers = [process for process, name in names.items() if name == "gamescopereaper"]
    launched = [child for reaper in reapers for child in _descendants(reaper)] if reapers else names
    return any(names.get(process, "gamescopereaper") not in _BACKGROUND_PROCESSES for process in launched)


def _close_gamescope(gamescope):
    """结束 gamescope 及其中残留的进程。残留的 winedevice.exe 会让 gamescope 一直不退出。"""
    processes = _descendants(gamescope)
    for action in ("terminate", "kill"):
        for process in processes:
            try:
                getattr(process, action)()
            except psutil.Error:
                continue
        # 子进程都结束后 gamescope 会自行退出。
        _, processes = psutil.wait_procs([*processes, gamescope], timeout=_PROCESS_EXIT_SECONDS)
        if not processes:
            return


class LinuxLocalGameController(LocalGameController):
    def __init__(self, cfg, logger=None):
        self._x11_lock = RLock()
        self._session = None
        self._session_pids = frozenset()
        self._gamescope = False
        self._launcher_deadline = None
        super().__init__(cfg, logger)

    def reload_config(self, cfg):
        super().reload_config(cfg)
        self.launch_command = cfg.get_value("linux_launch_command", "")
        self.gamescope_mode = cfg.get_value("linux_gamescope_mode", "window")

    # ---------- 进程与窗口 ----------

    def _names(self):
        return self._expected_process_names(self.process_name)

    def process_running(self):
        return self._has_session_process(self.process_name)

    def _close_session(self):
        with self._x11_lock:
            session, self._session = self._session, None
            if session is not None:
                session.close()

    def _attach(self):
        """连接正在运行的游戏所在的 X 显示，返回 (会话, 窗口)；暂时没有游戏窗口时返回 (None, None)。"""
        # module.automation 会导入本包，只能在使用时导入。
        from module.automation.input_base import InputInterrupted
        from module.automation.x11 import X11Error, X11Session, find_game_processes

        with self._x11_lock:
            if self._session is not None:
                try:
                    window = self._session.find_window(self._names(), self._session_pids)
                    if window is not None:
                        return self._session, window
                except X11Error as error:
                    self.log_debug(f"游戏所在的 X 显示已不可用：{error}")
                # 游戏重启后可能换到另一个显示，重新从进程查找。
                self._close_session()

            tried = set()
            processes = find_game_processes(self._names())
            for process in processes:
                if process.display in tried:
                    continue
                tried.add(process.display)
                try:
                    session = X11Session(process.display, process.xauthority)
                except X11Error as error:
                    self.log_debug(str(error))
                    continue
                try:
                    pids = frozenset().union(*(item.pids for item in processes if item.display == process.display))
                    window = session.find_window(self._names(), pids)
                    gamescope = window is not None and session.is_gamescope()
                except X11Error as error:
                    self.log_debug(str(error))
                    window = None
                if window is None:
                    session.close()
                    continue
                if gamescope and process.bypasses_window:
                    session.close()
                    raise InputInterrupted(
                        "游戏启用了 gamescope 的 Vulkan 层，只能截到黑屏。请关闭游戏后由小助手启动，"
                        "或在启动器中为游戏设置环境变量 ENABLE_GAMESCOPE_WSI=0")
                self._session, self._session_pids, self._gamescope = session, pids, gamescope
                self.log_debug(f"已连接游戏窗口：显示 {session.name}，{window.width}×{window.height}，"
                               f"{'gamescope' if gamescope else '桌面窗口'}")
                return session, window
            return None, None

    def target(self):
        """供输入类使用：返回当前的 (会话, 窗口)，游戏窗口不存在时报错。"""
        from module.automation.input_base import GameWindowLost

        session, window = self._attach()
        if session is None:
            raise GameWindowLost("未找到游戏窗口")
        return session, window

    def get_window_handle(self):
        _, window = self._attach()
        return window.id if window is not None else 0

    def is_game_running(self):
        from module.automation.input_base import InputInterrupted

        try:
            return bool(self.get_window_handle())
        except InputInterrupted:
            return True

    def get_resolution(self):
        _, window = self._attach()
        return (window.width, window.height) if window is not None else None

    def switch_to_game(self, force=False):
        """gamescope 中的游戏始终有焦点；直接在桌面上运行时请求切到前台，并确认焦点确实在游戏上。"""
        session, window = self._attach()
        if session is None:
            self._report_waiting_launcher()
            return False
        if self._gamescope or session.has_focus(window):
            return True
        session.activate(window)
        deadline = time.monotonic() + _ACTIVATE_SECONDS
        while time.monotonic() < deadline:
            if session.has_focus(window):
                return True
            time.sleep(0.1)
        self.log_warning("桌面没有把游戏窗口切到前台，请手动点击游戏窗口，或改用 gamescope 运行游戏")
        return False

    def _report_waiting_launcher(self):
        """启动器停在自己的界面时提示一次原因，而不是一直等到启动超时。"""
        if self._launcher_deadline is None or time.monotonic() < self._launcher_deadline:
            return
        self._launcher_deadline = None
        if self.process_running():
            return
        message = "启动器还没有启动游戏，可能需要更新、可以预下载，或者兼容补丁尚未验证支持当前游戏版本。"
        if self.gamescope_mode == "headless":
            message += "请先把「游戏窗口」改为在 gamescope 窗口中运行，再查看启动器的提示"
        else:
            message += "请在启动器窗口中查看提示并手动启动，小助手会继续等待"
        self.log_warning(message)

    def game_server(self):
        """按正在运行的客户端判断服务器：cn、global，无法判断时返回 None。"""
        from module.automation.x11 import find_game_processes

        for process in find_game_processes(self._names()):
            try:
                info = Path(os.readlink(f"/proc/{process.pid}/cwd"), "StarRail_Data", "app.info")
                company = info.read_text(encoding="utf-8").splitlines()[0].strip().lower()
            except (OSError, IndexError, UnicodeDecodeError):
                continue
            if company in ("mihoyo", "cognosphere"):
                return "cn" if company == "mihoyo" else "global"
        return None

    # ---------- 截图与输入 ----------

    def capture_frame(self, crop=(0, 0, 1, 1), *, prefer_frame=True) -> FrameCapture:
        from module.automation.input_base import GameWindowLost
        from module.automation.x11 import X11Error

        session, window = self._attach()
        if session is None:
            if not self.process_running():
                raise GameWindowLost("游戏进程已退出，游戏窗口已关闭")
            return False
        width, height = window.width, window.height
        left, top = int(width * crop[0]), int(height * crop[1])
        crop_width = min(int(width * crop[2]), width - left)
        crop_height = min(int(height * crop[3]), height - top)
        if crop_width <= 0 or crop_height <= 0:
            return False
        try:
            image = session.grab(window, left, top, crop_width, crop_height)
        except X11Error as error:
            self.log_debug(f"截图失败：{error}")
            self._close_session()
            return False
        if image is None:
            return False
        scale = 1
        if width > RESOLUTION[0]:
            # 与 Windows 相同：高分辨率画面缩小到 1080p 识别，点击时按缩放系数还原。
            scale = RESOLUTION[0] / width
            image = image.resize((int(RESOLUTION[0] * crop[2]), int(RESOLUTION[1] * crop[3])))
        return image, (left, top, int(width * crop[2] * scale), int(height * crop[3] * scale)), scale

    def get_input_handler(self):
        from module.automation.x11_input import X11Input
        return X11Input(self, self.logger)

    def copy(self, text):
        """写入游戏所在显示的剪贴板。gamescope 的剪贴板与桌面不互通，不能使用 wl-copy。"""
        session, _ = self.target()
        clipboard.copy_x11(text, session.name)

    # ---------- 启动与停止 ----------

    def _wait_for_launcher(self, gamescopes):
        """游戏已退出，等启动器自行收尾。"""
        deadline = time.monotonic() + _LAUNCHER_EXIT_SECONDS
        while time.monotonic() < deadline and any(_launch_in_progress(process) for process in gamescopes):
            time.sleep(0.2)

    def start_game_process(self):
        self.launched_new_process = None
        if self.is_game_running() or self.process_running():
            self.launched_new_process = False
            self.log_info("游戏已运行，复用现有游戏窗口")
            return True
        for gamescope in _own_gamescopes():
            if _launch_in_progress(gamescope):
                self.launched_new_process = False
                self._launcher_deadline = time.monotonic() + _LAUNCHER_WAITING_SECONDS
                self.log_info("启动器正在启动游戏，等待游戏窗口就绪")
                return True
            _close_gamescope(gamescope)
        if self.gamescope_mode not in GAMESCOPE_MODES:
            self.log_error(f"无效的 linux_gamescope_mode：{self.gamescope_mode}，可选值为 {'、'.join(GAMESCOPE_MODES)}")
            return False
        try:
            command = launcher_command(self.launch_command)
        except ValueError as error:
            self.log_error(f"启动命令格式不正确：{error}")
            return False
        if not command:
            self.log_error("没有找到可用的启动器，请在「设置 → 运行方式」中填写启动游戏的命令")
            return False
        command = gamescope_command(command, self.gamescope_mode)
        if shutil.which(command[0]) is None:
            self.log_error(f"没有找到 {command[0]}，请先安装，或修改「设置 → 运行方式」中的启动设置")
            return False
        try:
            launch_log = Path(paths.logs_dir()) / _LAUNCH_LOG_NAME
            launch_log.parent.mkdir(parents=True, exist_ok=True)
            with launch_log.open("wb") as output:
                # 独立会话：小助手退出或任务被停止时不连带关闭游戏。
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        except OSError as error:
            self.log_error(f"启动游戏时发生错误：{error}")
            return False
        self.launched_new_process = True
        self._launcher_deadline = time.monotonic() + _LAUNCHER_WAITING_SECONDS
        self.log_info(f"游戏启动：{shlex.join(command)}")
        self.log_info(f"启动器输出保存在 {launch_log}")
        return True

    def stop_game(self):
        gamescopes = _own_gamescopes()
        was_running = self.process_running()
        stopped = super().stop_game()
        self._close_session()
        if stopped and gamescopes:
            if was_running:
                self._wait_for_launcher(gamescopes)
            for gamescope in gamescopes:
                _close_gamescope(gamescope)
        if stopped and self.process_running():
            self.log_error(f"未能终止游戏进程：{self.process_name}")
            return False
        return stopped

    def shutdown(self, action, delay=60, *, on_stopped=None):
        command = _SYSTEM_COMMANDS.get(action)
        if command is None and action not in ("Logoff", "TurnOffDisplay", "RunScript"):
            return super().shutdown(action, delay, on_stopped=on_stopped)
        if self.stop_game() is False:
            return False
        if on_stopped is not None:
            on_stopped()
        if action == "RunScript":
            command = self._script_command()
        if command is None:
            self.log_warning(f"Linux 不支持该系统操作，已跳过：{action}")
            return False
        self.log_warning(f"将在{delay}秒后开始执行系统操作：{action}")
        time.sleep(delay)
        try:
            if action == "RunScript":
                subprocess.Popen(command, cwd=os.path.dirname(command[0]), start_new_session=True)
            else:
                subprocess.run(command, check=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as error:
            self.log_error(f"执行系统操作时发生错误：{action}, 错误：{error}")
            return False
        self.log_info(f"执行系统操作：{action}")
        return True

    def _script_command(self):
        path = os.path.abspath(self.script_path) if self.script_path else None
        if path is None or not os.path.isfile(path) or not os.access(path, os.X_OK):
            self.log_warning(f"指定的脚本不存在或没有执行权限：{self.script_path}")
            return None
        return [path]
