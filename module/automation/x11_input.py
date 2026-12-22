"""Linux 本地客户端的键鼠输入：通过 XTEST 发送到游戏所在的 X 显示。

游戏在 gamescope 中运行时有自己的指针和键盘，不会移动用户桌面上的鼠标，也不要求游戏窗口在前台。
坐标相对于游戏窗口，与 LinuxLocalGameController.capture_frame 返回的位置一致。
"""
from math import ceil, isfinite
import time

from module.automation.input_base import InputBase, begin_input_dispatch, input_deadline_reached
from module.automation.x11 import BUTTON_LEFT, BUTTON_WHEEL_DOWN, BUTTON_WHEEL_UP
from utils.pause import pause_ctl


# 游戏按帧读取输入，按下和松开落在同一帧时可能漏掉点击。
_CLICK_SECONDS = 0.05
_KEY_SECONDS = 0.03
_SCROLL_INTERVAL = 0.02


class X11Input(InputBase):
    reports_dispatch = True

    def __init__(self, controller, logger):
        self._controller = controller
        self.logger = logger
        self._held_keys = {}
        self._button_down = False

    # ---------- 鼠标 ----------

    def _press_button(self):
        session, _ = self._controller.target()
        session.button(BUTTON_LEFT, True)
        self._button_down = True

    def _release_button(self):
        if not self._button_down:
            return
        self._button_down = False
        session, _ = self._controller.target()
        session.button(BUTTON_LEFT, False)

    def _move(self, x, y):
        session, window = self._controller.target()
        session.move(window, x, y)

    def mouse_click(self, x, y):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            self._move(x, y)
            self._press_button()
            try:
                time.sleep(_CLICK_SECONDS)
            finally:
                self._release_button()
            self.logger.debug(f"鼠标点击 ({x}, {y})")
        except Exception as e:
            self.logger.error(f"鼠标点击出错：{e}")
            return False

    def mouse_down(self, x, y):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            self._move(x, y)
            self._press_button()
            self.logger.debug(f"鼠标按下 ({x}, {y})")
        except Exception as e:
            self.logger.error(f"鼠标按下出错：{e}")
            return False

    def mouse_up(self):
        try:
            self._release_button()
            self.logger.debug("鼠标释放")
        except Exception as e:
            self.logger.error(f"鼠标释放出错：{e}")
            return False

    def mouse_move(self, x, y):
        try:
            self._move(x, y)
            self.logger.debug(f"鼠标移动 ({x}, {y})")
        except Exception as e:
            self.logger.error(f"鼠标移动出错：{e}")

    def mouse_move_relative(self, dx, dy=0):
        dx, dy = float(dx), float(dy)
        if not isfinite(dx) or not isfinite(dy):
            raise ValueError("相对鼠标位移必须为有限数值")
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            session, _ = self._controller.target()
            session.move_relative(dx, dy)
            return True
        except Exception as e:
            self.logger.error(f"视角转动出错：{e}")
            return False

    def mouse_drag(self, start_x, start_y, end_x, end_y, duration=0.5, end_pause=0.0, repeats=1):
        duration = max(0.0, float(duration or 0.0))
        steps = max(1, ceil(duration * 60))
        try:
            for index in range(repeats):
                pause_ctl.check_stop()
                if input_deadline_reached(time.monotonic()):
                    return False
                self._move(start_x, start_y)
                pause_ctl.check_stop()
                if not begin_input_dispatch(time.monotonic()):
                    return False
                try:
                    self._press_button()
                    started = time.monotonic()
                    for step in range(1, steps + 1):
                        pause_ctl.check_stop()
                        progress = step / steps
                        remaining = started + duration * progress - time.monotonic()
                        if remaining > 0:
                            time.sleep(remaining)
                        self._move(start_x + (end_x - start_x) * progress, start_y + (end_y - start_y) * progress)
                    if end_pause and index == repeats - 1:
                        release_at = time.monotonic() + end_pause
                        while (remaining := release_at - time.monotonic()) > 0:
                            pause_ctl.check_stop()
                            time.sleep(min(1 / 60, remaining))
                finally:
                    self._release_button()
                pause_ctl.check_stop()
            self.logger.debug(f"鼠标拖动 ({start_x}, {start_y}) -> ({end_x}, {end_y})")
            return True
        except Exception as e:
            self.logger.error(f"鼠标拖动出错：{e}")
            raise

    def mouse_scroll(self, count, direction=-1, pause=True):
        if not count or not direction:
            return
        button = BUTTON_WHEEL_UP if direction > 0 else BUTTON_WHEEL_DOWN
        try:
            session, _ = self._controller.target()
            for _ in range(count):
                session.button(button, True)
                session.button(button, False)
                if pause:
                    time.sleep(_SCROLL_INTERVAL)
            self.logger.debug(f"滚轮滚动 {count * direction} 次")
        except Exception as e:
            self.logger.error(f"滚轮滚动出错：{e}")

    # ---------- 键盘 ----------

    def _key_down(self, key):
        session, _ = self._controller.target()
        found = session.keycode(key)
        if found is None:
            raise ValueError("当前键盘布局没有该按键")
        code, _ = found
        session.key(code, True)
        self._held_keys[str(key).lower()] = code

    def _key_up(self, key):
        code = self._held_keys.pop(str(key).lower(), None)
        if code is not None:
            session, _ = self._controller.target()
            session.key(code, False)

    def _tap(self, key, wait_time):
        self._key_down(key)
        try:
            time.sleep(wait_time)
        finally:
            self._key_up(key)

    def press_key(self, key, wait_time=0.2):
        pause_ctl.check_stop()
        if not begin_input_dispatch(time.monotonic()):
            return False
        try:
            self._tap(key, wait_time)
            self.logger.debug(f"键盘按下 {key}")
            return True
        except Exception as e:
            self.logger.error(f"键盘按下 {key} 出错：{e}")
            return False

    def press_key_down(self, key):
        try:
            self._key_down(key)
            self.logger.debug(f"键盘按下 {key}")
        except Exception as e:
            self.logger.error(f"键盘按下 {key} 出错：{e}")

    def press_key_up(self, key):
        try:
            self._key_up(key)
            self.logger.debug(f"键盘释放 {key}")
        except Exception as e:
            self.logger.error(f"键盘释放 {key} 出错：{e}")

    def secretly_press_key(self, key, wait_time=0.2):
        try:
            self._tap(key, wait_time)
            self.logger.debug("键盘按下 *")
        except Exception:
            self.logger.error("键盘按下 * 出错")

    def press_mouse(self, wait_time=0.2):
        try:
            self._press_button()
            try:
                time.sleep(wait_time)
            finally:
                self._release_button()
            self.logger.debug("按下鼠标左键")
        except Exception as e:
            self.logger.error(f"按下鼠标左键出错：{e}")

    def secretly_write(self, text, interval=0.1):
        try:
            session, _ = self._controller.target()
            shift, _ = session.keycode("shift")
            for character in text:
                pause_ctl.check_stop()
                found = session.keycode(character)
                if found is None:
                    raise ValueError
                code, shifted = found
                if not begin_input_dispatch(time.monotonic()):
                    return False
                if shifted:
                    session.key(shift, True)
                try:
                    session.key(code, True)
                    time.sleep(_KEY_SECONDS)
                    session.key(code, False)
                finally:
                    if shifted:
                        session.key(shift, False)
                time.sleep(interval)
            pause_ctl.check_stop()
            self.logger.debug("键盘输入 ***")
            return True
        except Exception:
            pause_ctl.check_stop()
            # 不记录异常内容，避免把账号密码中的字符写进日志。
            self.logger.error("键盘输入 *** 出错")
            return False

    def release_all(self):
        """任务结束或切换后端时松开仍按住的键鼠。游戏已退出时没有可释放的输入。"""
        try:
            self._release_button()
            for key in tuple(self._held_keys):
                self._key_up(key)
        except Exception as e:
            self.logger.debug(f"释放键鼠时游戏已不可用：{e}")
        self._held_keys.clear()
