"""Unified batch controls and global hotkeys under the title bar."""

import time
from ctypes import byref, windll, wintypes
from dataclasses import dataclass

from PySide6.QtCore import QCoreApplication, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy

from ok import Handler
from ok.ui.qt.Communicate import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.feedback import Pill, ProgressRing, StatusDot
from ok.ui.qt.kit.icons import icon as kit_icon
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import set_style_property, theme
from ok.ui.qt.shell.connection import ConnectionPopover
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

HOTKEY_ID = 999
START_HOTKEY_ID = 1000
STOP_HOTKEY_ID = 1001
WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000
START_SHORTCUT = "Alt+F10"
STOP_SHORTCUT = "Alt+F11"
HOTKEY_KEYS = {'F9': 0x78, 'F10': 0x79, 'F11': 0x7A, 'F12': 0x7B}


def _t(context: str, text: str) -> str:
    return QCoreApplication.translate(context, text)


def format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


def game_display_name(config) -> str:
    """The translated ``game_name`` config, or a generic "Game"."""

    from ok import og

    name = (config or {}).get('game_name')
    if name:
        return og.app.tr(name) if og.app is not None else name
    return _t("RunBar", "Game")


@dataclass
class RunState:
    """What the right side of the run bar shows."""

    button: str  # start, resume, stop, pause, cancel or disabled
    button_text: str = ""
    message: str = ""
    tone: str = "neutral"  # tone of the message text
    task: object = None  # the one-time task being run, if any
    queued: int = 0
    starting: bool = False


def compute_run_state(executor, device_manager, starting: bool = False, game_name: str = "Game",
                      app_name: str = "", batch_name: str = "", batch_ready: bool = True) -> RunState:
    """Use the same main action for the displayed batch and the active executor."""
    start_app = _t("RunBar", "Start {name}").format(name=app_name).strip()
    pause_app = _t("RunBar", "Pause {name}").format(name=app_name).strip()
    owner = getattr(executor, "exclusive_owner", None)
    if owner is not None:
        return RunState("disabled", start_app,
                        _t("MainWindow", "{owner} is controlling the app. Other tasks are stopped.")
                        .format(owner=owner), "warning")
    if starting:
        return RunState("cancel", _t("RunBar", "Cancel"),
                        _t("RunBar", "Launching {name}").format(name=game_name), starting=True)

    task = executor.current_task
    if task is not None and task in executor.onetime_tasks and task.enabled:
        queued = len([t for t in executor.onetime_task_queue if t is not task and t.enabled])
        if executor.paused or task.paused:
            return RunState("resume", _t("TaskCard", "Resume"), task=task, queued=queued)
        message = "" if executor.can_capture() else _t("StartCard", "Paused: PC Game Window Must Be in Front!")
        return RunState("stop", _t("TaskCard", "Stop"), message, "danger" if message else "neutral",
                        task=task, queued=queued)

    if batch_name:
        text = _t("RunBar", "Start {name}").format(name=batch_name)
        if not batch_ready:
            return RunState("disabled", text, "请先勾选要运行的任务")
        return RunState("start", text)

    if executor.paused:
        device = device_manager.get_preferred_device() if device_manager else None
        if device is not None and not device.get("connected"):
            return RunState("start", _t("RunBar", "Start {name}").format(name=game_name))
        return RunState("start", start_app)
    if not executor.connected():
        return RunState("pause", pause_app, _t("StartCard", "Game Window Disconnected"), "danger")
    if executor.active_trigger_task_count():
        if not executor.can_capture():
            return RunState("pause", pause_app, _t("StartCard", "Paused: PC Game Window Must Be in Front!"), "danger")
        return RunState("pause", pause_app)
    return RunState("pause", pause_app, _t("StartCard", "Waiting for task to be enabled"))


