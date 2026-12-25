import re

from ok import WaitFailedException

from src.Labels import Labels
from src.tasks.BaseNTETask import BaseNTETask
from src.tasks.NTEOneTimeTask import NTEOneTimeTask
from src.ui.icons import task_icon


GIFT_NAME = re.compile(r"^[环環]期[赠贈][礼禮]$")
LIMITED = re.compile(r"^(?:限[时時]|limited)$", re.I)
CLAIMABLE = re.compile(r"^(?:可[领領]取|claim)$", re.I)
CLAIMED = re.compile(r"^(?:已[领領]取|claimed)$", re.I)
OTHER_CARD = re.compile(r"^(?:未解[锁鎖]|未达成|未達成|未开启|未開啟|不可[领領]取|locked)$", re.I)
DISMISS = re.compile(r"[点點][击擊]空白[区區]域[关關][闭閉]|click.*blank.*close", re.I)


class PeriodGiftTask(NTEOneTimeTask, BaseNTETask):
    """Open the F4 Events menu and claim only the marked sign-in cards."""

    TAB_LIST = (0.047, 0.208, 0.154, 0.865)
    LIMITED_TAB = (0.040, 0.150, 0.107, 0.211)
    PAGE_TITLE = (0.802, 0.130, 0.990, 0.228)
    CARDS = (0.549, 0.556, 0.974, 0.894)
    REWARD_TITLE = (0.415, 0.2, 0.585, 0.44)
    REWARD_HINT = (0.18, 0.65, 0.82, 0.99)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "领取环期赠礼"
        self.description = "从 F4 活动页领取环期赠礼中显示「可领取」的奖励。"
        self.group_name = "活动"
        self.group_icon = task_icon("activity")
        self.icon = self.group_icon
        self.support_schedule_task = True

    def run(self):
        super().run()
        return self.do_run()

    @staticmethod
    def _label(box):
        return "".join(box.name.split())

    def _find_label(self, region, expected):
        return next(
            (box for box in self.ocr(*region) if expected.fullmatch(self._label(box))),
            None,
        )

    def _on_gift_page(self):
        return self._find_label(self.PAGE_TITLE, GIFT_NAME) is not None

    def _open_gift_page(self):
        # Adapt MaaNTE's SceneEvents route, then verify the actual event title.
        if self._on_gift_page():
            return True
        if not self.find_one(Labels.f4_panel):
            self.openF4panel()
        tab = self.wait_until(lambda: self._find_label(self.TAB_LIST, GIFT_NAME), time_out=4)
        if not tab:
            limited = self._find_label(self.LIMITED_TAB, LIMITED)
            if limited:
                self.operate_click(limited, after_sleep=0.4)
            self.operate(lambda: self.scroll(0.105, 0.48, 20), block=True)
            tab = self.wait_until(lambda: self._find_label(self.TAB_LIST, GIFT_NAME), time_out=4)
        if not tab:
            return False
        self.operate_click(tab, after_sleep=0.4)
        if not self.wait_until(self._on_gift_page, time_out=6, settle_time=0.35):
            raise WaitFailedException("点开「环期赠礼」后未识别到活动页面。")
        return True

    def _card_states(self):
        cards = []
        for box in self.ocr(*self.CARDS):
            label = self._label(box)
            if CLAIMABLE.fullmatch(label):
                cards.append((box, "claimable"))
            elif CLAIMED.fullmatch(label):
                cards.append((box, "claimed"))
            elif OTHER_CARD.fullmatch(label):
                cards.append((box, "locked"))
        return cards

    def _reward_popup(self):
        return bool(
            self.find_one(Labels.reward_popup, box=self.box_of_screen(*self.REWARD_TITLE))
            or self.ocr(*self.REWARD_HINT, match=DISMISS)
        )

    def _claim_state(self, selected):
        if self._reward_popup():
            return "popup"
        if self._on_gift_page():
            x, y = selected.center()
            for box, state in self._card_states():
                bx, by = box.center()
                same_card = abs(bx - x) < self.width * 0.04 and abs(by - y) < self.height * 0.04
                if state == "claimed" and same_card:
                    return "claimed"
        return None

    def _dismiss_reward(self):
        hints = self.ocr(*self.REWARD_HINT, match=DISMISS)
        if hints:
            self.operate_click(hints[0], after_sleep=0.4)
        elif self.find_one(Labels.reward_popup, box=self.box_of_screen(*self.REWARD_TITLE)):
            self.send_key("esc", after_sleep=0.4)
        return self.wait_until(
            lambda: not self._reward_popup() and self._on_gift_page(), time_out=6, settle_time=0.3,
        )

    def _leave_events(self):
        self.wait_until(
            self.is_in_team,
            post_action=lambda: self.send_key("esc", action_name="period_gift_close", interval=1.2),
            time_out=8,
        )

    def do_run(self):
        self.info_set("已领取", 0)
        if not self._open_gift_page():
            self.log_info("F4 活动列表中没有环期赠礼。")
            self._leave_events()
            return None

        claimed = 0
        for _ in range(7):
            cards = self.wait_until(self._card_states, time_out=5, settle_time=0.25)
            if not cards:
                raise WaitFailedException("已进入环期赠礼，但无法识别签到卡片状态。")
            target = next((box for box, state in cards if state == "claimable"), None)
            if target is None:
                break
            self.operate_click(target, after_sleep=0.45)
            state = self.wait_until(lambda: self._claim_state(target), time_out=8)
            if not state:
                raise WaitFailedException("点击「可领取」后没有出现奖励或已领取状态。")
            claimed += 1
            self.info_set("已领取", claimed)
            if state == "popup" and not self._dismiss_reward():
                raise WaitFailedException("已领取奖励，但获得弹窗没有关闭。")

        self.log_info(f"环期赠礼已领取 {claimed} 项。" if claimed else "环期赠礼没有可领取的奖励。")
        self._leave_events()
        return True if claimed else None
