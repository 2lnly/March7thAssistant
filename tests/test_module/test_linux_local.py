"""Linux 本地客户端：启动命令、gamescope 归属、截图换算和输入释放。不连接真实的 X 服务器。"""
from types import SimpleNamespace

from PIL import Image
import pytest

from module import connection_values
from module.automation import x11
from module.automation.input_base import GameWindowLost, InputInterrupted
from module.automation.x11_input import X11Input
from module.game import linux_local
from module.game.linux_local import LinuxLocalGameController, gamescope_command, launcher_command
from utils import tasks


class Log:
    def __getattr__(self, _name):
        return lambda *_args, **_options: None


class Config(SimpleNamespace):
    def get_value(self, key, default=None):
        return getattr(self, key, default)


class Session:
    name = ":9"

    def __init__(self, window=x11.GameWindow(7, 1920, 1080), gamescope=True, focus=True):
        self.window, self.gamescope, self.focus = window, gamescope, focus
        self.events, self.closed, self.activated = [], False, 0

    def find_window(self, _names, _pids=frozenset()):
        return self.window

    def is_gamescope(self):
        return self.gamescope

    def has_focus(self, _window):
        return self.focus

    def activate(self, _window):
        self.activated += 1

    def grab(self, _window, x, y, width, height):
        self.events.append(("grab", x, y, width, height))
        return Image.new("RGB", (width, height))

    def move(self, _window, x, y):
        self.events.append(("move", x, y))

    def button(self, button, pressed):
        self.events.append(("button", button, pressed))

    def keycode(self, key):
        return {"shift": (50, False), "a": (38, False), "A": (38, True), "esc": (9, False)}.get(key)

    def key(self, code, pressed):
        self.events.append(("key", code, pressed))

    def close(self):
        self.closed = True


@pytest.fixture
def controller(monkeypatch):
    config = Config(script_path="", game_path="StarRail.exe", game_process_name="StarRail", game_title_name="崩坏：星穹铁道",
                    linux_launch_command="fake-launcher --run", linux_gamescope_mode="window")
    result = LinuxLocalGameController(config, Log())
    monkeypatch.setattr(linux_local, "_own_gamescopes", lambda: [])
    monkeypatch.setattr(linux_local.time, "sleep", lambda _seconds: None)
    return result


@pytest.fixture
def attach(controller, monkeypatch):
    def connect(session, *, bypasses_window=False):
        process = x11.GameProcess(1, session.name, None, bypasses_window)
        monkeypatch.setattr(x11, "find_game_processes", lambda _names: [process])
        monkeypatch.setattr(x11, "X11Session", lambda *_args: session)
        return session
    return connect


