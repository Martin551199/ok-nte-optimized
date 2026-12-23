import json
import math
import re
import time
from functools import cached_property
from pathlib import Path

import cv2
import win32api
import win32con
from ok import WaitFailedException
from ok.util.file import get_path_relative_to_exe

from src.Labels import Labels
from src.tasks.CityHobbies import DESTINATION_BOX, open_hobby_map


CAFE_TOWER_BOX = (0.425, 0.452, 0.494, 0.560)
TOWER_TITLE = (0.78, 0.067, 0.96, 0.18)
TOWER_TRAVEL = (0.729, 0.865, 0.858, 0.928)
CAFE_NAME = re.compile(r"一咖舍")
OWNER_ENTRY_TEXT = re.compile(r"店[长長](?:特供|精選)|owner\s*'\s*s\s*selection|店長スペシャル", re.I)
TOWER_NAME = re.compile(r"维特海默塔|維特海默塔")
TRAVEL = re.compile(r"^\s*[传傳]送\s*$")

# Time since W was pressed and offsets on the 2560x1440 minimap.
# The points were measured in the same recording as the key sequence.
ROUTE_CHECKS = (
    (1450, (10, -3), 6, "走出传送点"),
    (6300, (44, -12), 7, "抵达长椅前"),
    (9650, (67, -17), 7, "跳过长椅和花坛"),
    (12000, (79, -23), 7, "进入一咖舍"),
)
MINIMAP_CROP = (48, 60, 375, 338)
LANDMARKS = (
    ("route_market_landmark.png", 198, 269),
    ("route_tower_landmark.png", 222, 192),
)
VIRTUAL_KEYS = {"w": ord("W"), "a": ord("A"), "space": win32con.VK_SPACE}


