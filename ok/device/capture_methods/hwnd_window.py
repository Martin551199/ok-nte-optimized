import threading
import time

import win32api
import win32con
import win32gui
import win32process

from ok.core.events import communicate
from ok.core.notifications import alert_info
from ok.util.GlobalConfig import basic_options
from ok.util.logger import Logger
from ok.util.window import (show_title_bar, hide_title_bar, set_window_style, get_window_bounds, resize_window,
                            is_foreground_window, find_hwnd, resolution_matches)

from ok.device.capture_methods.base import BaseWindowsCaptureMethod
from ok.device.capture_methods.bitblt_utils import get_crop_point

logger = Logger.get_logger(__name__)

# --resize enforcement (see HwndWindow.check_enforced_size), in seconds.
ENFORCE_SETTLE_TIME = 1  # a wrong frame size must last this long before resizing
ENFORCE_MIN_INTERVAL = 2  # first interval between resizes, doubled after each one
ENFORCE_MAX_INTERVAL = 60
ENFORCE_STABLE_TIME = 30  # size held this long after a resize: back to the first interval
DISPLAY_SETTLE_TIME = 1.5

# Back off repeated background mute polls only. Unmute can be a one-off
# request when the user changes settings or closes the app.
AUDIO_UNAVAILABLE_RETRY_SECONDS = 60.0
_E_NOTFOUND = -2147023728  # HRESULT_FROM_WIN32(ERROR_NOT_FOUND)
_audio_retry_after = {}
_audio_retry_lock = threading.Lock()


