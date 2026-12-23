import re
from functools import cached_property
from pathlib import Path

import cv2
import numpy as np
from ok import CannotFindException, TaskDisabledException, WaitFailedException
from ok.device.interaction_methods.pynput import PynputInteraction
from ok.util.file import get_path_relative_to_exe
from pynput.keyboard import Controller, Key

from src.Labels import Labels
from src.tasks.CityHobbies import CITY_VITALITY_BOX, read_counter
from src.tasks.NTEOneTimeTask import NTEOneTimeTask
from src.tasks.RecordTask import RecordTask
from src.tasks.onetime.OwnerCounterRoute import OWNER_ENTRY_TEXT, OwnerCounterRoute
from src.ui.icons import task_icon
from src.utils import html_format as html

INST = html.join(
    html.line("按 Maa 的流程循环挑战 1-1。开启「抢钱流」时，使用前台输入点击锤子。"),
    html.gap(),
    html.line("使用方法", bold=True),
    html.ol(
        "确保您已配置好游戏内的挂机流派。",
        "从大世界启动会传送到维特海默塔并跑到柜台，也可从柜台或选关页直接开始。默认刷 1-1「新品练习」。",
        "点击[开始]。",
    ),
    html.gap(),
    html.line("使用录制功能", bold=True),
    html.ol(
        "站在咖啡店可进行 F 交互的位置。",
        "启用[使用录制功能]。<b>首次启动需录制目标</b>, 点击[开始]后请跟随指示操作。",
    ),
)

EN_INST = html.join(
    html.line(
        "This task repeats stage 1-1 using the Maa workflow. "
        "Hammer mode clicks the hammer using foreground input."
    ),
    html.gap(),
    html.line("How to use", bold=True),
    html.ol(
        "Make sure you have configured your in-game AFK build.",
        "From the open world, the task travels to Wertheimer Tower and walks to the cafe. "
        "You can also start at the counter or stage list. The default stage is 1-1.",
        "Click [Start].",
    ),
    html.gap(),
    html.line("Using the recording feature", bold=True),
    html.ol(
        "Stand at the cafe where the F interaction is available.",
        "Enable [Use recording feature]. "
        "<b>Record the target level on first use</b>. "
        "Click [Start], then follow the prompts.",
    ),
)

RECORD_INS = (
    "记录点击目标关卡的操作，分为两个步骤：\n"
    "1. 使用滚轮滚动至[目标关卡]可见 (若不需要则点击[目标关卡])\n"
    "2. 点击目标关卡\n\n"
    "※ 请勿点击[开始营业]"
)

EN_RECORD_INS = (
    "Record the actions used to select the target level in two steps:\n"
    "1. Scroll until [Target Level] is visible (if it already is, click [Target Level]).\n"
    "2. Click [Target Level]\n\n"
    "※ Do not click [Start Business]."
)


START_BUSINESS_TEXT = re.compile(
    r"开始营业|開始營業|open\s*(?:shop|for business)|start business|営業開始|영업\s*개시", re.I
)
REWARD_CLOSE_TEXT = re.compile(r"[点點][击擊]\s*空白\s*[区區]域\s*[关關]闭|click.*blank.*close", re.I)
STAGE_NUMBER = re.compile(r"(?<!\d)(\d+)\s*[-–－]\s*(\d+)(?!\d)")
FIRST_STAGE_TEXT = re.compile(
    r"(?<!\d)1\s*[-–－]\s*1(?!\d)|新品|new\s*product|新作|신제품", re.I
)
REVENUE_TEXT = re.compile(r"([\d,，]+)\s*[/／]\s*([\d,，]+)")
FAILED_TEXT = re.compile(r"挑[战戰]失[败敗]|challenge\s*failed", re.I)
SUCCEEDED_TEXT = re.compile(r"挑[战戰]成功|challenge\s*(?:complete|success)", re.I)
CLAIM_TEXT = re.compile(r"^(?:领取|領取|claim|受け取る|수령)", re.I)
EXIT_TEXT = re.compile(r"^(?:退出|离开|離開|exit|leave)$", re.I)
PREVIOUS_PANEL_TEXT = re.compile(r"[历歷][练練][奖獎][赏賞]|[环環]期[赏賞]令|活动菜单")