def test_launcher_command_prefers_the_configured_command(monkeypatch):
    monkeypatch.setattr(linux_local.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert launcher_command("'my launcher' --game hsr") == ["my launcher", "--game", "hsr"]
    assert launcher_command("") == ["the-honkers-railway-launcher", "--run-game"]


def test_launcher_command_reports_a_missing_launcher(monkeypatch):
    monkeypatch.setattr(linux_local.shutil, "which", lambda _name: None)
    assert launcher_command("  ") is None


def test_gamescope_always_disables_the_layer_that_makes_captures_black():
    command = gamescope_command(["flatpak", "run", "app", "--run-game"], "headless")
    child = command[command.index("--") + 1:]
    assert command[:3] == ["gamescope", "--backend", "headless"]
    assert "ENABLE_GAMESCOPE_WSI=0" in child and "--env=ENABLE_GAMESCOPE_WSI=0" in child
    assert gamescope_command(["launcher"], "off") == ["launcher"]


def test_only_gamescopes_started_by_the_assistant_are_closed(monkeypatch):
    ids = SimpleNamespace(real=linux_local.os.getuid())

    def process(command):
        return SimpleNamespace(info={"name": "gamescope-wl", "uids": ids, "cmdline": command})

    own = process(gamescope_command(["launcher"], "window"))
    others = [process(["gamescope", "-e", "--", "steam", "-gamepadui"]), process(["gamescope"]), process([])]
    monkeypatch.setattr(linux_local.psutil, "process_iter", lambda _attrs: [*others, own])
    assert linux_local._own_gamescopes() == [own]


class FakeProcess:
    def __init__(self, name, *children):
        self._name, self._children = name, children

    def name(self):
        return self._name

    def children(self, recursive=False):
        return [item for child in self._children for item in (child, *child.children(recursive=True))]


@pytest.mark.parametrize("launched, expected", [
    ((FakeProcess("the-honkers-railway-launcher"),), True),
    ((FakeProcess("bwrap", FakeProcess("the-honkers-railway-launcher")),), True),  # Flatpak 版启动器
    ((FakeProcess("StarRail.exe"), FakeProcess("wineserver")), True),
    ((FakeProcess("winedevice.exe"),), False),
    ((), False),
])
def test_gamescope_icon_loader_is_not_mistaken_for_the_launcher(launched, expected):
    # 误判时，游戏崩溃后会一直等待窗口而不重新启动。
    icon_loader = FakeProcess("bwrap", FakeProcess("bwrap", FakeProcess("glycin-svg")))
    gamescope = FakeProcess("gamescope-wl", icon_loader, FakeProcess("gamescopereaper", *launched))
    assert linux_local._launch_in_progress(gamescope) is expected


@pytest.mark.parametrize("window_class, window_pid, expected", [
    (("starrail.exe", "starrail.exe"), None, True),   # 普通 Wine
    (("steam_proton", "steam_proton"), 42, True),     # 基于 Proton 的 Wine
    (("steam_app_0", "steam_app_0"), 42, True),
    (("steam_proton", "steam_proton"), 7, False),     # 桌面上其他用 Proton 运行的游戏
    (("steam_proton", "steam_proton"), None, False),
    (("firefox", "Firefox"), 42, False),              # 其他沙盒里编号恰好相同的程序
    (None, 42, False),
])
def test_game_window_is_recognised_across_wine_builds(window_class, window_pid, expected):
    assert x11._is_game_window(window_class, window_pid, {"starrail", "starrail.exe"}, {42}) is expected


def test_capture_uses_window_relative_positions(controller, attach):
    session = attach(Session())
    image, position, scale = controller.capture_frame((0.5, 0.25, 0.25, 0.5))
    assert (image.size, position, scale) == ((480, 540), (960, 270, 480, 540), 1)
    assert session.events == [("grab", 960, 270, 480, 540)]


def test_capture_scales_a_4k_window_to_1080p(controller, attach):
    attach(Session(x11.GameWindow(7, 3840, 2160)))
    image, position, scale = controller.capture_frame((0.5, 0.5, 0.5, 0.5))
    assert (image.size, position, scale) == ((960, 540), (1920, 1080, 960, 540), 0.5)


def test_capture_distinguishes_a_missing_window_from_an_exited_game(controller, monkeypatch):
    monkeypatch.setattr(x11, "find_game_processes", lambda _names: [])
    monkeypatch.setattr(controller, "process_running", lambda: True)
    assert controller.capture_frame() is False
    monkeypatch.setattr(controller, "process_running", lambda: False)
    with pytest.raises(GameWindowLost):
        controller.capture_frame()


def test_black_capture_layer_is_reported_instead_of_reading_black_frames(controller, attach):
    session = attach(Session(), bypasses_window=True)
    with pytest.raises(InputInterrupted):
        controller.switch_to_game()
    assert session.closed and controller.is_game_running()


def test_desktop_window_without_focus_is_not_reported_as_ready(controller, attach, monkeypatch):
    clock = iter(range(100))
    monkeypatch.setattr(linux_local.time, "monotonic", lambda: next(clock))
    session = attach(Session(gamescope=False, focus=False))
    assert controller.switch_to_game() is False
    assert session.activated == 1


def test_running_game_is_reused(controller, monkeypatch):
    monkeypatch.setattr(controller, "is_game_running", lambda: False)
    monkeypatch.setattr(controller, "process_running", lambda: True)
    monkeypatch.setattr(linux_local.subprocess, "Popen", lambda *_args, **_options: pytest.fail("不应重复启动游戏"))
    assert controller.start_game_process() and controller.launched_new_process is False


def test_missing_gamescope_does_not_start_the_launcher(controller, monkeypatch):
    monkeypatch.setattr(controller, "is_game_running", lambda: False)
    monkeypatch.setattr(controller, "process_running", lambda: False)
    monkeypatch.setattr(linux_local.shutil, "which", lambda name: None if name == "gamescope" else name)
    monkeypatch.setattr(linux_local.subprocess, "Popen", lambda *_args, **_options: pytest.fail("不应启动"))
    assert controller.start_game_process() is False


@pytest.mark.parametrize("mode, advice", [("window", "手动启动"), ("headless", "gamescope 窗口中运行")])
def test_launcher_waiting_for_the_user_is_reported_once(controller, monkeypatch, mode, advice):
    warnings = []
    now = [100.0]
    controller.gamescope_mode = mode
    monkeypatch.setattr(controller, "log_warning", warnings.append)
    monkeypatch.setattr(controller, "is_game_running", lambda: False)
    monkeypatch.setattr(controller, "process_running", lambda: False)
    monkeypatch.setattr(controller, "_attach", lambda: (None, None))
    monkeypatch.setattr(linux_local, "_own_gamescopes", lambda: [object()])
    monkeypatch.setattr(linux_local, "_launch_in_progress", lambda _process: True)
    monkeypatch.setattr(linux_local.time, "monotonic", lambda: now[0])
    assert controller.start_game_process()
    assert not controller.switch_to_game() and not warnings
    now[0] += linux_local._LAUNCHER_WAITING_SECONDS
    assert not controller.switch_to_game() and not controller.switch_to_game()
    assert len(warnings) == 1 and advice in warnings[0]


def test_drag_releases_the_button_when_interrupted(controller, attach):
    session = attach(Session())
    handler = X11Input(controller, Log())
    move, calls = session.move, []

    def fail_midway(window, x, y):
        calls.append((x, y))
        if len(calls) == 3:
            raise x11.X11Error("断开")
        move(window, x, y)

    session.move = fail_midway
    with pytest.raises(x11.X11Error):
        handler.mouse_drag(0, 0, 100, 100, duration=0.1)
    assert session.events[-1] == ("button", 1, False)


def test_release_all_releases_held_keys(controller, attach):
    session = attach(Session())
    handler = X11Input(controller, Log())
    handler.press_key_down("esc")
    handler.release_all()
    handler.release_all()
    assert session.events == [("key", 9, True), ("key", 9, False)]


def test_text_uses_shift_and_never_logs_the_characters(controller, attach):
    session = attach(Session())
    messages = []
    logger = SimpleNamespace(debug=messages.append, error=messages.append)
    handler = X11Input(controller, logger)
    assert handler.secretly_write("aA", interval=0) is True
    assert session.events == [("key", 38, True), ("key", 38, False), ("key", 50, True), ("key", 38, True),
                              ("key", 38, False), ("key", 50, False)]
    assert handler.secretly_write("密", interval=0) is False
    assert messages == ["键盘输入 ***", "键盘输入 *** 出错"]


@pytest.mark.parametrize("task, supported", [("daily", True), ("currencywars", True), ("fight", False), ("kitchen", False)])
def test_windows_only_tasks_are_not_offered(monkeypatch, task, supported):
    monkeypatch.setattr(connection_values, "LINUX_LOCAL_CLIENT", True)
    config = Config(control_backend="local", ui_profile="pc_1080")
    assert tasks.task_is_supported(task, config) is supported
