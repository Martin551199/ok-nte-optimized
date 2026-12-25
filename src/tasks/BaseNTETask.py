import inspect
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, List

from ok import (
    BaseTask,
    Box,
    CannotFindException,
    Logger,
    TaskDisabledException,
    WaitFailedException,
    og,
    safe_get,
)

from src import text_black_color
from src.events import ConfirmationRequested, communicate
from src.Labels import Labels
from src.patches.bot_notification_patch import BotNotificationMessage
from src.scene.NTEScene import NTEScene
from src.scene.PositionMap import PositionMap
from src.tasks.mixin.CharUIMixin import CharUIMixin
from src.tasks.mixin.MovementMixin import MovementMixin
from src.tasks.mixin.OgMixin import OgMixin
from src.tasks.mixin.RoundMixin import RoundMixin
from src.tasks.mixin.VisionMixin import VisionMixin
from src.utils import clock
from src.utils import image_utils as iu
from src.utils import vision_utils as vu
from src.utils.log_gate import LogGateMixin

logger = Logger.get_logger(__name__)
stamina_re = re.compile(r"(?<!\d)(\d++)/(\d++)")
MSG_MAIN_DETECTION_FAILED = (
    "主界面检测失败。建议操作: \n"
    "1. 关闭显卡滤镜与锐化功能；\n"
    "2. 尝试开启 Windows “自动管理应用的颜色”设置。"
)
MSG_WORLD_DETECTION_FAILED = "大世界检测失败: 请检查游戏内 UI 透明度是否已设置为 1.0。"
MSG_ACCOUNT_CONFIRMATION = "游戏入口等待确认。请在游戏窗口完成登录并进入主界面，任务随后继续。"
ACCOUNT_CONFIRMATION = re.compile(r"^(?:(?:使用其他方式)?登[录錄入]|log\s*in|sign\s*in)$", re.I)
LOGIN_SUBMIT_BUTTON = re.compile(r"^(?:登[录錄入]|log\s*in|sign\s*in)$", re.I)
MANUAL_LOGIN_REQUIRED = re.compile(
    r"(?:验证码|获取验证码|请输入|输入密码|密码登录|扫码|二维码|滑块|安全验证|人机|图形验证|captcha|verify|password|qr\s*code)",
    re.I,
)
LOGIN_LOADING_TEXT = re.compile(
    r"(?:正在)?(?:登[录錄入]|加[载載]|连[接結]|验[证證])中|loading|logging\s*in|connecting",
    re.I,
)
GAME_ENTRY = re.compile(r"^(?:[点點][击擊])?(?:进入游戏|進入遊戲|开始游戏|開始遊戲)$|^(?:enter|start)\s+game$", re.I)
LOGIN_POPUP_RETRY_DELAY = 4.0
LOGIN_POPUP_MAX_ATTEMPTS = 5
LOGIN_POPUP_CONFIRM_DELAY = 25.0
LOGIN_POST_CLOSE_SETTLE = 4.0
GAME_ENTRY_RETRY_DELAY = 3.0
GAME_ENTRY_MAX_ATTEMPTS = 15
GAME_ENTRY_CONFIRM_DELAY = 48.0
TRAVEL_TEXT = re.compile(r"^(?:快速\s*)?[传傳]\s*送$|^(?:fast\s+travel|teleport)$", re.I)
MOUSE_CONTROL_WARNING_TITLE = "鼠标占用警告"
MOUSE_CONTROL_WARNING = (
    "即将运行: {mode}\n\n"
    "此任务会频繁控制鼠标。\n"
    "停止方法: 按热键暂停 ok-nte, 再手动停止任务。\n\n"
    "当前热键: {hotkey}\n"
    "如不确定热键, 请点击取消, 确认后再运行。"
)


