import re

import cv2
from ok import WaitFailedException

from src.Labels import Labels
from src.tasks.CityHobbies import DESTINATION_BOX, first_text, open_hobby_map, parse_counter, read_counter


HEIST_ENTRY_BOX = (0.47, 0.635, 0.74, 0.768)
BANK_REWARD_BOX = (0.735, 0.36, 0.980, 0.876)
BANK_REWARD_LABEL_BOX = (0.735, 0.36, 0.842, 0.876)
BANK_TRAVEL_BOX = (0.728, 0.846, 0.979, 0.953)
XIAOZHI_PROMPT_BOX = (0.59, 0.496, 0.876, 0.624)
TEAM_HEADER_BOX = (0.045, 0.024, 0.141, 0.110)
TEAM_3_BOX = (0.047, 0.395, 0.089, 0.468)
TEAM_APPLY_BOX = (0.230, 0.882, 0.397, 0.971)

HEIST_NAME = re.compile(r"粉爪大[劫刧]案")
BANK_NAME = re.compile(r"粉爪[总總]行")
BANK_REWARD_NAME = re.compile(r"大亨[计計][划劃][激][励勵]金")
TRAVEL_TEXT = re.compile(r"^\s*[传傳]送\s*$")
XIAOZHI_NAME = re.compile(r"小[吱岐咕哆]|Chiz", re.I)
TEAM_TITLE = re.compile(r"^[编編][队隊]$")
CHOOSE_TEAM = re.compile(r"^(?:选择队伍|選擇隊伍)$")
ACTIVE_TEAM = re.compile(r"当前队伍|當前隊伍|已[启啟]用|已[选選][择擇]|已[选選]定|已上[阵陣]|已出[战戰]|出[战戰]中")
INCENTIVE_TARGET = 1_050_000


class HeistPreparation:
    def __init__(self, task):
        self.task = task

    def bank_visible(self):
        task = self.task
        return task.find_one(Labels.map_zoom_in) and first_text(task, DESTINATION_BOX, BANK_NAME)

    def open_bank(self):
        task = self.task
        if self.bank_visible():
            return
        task.ensure_main(time_out=15)
        task.info_set("当前阶段", "定位粉爪总行")
        if not open_hobby_map(task, HEIST_NAME, BANK_NAME, entry_box=HEIST_ENTRY_BOX):
            raise WaitFailedException("点击都市闲趣的「粉爪大劫案」后，未打开粉爪总行详情。")

    def incentive_is_full(self):
        task = self.task
        numbers = task.wait_until(self._read_incentive_amount, time_out=5)
        if numbers is None:
            task.log_warning("未能读取大亨计划激励金，继续执行粉爪大劫案。")
            return False
        current, limit = numbers
        task.info_set("大亨计划激励金", f"{current:,}/{limit:,}")
        return current == limit and limit >= INCENTIVE_TARGET

    def _read_incentive_amount(self):
        task = self.task
        frame = task.frame
        if frame is None:
            return None
        label = next(iter(task.ocr(
            *BANK_REWARD_LABEL_BOX, match=BANK_REWARD_NAME, frame=frame, threshold=0.6
        )), None)
        if label is not None:
            # Recognize the two amounts separately from the long label.
            h = frame.shape[0]
            mid_y = label.center()[1]
            half_height = label.height * 0.85
            numbers = task.ocr(
                0.838, (mid_y - half_height) / h, 0.982, (mid_y + half_height) / h,
                frame=frame, det=False, threshold=0.55,
            )
            parsed = parse_counter(" ".join(box.name for box in numbers))
            if parsed is not None:
                return parsed
        return read_counter(task, BANK_REWARD_BOX, label=BANK_REWARD_NAME)

    def teleport_to_bank(self):
        task = self.task
        if not self.bank_visible():
            raise WaitFailedException("地图未显示粉爪总行详情。")
        button = task.wait_until(
            lambda: first_text(task, BANK_TRAVEL_BOX, TRAVEL_TEXT), time_out=5
        )
        if button is None:
            raise WaitFailedException("粉爪总行详情未显示「传送」。")
        task.operate_click(button, down_time=0.10, after_sleep=0.55)
        task.wait_in_team(time_out=60, settle_time=0.7)

    def at_entrance(self):
        task = self.task
        return task.is_in_team() and first_text(task, XIAOZHI_PROMPT_BOX, XIAOZHI_NAME)

    def select_team_03(self):
        task = self.task
        task.info_set("当前阶段", "选择 03 号队伍")
        task.ensure_main(time_out=12)
        task.send_key("l", down_time=0.08, after_sleep=0.5)
        if not task.wait_until(lambda: first_text(task, TEAM_HEADER_BOX, TEAM_TITLE), time_out=7):
            raise WaitFailedException("按 L 后未打开游戏编队界面。")

        task.operate_click(0.068, 0.431, down_time=0.06, after_sleep=0.35)
        if not task.wait_until(self._team_03_highlighted, time_out=5, settle_time=0.2):
            raise WaitFailedException("编队界面未高亮 03 号队伍。")

        selected = task.wait_until(
            lambda: first_text(task, TEAM_APPLY_BOX, CHOOSE_TEAM)
            or first_text(task, TEAM_APPLY_BOX, ACTIVE_TEAM),
            time_out=4,
        )
        if selected is None:
            raise WaitFailedException("未找到 03 号队伍的「选择队伍」按钮。")
        if CHOOSE_TEAM.search(selected.name):
            task.operate_click(selected, down_time=0.07, after_sleep=0.65)
            if task.wait_in_team(time_out=3, settle_time=0.3, raise_if_not_found=False):
                task.log_info("粉爪大劫案：已选择 03 号队伍")
                return
            if not task.wait_until(
                lambda: first_text(task, TEAM_APPLY_BOX, ACTIVE_TEAM), time_out=2
            ):
                raise WaitFailedException("点击「选择队伍」后未确认 03 号队伍上阵。")

        task.ensure_main(time_out=10)
        task.log_info("粉爪大劫案：已选择 03 号队伍")

    def _team_03_highlighted(self):
        task = self.task
        frame = task.frame
        if frame is None:
            return False
        patch = task.box_of_screen(*TEAM_3_BOX).crop_frame(frame)
        if patch.size == 0:
            return False
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        pink = cv2.inRange(hsv, (143, 105, 135), (179, 255, 255))
        return cv2.countNonZero(pink) >= pink.size * 0.09