class HwndWindow:

    def __init__(self, exit_event, title, exe_name=None, frame_width=0, frame_height=0, player_id=-1, hwnd_class=None,
                 global_config=None, device_manager=None, top_hwnd_class=None):
        super().__init__()
        logger.info(
            f'HwndWindow init title:{title} player_id:{player_id} exe_name:{exe_name} hwnd_class:{hwnd_class} top_hwnd_class:{top_hwnd_class}')
        self.app_exit_event = exit_event
        self.exe_names = None
        self.visible_monitors = []
        self.device_manager = device_manager
        self.to_handle_mute = True
        self.title = title
        self.stop_event = threading.Event()
        self.visible = False
        self.player_id = player_id
        self.window_width = 0
        self.window_height = 0
        self.client_width = 0
        self.client_height = 0
        self.x = 0
        self.y = 0
        self.width = 0
        self.height = 0
        self.hwnd = 0
        self.frame_width = 0
        self.frame_height = 0
        self.exists = False
        self.title = None
        self.exe_full_path = None
        self.real_width = 0
        self.real_height = 0
        self.real_x_offset = 0
        self.real_y_offset = 0
        self.scaling = 1.0
        self.frame_aspect_ratio = 0
        self.last_mute_check = 0
        self.hwnds = []
        self.top_hwnd = 0
        self.top_offset_x = 0
        self.top_offset_y = 0

        self.hwnd_class = hwnd_class
        self.top_hwnd_class = top_hwnd_class
        self.pos_valid = False
        self._hwnd_title = ""
        self.monitors_bounds = ()
        self._position_invalid_since = None
        self._window_position_was_valid = False
        self._resize_lock = threading.Lock()
        self._adaptive_resolution = None
        self._adaptive_mismatch_since = None
        self._adaptive_next_resize = 0
        # Size requested with --resize, kept in force by check_enforced_size (see enforce_size).
        self._enforced_size = None
        self._enforce_mismatch_since = 0
        self._enforce_last_resize = 0
        self._enforce_interval = ENFORCE_MIN_INTERVAL
        self._frame_size = None
        self._frame_size_time = 0
        # (hwnd, style, ex_style) from before try_resize_to made the window borderless.
        self._style_before_borderless = None
        self.mute_option = global_config.get_config(basic_options)
        self.global_config = global_config
        self.mute_option.validator = self.validate_mute_config
        self.update_window(title, exe_name, frame_width, frame_height, player_id, hwnd_class, top_hwnd_class)
        self.thread = threading.Thread(target=self.update_window_size, name="update_window_size", daemon=True)
        self.thread.start()

    def validate_mute_config(self, key, value):
        from ok.device.capture_methods.browser import BrowserCaptureMethod
        if self.device_manager and isinstance(self.device_manager.capture_method, BrowserCaptureMethod):
            # BrowserAudioMute polls this setting and restores page volume.
            return True, None
        if key == 'Mute Game while in Background' and self.hwnd:
            logger.info(f'validate_mute_config {value}')
            if value:
                self.handle_mute(value)
            else:
                logger.info(f'config changed unmute set_mute_state {value}')
                set_mute_state(self.hwnd, 0)
        return True, None

    def stop(self):
        try:
            self.stop_event.set()
            window_thread = getattr(self, 'thread', None)
            if window_thread is not None and window_thread is not threading.current_thread():
                window_thread.join(timeout=1)
        except Exception as error:
            logger.error(f'hwnd window close failed: {error}')

    def _front_hwnd_candidates(self):
        return list(dict.fromkeys(hwnd for hwnd in (self.top_hwnd, self.hwnd) if hwnd))

    def _top_hwnd_info(self, hwnds):
        if not hwnds:
            return None

        for hwnd_info in hwnds:
            if hwnd_info[0] != self.hwnd:
                return hwnd_info
        return hwnds[0]

    def _activate_hwnd(self, hwnd):
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
            if self.is_foreground():
                return True
        except Exception:
            pass
        # Windows blocks SetForegroundWindow from a background process unless it
        # recently received input; an Alt tap satisfies that rule in the session,
        # and toggling HWND_TOPMOST lifts the window above other windows.
        try:
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        except Exception:
            pass
        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
        try:
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        except Exception:
            pass
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        return True

    def bring_to_front(self):
        errors = []
        for refreshed in (False, True):
            hwnds = self._front_hwnd_candidates()
            if not hwnds:
                if not refreshed:
                    self.do_update_window_size()
                    continue
                logger.warning('bring_to_front failed: no hwnd found')
                return False

            invalid_hwnds = []
            for hwnd in hwnds:
                try:
                    if not win32gui.IsWindow(hwnd):
                        invalid_hwnds.append(hwnd)
                        continue
                    if self._activate_hwnd(hwnd):
                        return True
                except Exception as e:
                    errors.append(f'{hwnd}: {e}')

            if invalid_hwnds and len(invalid_hwnds) == len(hwnds) and not refreshed:
                self.do_update_window_size()
                continue
            if invalid_hwnds:
                errors.append(f'invalid hwnds: {invalid_hwnds}')
            break

        logger.warning(f'bring_to_front failed: {", ".join(errors)}')
        return False

    def try_resize_to(self, resize_to, force=False):
        """Fit the first usable client size on the monitor that owns the game window."""
        if not force and not self.global_config.get_config('Basic Options').get('Auto Resize Game Window'):
            return False
        with self._resize_lock:
            hwnd = self.hwnd
            if not hwnd or self.window_width <= 0 or win32gui.IsIconic(hwnd):
                return False
            monitor = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST))
            work, screen = monitor['Work'], monitor['Monitor']
            candidates = [size for size in resize_to if fits_bounds(*size, screen)]
            if not candidates:
                logger.warning(f'No requested client size {resize_to} fits {monitor["Device"]} {screen}')
                return False
            if win32gui.GetWindowPlacement(hwnd)[1] == win32con.SW_SHOWMAXIMIZED:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            self._show_window_frame()
            _, _, outer_width, outer_height, width, height, scaling = get_window_bounds(hwnd)
            border = max(0, outer_width - width)
            title_height = max(0, outer_height - height)
            for target_width, target_height in candidates:
                framed_width, framed_height = target_width + border, target_height + title_height
                if fits_bounds(framed_width, framed_height, work):
                    success = self._resize_window(hwnd, framed_width, framed_height, work)
                else:
                    if not self._hide_window_frame():
                        continue
                    _, _, outer_width, outer_height, width, height, _ = get_window_bounds(hwnd)
                    borderless_width = target_width + max(0, outer_width - width)
                    borderless_height = target_height + max(0, outer_height - height)
                    success = (fits_bounds(borderless_width, borderless_height, screen)
                               and self._resize_window(hwnd, borderless_width, borderless_height, screen))
                    if not success or (self.client_width, self.client_height) != (target_width, target_height):
                        self._show_window_frame()
                if success and (self.client_width, self.client_height) == (target_width, target_height):
                    logger.info(f'Resized game client to {target_width}x{target_height} on '
                                f'{monitor["Device"]} {screen}, DPI scale {scaling:.0%}')
                    return True
            logger.warning(f'Game window did not accept any size in {candidates}')
            return False

    def _resize_window(self, hwnd, window_width, window_height, bounds):
        resized = resize_window(hwnd, window_width, window_height, bounds)
        self.do_update_window_size()
        return resized and self.hwnd == hwnd

    def _hide_window_frame(self):
        previous = hide_title_bar(self.hwnd)
        if previous is None:
            return False
        self._style_before_borderless = (self.hwnd, *previous)
        return True

    def _show_window_frame(self):
        """Give the window its title bar back, with the frame it had before a borderless resize."""
        saved = self._style_before_borderless
        self._style_before_borderless = None
        if saved is not None and saved[0] == self.hwnd:
            set_window_style(*saved)
        else:
            show_title_bar(self.hwnd)

    def enforce_size(self, size):
        """Keep the client area at ``size`` (width, height) for the rest of the run.

        Games reset their own resolution at times (a starting game once its renderer is up, again
        after login or a loading screen), undoing a resize. While enforced, captured frames of
        another size make check_enforced_size resize the window back, with a growing interval
        between attempts so a game that keeps switching back is not fought in a tight loop.
        """
        self._enforced_size = (int(size[0]), int(size[1]))
        self._enforce_mismatch_since = 0
        self._enforce_last_resize = time.time()
        self._enforce_interval = ENFORCE_MIN_INTERVAL
        self._frame_size = None
        logger.info(f'enforce window size {size[0]}x{size[1]}')

    def report_frame_size(self, width, height, now=None):
        """Called with the size of every captured frame; check_enforced_size acts on it."""
        self._frame_size = (int(width), int(height))
        self._frame_size_time = time.time() if now is None else now

    def configure_adaptive_resolution(self, ratio, min_size, sizes):
        self._adaptive_resolution = (ratio, min_size, tuple(sizes))

    def accepts_task_frame(self, width, height):
        policy = self._adaptive_resolution
        if policy is None or not self.auto_resize_enabled():
            return True
        return self.pos_valid and resolution_matches(width, height, *policy[:2])

    def auto_resize_enabled(self):
        return self.global_config.get_config('Basic Options').get('Auto Resize Game Window', True)

    def check_adaptive_resolution(self, now=None):
        policy = self._adaptive_resolution
        if policy is None:
            return False
        ratio, min_size, sizes = policy
        now = time.monotonic() if now is None else now
        frame = self._frame_size
        needs_resize = (
            self.hwnd and self.exists and not win32gui.IsIconic(self.hwnd) and self.auto_resize_enabled()
            and frame is not None and 0 < time.time() - self._frame_size_time < 5
            and not resolution_matches(*frame, ratio, min_size)
            and not resolution_matches(self.client_width, self.client_height, ratio, min_size)
        )
        if not needs_resize:
            self._adaptive_mismatch_since = None
            return False
        if self._adaptive_mismatch_since is None:
            self._adaptive_mismatch_since = now
            return False
        if now - self._adaptive_mismatch_since < ENFORCE_SETTLE_TIME or now < self._adaptive_next_resize:
            return False
        self._adaptive_next_resize = now + 5
        logger.info(f'Game capture changed to {frame[0]}x{frame[1]}, adapting window to the current display')
        return self.try_resize_to(sizes)

    def check_enforced_size(self, now=None):
        """Resize back to the enforced size when captured frames have the wrong size.

        A resize happens only when the latest frame (captured after the last resize) and the
        window's client area both differ from the enforced size, the mismatch has lasted
        ENFORCE_SETTLE_TIME (the game may be switching modes), and the interval since the last
        resize has passed. The interval doubles after each resize up to ENFORCE_MAX_INTERVAL and
        drops back to ENFORCE_MIN_INTERVAL once the size has held for ENFORCE_STABLE_TIME.
        Returns True if it resized.
        """
        size = self._enforced_size
        if size is None:
            return False
        now = time.time() if now is None else now
        if not self.hwnd or not self.exists or self.window_width <= 0 or win32gui.IsIconic(self.hwnd):
            self._enforce_mismatch_since = 0
            return False
        frame_size = self._frame_size
        fresh = frame_size is not None and self._frame_size_time > self._enforce_last_resize
        # Frames may be cropped from the client area: only act when resizing can change something.
        if not fresh or frame_size == size or (self.client_width, self.client_height) == size:
            self._enforce_mismatch_since = 0
            if (self._enforce_interval > ENFORCE_MIN_INTERVAL
                    and now - self._enforce_last_resize >= ENFORCE_STABLE_TIME):
                self._enforce_interval = ENFORCE_MIN_INTERVAL
            return False
        if not self._enforce_mismatch_since:
            self._enforce_mismatch_since = now
            return False
        if (now - self._enforce_mismatch_since < ENFORCE_SETTLE_TIME
                or now - self._enforce_last_resize < self._enforce_interval):
            return False
        logger.warning(f'captured frame is {frame_size[0]}x{frame_size[1]}, resize window back to '
                       f'{size[0]}x{size[1]} (next retry after {self._enforce_interval:g}s at the earliest)')
        self._enforce_last_resize = now
        self._enforce_mismatch_since = 0
        try:
            return bool(self.try_resize_to([size], force=True))
        finally:
            self._enforce_interval = min(self._enforce_interval * 2, ENFORCE_MAX_INTERVAL)

    def update_window(self, title, exe_name, frame_width, frame_height, player_id=-1, hwnd_class=None,
                      top_hwnd_class=None):
        self.player_id = player_id
        self.title = title
        if isinstance(exe_name, str):
            self.exe_names = [exe_name]
        else:
            self.exe_names = exe_name
        if self.hwnd_class != hwnd_class:
            self._adaptive_resolution = None
            self._frame_size = None
            self._position_invalid_since = None
            self._window_position_was_valid = False
        self.hwnd_class = hwnd_class
        self.top_hwnd_class = top_hwnd_class
        self.update_frame_size(frame_width, frame_height)

    def update_frame_size(self, width, height):
        logger.debug(f"update_frame_size:{self.frame_width}x{self.frame_height} to {width}x{height}")
        if width != self.frame_width or height != self.frame_height:
            self.frame_width = width
            self.frame_height = height
            if width > 0 and height > 0:
                self.frame_aspect_ratio = width / height
                logger.debug(f"HwndWindow: frame ratio: width: {width}, height: {height}")
        self.hwnd = 0
        self.do_update_window_size()

    def update_window_size(self):
        try:
            while not self.app_exit_event.is_set() and not self.stop_event.is_set():
                self.do_update_window_size()
                try:
                    if not self.check_enforced_size():
                        self.check_adaptive_resolution()
                except Exception as error:
                    logger.error(f'check_enforced_size exception: {error}')
                time.sleep(0.2)
            if self.hwnd and self.mute_option.get('Mute Game while in Background'):
                logger.info(f'exit reset mute state to 0')
                set_mute_state(self.hwnd, 0)
        except Exception as error:
            logger.error(f'update_window_size exception: {error}')

    def get_abs_cords(self, x, y):
        return self.x + x, self.y + y

    def get_capture_origin(self):
        """Return the screen origin of the cropped game content."""
        if self.real_x_offset != 0 or self.real_y_offset != 0:
            offset_x = self.real_x_offset
            offset_y = self.real_y_offset
        else:
            offset_x, offset_y = get_crop_point(
                self.client_width, self.client_height, self.width, self.height)
        return self.x + offset_x, self.y + offset_y

    def get_top_window_cords(self, x, y):
        return x - self.top_offset_x, y - self.top_offset_y

    @property
    def capture_target_signature(self):
        hwnds = tuple(hwnd_info[0] for hwnd_info in (self.hwnds or []))
        return (
            self.hwnd,
            self.top_hwnd,
            self.width,
            self.height,
            self.client_width,
            self.client_height,
            self.real_x_offset,
            self.real_y_offset,
            self.real_width,
            self.real_height,
            self.scaling,
            hwnds,
        )

    def _update_screen_position(self, x, y, width, height, minimized):
        bounds = get_monitors_bounds()
        if bounds != self.monitors_bounds:
            logger.info(f'Active display bounds changed: {self.monitors_bounds} -> {bounds}')
            self.monitors_bounds = bounds
            self._position_invalid_since = None
        self.pos_valid = not minimized and check_pos(x, y, width, height, bounds)
        if self.pos_valid:
            self._position_invalid_since = None
            self._window_position_was_valid = True
            return
        if not self._window_position_was_valid:
            return
        now = time.monotonic()
        if self._position_invalid_since is None:
            self._position_invalid_since = now
            return
        # Lid and monitor changes can briefly expose stale window geometry.
        if now - self._position_invalid_since < DISPLAY_SETTLE_TIME:
            return
        self._window_position_was_valid = False
        manager = self.device_manager
        if isinstance(manager.capture_method, BaseWindowsCaptureMethod) and manager.executor and manager.executor.pause():
            logger.warning(f'Game window minimized or outside active displays: {(x, y, width, height)}, {bounds}')
            communicate.notification.emit('Paused because game window is minimized or out of screen!',
                                          None, True, True, "start", None, None)

    def do_update_window_size(self):
        if self.device_manager and getattr(self.device_manager, 'capture_method', None):
            from ok.device.capture_methods.browser import BrowserCaptureMethod
            if isinstance(self.device_manager.capture_method, BrowserCaptureMethod):
                return
        try:
            changed = False
            exists = False
            visible, x, y = self.visible, self.x, self.y
            window_width, window_height = self.window_width, self.window_height
            client_width, client_height = self.client_width, self.client_height
            width, height, scaling = self.width, self.height, self.scaling
            name, find_hwnd_res, exe_full_path, real_x_offset, real_y_offset, real_width, real_height, hwnds = find_hwnd(
                self.title,
                self.exe_names or self.device_manager.config.get('selected_exe'),
                self.frame_width, self.frame_height, player_id=self.player_id, class_name=self.hwnd_class,
                selected_hwnd=self.device_manager.config.get('selected_hwnd'),
                top_hwnd_class=self.top_hwnd_class, last_hwnd=self.hwnd)

            if find_hwnd_res > 0 and self.hwnd != find_hwnd_res:
                old_hwnd = self.hwnd
                self.hwnd = find_hwnd_res
                self.exe_full_path = exe_full_path
                self._hwnd_title = ""
                self._position_invalid_since = None
                self._window_position_was_valid = False
                logger.info(
                    f'do_update_window_size hwnd changed from {old_hwnd} to {self.hwnd} top {hwnds[0][0] if hwnds else self.hwnd} {self.exe_full_path} {win32gui.GetClassName(self.hwnd)} real:{real_x_offset},{real_y_offset},{real_width},{real_height}')
                changed = True

            if find_hwnd_res > 0:
                self.hwnds = hwnds
                self.real_x_offset = real_x_offset
                self.real_y_offset = real_y_offset
                self.real_width = real_width
                self.real_height = real_height
                top_hwnd_info = self._top_hwnd_info(hwnds)
                self.top_hwnd = top_hwnd_info[0] if top_hwnd_info else self.hwnd
                self.top_offset_x = 0
                self.top_offset_y = 0
                if top_hwnd_info:
                    bg_hwnd_info = next((w for w in hwnds if w[0] == self.hwnd), None)
                    if bg_hwnd_info:
                        self.top_offset_x = top_hwnd_info[4] - bg_hwnd_info[4]
                        self.top_offset_y = top_hwnd_info[5] - bg_hwnd_info[5]

            exists = self.hwnd > 0
            minimized = False
            if self.hwnd > 0:
                exists = win32gui.IsWindow(self.hwnd)
                if exists:
                    visible = self.is_foreground()
                    minimized = bool(win32gui.IsIconic(self.hwnd))
                    x, y, window_width, window_height, width, height, scaling = get_window_bounds(
                        self.hwnd)
                    client_width, client_height = width, height
                    if self.frame_aspect_ratio != 0 and height != 0:
                        window_ratio = width / height
                        if window_ratio < self.frame_aspect_ratio:
                            cropped_window_height = int(width / self.frame_aspect_ratio)
                            height = cropped_window_height
                    self._update_screen_position(x, y, width, height, minimized)
                else:
                    if self.global_config.get_config('Basic Options').get(
                            'Exit App when Game Exits') and self.device_manager.executor is not None and self.device_manager.executor.pause():
                        alert_info('Auto exit because game exited', True)
                        communicate.quit.emit()
                    else:
                        communicate.notification.emit('Game Exited', None, True, True, None, None, None)
                    self.hwnd = 0
                    self.pos_valid = False
                    visible = False
                if visible != self.visible:
                    self.visible = visible
                    for visible_monitor in self.visible_monitors:
                        visible_monitor.on_visible(visible)
                    changed = True

                if changed or (time.time() - self.last_mute_check > 2):
                    self.handle_mute()
                    self.last_mute_check = time.time()

                if (window_width != self.window_width or window_height != self.window_height or
                    client_width != self.client_width or client_height != self.client_height or
                    x != self.x or y != self.y or width != self.width or height != self.height or scaling != self.scaling) and (
                        not minimized and client_width > 0 and client_height > 0):
                    self.x, self.y = x, y
                    self.window_width, self.window_height = window_width, window_height
                    self.client_width, self.client_height = client_width, client_height
                    self.width, self.height, self.scaling = width, height, scaling
                    changed = True
                if self.exists != exists:
                    self.exists = exists
                    changed = True
                if changed:
                    device = self.device_manager.get_preferred_device()
                    if device:
                        logger.info(f"hwnd changed,connected:{self.exists}")
                        device['connected'] = self.exists
                        device['width'] = width
                        device['height'] = height
                        device['resolution'] = f"{width}x{height}"
                        communicate.adb_devices.emit(True)
                    logger.info(
                        f"do_update_window_size changed,visible:{self.visible},exists:{self.exists} x:{self.x} y:{self.y} window:{self.width}x{self.height} self.window:{self.window_width}x{self.window_height} real:{self.real_width}x{self.real_height} scale:{self.scaling:.0%}")
                    capture_x, capture_y = self.get_capture_origin()
                    communicate.window.emit(self.visible, capture_x, capture_y,
                                            self.window_width, self.window_height,
                                            self.width,
                                            self.height, self.scaling)
        except Exception as e:
            logger.error(f"do_update_window_size exception", e)

    def is_foreground(self):
        if is_foreground_window(self.hwnd):
            return True
        for w in self.hwnds:
            if is_foreground_window(w[0]):
                return True
        return False

    def handle_mute(self, mute=None):
        if mute is None:
            mute = self.mute_option.get('Mute Game while in Background')
        if self.hwnd and self.to_handle_mute and mute:
            set_mute_state(self.hwnd, 0 if self.visible else 1)

    def frame_ratio(self, size):
        if self.frame_width > 0 and self.width > 0:
            return int(size / self.frame_width * self.width)
        else:
            return size

    @property
    def hwnd_title(self):
        if not self._hwnd_title:
            if self.hwnd:
                self._hwnd_title = win32gui.GetWindowText(self.hwnd)
        return self._hwnd_title

    def __str__(self) -> str:
        return str(
            f"title_{self.title}_{self.exe_names}_{self.width}x{self.height}_{self.hwnd}_{self.exists}_{self.visible}")