class ConnectionPill(QPushButton):
    """Status dot, game name, resolution and the capture/interaction methods."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(40)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.dot = StatusDot("neutral")
        self.name_label = Label("", "strong")
        self.resolution_label = Label("", "caption")
        self.capture_chip = Label("", "chip")
        self.interaction_chip = Label("", "chip")
        self.chevron = QLabel()
        self.chevron.setFixedSize(14, 14)
        for widget in (self.dot, self.name_label, self.resolution_label, self.capture_chip, self.interaction_chip,
                       self.chevron):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(10)
        layout.addWidget(self.dot)
        layout.addWidget(self.name_label)
        layout.addWidget(self.resolution_label)
        layout.addWidget(self.capture_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.interaction_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.chevron)
        theme.changed.connect(self._refresh_chevron)
        self.set_open(False)

    def set_open(self, open_: bool) -> None:
        set_style_property(self, "open", open_)
        self._refresh_chevron()

    def _refresh_chevron(self) -> None:
        # The popover opens downward from the toolbar.
        name = "chevron-up" if self.property("open") else "chevron-down"
        self.chevron.setPixmap(kit_icon(name, "text_tertiary", 2).pixmap(QSize(14, 14), self.devicePixelRatioF()))

    def sizeHint(self) -> QSize:
        return QSize(self.layout().sizeHint().width(), self.height())

    def update_from(self, device_manager) -> None:
        device = device_manager.get_preferred_device() if device_manager else None
        if device is None:
            self.dot.set_tone("neutral")
            self.name_label.setText(_t("RunBar", "No game selected"))
            for label in (self.resolution_label, self.capture_chip, self.interaction_chip):
                label.hide()
            return
        connected = bool(device.get('connected'))
        self.dot.set_tone("success" if connected else "neutral")
        self.name_label.setText(str(device.get('nick') or device.get('address') or ''))
        resolution = device.get('resolution') if connected else _t("StartTab", "Disconnected")
        self.resolution_label.setText(str(resolution or ''))
        self.resolution_label.setVisible(bool(resolution))
        capture = device_manager.get_preferred_capture() if device.get('device') == 'windows' else None
        interaction = (
            (device_manager.get_preferred_interaction()
             if hasattr(device_manager, 'get_preferred_interaction')
             else device_manager.config.get('interaction'))
            if device.get('device') == 'windows'
            else None
        )
        self.capture_chip.setText(str(capture or ''))
        self.capture_chip.setVisible(bool(capture))
        self.interaction_chip.setText(str(interaction or ''))
        self.interaction_chip.setVisible(bool(interaction))


class RunBar(QFrame):
    """Connection pill, executor status and the executor button."""

    HEIGHT = 52
    toggle_requested = Signal()
    start_requested = Signal()
    stop_requested = Signal()

    def __init__(self, exit_event, parent=None, *, current_page=None):
        super().__init__(parent)
        from ok import og
        self.setFixedHeight(self.HEIGHT)
        self._starting = False
        self._launch_deadline = 0.0
        self._state = None
        self._current_page = current_page

        self.connection_pill = ConnectionPill(self)
        self.popover = ConnectionPopover(self)
        self.connection_pill.clicked.connect(self.toggle_popover)
        self.popover.closed.connect(lambda: self.connection_pill.set_open(False))
        self.popover.changed.connect(self.refresh)

        self.ring = ProgressRing(18)
        self.task_label = Label("", "strong")
        self.elapsed_label = Label("", "mono")
        self.queue_pill = Pill("", "neutral")
        self.message_label = Label("", "secondary")
        self.executor_button = Button("", "power", "tonal")
        self.executor_button.clicked.connect(self.toggle_executor)
        self.toggle_requested.connect(self.toggle_pause)
        self.start_requested.connect(self.start_execution)
        self.stop_requested.connect(self.stop_execution)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 12, 0)
        layout.setSpacing(12)
        layout.addWidget(self.connection_pill)
        layout.addStretch(1)
        for widget in (self.ring, self.task_label, self.elapsed_label, self.queue_pill,
                       self.message_label):
            layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.executor_button)
        theme.install(self)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

        communicate.executor_paused.connect(self._on_event)
        communicate.window.connect(self._on_event)
        communicate.task.connect(self._on_event)
        communicate.executor_exclusive.connect(self._on_event)
        communicate.adb_devices.connect(self._on_devices)
        communicate.starting_emulator.connect(self._on_starting)

        self.basic_options = og.executor.basic_options
        self.current_hotkey = "UNINIT"
        self._actions_registered = False
        self.handler = Handler(exit_event, "RunBarHotkey")
        self.handler.post(self._check_hotkey, 0.1)
        self.refresh()

    # --- state ----------------------------------------------------------------

    def _batch_page(self):
        page = self._current_page() if self._current_page is not None else None
        return page if callable(getattr(page, "start_batch", None)) else None

    def _compute_state(self) -> RunState:
        from ok import og
        config = og.config or {}
        controller = getattr(og.app, "start_controller", None)
        starting = self._starting or getattr(controller, "starting", False) is True
        batch = self._batch_page()
        return compute_run_state(
            og.executor, og.device_manager, starting, game_display_name(config),
            config.get("gui_title") or "", batch.name if batch is not None else "",
            batch.can_start_batch() if batch is not None else True,
        )

    def refresh(self) -> None:
        from ok import og
        state = self._compute_state()
        self._state = state
        self.connection_pill.update_from(og.device_manager)

        running_task = state.task is not None
        self.ring.setVisible(state.starting)
        self.task_label.setVisible(running_task)
        self.elapsed_label.setVisible(running_task or state.starting)
        self.queue_pill.setVisible(running_task and state.queued > 0)
        self.message_label.setVisible(bool(state.message))
        self.message_label.setText(state.message)
        self.message_label.setStyleSheet(
            "" if state.tone == "neutral" else f"color: {theme.color(state.tone).name()};")
        if running_task:
            self.task_label.setText(og.app.tr(state.task.name))
            started = getattr(state.task, 'start_time', 0) or 0
            self.elapsed_label.setText(format_elapsed(time.time() - started) if started else "")
            self.queue_pill.setText(_t("RunBar", "+{count} queued").format(count=state.queued))
        elif state.starting:
            left = max(0, self._launch_deadline - time.time())
            self.elapsed_label.setText(format_elapsed(left))

        button = self.executor_button
        button.setEnabled(state.button != "disabled")
        button.setText(state.button_text)
        if state.button in ("start", "resume", "disabled"):
            button.set_icon("play")
            button.set_variant("tonal" if state.button == "disabled" else "primary")
            button.set_hint(START_SHORTCUT)
        else:
            button.set_icon("x" if state.button == "cancel" else "stop")
            button.set_variant("secondary" if state.button == "cancel" else "danger")
            button.set_hint(STOP_SHORTCUT)
        button.setToolTip(f"{START_SHORTCUT} 开始或继续 · {STOP_SHORTCUT} 停止")

    def _on_event(self, *_args) -> None:
        self.refresh()

    def _on_devices(self, finished=True) -> None:
        if self.popover.isVisible():
            self.popover.refresh(finished)
        self.refresh()

    def _on_starting(self, done, error, seconds_left) -> None:
        self._starting = not done
        if not done:
            self._launch_deadline = time.time() + (seconds_left or 0)
        self.refresh()

    # --- actions --------------------------------------------------------------

    def toggle_popover(self) -> None:
        if not self.popover.isVisible():
            self.popover.refresh()
            self.connection_pill.set_open(True)
        self.popover.toggle(self.connection_pill, above=False)

    def open_popover(self) -> None:
        if not self.popover.isVisible():
            self.toggle_popover()

    def toggle_executor(self) -> None:
        state = self._compute_state()
        if state.button in ("stop", "cancel", "pause"):
            self.stop_execution()
        else:
            self.start_execution()

    def start_execution(self) -> None:
        from ok import og

        state = self._compute_state()
        if state.button == "resume":
            state.task.unpause()
        elif state.button == "start":
            if batch := self._batch_page():
                batch.start_batch()
            else:
                og.app.start_controller.start()
        self.refresh()

    def stop_execution(self) -> None:
        from ok import og

        if og.executor.exclusive_owner is not None:
            return
        controller = og.app.start_controller
        if controller.starting or self._starting:
            controller.cancel_start()
        og.executor.stop_automation()
        self.refresh()

    def toggle_pause(self) -> None:
        from ok import og

        state = self._compute_state()
        if state.button in ("disabled", "cancel"):
            return
        if state.button == "resume":
            state.task.unpause()
        elif og.executor.paused:
            og.app.start_controller.start()
        else:
            og.executor.pause()
        self.refresh()

    # --- global hotkey (runs on the handler thread) ----------------------------

    def dispose(self) -> None:
        """Release the hotkey and stop polling so a replacement run bar can bind it."""
        self.timer.stop()
        self.handler.post(self._release_hotkey)
        self.handler.join(1)

    def _release_hotkey(self) -> None:
        # RegisterHotKey belongs to the handler thread, including its release.
        for hotkey_id in (HOTKEY_ID, START_HOTKEY_ID, STOP_HOTKEY_ID):
            windll.user32.UnregisterHotKey(None, hotkey_id)
        self.handler.stop()

    def _check_hotkey(self) -> None:
        if not self._actions_registered:
            self._actions_registered = True
            for hotkey_id, key, display in (
                (START_HOTKEY_ID, "F10", START_SHORTCUT), (STOP_HOTKEY_ID, "F11", STOP_SHORTCUT)
            ):
                if not windll.user32.RegisterHotKey(None, hotkey_id, MOD_ALT | MOD_NOREPEAT, HOTKEY_KEYS[key]):
                    logger.error(f"Failed to register hotkey {display}")
        new_hotkey = self.basic_options.get("Start/Stop")
        if new_hotkey != self.current_hotkey:
            self._rebind_hotkey(new_hotkey)
            self.current_hotkey = new_hotkey
        msg = wintypes.MSG()
        actions = {
            HOTKEY_ID: self.toggle_requested,
            START_HOTKEY_ID: self.start_requested,
            STOP_HOTKEY_ID: self.stop_requested,
        }
        # Drain only hotkey messages. Dispatch to the Qt GUI thread.
        while windll.user32.PeekMessageW(byref(msg), None, WM_HOTKEY, WM_HOTKEY, 1):
            if action := actions.get(msg.wParam):
                action.emit()
        self.handler.post(self._check_hotkey, 0.1)

    @staticmethod
    def _rebind_hotkey(hotkey) -> None:
        windll.user32.UnregisterHotKey(None, HOTKEY_ID)
        if hotkey in HOTKEY_KEYS:
            if not windll.user32.RegisterHotKey(None, HOTKEY_ID, MOD_NOREPEAT, HOTKEY_KEYS[hotkey]):
                logger.error(f"Failed to register pause hotkey {hotkey}")