class OwnerCounterRoute:
    def __init__(self, task):
        self.task = task

    def teleport_to_tower(self):
        task = self.task
        map_open = task.find_one(Labels.map_zoom_in)
        if not (map_open and task._ocr_button(TOWER_TITLE, TOWER_NAME)):
            if map_open:
                task.ensure_main(time_out=15)
            self._open_map_at_cafe()
            task.info_set("当前阶段", "识别一咖舍旁的传送锚点")
            self._open_tower_beside_cafe()

        task.info_set("当前阶段", "传送到绘空町维特海默塔")
        if not task.wait_until(lambda: task._ocr_button(TOWER_TITLE, TOWER_NAME), time_out=4):
            raise WaitFailedException("地图右侧未打开「维特海默塔」详情。")
        travel = task.wait_until(lambda: task._ocr_button(TOWER_TRAVEL, TRAVEL), time_out=5)
        if travel is None:
            raise WaitFailedException("维特海默塔详情未出现「传送」。")
        task.operate_click(travel, down_time=0.06, after_sleep=0.45)
        task.log_info("店长特供路线：已点击维特海默塔传送")
        task.wait_in_team(time_out=60, settle_time=0.7)

    def _open_map_at_cafe(self):
        task = self.task
        task.info_set("当前阶段", "在都市闲趣定位一咖舍")
        if not open_hobby_map(task, OWNER_ENTRY_TEXT, CAFE_NAME):
            raise WaitFailedException("点击「店长特供」后，地图上未显示「一咖舍」。")
        task.log_info("店长特供路线：都市闲趣已将地图定位到一咖舍")
        task.send_key("esc", down_time=0.06, after_sleep=0.4)

        def map_open_without_shop():
            return (task.find_one(Labels.map_zoom_in)
                    and not task._ocr_button(DESTINATION_BOX, CAFE_NAME))

        if not task.wait_until(map_open_without_shop, time_out=4, settle_time=0.25):
            raise WaitFailedException("关闭一咖舍详情后，未能返回地图。")
        task.log_info("店长特供路线：退出一咖舍详情，继续查找维特海默塔")

    def _open_tower_beside_cafe(self):
        task = self.task
        task.log_info("店长特供路线：识别一咖舍旁的传送锚点")
        tower_box = task.box_of_screen(*CAFE_TOWER_BOX)
        marker = task.wait_until(
            lambda: task.find_one(Labels.map_big_teleport, box=tower_box, threshold=0.82),
            time_out=5,
            settle_time=0.35,
        )
        if marker is None:
            raise WaitFailedException("一咖舍旁未识别到维特海默塔传送锚点。")
        task.operate_click(marker, down_time=0.06, after_sleep=0.45)

    @cached_property
    def landmarks(self):
        assets = Path(get_path_relative_to_exe("assets", "game", "owner_selection"))
        templates = []
        for name, center_x, center_y in LANDMARKS:
            template = cv2.imread(str(assets / name), cv2.IMREAD_GRAYSCALE)
            if template is None:
                raise WaitFailedException(f"缺少店长特供路线的小地图地标 {name}。")
            templates.append((template, center_x, center_y))
        return templates

    def locate(self, frame, previous=None):
        if frame is None:
            return None
        left, top, right, bottom = MINIMAP_CROP
        height, width = frame.shape[:2]
        minimap = frame[round(top * height / 1440):round(bottom * height / 1440),
                        round(left * width / 2560):round(right * width / 2560)]
        if minimap.size == 0:
            return None
        gray = cv2.cvtColor(minimap, cv2.COLOR_BGR2GRAY)
        gray = cv2.resize(gray, (right - left, bottom - top), interpolation=cv2.INTER_LINEAR)
        matches = []
        for patch, center_x, center_y in self.landmarks:
            scores = cv2.matchTemplate(gray, patch, cv2.TM_CCOEFF_NORMED)
            _, confidence, _, (x, y) = cv2.minMaxLoc(scores)
            if confidence < 0.69:
                continue
            point = (center_x - (left + x + patch.shape[1] // 2),
                     center_y - (top + y + patch.shape[0] // 2))
            if previous is None:
                if math.hypot(*point) <= 5:
                    matches.append(point)
            elif math.dist(point, previous) <= 12:
                matches.append(point)
        if len(matches) == 2:
            if math.dist(*matches) <= 3:
                return tuple((a + b) / 2 for a, b in zip(*matches))
        elif len(matches) == 1 and previous is not None:
            return matches[0]
        return None

    def _position(self, previous=None, timeout=1.5):
        return self.task.wait_until(lambda: self.locate(self.task.frame, previous), time_out=timeout)

    @cached_property
    def recording(self):
        path = Path(get_path_relative_to_exe("assets", "game", "owner_selection", "counter_route.json"))
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise WaitFailedException("无法读取店长特供的跑图录制数据。") from error

    def _wait_for_action(self, deadline):
        task = self.task
        executor = task.executor
        while True:
            executor.check_enabled(check_pause=False)
            if executor.exit_event.is_set() or executor.blocked_by_pause() or task.paused:
                raise WaitFailedException("店长特供跑图中断，已释放移动按键。")
            if not task.is_foreground():
                raise WaitFailedException("跑图时《异环》失去焦点，已释放移动按键。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.025))

    def _turn_camera(self):
        interaction = self.task.executor.interaction
        started = time.monotonic()
        for offset_ms, dx, dy in self.recording["camera_turn"]:
            self._wait_for_action(started + offset_ms / 1000)
            interaction.move_mouse_relative(dx, dy)

    def _set_movement_key(self, key, down):
        virtual_key = VIRTUAL_KEYS[key]
        scan_code = win32api.MapVirtualKey(virtual_key, 0)
        flags = 0 if down else win32con.KEYEVENTF_KEYUP
        win32api.keybd_event(virtual_key, scan_code, flags, 0)

    def _replay_movement(self):
        task = self.task
        actions = [(ms, "key", key, down) for ms, key, down in self.recording["movement_keys"]]
        actions.extend((ms, "check", point, (tolerance, phase))
                       for ms, point, tolerance, phase in ROUTE_CHECKS)
        pressed = set()
        started = time.monotonic()
        try:
            for ms, kind, target, detail in sorted(actions):
                self._wait_for_action(started + ms / 1000)
                if kind == "key":
                    if detail:
                        pressed.add(target)
                    self._set_movement_key(target, detail)
                    if not detail:
                        pressed.discard(target)
                else:
                    tolerance, phase = detail
                    # Fresh minimap frame so a stopped character cannot pass a later checkpoint.
                    position = self.locate(task.next_frame(), target)
                    if position is None or math.dist(position, target) > tolerance:
                        raise WaitFailedException(f"{phase}时偏离录制路线，定位 {position}。")
                    task.info_set("当前阶段", phase)
                    task.log_info(f"店长特供路线：{phase} {position}")
        finally:
            for key in sorted(pressed):
                self._set_movement_key(key, False)

    def walk_to_counter(self):
        task = self.task
        position = self._position(timeout=7)
        if position is None:
            raise WaitFailedException("传送后的小地图与维特海默塔落点不符。")
        task.log_info(f"店长特供路线：确认维特海默塔落点 {position}")
        if not task.bring_to_front(after_sleep=0.25):
            raise WaitFailedException("无法将《异环》切到前台，跑图需要前台键鼠输入。")
        task.info_set("当前阶段", "转向一咖舍并开始跑图")
        self._turn_camera()
        task.sleep(0.25)
        self._replay_movement()
        task.info_set("当前阶段", "识别店长特供柜台")
        entry = task.wait_until(task._find_counter_entry, time_out=4)
        if entry is None:
            raise WaitFailedException("已走完一咖舍路线，未识别到柜台的「店长特供」。")
        task.log_info("店长特供路线：识别到柜台交互")
        return entry

    def run(self):
        self.teleport_to_tower()
        return self.walk_to_counter()