def check_pos(x, y, width, height, monitors_bounds):
    return width > 0 and height > 0 and is_window_in_screen_bounds(x, y, width, height, monitors_bounds)


def get_monitors_bounds():
    return tuple(sorted(rect for _, _, rect in win32api.EnumDisplayMonitors()))


def fits_bounds(width, height, bounds):
    left, top, right, bottom = bounds
    return width <= right - left and height <= bottom - top


def is_window_in_screen_bounds(window_left, window_top, window_width, window_height, monitors_bounds):
    window_right, window_bottom = window_left + window_width, window_top + window_height
    # Allow a small border overhang and cover the whole viewport across adjacent displays.
    monitors = [(l - 20, t - 20, r + 20, b + 20) for l, t, r, b in monitors_bounds]
    cuts = {window_top, window_bottom}
    cuts.update(y for _, top, _, bottom in monitors for y in (top, bottom) if window_top < y < window_bottom)
    rows = sorted(cuts)
    for top, bottom in zip(rows, rows[1:]):
        intervals = sorted((left, right) for left, t, right, b in monitors if t <= top and b >= bottom)
        covered = window_left
        for left, right in intervals:
            if left > covered:
                break
            covered = max(covered, right)
            if covered >= window_right:
                break
        if covered < window_right:
            return False
    return True