class BaseNTETask(
    CharUIMixin,
    MovementMixin,
    VisionMixin,
    RoundMixin,
    OgMixin,
    LogGateMixin,
    BaseTask,
):
    clock = clock
    CONF_CLAIM_REWARD_COUNT = "领取奖励次数"
    DEFAULT_MOVE = False
    INFO_DAILY_FAILURE_REASON = "日常失败原因"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scene: NTEScene | None = None
        self.key_config = self.get_global_config("Game Hotkey Config")
        self.monthly_card_config = self.get_global_config("Monthly Card Config")
        self.sound_config = self.get_global_config("Sound Trigger Config")
        self.pos = PositionMap(self)
        self._init_char_ui_state()
        self.next_monthly_card_start: datetime | None = None
        self._account_confirmation_pending = False
        self._manual_login_required = False
        self._login_popup_seen = False
        self._login_popup_clicked_at = None
        self._login_popup_last_click_at = None
        self._login_popup_attempts = 0
        self._login_popup_closed_at = None
        self._game_entry_clicked_at = None
        self._game_entry_last_click_at = None
        self._game_entry_attempts = 0
        self._game_entry_retried = False
        self._last_interval_action_time: dict[Any, clock.TimePoint] = {}
        self._action_interval_lock = threading.Lock()

    @property
    def instructions(self) -> str | None:
        """Resolve a (Chinese, English) pair using the current app language."""
        text = self._instructions
        if isinstance(text, tuple):
            chinese, english = text
            return chinese if self.is_chinese() else english
        return self.tr(text)

    @instructions.setter
    def instructions(self, text: str | tuple[str, str] | None) -> None:
        self._instructions = text

    def log_bot_info(self, message: str, **kwargs) -> None:
        """Log and notify locally and through the enabled external providers."""
        self.log_info(BotNotificationMessage(message), notify=True, **kwargs)

    def set_daily_failure_reason(self, reason: str | tuple[str, str] | None) -> None:
        """Record a localized plain-text failure reason in task info for daily reports."""
        if isinstance(reason, tuple):
            chinese, english = reason
            reason = chinese if self.is_chinese() else english
        text = str(reason).strip() if reason is not None else ""
        if text:
            self.info_set(self.INFO_DAILY_FAILURE_REASON, text)
        elif isinstance(self.info, dict):
            self.info.pop(self.INFO_DAILY_FAILURE_REASON, None)

    def add_claim_reward_count_config(self, default=0):
        self.default_config.update({self.CONF_CLAIM_REWARD_COUNT: default})
        self.config_description.update(
            {self.CONF_CLAIM_REWARD_COUNT: "设置为0则领取当前体力可领取的全部奖励"}
        )

    def confirm_mouse_control_warning(
        self, *, mode: str | None = None, close_delay_seconds: int = 3
    ) -> bool:
        try:
            hotkey = og.executor.basic_options.get("Start/Stop")
        except Exception:
            hotkey = "--"

        if mode is None:
            mode = self.tr(self.name)

        confirmation = ConfirmationRequested(
            self.tr(MOUSE_CONTROL_WARNING_TITLE),
            self.tr(MOUSE_CONTROL_WARNING).format(mode=mode, hotkey=hotkey),
            rich_text=False,
            hide_cancel=False,
            close_delay_seconds=close_delay_seconds,
        )
        communicate.confirmation_requested.emit(confirmation)
        return confirmation.wait_for_response()

    @property
    def thread_pool_executor(self) -> ThreadPoolExecutor | None:
        if og.my_app is None:
            return None
        return og.my_app.get_thread_pool_executor()

    @staticmethod
    def submit_periodic_task(delay, task, *args, **kwargs):
        """
        提交一个循环任务到线程池。
        如果要停止循环，任务函数应返回 False。

        :param task: 要执行的函数
        :param delay: 每次执行后的间隔时间（秒）
        :param args: 位置参数
        :param kwargs: 关键字参数
        """
        if og.my_app is None:
            return
        return og.my_app.submit_periodic_task(delay, task, *args, **kwargs)

    def openvino_detect(
        self,
        frame=None,
        sync: bool = False,
        box: Box = None,
        threshold: float = 0.7,
        force: bool = False,
        mask_regions=None,
        *,
        model: str = "target",
        label: str | None = None,
    ) -> List[Box] | None:
        """Run the selected model and optionally filter detections by class label."""
        if og.my_app is None:
            return []
        box_name = f"openvino_{model}"
        if box is None:
            box = self.box_of_screen(0, 0, 1, 1, name=box_name)
        else:
            box.name = box_name
        self.draw_boxes(boxes=box, color="blue")
        if frame is None:
            frame = self.frame
        results = og.my_app.openvino_detect(
            image=frame,
            sync=sync,
            box=box,
            threshold=threshold,
            force=force,
            mask_regions=mask_regions,
            model=model,
            label=label,
        )
        if results:
            self.draw_boxes(boxes=results, color="red")
        return results

    def openvino_clear_cache(self, model: str = "target"):
        """清空缓存"""
        if og.my_app is None:
            return
        og.my_app.openvino_clear_cache(model)

    def get_last_openvino_image(self, model: str = "target"):
        if og.my_app is None:
            return None
        detector = og.my_app.get_openvino_detector(model, wait=False)
        return detector.latest_image if detector is not None else None

    def openvino_available(self, model: str = "target") -> bool | None:
        app = og.my_app
        return app.get_openvino_detector(model).available if app is not None else None

    def parse_ocr_number(self, ocr_result) -> int:
        if not ocr_result:
            return 0

        result = "".join(item.name for item in ocr_result)
        result = re.sub(r"[,.]", "", result)
        match = re.search(r"(\d+)", result)
        if not match:
            return 0

        try:
            return int(match.group(1))
        except ValueError:
            self.log_warning(f"OCR number parse error: {result}")
            return 0

    # fmt: off
    def click(self, x: int | Box | List[Box] = -1, y=-1, move_back=None, name=None,
              interval=-1, move=None, down_time=0.02, after_sleep=0, key='left',
              hcenter=False, vcenter=False, action_name=None) -> Any:
        if action_name is not None:
            if not self._check_action_interval(action_name, interval):
                return False
            interval = -1

        if move is None:
            move = self.DEFAULT_MOVE
        if move_back is None:
            move_back = move
        return super().click(
            x, y, move_back=move_back, name=name, interval=interval, move=move,
            down_time=down_time, after_sleep=after_sleep, key=key,
            hcenter=hcenter, vcenter=vcenter
        )

    def operate_click(self, x: int | Box | List[Box] = -1, y=-1, restore_cursor=True, name=None,
                      interval=-1, down_time=0.02, after_sleep=0, key='left',
                      hcenter=False, vcenter=False, action_name=None) -> Any:
        action_name = action_name or "operate_click"
        if not self._check_action_interval(action_name, interval):
            return False
        result = self.operate(
            lambda: self.click(
                x, y, name=name, interval=-1, move=True, down_time=down_time,
                after_sleep=0, key=key, hcenter=hcenter, vcenter=vcenter
            ),
            block=True,
            restore_cursor=restore_cursor,
        )
        self.sleep(after_sleep)
        return result

    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0, action_name=None) -> bool:
        if action_name is not None:
            if not self._check_action_interval(action_name, interval):
                return False
            interval = -1
        return super().send_key(
            key, down_time=down_time, interval=interval, after_sleep=after_sleep
        )
    # fmt: on

    def _check_action_interval(self, action_name: Any, interval: float) -> bool:
        if interval <= 0:
            return True
        # action_name must be a stable identifier, not a dynamic value.
        with self._action_interval_lock:
            now = self.clock.now()
            last_time = self._last_interval_action_time.get(action_name, self.clock.UNSET)
            if now - last_time < interval:
                return False
            self._last_interval_action_time[action_name] = now
            return True

    def _get_interval_func_key(self, func: Callable):
        bound_func = getattr(func, "__func__", None)
        if bound_func is not None:
            return (
                "func_interval",
                "bound_method",
                id(getattr(func, "__self__", None)),
                bound_func,
            )

        code = getattr(func, "__code__", None)
        if code is not None:
            return ("func_interval", "code", code, None)

        try:
            hash(func)
        except TypeError:
            return ("func_interval", "id", id(func), None)
        return ("func_interval", "callable", func, None)

    def run_with_interval(
        self,
        func: Callable,
        interval: float,
        *args,
        action_name=None,
        **kwargs,
    ) -> Any:
        """按函数自己的时间间隔执行，未到间隔时返回 False。"""
        action_name = action_name or self._get_interval_func_key(func)
        if not self._check_action_interval(action_name, interval):
            return False
        return func(*args, **kwargs)

    def operate(self, func: Callable, block=True, restore_cursor=True):
        from src.interaction.NTEInteraction import NTEInteraction

        if isinstance(self.executor.interaction, NTEInteraction):
            return self.executor.interaction.operate(func, block, restore_cursor=restore_cursor)
        else:
            return func()

    def move_mouse_relative(self, dx, dy):
        from src.interaction.NTEInteraction import NTEInteraction

        if isinstance(self.executor.interaction, NTEInteraction):
            self.bring_to_front(after_sleep=1)
            return self.executor.interaction.move_mouse_relative(dx, dy)

    def get_char_box(self, index: int):
        box = self.get_box_by_name(f"box_char_{index + 1}")
        if self._char_ui_offset:
            box = self._shift_char_ui_box(box)
        return box

    def is_char_at_index(self, index, threshold=0.5, frame=None, char_count=None):
        detection = self._get_current_char_detection(frame=frame, char_count=char_count)
        score = detection.scores[index]
        new = f"idx {index} conf {score:.3f} {detection.reason}"
        if detection.accepted and detection.index == index and score < threshold:
            self.info_set("current char", new)
            return True
        self.run_with_interval(lambda: self.info_set("current char", new), 0.5)

    def is_in_team(self, frame=None) -> Box | None:
        frame = self.frame if frame is None else frame
        if frame is None:
            self.log_warning("Received an empty or None frame. Skipping...")
            time.sleep(1)
            return
        box = self.find_one(
            Labels.health_bar_slash,
            mask_function=iu.mask_corners,
            horizontal_variance=0.01,
            vertical_variance=0.005,
            frame=frame,
        )
        if box is None and frame.shape[:2] == (720, 1280):
            # At 720p the HP slash is just 8 pixels wide. Corroborate a weak
            # slash with two separate party hotkeys before accepting this HUD.
            candidate = self.find_one(
                Labels.health_bar_slash,
                mask_function=iu.mask_corners,
                horizontal_variance=0.01,
                vertical_variance=0.005,
                threshold=0.45,
                frame=frame,
            )
            if candidate:
                hits = 0
                for index in range(4):
                    if self.find_one(
                        f"char_{index + 1}_text",
                        threshold=0.78,
                        mask_function=iu.mask_outside_white_rect,
                        horizontal_variance=0.005,
                        frame=frame,
                    ):
                        hits += 1
                        if hits == 2:
                            return candidate
        return box

    def in_team(self):
        if not self.is_in_team():
            return False, -1, 0

        if self.scene is not None:
            state, timestamp = self.scene.get_is_in_team_record()
            if state and (to_sleep := 0.5 - (self.clock.now() - timestamp)) > 0:
                self.sleep(to_sleep)

        arr = self._update_char_ui_offset()

        # self.log_debug(f"in_team {arr}")
        exist_count = 0
        for i in range(len(arr)):
            if arr[i] is not None:
                exist_count += 1

        if exist_count == 0:
            self.log_warning("in_team exist_count is 0")
            return False, -1, 0

        # The active slot can be the last one and has no numbered hotkey.
        current = self.get_current_char_index(char_count=min(len(arr), exist_count + 1))
        if current != -1 and safe_get(arr, current) is None:
            exist_count += 1

        if current == -1:
            self.log_warning("in_team not found current char")
            return False, -1, 0

        self.scene.set_logged_in()
        return True, current, exist_count

    def in_world(self) -> bool:
        return self.world_angle() is not None

    def world_angle(self) -> float | None:
        res = self.check_mini_map_arrow()
        return res[0]["angle"] if len(res) == 1 else None

    def check_mini_map_arrow(self) -> list[dict]:
        frame = self.frame
        res, _ = self.find_rotated_template(
            Labels.mini_map_arrow,
            box=self.pos.screen.minimap.player_arrow.to_box(),
            frame=frame,
            threshold=0.75,
            template_angle=15.5,
            frame_processor=lambda cropped: iu.binarize_bgr_by_brightness(
                cropped, threshold=200, to_bgr=False
            ),
        )
        # self.log_debug(f"in_world {res}, cost {self.clock.now() - now} ms")
        return res

    def in_team_and_world(self):
        in_team = self.is_in_team()
        in_world = self.in_world()
        return in_team and in_world

    def wait_in_team(
        self, time_out=30, raise_if_not_found=True, esc=False, settle_time=0
    ) -> Box | None:
        success = self.wait_until(
            self.is_in_team,
            time_out=time_out,
            raise_if_not_found=False,
            post_action=lambda: self.back(after_sleep=2) if esc else None,
            settle_time=settle_time,
        )
        if success:
            self.sleep(0.1)
        elif raise_if_not_found:
            msg = self.tr(MSG_MAIN_DETECTION_FAILED)
            self.log_error(msg, notify=True)
            raise CannotFindException(msg)
        return success

    def wait_in_team_and_world(self, time_out=30, raise_if_not_found=True, esc=False):
        success = self.wait_until(
            self.in_team_and_world,
            time_out=time_out,
            raise_if_not_found=False,
            post_action=lambda: self.back(after_sleep=2) if esc else None,
        )
        if success:
            self.sleep(0.1)
        elif raise_if_not_found:
            msg = self.tr(MSG_MAIN_DETECTION_FAILED)
            msg += "\n" + self.tr(MSG_WORLD_DETECTION_FAILED)
            self.log_error(msg, notify=True)
            raise CannotFindException(msg)
        return success

    def set_pynput_interaction(self):
        self.bring_to_front()
        self.set_interaction(1)

    def set_post_interaction(self):
        self.set_interaction(0)

    def set_interaction(self, idx=0):
        """
        通过索引 (idx) 设置交互方法。
        会从配置的交互列表中读取指定索引的方法。
        """

        def get_name(m):
            return getattr(m, "__name__", str(m))

        methods: list = og.device_manager.windows_capture_config.get("interaction", [])
        available_options = [get_name(m) for m in methods]

        m = safe_get(methods, idx)
        if m is None:
            self.log_error(
                f"无法设置交互方式：索引 {idx} 越界。当前可用选择有: {available_options}"
            )
            return
        og.device_manager.set_interaction(m)
        self.log_info(f"已切换交互式方式: {get_name(m)}")

    @property
    def interac_box(self):
        interac_box = self.get_box_by_name(Labels.interactable)
        interac_box = interac_box.copy(
            x_offset=-interac_box.width * 0.3,
            y_offset=-interac_box.height * 2.5,
            width_offset=interac_box.width * 0.6,
            height_offset=interac_box.height * 5,
            name="search_interac",
        )
        return interac_box

    def find_interac(self) -> list[Box]:
        return self.find_feature(
            Labels.interactable,
            box=self.interac_box,
            threshold=0.7,
            mask_function=interac_mask,
            use_gray_scale=True,
        )

    def walk_until_interac(self, direction="w", time_out=10, raise_if_not_found=False):
        ret = False
        try:
            self.middle_click(after_sleep=0.2)
            self.send_key_down(direction)
            ret = bool(
                self.wait_until(
                    self.find_interac,
                    time_out=time_out,
                    raise_if_not_found=raise_if_not_found,
                )
            )
        finally:
            self.send_key_up(direction)
        return ret

    def find_traval_button(self, match=TRAVEL_TEXT):
        box = self.get_box_by_name(Labels.teleport)
        w = box.width - (box.x - self.width_of_screen(0.99))
        y = -box.width * 0.2
        box = box.copy(y_offset=y, width_offset=w, height_offset=-y)
        if button := self.find_one(Labels.teleport, box=box):
            return button
        # The template is only the rounded end of a button. Verify the text for a wider search.
        search = self.box_of_screen(0.62, 0.68, 0.998, 0.99, name="teleport_search")
        button = self.find_one_scaled(
            Labels.teleport, box=search, scale_range=(0.8, 1.3), scale_step=0.1,
            threshold=0.85, use_gray_scale=True,
        )
        if button and self.find_travel_text(button, match):
            return button

    def find_travel_text(self, button, match=TRAVEL_TEXT):
        region = Box(
            max(0, button.x - 4 * button.height), button.y,
            to_x=min(self.width, button.x + button.width),
            to_y=min(self.height, button.y + button.height),
            name="teleport_text",
        )
        if isinstance(match, list):
            match = match.copy()
        results = self.ocr(box=region, match=match, threshold=0.75)
        if not results:
            results = self.ocr(
                box=region, match=match, threshold=0.75,
                frame_processor=lambda image: iu.create_color_mask(image, text_black_color, invert=True),
            )
        return results[0] if results else None

    def open_map(self, zoom="mid"):
        self.wait_until(
            lambda: self.find_one(Labels.map_zoom_in),
            time_out=30,
            pre_action=lambda: self.send_key("m", interval=2),
            raise_if_not_found=True,
        )
        self.sleep(1)

        if zoom is None:
            return

        if isinstance(zoom, str):
            if zoom == "max":
                self.operate_click(0.050, 0.372)
            elif zoom == "mid":
                self.operate_click(0.050, 0.526)
            elif zoom == "low":
                self.operate_click(0.050, 0.590)
            elif zoom == "min":
                self.operate_click(0.050, 0.680)
        elif callable(zoom):
            zoom()
        self.sleep(0.5)

    def _execute_map_teleport(self, find_func, zoom="mid", time_out=5):
        """
        通用的地图传送核心逻辑
        :param find_func: 查找传送点的具体策略函数
        :param time_out: 查找超时时间
        :param action_name: 动作名称（用于日志和点击操作）
        """
        # 1. 确保在主界面并打开地图
        self.ensure_main()
        self.open_map(zoom=zoom)

        # 2. 执行传入的自定义查找策略
        teleport = self.wait_until(find_func, time_out=time_out, raise_if_not_found=True)
        self.log_info(f"found map teleport {teleport}")

        # 3. 点击传送点并执行传送(Travel)
        self.operate_click(teleport)
        if not self.wait_feature(Labels.close_button, threshold=0.8, time_out=1):
            box = self.box_of_screen(0.578, 0.426, 0.607, 0.580)
            to_find = [Labels.map_big_teleport, Labels.map_small_teleport]
            max_conf = 0
            max_box = None
            for feature_name in to_find:
                feature = self.find_one_scaled(
                    feature_name,
                    box=box,
                    scale_range=(0.9, 1.0),
                    scale_step=0.05,
                    threshold=0.7,
                    use_gray_scale=True,
                )
                if feature and feature.confidence > max_conf:
                    max_conf = feature.confidence
                    max_box = feature
            if max_box:
                self.operate_click(max_box, after_sleep=1)
        self.click_traval_button()

        return teleport

    def click_nearest_map_teleport(self, zoom="low", threshold=0.7, time_out=5):
        """
        从屏幕中心向外延展搜索，点击最近的传送点
        """
        to_find = [Labels.map_big_teleport, Labels.map_small_teleport]
        template_boxes = [self.get_box_by_name(label) for label in to_find]
        max_template_size = max(
            max(template_box.width, template_box.height) for template_box in template_boxes
        )
        step = max(max_template_size, self.width_of_screen(0.02), 1)
        center_x = self.width_of_screen(0.5)
        center_y = self.height_of_screen(0.5)
        max_radius = max(self.width, self.height)

        # 定义中心向外扩展的查找策略
        def find_nearest_teleport():
            radius = step
            while radius <= max_radius:
                x = max(0, center_x - radius)
                y = max(0, center_y - radius)
                to_x = min(self.width, center_x + radius)
                to_y = min(self.height, center_y + radius)
                box = Box(x=x, y=y, to_x=to_x, to_y=to_y, name="nearest_map_teleport")
                teleport = self.find_best_match_in_box(box, to_find, threshold=threshold)
                if teleport:
                    return teleport
                radius += step

        # 调用通用方法
        return self._execute_map_teleport(
            find_func=find_nearest_teleport, zoom=zoom, time_out=time_out
        )

    def click_map_teleport(self, box, zoom="low", threshold=0.7, time_out=5):
        """
        在指定的 box 区域内搜索并点击传送点
        :param box: Box 对象，指定查找的固定范围
        """
        to_find = [Labels.map_big_teleport, Labels.map_small_teleport]

        # 定义特定区域的查找策略
        def find_teleport_in_box():
            return self.find_best_match_in_box(box, to_find, threshold=threshold)

        # 调用通用方法
        return self._execute_map_teleport(
            find_func=find_teleport_in_box, zoom=zoom, time_out=time_out
        )

    def teleport_on_spot(self, zoom="mid"):
        self.ensure_main()
        self.open_map(zoom=zoom)
        self.operate_click(0.5, 0.5, action_name="click_map_teleport")
        self.sleep(0.5)
        return self.click_traval_button(raise_if_not_found=False)

    def click_traval_button(self, travel_btn=None, raise_if_not_found=True, *, match=None):
        def find_button():
            if match is None:
                return self.find_traval_button()
            button = self.find_traval_button(match)
            return self.find_travel_text(button, match) if button else None

        if not isinstance(travel_btn, Box):
            travel_btn = self.wait_until(find_button, time_out=10, raise_if_not_found=raise_if_not_found)
        if not travel_btn:
            return False

        for attempt in range(2):
            if attempt:
                # Reacquire on the current frame. The map sidebar may have shifted after the first click.
                travel_btn = self.wait_until(find_button, time_out=2)
                if not travel_btn:
                    break
            self.operate_click(travel_btn, after_sleep=0.35)
            if self.wait_until(lambda: self._travel_panel_closed(match), time_out=7, settle_time=0.45):
                return True
        if raise_if_not_found:
            raise WaitFailedException("点击传送后没有离开地图或传送面板。")
        return False

    def _travel_panel_closed(self, match):
        if self.find_one(Labels.close_button, threshold=0.8):
            return False
        return not self.find_traval_button(TRAVEL_TEXT if match is None else match)

    def openF1panel(self):
        def action():
            if self.is_in_team():
                self.send_key("f1", after_sleep=1)
                self.log_info("send f1 key to open the panel")
            return self.wait_panel(Labels.f1_panel)

        result = self.retry_on_action(action, self.ensure_main)
        if not result:
            self.log_error("can't find panel, make sure f1 is the hotkey for panel", notify=True)
            raise CannotFindException("can't find panel, make sure f1 is the hotkey for panel")
        self.sleep(0.5)
        return result

    def openF2panel(self):
        def action():
            if self.is_in_team():
                self.send_key("f2", after_sleep=1)
                self.log_info("send f2 key to open the panel")
            return self.wait_panel(Labels.f2_panel)

        result = self.retry_on_action(action, self.ensure_main)
        if not result:
            self.log_error("can't find panel, make sure f2 is the hotkey for panel", notify=True)
            raise CannotFindException("can't find panel, make sure f2 is the hotkey for panel")
        self.sleep(0.5)
        return result

    def openF4panel(self):
        def action():
            if self.is_in_team():
                self.send_key("f4", after_sleep=1)
                self.log_info("send f4 key to open the panel")
            return self.wait_panel(Labels.f4_panel)

        result = self.retry_on_action(action, self.ensure_main)
        if not result:
            self.log_error("can't find panel, make sure f4 is the hotkey for panel", notify=True)
            raise CannotFindException("can't find panel, make sure f4 is the hotkey for panel")
        self.sleep(0.5)
        return result

    def openF5panel(self):
        def action():
            if self.is_in_team():
                self.send_key("f5", after_sleep=1)
                self.log_info("send f5 key to open the panel")
            return self.wait_panel(Labels.f5_panel)

        result = self.retry_on_action(action, self.ensure_main)
        if not result:
            self.log_error("can't find panel, make sure f5 is the hotkey for panel", notify=True)
            raise CannotFindException("can't find panel, make sure f5 is the hotkey for panel")
        self.sleep(1.5)
        return result

    def openESCpanel(self):
        def action():
            if self.is_in_team():
                self.send_key("esc", after_sleep=1)
                self.log_info("send esc key to open the panel")
            return self.wait_panel(Labels.esc_option, box=Labels.box_all_esc_options, threshold=0.3)

        result = self.retry_on_action(action, self.ensure_main)
        if not result:
            self.log_error("can't find panel, make sure esc is the hotkey for panel", notify=True)
            raise CannotFindException("can't find panel, make sure esc is the hotkey for panel")
        self.sleep(0.5)
        return result

    def wait_panel(
        self,
        feature,
        box=None,
        threshold=0.7,
        time_out=5,
        horizontal_variance=0.03,
        vertical_variance=0.03,
    ):
        result = self.wait_until(
            lambda: self.find_one(
                feature,
                box=box,
                threshold=threshold,
                horizontal_variance=horizontal_variance,
                vertical_variance=vertical_variance,
            ),
            time_out=time_out,
            settle_time=0.5,
        )
        logger.info(f"found {feature} {result}")
        return result

    def ensure_main(self, esc=True, in_world=False, check_exit=False, time_out=30):
        self._account_confirmation_pending = False
        self._manual_login_required = False
        self._login_popup_seen = False
        self._login_popup_clicked_at = None
        self._login_popup_last_click_at = None
        self._login_popup_attempts = 0
        self._login_popup_closed_at = None
        self._game_entry_clicked_at = None
        self._game_entry_last_click_at = None
        self._game_entry_attempts = 0
        self._game_entry_retried = False
        if not self.scene.logged_in():
            time_out = 600
        if not self.wait_until(
            lambda: self.is_main(esc=esc, in_world=in_world, check_exit=check_exit),
            time_out=time_out,
            raise_if_not_found=False,
            settle_time=0.25,
        ):
            if self._account_confirmation_pending:
                self.log_warning("等待账号登录确认超时，任务已停止。", notify=True)
                raise TaskDisabledException(MSG_ACCOUNT_CONFIRMATION)
            msg = self.tr(MSG_MAIN_DETECTION_FAILED)
            if in_world:
                msg += "\n" + self.tr(MSG_WORLD_DETECTION_FAILED)
            self.log_error(msg, notify=True)
            raise CannotFindException(msg)
        self.sleep(0.5)

    def is_main(self, esc=True, in_world=True, check_exit=False):
        if in_world:
            in_team_or_world = bool(self.in_team_and_world())
        else:
            in_team_or_world = bool(self.is_in_team())
        if in_team_or_world:
            self.scene.set_logged_in()
            if check_exit and self.find_exit():
                self.exit_anomaly()
            return True
        if self.handle_monthly_card(log=False):
            return
        if self.check_login():
            return
        if esc:
            self.send_key("esc", action_name="is_main", interval=2)

    def find_monthly_card(self):
        return self.find_one(Labels.monthly_card)

    def check_monthly_card(self):
        if (
            self.next_monthly_card_start is not None
            and 0 < (datetime.now(UTC) - self.next_monthly_card_start).total_seconds() < 120
            and not self.is_in_team()
            and self.find_monthly_card()
        ):
            return True
        return False

    def handle_monthly_card(self, log=True):
        monthly_card = self.find_monthly_card()
        if monthly_card is not None:
            self.log_info("monthly_card found click")
            timer = self.clock.timer(timeout=20)
            settle = self.clock.UNSET
            while not timer.expired():
                if self.find_monthly_card():
                    self.operate_click(0.50, 0.89, after_sleep=2)
                    settle = self.clock.UNSET
                    continue
                if self.find_one(Labels.reward_popup):
                    self.send_key("esc", after_sleep=2)
                    settle = self.clock.UNSET
                    continue
                if not settle:
                    settle = self.clock.now()
                elif self.clock.now() - settle > 2:
                    break
            else:
                self.wait_until(
                    self.is_in_team,
                    post_action=lambda: self.send_key("esc", after_sleep=2),
                    raise_if_not_found=True,
                )
            self.set_check_monthly_card(next_day=True)
        elif log:
            self.log_warning_gated("monthly_card not found")
        return monthly_card is not None

    def set_check_monthly_card(self, next_day=False):
        if self.monthly_card_config.get("Check Monthly Card"):
            now = datetime.now()
            hour = self.monthly_card_config.get("Monthly Card Time")
            # Calculate the next 4 o'clock in the morning
            next_four_am = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if now >= next_four_am or next_day:
                next_four_am += timedelta(days=1)
            next_monthly_card_start_date_time = next_four_am - timedelta(seconds=30)
            # Subtract 1 minute from the next 4 o'clock in the morning
            # Resolve the scheduled local date with OS timezone rules, including DST.
            self.next_monthly_card_start = next_monthly_card_start_date_time.astimezone(UTC)
            logger.info(
                "set next monthly card start time to {}".format(next_monthly_card_start_date_time)
            )
        else:
            self.next_monthly_card_start = None

    def _log_account_confirmation_warning(self):
        self.log_gated(
            "warning",
            MSG_ACCOUNT_CONFIRMATION,
            interval=120,
            notify=True,
            key="account_confirmation",
        )

    @staticmethod
    def _normalize_login_text(text: str) -> str:
        return re.sub(r"\s+(?=[\u4e00-\u9fff])", "", text).strip()

    def _find_game_account_popup(self) -> int:
        if self.is_browser() or self.is_adb():
            return 0
        hwnd_window = getattr(self, "hwnd", None)
        game_hwnd = getattr(hwnd_window, "hwnd", 0)
        if not game_hwnd:
            return 0
        try:
            import win32con
            import win32gui
            import win32process
            from ok.util.win32_window import _same_install, get_exe_by_hwnd, get_window_bounds
            from src import LAUNCHER_EXE

            _, game_pid = win32process.GetWindowThreadProcessId(game_hwnd)
            game_exe = getattr(hwnd_window, "exe_full_path", None) or get_exe_by_hwnd(game_hwnd)[1]
            gx, gy, _, _, gw, gh, _ = get_window_bounds(game_hwnd)
            launcher_names = {
                str(name).lower()
                for name in (LAUNCHER_EXE if isinstance(LAUNCHER_EXE, (list, tuple, set)) else (LAUNCHER_EXE,))
                if name
            }
            found = []

            def collect(hwnd, _):
                if found or hwnd == game_hwnd:
                    return True
                if not win32gui.IsWindowVisible(hwnd) or not win32gui.IsWindowEnabled(hwnd):
                    return True
                px, py, _, _, pw, ph, _ = get_window_bounds(hwnd)
                if pw < 200 or ph < 200:
                    return True
                owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
                if owner == game_hwnd:
                    found.append(hwnd)
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid and pid == game_pid:
                    found.append(hwnd)
                    return True
                name, exe, _ = get_exe_by_hwnd(hwnd)
                if _same_install(exe, game_exe):
                    found.append(hwnd)
                    return True
                if name and name.lower() in launcher_names:
                    cls = win32gui.GetClassName(hwnd)
                    overlaps = (
                        gw > 0 and gh > 0
                        and px < gx + gw and px + pw > gx
                        and py < gy + gh and py + ph > gy
                    )
                    if overlaps and "ToolSaveBits" in cls:
                        found.append(hwnd)
                        return True
                return True

            win32gui.EnumWindows(collect, None)
            return found[0] if found else 0
        except Exception as exc:
            logger.debug(f"find game account popup failed: {exc}")
            return 0

    def _has_game_account_popup(self) -> bool:
        return bool(self._find_game_account_popup())

    @staticmethod
    def _activate_popup_hwnd(popup_hwnd: int) -> bool:
        import win32api
        import win32con
        import win32gui

        if win32gui.IsIconic(popup_hwnd):
            win32gui.ShowWindow(popup_hwnd, win32con.SW_RESTORE)
        if win32gui.GetForegroundWindow() == popup_hwnd:
            return True
        try:
            win32gui.BringWindowToTop(popup_hwnd)
            win32gui.SetForegroundWindow(popup_hwnd)
            if win32gui.GetForegroundWindow() == popup_hwnd:
                return True
        except Exception:
            pass
        try:
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        except Exception:
            pass
        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
        try:
            win32gui.SetWindowPos(popup_hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetWindowPos(popup_hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            win32gui.BringWindowToTop(popup_hwnd)
            win32gui.SetForegroundWindow(popup_hwnd)
        except Exception:
            pass
        return win32gui.GetForegroundWindow() == popup_hwnd

    @staticmethod
    def _send_hardware_left_click(down_time: float = 0.08) -> bool:
        import ctypes
        from ok.device.intercation import INPUT, MOUSEINPUT, SendInput

        mouse_down = INPUT(0, MOUSEINPUT(0, 0, 0, 0x0002, 0, None))
        mouse_up = INPUT(0, MOUSEINPUT(0, 0, 0, 0x0004, 0, None))
        sent_down = SendInput(1, ctypes.pointer(mouse_down), ctypes.sizeof(INPUT))
        time.sleep(down_time)
        sent_up = SendInput(1, ctypes.pointer(mouse_up), ctypes.sizeof(INPUT))
        return bool(sent_down and sent_up)

    def _capture_popup_window(self, popup_hwnd: int):
        import ctypes
        import cv2
        import numpy as np
        import win32gui
        from ok.device.capture_methods.bitblt_utils import (
            BitBltCtxDummy,
            capture_by_bitblt,
            capture_desktop_by_bitblt,
            clean_up_bitblt,
            clean_up_desktop_bitblt,
        )
        from ok.util.win32_window import get_window_bounds

        client_x, client_y, _, _, client_w, client_h, monitor_scale = get_window_bounds(popup_hwnd)
        if client_w <= 0 or client_h <= 0:
            return None
        window_scale = monitor_scale
        try:
            window_scale = ctypes.windll.user32.GetDpiForWindow(popup_hwnd) / 96.0
        except Exception:
            pass
        ratio = monitor_scale / window_scale if window_scale and window_scale < monitor_scale else 1.0
        off_x = 0
        off_y = 0
        try:
            wr = win32gui.GetWindowRect(popup_hwnd)
            off_x = client_x - wr[0]
            off_y = client_y - wr[1]
        except Exception:
            pass

        img = None
        ctx = BitBltCtxDummy()
        try:
            cap_w = max(1, int(client_w / ratio))
            cap_h = max(1, int(client_h / ratio))
            raw = capture_by_bitblt(
                ctx, popup_hwnd, cap_w, cap_h, int(off_x / ratio), int(off_y / ratio), True
            )
            if raw is not None and raw.size > 0 and int(raw[:, :, :3].max()) > 10:
                img = np.ascontiguousarray(raw[:, :, :3])
                if ratio != 1.0:
                    img = cv2.resize(img, (client_w, client_h), interpolation=cv2.INTER_LINEAR)
        finally:
            clean_up_bitblt(ctx)

        if img is None:
            self._activate_popup_hwnd(popup_hwnd)
            time.sleep(0.05)
            desk_ctx = BitBltCtxDummy()
            try:
                raw = capture_desktop_by_bitblt(desk_ctx, client_w, client_h, client_x, client_y)
                if raw is not None and raw.size > 0:
                    img = np.ascontiguousarray(raw[:, :, :3])
            finally:
                clean_up_desktop_bitblt(desk_ctx)

        if img is None or img.size == 0:
            return None
        return img, client_x, client_y, client_w, client_h, ratio

    def _click_popup_button(self, popup_hwnd: int, button: Box, client_x: int, client_y: int, ratio: float) -> bool:
        import win32api
        import win32con
        import win32gui

        bx, by = button.relative_with_variance(0.5, 0.5)
        msg_x = int(round(bx / ratio)) if ratio != 1.0 else int(bx)
        msg_y = int(round(by / ratio)) if ratio != 1.0 else int(by)
        abs_x = int(client_x + bx)
        abs_y = int(client_y + by)
        lparam = win32api.MAKELONG(msg_x, msg_y)
        interaction = getattr(self.executor, "interaction", None)

        def do_click():
            is_fg = self._activate_popup_hwnd(popup_hwnd)
            win32gui.PostMessage(popup_hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
            if interaction is not None and hasattr(interaction, "_cursor_sync"):
                interaction._cursor_sync.set_cursor_pos((abs_x, abs_y))
                interaction._cursor_sync.mark_internal_move()
            else:
                win32api.SetCursorPos((abs_x, abs_y))
            win32gui.PostMessage(popup_hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
            time.sleep(0.08)
            if is_fg and win32gui.GetForegroundWindow() == popup_hwnd:
                clicked = self._send_hardware_left_click(down_time=0.08)
                self.log_info(f"popup SendInput left_click {button.name} ({msg_x}, {msg_y}) ok={clicked}")
            else:
                win32gui.PostMessage(popup_hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
                time.sleep(0.06)
                win32gui.PostMessage(popup_hwnd, win32con.WM_LBUTTONUP, 0, lparam)
                clicked = True
                self.log_info(f"popup PostMessage left_click {button.name} ({msg_x}, {msg_y})")
            time.sleep(0.15)
            return clicked

        return bool(self.operate(do_click, block=True, restore_cursor=True))

    def _handle_external_login_popup(self, popup_hwnd: int) -> bool:
        self._login_popup_seen = True
        self._login_popup_closed_at = None
        if self._manual_login_required:
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        captured = self._capture_popup_window(popup_hwnd)
        if captured is None:
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        popup_frame, client_x, client_y, _client_w, client_h, ratio = captured
        boxes = self.ocr(0.20, 0.10, 0.80, 0.90, threshold=0.75, frame=popup_frame, log=False)
        labels = [(box, self._normalize_login_text(box.name)) for box in boxes]

        if any(MANUAL_LOGIN_REQUIRED.search(text) for _, text in labels):
            self.log_warning("检测到外部登录弹窗需要人工验证或输入凭据，暂停自动点击。")
            self._manual_login_required = True
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        if any(LOGIN_LOADING_TEXT.search(text) for _, text in labels):
            self.log_info_gated("外部登录弹窗正在加载登录状态，等待完成。", interval=5)
            self.sleep(0.7)
            return True

        login_btn = next(
            (
                box for box, text in labels
                if LOGIN_SUBMIT_BUTTON.fullmatch(text) and box.center()[1] >= client_h * 0.40
            ),
            None,
        )
        if login_btn is None:
            now = self.clock.now()
            if (
                self._login_popup_clicked_at is not None
                and now - self._login_popup_clicked_at < LOGIN_POPUP_CONFIRM_DELAY
            ):
                self.sleep(0.7)
                return True
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        now = self.clock.now()
        first_click = self._login_popup_clicked_at
        last_click = self._login_popup_last_click_at
        elapsed_first = now - first_click if first_click is not None else None
        elapsed_last = now - last_click if last_click is not None else None
        if (
            self._login_popup_attempts >= LOGIN_POPUP_MAX_ATTEMPTS
            and elapsed_first is not None
            and elapsed_first >= LOGIN_POPUP_CONFIRM_DELAY
        ):
            self._manual_login_required = True
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        if self._login_popup_attempts < LOGIN_POPUP_MAX_ATTEMPTS:
            if elapsed_last is not None and elapsed_last < LOGIN_POPUP_RETRY_DELAY:
                self.sleep(min(0.7, LOGIN_POPUP_RETRY_DELAY - elapsed_last))
                return True
            if self._click_popup_button(popup_hwnd, login_btn, client_x, client_y, ratio):
                click_time = self.clock.now()
                self._login_popup_attempts += 1
                self._login_popup_last_click_at = click_time
                if first_click is None:
                    self._login_popup_clicked_at = click_time
                self.log_info(
                    f"检测到外部登录弹窗，已点击「登录」按钮（第 {self._login_popup_attempts}/{LOGIN_POPUP_MAX_ATTEMPTS} 次），等待登录加载完成。"
                )
        self.sleep(0.7)
        return True

    def _reset_title_entry_after_login_popup(self):
        self._login_popup_seen = False
        self._login_popup_clicked_at = None
        self._login_popup_last_click_at = None
        self._login_popup_attempts = 0
        self._login_popup_closed_at = self.clock.now()
        self._manual_login_required = False
        self._account_confirmation_pending = False
        self._game_entry_clicked_at = None
        self._game_entry_last_click_at = None
        self._game_entry_attempts = 0
        self._game_entry_retried = False
        self.log_info("外部登录弹窗已关闭，等待游戏完成账号加载后点击进入游戏。")

    def _click_game_entry(self, entry, *, use_hardware_click: bool = False) -> bool:
        x, y = entry.relative_with_variance(0.5, 0.5)
        interaction = getattr(self.executor, "interaction", None)

        def do_click():
            if (
                not self.is_browser()
                and not self.is_adb()
                and interaction is not None
                and hasattr(interaction, "post")
                and hasattr(interaction, "try_activate")
            ):
                try:
                    import win32api
                    import win32con

                    interaction.try_activate(force=True)
                    if hasattr(interaction, "_cursor_sync") and hasattr(interaction, "capture"):
                        abs_x, abs_y = interaction.capture.get_abs_cords(x, y)
                        interaction._cursor_sync.set_cursor_pos((abs_x, abs_y))
                        interaction._cursor_sync.mark_internal_move()
                    interaction.post(win32con.WM_MOUSEMOVE, 0, win32api.MAKELONG(int(x), int(y)))
                    time.sleep(0.12)
                except Exception as exc:
                    logger.debug(f"title entry pre-hover failed: {exc}")
            if use_hardware_click and not self.is_browser() and not self.is_adb() and self.is_foreground():
                clicked = self._send_hardware_left_click(down_time=0.08)
                self.log_info(f"title SendInput left_click {entry.name} ({int(x)}, {int(y)}) ok={clicked}")
                self.executor.reset_scene()
            else:
                clicked = self.click(
                    x, y, name=entry.name, interval=-1, move=True, down_time=0.08, after_sleep=0
                )
            # Keep the cursor over the title button briefly before operate() restores it,
            # so a slow cold-start or display-off frame still sees the cursor on release.
            time.sleep(0.20)
            return clicked

        return bool(
            self.operate(
                do_click,
                block=True,
                restore_cursor=True,
            )
        )

    def check_login(self):
        if self.scene.logged_in():
            return False

        popup_hwnd = self._find_game_account_popup()
        if popup_hwnd:
            return self._handle_external_login_popup(popup_hwnd)
        if self._login_popup_seen:
            self._reset_title_entry_after_login_popup()

        if not (self.find_one(Labels.login_setting) or self.find_one_scaled(
            Labels.login_setting, box=self.box_of_screen(0.85, 0.0, 1.0, 0.14),
            scale_range=(0.8, 1.3), scale_step=0.1, threshold=0.87, use_gray_scale=True,
        )):
            last_click = self._game_entry_last_click_at or self._game_entry_clicked_at
            if last_click is not None and self.clock.now() - last_click >= 30:
                self._account_confirmation_pending = True
                self._log_account_confirmation_warning()
            elif self._account_confirmation_pending:
                self._log_account_confirmation_warning()
            if (
                self._account_confirmation_pending
                or self._game_entry_clicked_at is not None
                or self._login_popup_closed_at is not None
            ):
                self.sleep(0.7)
                return True
            return False

        # Wait briefly after closing the login popup so the game finishes applying the session.
        if self._login_popup_closed_at is not None:
            settled_for = self.clock.now() - self._login_popup_closed_at
            if settled_for < LOGIN_POST_CLOSE_SETTLE:
                self.sleep(min(0.7, LOGIN_POST_CLOSE_SETTLE - settled_for))
                return True

        # Read only the lower button area, below the account details.
        labels = [(box, self._normalize_login_text(box.name))
                  for box in self.ocr(0.24, 0.56, 0.76, 0.95, threshold=0.75, log=False)]
        if any(LOGIN_LOADING_TEXT.search(text) for _, text in labels):
            self.log_info_gated("游戏标题页正在加载登录状态，等待完成。", interval=5)
            self.sleep(0.7)
            return True

        if any(MANUAL_LOGIN_REQUIRED.search(text) for _, text in labels):
            self._manual_login_required = True
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
            self.sleep(0.7)
            return True

        in_game_login = next((box for box, text in labels if LOGIN_SUBMIT_BUTTON.fullmatch(text)), None)
        if in_game_login is not None and not self._manual_login_required:
            now = self.clock.now()
            first_click = self._login_popup_clicked_at
            last_click = self._login_popup_last_click_at
            elapsed_first = now - first_click if first_click is not None else None
            elapsed_last = now - last_click if last_click is not None else None
            if (
                self._login_popup_attempts >= LOGIN_POPUP_MAX_ATTEMPTS
                and elapsed_first is not None
                and elapsed_first >= LOGIN_POPUP_CONFIRM_DELAY
            ):
                self._manual_login_required = True
                self._account_confirmation_pending = True
                self._log_account_confirmation_warning()
            elif self._login_popup_attempts < LOGIN_POPUP_MAX_ATTEMPTS:
                if elapsed_last is not None and elapsed_last < LOGIN_POPUP_RETRY_DELAY:
                    self.sleep(min(0.7, LOGIN_POPUP_RETRY_DELAY - elapsed_last))
                    return True
                if not self.is_foreground():
                    self.bring_to_front()
                elif self._click_game_entry(in_game_login):
                    click_time = self.clock.now()
                    self._login_popup_attempts += 1
                    self._login_popup_last_click_at = click_time
                    if first_click is None:
                        self._login_popup_clicked_at = click_time
                    self.log_info(
                        f"已点击标题页「登录」按钮（第 {self._login_popup_attempts}/{LOGIN_POPUP_MAX_ATTEMPTS} 次），等待登录加载完成。"
                    )
            self.sleep(0.7)
            return True

        if any(ACCOUNT_CONFIRMATION.fullmatch(text) for _, text in labels):
            self._account_confirmation_pending = True
            self._log_account_confirmation_warning()
        elif self._account_confirmation_pending:
            self._log_account_confirmation_warning()
        else:
            entry = next((box for box, text in labels if GAME_ENTRY.fullmatch(text)), None)
            if entry is not None:
                now = self.clock.now()
                first_click = self._game_entry_clicked_at
                last_click = self._game_entry_last_click_at
                elapsed_first = now - first_click if first_click is not None else None
                elapsed_last = now - last_click if last_click is not None else None
                if (
                    self._game_entry_attempts >= GAME_ENTRY_MAX_ATTEMPTS
                    and elapsed_first is not None
                    and elapsed_first >= GAME_ENTRY_CONFIRM_DELAY
                ):
                    # The game's account popup can cover the title without appearing in the game capture.
                    self._account_confirmation_pending = True
                    self._log_account_confirmation_warning()
                elif self._game_entry_attempts < GAME_ENTRY_MAX_ATTEMPTS:
                    if elapsed_last is not None and elapsed_last < GAME_ENTRY_RETRY_DELAY:
                        self.sleep(min(0.7, GAME_ENTRY_RETRY_DELAY - elapsed_last))
                        return True
                    if not self.is_foreground():
                        self.bring_to_front()
                    elif self._click_game_entry(entry, use_hardware_click=self._game_entry_attempts >= 2):
                        click_time = self.clock.now()
                        self._game_entry_attempts += 1
                        self._game_entry_last_click_at = click_time
                        self._login_popup_closed_at = None
                        if first_click is None:
                            self._game_entry_clicked_at = click_time
                            self.log_info("已点击游戏标题页的进入按钮，等待游戏主界面。")
                        else:
                            self._game_entry_retried = True
                            self.log_info(
                                f"仍在游戏标题页，已重新识别并点击进入按钮（第 {self._game_entry_attempts}/{GAME_ENTRY_MAX_ATTEMPTS} 次）。"
                            )
        self.sleep(0.7)
        return True

    def back_to_login(self):
        self.ensure_main(in_world=False)
        box = self.box_of_screen(0.6352, 0.6125, 0.7168, 0.7083, hcenter=True)

        def action():
            self.openESCpanel()
            self.operate_click(*self.pos.panels.esc.back_to_login)
            self.sleep(0.5)
            return self.find_confirm(box=box)

        if self.retry_on_action(action, self.ensure_main):
            if self.wait_click_confirm(range=box):
                self.scene.set_logged_in(False)
                return True

    def find_treasure(self):
        return self.find_one(
            Labels.treasure,
            box=self.pos.screen.main_viewport.to_box(),
            threshold=0.7,
            use_gray_scale=True,
        )

    def walk_to_treasure(self):
        if self.walk_to_box(
            self.find_treasure, end_condition=self.find_interac, y_offset=0.1, x_threshold=0.15
        ):
            return True

    def rotate_and_find_treasure(self):
        return self.rotate_and_find(self.find_treasure, self.find_interac)

    def send_interac(self, handle_claim=False):
        if self.find_interac():
            self.send_key("f", after_sleep=0.8)
            if not handle_claim:
                return True
            if not self.handle_claim_button():
                return True

    def handle_claim_button(self):
        while self.wait_until(self.has_claim, raise_if_not_found=False, time_out=1.5):
            self.sleep(0.5)
            self.send_key("esc")
            self.sleep(0.5)
            logger.info("handle_claim_button found a claim reward")
        return True

    def has_claim(self):
        return not self.is_in_team() and self.find_all_claim()

    def find_all_claim(self) -> List[Box]:
        box = self.box_of_screen(0.2645, 0.6167, 0.7352, 0.6785, name="reward_area")
        return self.find_feature(Labels.claim_icon, box=box)

    def get_stamina(self):
        def fix_stamina_ocr_slash(text):
            if len(text) < 4:
                return text

            numerator = text[:-4]
            maybe_slash = text[-4]
            denominator = text[-3:]

            if maybe_slash in ["1", "l", "|"]:
                return f"{numerator}/{denominator}"

            return text

        boxes = self.wait_ocr(0.814, 0.029, 0.898, 0.083, raise_if_not_found=False)
        if not boxes:
            self.screenshot("stamina_error")
            return -1
        current = 0
        for box in boxes:
            box.name = fix_stamina_ocr_slash(box.name)
            if match := stamina_re.search(box.name):
                current = int(match.group(1))
        self.info_set("当前体力", current)
        return current

    def retry_on_action(
        self,
        action: Callable,
        reset_action: Callable | None = None,
        attempt=3,
        raise_if_failed=False,
    ):
        result = None
        count = 0

        sig = inspect.signature(action)
        params = sig.parameters
        has_count_param = "count" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

        while not result and count <= attempt:
            count += 1
            if has_count_param:
                result = action(count=count)  # 建议用关键字传参更安全
            else:
                result = action()
            if not result and reset_action is not None:
                reset_action()
        if raise_if_failed and not result:
            raise WaitFailedException()
        return result

    def wait_click_confirm(
        self,
        pre_action: Any | None = None,
        range: tuple[float, float, float, float] | Box | None = None,
        on_found: Any | None = None,
        time_out=10,
        settle_time=0.25,
        raise_if_not_found=True,
    ):
        if range is None:
            box = self.pos.screen.main_viewport.to_box()
        elif isinstance(range, Box):
            box = range
        else:
            box = self.box_of_screen(*range, hcenter=True)
        button = self.wait_until(
            lambda: self.find_confirm(box=box),
            pre_action=pre_action,
            time_out=time_out,
            settle_time=settle_time,
            raise_if_not_found=raise_if_not_found,
        )
        if not button:
            return False
        self.sleep(0.1)
        if callable(on_found):
            on_found()
            self.sleep(0.1)
        result = self.wait_until(
            lambda: not self.find_confirm(box=box),
            pre_action=lambda: self.operate_click(button, interval=2),
            time_out=time_out,
            settle_time=settle_time,
            raise_if_not_found=raise_if_not_found,
        )
        return bool(result)

    def find_confirm(self, box=None, threshold=0.7) -> Box:
        if not isinstance(box, Box):
            box = self.pos.screen.main_viewport.to_box()
        return self.find_best_match_in_box(
            box=box,
            to_find=[Labels.confirm_btn_1, Labels.confirm_btn_2],
            threshold=threshold,
            mask_function=confirm_mask,
        )

    def find_confirms(self, box=None, threshold=0.7) -> list[Box]:
        if not isinstance(box, Box):
            box = self.pos.screen.main_viewport.to_box()
        match_feature: list[list[Box]] = []
        for feature_name in [Labels.confirm_btn_1, Labels.confirm_btn_2]:
            features = self.find_feature(
                feature_name=feature_name,
                box=box,
                threshold=threshold,
                mask_function=confirm_mask,
            )
            if features:
                match_feature.append(features)

        return vu.suppress_boxes(match_feature)

    @staticmethod
    def get_app_locale() -> str | None:
        """get app locale."""

        try:
            return og.app.locale.name()
        except Exception:
            return None

    def is_chinese(self) -> bool:
        """判断当前应用语言是否为中文"""

        return "zh" in (self.get_app_locale() or "")

    def open_f1_domain(self):
        def action():
            self.openF1panel()
            feature = self.get_feature_by_name(Labels.f1_domain).mat
            templates = [iu.binarize_bgr_by_brightness(feature, threshold=20, invert=invert)
                         for invert in (False, True)]
            sidebar = self.pos.panels.f1.entry_area.to_box()
            wider_sidebar = self.box_of_screen(0.015, 0.12, 0.12, 0.88, name="f1_sidebar")

            def find_entry():
                for template in templates:
                    if entry := self.find_one(Labels.f1_domain, template=template, box=sidebar):
                        return entry
                for template in templates:
                    if entry := self.find_one_scaled(
                        Labels.f1_domain, template=template, box=wider_sidebar,
                        scales=(0.8, 0.9, 1.0, 1.1, 1.25), threshold=0.84,
                    ):
                        return entry

            entry = self.wait_until(find_entry, time_out=5)
            if not entry:
                return False

            self.operate_click(entry)
            stamina_area = self.box_of_screen(0.65, 0.0, 0.98, 0.13, name="f1_stamina")
            return self.wait_until(lambda: self.find_one(
                Labels.stamina_icon, horizontal_variance=0.1, vertical_variance=0.025,
            ) or self.find_one_scaled(
                Labels.stamina_icon, box=stamina_area, scales=(0.8, 0.9, 1.0, 1.1, 1.25), threshold=0.84,
            ), time_out=5, settle_time=0.25)

        return self.retry_on_action(
            action=action, reset_action=self.ensure_main, raise_if_failed=True
        )

    def _get_health_box(self, frame):
        box = self.is_in_team(frame=frame)
        if box is None:
            return
        return box.copy(x_offset=box.width, width_offset=box.width * 3)

    def _get_health_snapshot(self, frame):
        """截取当前出场角色血条颜色快照，用于快速判断切人是否已经发生。"""

        health_box = self._get_health_box(frame)
        if health_box is None:
            return None
        cropped = health_box.crop_frame(frame)
        snapshot = iu.create_color_mask(cropped, char_health_color, to_bgr=False)
        return snapshot

    def is_health_changed(self, frame):
        """判断当前出场血条是否已经不同于切人前快照。"""

        def frame_processor(cv):
            return iu.create_color_mask(cv, char_health_color, to_bgr=False)

        snapshot = self.scene.health_snapshot()
        if snapshot is None:
            snapshot = self.scene.health_snapshot(image=self._get_health_snapshot(frame))
            return False if snapshot is not None else None

        health_box = self._get_health_box(frame)
        if health_box is None:
            return None
        health_box = health_box.scale(1.1)
        if self.find_one(
            "health_snapshot",
            template=snapshot,
            box=health_box,
            frame=frame,
            frame_processor=frame_processor,
            threshold=0.9,
        ):
            return False
        return True

    def run_and_check_changed(
        self,
        action,
        snap_box: Box,
        check_box: Box | None = None,
        after_sleep=0.25,
        threshold=0.85,
    ):
        if not callable(action):
            return
        if check_box is None:
            check_box = snap_box.scale(1.2)
        snapshot = snap_box.crop_frame(self.frame)
        action()
        self.sleep(after_sleep)
        if not self.find_one("snapshot", template=snapshot, box=check_box, threshold=threshold):
            return True

    def scroll_and_is_end(
        self,
        x,
        y,
        count,
        snap_box: Box,
        check_box: Box | None = None,
        after_sleep=0.25,
        threshold=0.85,
    ):
        return not self.run_and_check_changed(
            action=lambda: self.operate(
                lambda: self.scroll(x, y, count=count), block=True, restore_cursor=False
            ),
            snap_box=snap_box,
            check_box=check_box,
            after_sleep=after_sleep,
            threshold=threshold,
        )

    def find_exit(self, box=None):
        if box is None:
            box = self.box_of_screen(0.004, 0.012, 0.061, 0.097)
        return self.find_best_match_in_box(
            box,
            [Labels.exit_1, Labels.exit_2],
            threshold=0.7,
            mask_function=exit_mask,
        )

    def exit_anomaly(self):
        timer = self.clock.timer(timeout=30)
        while not timer.expired():
            if self.is_in_team() and not self.find_exit():
                if self.wait_until(
                    lambda: self.is_in_team() and not self.find_exit(),
                    settle_time=0.5,
                    time_out=1,
                ):
                    return True
            else:
                self.send_key("esc", after_sleep=1)

            if self.wait_click_confirm(
                range=(0.619, 0.607, 0.709, 0.709),
                raise_if_not_found=False,
                time_out=1,
            ):
                self.sleep(2)


def interac_mask(image):
    mask = iu.create_color_mask(image, interac_pink_color, to_bgr=False)
    dilated_mask = iu.morphology_mask(mask, kernel_size=5, to_bgr=False)
    return dilated_mask


def confirm_mask(image):
    import cv2
    import numpy as np

    mask = iu.create_color_mask(image, text_black_color, to_bgr=False)
    dilated_mask = iu.morphology_mask(mask, kernel_size=5, to_bgr=False)
    pts = cv2.findNonZero(mask)
    if pts is None:
        return dilated_mask
    hull = cv2.convexHull(pts)
    inner = cv2.fillConvexPoly(np.zeros_like(mask), hull, 255)
    return cv2.bitwise_and(dilated_mask, inner)


def exit_mask(image):
    mask = iu.create_color_mask(image, exit_white_color, to_bgr=False)
    dilated_mask = iu.morphology_mask(mask, kernel_size=5, to_bgr=False)
    return dilated_mask


interac_pink_color = {
    "r": (197, 221),
    "g": (71, 78),
    "b": (119, 133),
}

exit_white_color = {
    "r": (226, 246),
    "g": (226, 246),
    "b": (227, 247),
}

char_health_color = {
    "r": (160, 210),
    "g": (160, 210),
    "b": (160, 210),
}