class OwnerSelectionTask(NTEOneTimeTask, RecordTask):
    CONF_ROB = "抢钱流"
    CONF_USE_RECORD = "使用录制功能"
    CONF_SKIP_NO_VITALITY = "都市活力为 0 时跳过"

    CONTROL_TIMEOUT = 180
    STAGE_TIMEOUT = 25
    ENTRY_PROMPT_BOX = (0.55, 0.43, 0.88, 0.64)
    STAGE_TITLE_BOX = (0.01, 0.01, 0.52, 0.24)
    FIRST_STAGE_BOX = (0.0125, 0.28, 0.25, 0.415)
    START_BOX = (0.73, 0.83, 0.995, 0.99)
    STAGE_VITALITY_BOX = (0.835, 0.022, 0.918, 0.077)
    LEGACY_START_BOX = (0.922, 0.889, 0.969, 0.972)
    REWARD_TITLE_BOX = (0.42, 0.20, 0.58, 0.46)
    REWARD_HINT_BOX = (0.29, 0.80, 0.71, 0.96)
    REVENUE_BOX = (0.85, 0.086, 0.978, 0.133)
    BUSINESS_STAGE_BOX = (0.78, 0.024, 0.985, 0.082)
    ROUND_RESULT_BOX = (0.34, 0.12, 0.66, 0.31)
    FAILED_EXIT_BOX = (0.27, 0.70, 0.51, 0.87)
    CLAIM_BOX = (0.51, 0.68, 0.79, 0.86)
    POS_REWARD_CLOSE = (0.5, 0.9)

    # MaaNTE AutoCoffee uses a 1280x720 reference frame. Preserve the
    # centers of its scroll, hammer and exit regions in the capture coordinates.
    SCROLL_POS = (110 / 1280, 260 / 720)
    HAMMER_POS = (60 / 1280, 300 / 720)
    EXIT_POS = (30 / 1280, 30 / 720)
    STAR_BOX = (1204 / 1280, 109 / 720, 1233 / 1280, 136 / 720)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "店长特供"
        self.description = "按 Maa 的流程循环挑战 1-1，达标后领取奖励。"
        self.icon = task_icon("shop")
        self.instructions = (INST, EN_INST)
        self.group_name = "都市闲趣"
        self.group_icon = task_icon("city_fun")
        self.add_rounds_config()
        self._foreground_input = None
        self.default_config.update(
            {
                self.CONF_ROB: True,
                self.CONF_USE_RECORD: False,
                self.CONF_SKIP_NO_VITALITY: True,
            }
        )
        self.config_description.update(
            {
                self.CONF_ROB: "以前台输入分组点击锤子，需启用对应的游戏内经营特技。",
                self.CONF_USE_RECORD: "录制并回放选关操作。关闭时每轮选择 1-1。",
                self.CONF_SKIP_NO_VITALITY: "开跑前读取都市活力，确认剩余为 0 时跳过本任务。",
            }
        )
        self.config_type.update(
            {
                self.CONF_USE_RECORD: {
                    "sub_configs": {
                        True: [
                            self.CONF_RESET_RECORD,
                        ]
                    },
                },
            }
        )

    def run(self):
        super().run()
        try:
            return self.do_run()
        except TaskDisabledException:
            pass
        except Exception as e:
            self.screenshot("shop_special_unexpected_exception")
            self.log_error("OwnerSelection error", e)
            raise

    def show_notification(self):
        if self.config.get(self.CONF_USE_RECORD, False):
            super().show_notification()

    def do_run(self):
        if self.config.get(self.CONF_ROB, True) and not self.is_browser() and self.hwnd:
            if not self.bring_to_front(after_sleep=0.3):
                raise WaitFailedException("无法把《异环》切到前台，抢钱流需要前台鼠标输入。")
            self._foreground_input = PynputInteraction(self.executor.method, self.hwnd)
            self.log_info("使用 Maa 前台锤子点击节奏，每组点击 3 次")
        try:
            self.start_rounds()
            if self.config.get(self.CONF_SKIP_NO_VITALITY, True) and self._no_city_vitality():
                self.stop_rounds("都市活力已用完，跳过店长特供")
                self.info_set("当前阶段", "已跳过")
                self.finish_rounds(notify=False)
                return True
            success = True
            while self.begin_round():
                try:
                    completed = self.run_round()
                except (CannotFindException, WaitFailedException) as error:
                    completed = self._fail_round("shop_flow_timeout", str(error))
                if not completed:
                    success = False
                    break
                self.add_success()
            self.finish_rounds()
            return success
        finally:
            self._foreground_input = None

    def _no_city_vitality(self):
        if self._stage_selection_visible():
            counter = self.wait_until(
                lambda: read_counter(self, self.STAGE_VITALITY_BOX), time_out=3
            )
        else:
            if not self.find_one(Labels.map_zoom_in):
                self.ensure_main(time_out=12)
                self.open_map(zoom=None)
            counter = self.wait_until(lambda: read_counter(self, CITY_VITALITY_BOX), time_out=4)
            self.ensure_main(time_out=12)
        if counter is None:
            self.log_warning("未能读取都市活力，继续执行店长特供。")
            return False
        remaining, capacity = counter
        self.info_set("都市活力", f"{remaining}/{capacity}")
        return remaining == 0

    def run_round(self) -> bool:
        self.info_set("当前阶段", "识别店长特供入口")
        self.wait_for_owner_stage()
        if self.config.get(self.CONF_USE_RECORD, False):
            instruction = RECORD_INS if self.is_chinese() else EN_RECORD_INS
            self.record_or_replay_operations(2, instruction_text=instruction)
        else:
            self.select_first_stage()

        self.info_set("当前阶段", "开始营业")
        start_button = self.wait_until(self.find_start_business, time_out=8)
        if not start_button:
            raise WaitFailedException("选关后未找到「开始营业」。")
        self.operate_click(start_button, down_time=0.05, after_sleep=0.5)
        if not self.wait_until(
            lambda: not self.find_start_business(), time_out=12, settle_time=0.35
        ):
            return self._fail_round("shop_start_timeout", "点击「开始营业」后仍在选关页面。")

        self.info_set("当前阶段", "营业中")
        if failure := self.wait_for_revenue():
            self._fail_round("shop_revenue_failed", failure)
            self.leave_failed_stage()
            return False
        self.info_set("当前阶段", "领取结算")
        if not self.settle_owner_round():
            return self._fail_round("shop_settle_timeout", "未确认店长特供奖励已领取。")
        self.info_set("当前阶段", "本轮完成")
        return True

    def select_first_stage(self):
        self.info_set("当前阶段", "选择 1-1")
        for _ in range(2):
            if self._foreground_input is not None:
                self.ensure_front_input()
                point = self.box_of_screen(*self.SCROLL_POS, width=0.002, height=0.002)
                self._foreground_input.scroll(point.x, point.y, 24)
            else:
                self.operate(lambda: self.scroll(*self.SCROLL_POS, 24), block=True)
            self.sleep(0.6)
            stages = self.ocr(*self.FIRST_STAGE_BOX, match=FIRST_STAGE_TEXT)
            if stages:
                self.log_info(f"店长特供选择 1-1，识别文本 {stages[0].name}")
                self.operate_click(stages[0], down_time=0.05, after_sleep=0.5)
                return
        raise WaitFailedException("滚动到顶部后无法识别 1-1「新品练习」。")

    def ensure_front_input(self):
        if self._foreground_input is not None and not self._foreground_input.clickable():
            raise WaitFailedException("《异环》已离开前台，抢钱流已停止。")

    def tap_hammer(self):
        if self._foreground_input is None:
            for _ in range(3):
                self.operate_click(*self.HAMMER_POS, down_time=0.05, restore_cursor=False)
                self.sleep(0.05)
            return
        hammer = self.box_of_screen(*self.HAMMER_POS, width=0.002, height=0.002)
        for _ in range(3):
            self.executor.check_enabled()
            self.ensure_front_input()
            self._foreground_input.click(hammer.x, hammer.y, down_time=0.05)
            self.sleep(0.05)

    def find_start_business(self):
        buttons = self.ocr(*self.START_BOX, match=START_BUSINESS_TEXT)
        if buttons:
            return buttons[0]
        button = self.find_confirm(box=self.box_of_screen(*self.LEGACY_START_BOX))
        if button and self.ocr(*self.STAGE_TITLE_BOX, match=OWNER_ENTRY_TEXT):
            return button
        return None

    def dismiss_reward_popup(self) -> bool:
        title_box = self.box_of_screen(*self.REWARD_TITLE_BOX, name="owner_reward_title")
        if not self.find_one(Labels.reward_popup, box=title_box) and not self.ocr(
            *self.REWARD_HINT_BOX, match=REWARD_CLOSE_TEXT
        ):
            return False
        self.log_info("店长特供：关闭「获得」弹窗")
        self.operate_click(*self.POS_REWARD_CLOSE, after_sleep=0.5)
        return True

    def _ocr_button(self, region, label):
        return next(iter(self.ocr(*region, match=label)), None)

    def _stage_selection_visible(self):
        return bool(
            self.find_start_business()
            or (
                self._ocr_button(self.STAGE_TITLE_BOX, OWNER_ENTRY_TEXT)
                and self._ocr_button(self.FIRST_STAGE_BOX, FIRST_STAGE_TEXT)
            )
        )

    def _close_previous_panel(self):
        if not (
            self.find_one(Labels.f2_panel)
            or self.find_one(Labels.f4_panel)
            or self._ocr_button(self.STAGE_TITLE_BOX, PREVIOUS_PANEL_TEXT)
        ):
            return False
        self.log_info("退出上一任务留下的菜单，返回大世界")
        self.send_key("esc", action_name="owner_close_previous_panel", interval=1.2, after_sleep=0.5)
        return True

    def _open_counter_interaction(self, target):
        # MaaNTE selects the text row with Alt+Click. Pressing F could select
        # the other row when the shop also offers "管理店铺".
        self.executor.check_enabled()
        if self._foreground_input is not None:
            self.ensure_front_input()
            with Controller().pressed(Key.alt_l):
                self.sleep(0.15)
                self.ensure_front_input()
                self._foreground_input.click(*target.center(), down_time=0.06)
        else:
            interaction = self.executor.interaction
            interaction.send_key_down("lalt")
            try:
                self.sleep(0.15)
                self.operate_click(target, down_time=0.06)
            finally:
                interaction.send_key_up("lalt")
        self.sleep(0.55)

    def _find_counter_entry(self):
        return self._ocr_button(self.ENTRY_PROMPT_BOX, OWNER_ENTRY_TEXT)

    def wait_for_owner_stage(self):
        deadline = self.clock.timer(timeout=self.STAGE_TIMEOUT)
        interacted = False
        while not deadline.expired():
            if self.dismiss_reward_popup() or self.leave_failed_stage():
                continue
            if self._stage_selection_visible():
                return
            if self.is_in_team():
                entry = self._find_counter_entry()
                if not interacted:
                    if entry is None:
                        entry = OwnerCounterRoute(self).run()
                        deadline = self.clock.timer(timeout=self.STAGE_TIMEOUT)
                    self._open_counter_interaction(entry)
                    interacted = True
                elif entry is not None and self._check_action_interval("owner_counter_f", 2):
                    self.send_key("f", after_sleep=0.45)
            elif not interacted:
                if self._close_previous_panel():
                    continue
                self.send_key("esc", action_name="owner_recover_world", interval=2, after_sleep=0.35)
            self.sleep(0.25)
        raise WaitFailedException("未能打开「店长特供」选关页。")

    def leave_failed_stage(self):
        if not self.ocr(*self.ROUND_RESULT_BOX, match=FAILED_TEXT):
            return False
        buttons = self.ocr(*self.FAILED_EXIT_BOX, match=EXIT_TEXT)
        if not buttons:
            return False
        self.operate_click(buttons[0], action_name="owner_failed_exit", interval=2, after_sleep=0.8)
        return True

    def read_revenue(self, frame):
        for box in self.ocr(*self.REVENUE_BOX, match=REVENUE_TEXT, frame=frame):
            match = REVENUE_TEXT.search(box.name)
            if match:
                current, target = (int(field.replace(",", "").replace("，", "")) for field in match.groups())
                if target > 0:
                    return current, target
        return None

    @cached_property
    def star_template(self):
        # MaaNTE v1.6.0 resource/base/image/auto_make_coffee/star.png.
        path = Path(get_path_relative_to_exe("assets", "game", "owner_selection", "star.png"))
        return cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)

    def sees_revenue_star(self, frame):
        box = self.box_of_screen(*self.STAR_BOX)
        crop = box.crop_frame(frame)
        if crop.size == 0:
            return False
        height, width = self.star_template.shape[:2]
        scaled = cv2.resize(crop, (width, height), interpolation=cv2.INTER_AREA)
        similarity = cv2.matchTemplate(scaled, self.star_template, cv2.TM_CCOEFF_NORMED)
        return float(similarity.max()) >= 0.9

    def wait_for_revenue(self):
        deadline = self.clock.timer(timeout=self.CONTROL_TIMEOUT)
        previous_revenue = None
        stage_checked = False
        while not deadline.expired():
            frame = self.frame
            if frame is None:
                self.sleep(0.25)
                continue
            if not stage_checked and not self.config.get(self.CONF_USE_RECORD, False):
                for box in self.ocr(*self.BUSINESS_STAGE_BOX, match=STAGE_NUMBER, frame=frame):
                    stage = STAGE_NUMBER.search(box.name)
                    if stage is not None:
                        stage_checked = True
                        if stage.groups() != ("1", "1"):
                            return f"游戏进入了 {stage.group()}，预期关卡为 1-1。"
                        break
            revenue = self.read_revenue(frame)
            if revenue is not None:
                current, target = revenue
                if revenue != previous_revenue:
                    previous_revenue = revenue
                    self.info_set("营业额", f"{current} / {target}")
                if current >= target:
                    self.log_info("营业额已达标，准备退出并领取奖励")
                    return None
            if revenue is not None or ((stage_checked or previous_revenue is not None) and self.find_exit()):
                if self.sees_revenue_star(frame):
                    self.log_info("已识别营业额达标星标")
                    return None
                if self.config.get(self.CONF_ROB, True):
                    self.tap_hammer()
            elif self.ocr(*self.ROUND_RESULT_BOX, match=FAILED_TEXT, frame=frame):
                if previous_revenue is not None:
                    current, target = previous_revenue
                    return f"游戏判定挑战失败，营业额 {current}/{target}。"
                return "游戏判定挑战失败，未读到营业额。"
            elif self.ocr(*self.ROUND_RESULT_BOX, match=SUCCEEDED_TEXT, frame=frame):
                self.log_info("已到达挑战成功页面，准备领取奖励")
                return None
            self.sleep(2)
        if previous_revenue is not None:
            current, target = previous_revenue
            return f"等待达标超时，最后识别营业额 {current}/{target}。"
        return "等待超时，未识别到营业额或挑战结果。"

    def settle_owner_round(self) -> bool:
        deadline = self.clock.timer(timeout=35)
        claimed = False
        while not deadline.expired():
            if self.dismiss_reward_popup():
                continue
            if claimed and (self.is_in_team() or self.find_start_business()):
                self.log_info("奖励已领取，已离开本轮")
                return True

            buttons = self.ocr(*self.CLAIM_BOX, match=CLAIM_TEXT)
            if buttons:
                self.operate_click(buttons[0], action_name="owner_claim", interval=1, after_sleep=0.7)
                claimed = True
            elif self.ocr(*self.ROUND_RESULT_BOX, match=FAILED_TEXT):
                return False
            elif self.find_exit():
                self.operate_click(*self.EXIT_POS, action_name="owner_exit_round", interval=1, after_sleep=0.5)
            self.sleep(0.3)
        return False

    def _fail_round(self, reason: str, message: str) -> bool:
        self.screenshot(f"{reason}_{self.current_round}")
        self.add_failed(message)
        return False