def get_mute_state(hwnd):
    try:
        from pycaw.api.audioclient import ISimpleAudioVolume
        from pycaw.utils import AudioUtilities
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        sessions = AudioUtilities.GetAllSessions()
        for session in sessions:
            if session.Process and session.Process.pid == pid:
                volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                return volume.GetMute()
        return 0
    except Exception as e:
        logger.warning(f"get_mute_state exception: {e}")
        return 0


def _audio_not_found(error):
    return (getattr(error, 'hresult', None) == _E_NOTFOUND
            or getattr(error, 'winerror', None) == _E_NOTFOUND
            or isinstance(error, OSError) and error.errno == _E_NOTFOUND)


def _missing_audio_endpoint(audio, error):
    # GetAllSessions can also fail while enumerating individual sessions.
    # Confirm the default render endpoint itself is missing.
    if not _audio_not_found(error):
        return False
    try:
        return audio.GetSpeakers() is None
    except Exception as probe_error:
        if _audio_not_found(probe_error):
            return True
        raise


def _mute_sessions(audio, target, mute):
    now = time.monotonic()
    with _audio_retry_lock:
        for key, deadline in list(_audio_retry_after.items()):
            if deadline <= now:
                del _audio_retry_after[key]
        if mute and target in _audio_retry_after:
            return ()

    try:
        sessions = audio.GetAllSessions()
    except Exception as error:
        if not _missing_audio_endpoint(audio, error):
            raise
        with _audio_retry_lock:
            if target in _audio_retry_after:
                return ()
            _audio_retry_after[target] = now + AUDIO_UNAVAILABLE_RETRY_SECONDS
        logger.warning(f"No default audio endpoint, skip mute for {target}. Exception: {error}")
        return ()

    with _audio_retry_lock:
        _audio_retry_after.pop(target, None)
    return sessions


def set_mute_state(hwnd, mute):
    try:
        from pycaw.api.audioclient import ISimpleAudioVolume
        from pycaw.utils import AudioUtilities
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        for session in _mute_sessions(AudioUtilities, (hwnd, pid), mute):
            if session.Process and session.Process.pid == pid:
                volume = session._ctl.QueryInterface(ISimpleAudioVolume)
                volume.SetMute(mute, None)
                break
    except Exception as e:
        logger.warning(f"set_mute_state failed for hwnd={hwnd}, mute={mute}: {e}")
