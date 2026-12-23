"""Install a second routine page and relax the main window's initial size limit."""

from PySide6.QtCore import QEvent, QTimer
from ok import og
from src.tasks.daily.DailyRoutineTask import DailyRoutineTask
from src.ui.DailyRoutineTab import DailyRoutineTab

from .task_list import LIST_NAME, TaskListTask


START_HINTS = {
    "OwnerSelectionTask": "默认刷 1-1。从大世界启动会传送到维特海默塔并跑到柜台，也可从柜台或选关页直接开始。",
    "AutoHeistTask": "Maa 方案三会自动上阵 03 号队伍，可先检查粉爪总行的激励金。其它路线从小吱旁开始。",
    "RhythmTask": "从鼓组选歌界面开始，先选好歌曲和难度。",
    "FishingTask": "从可以按 F 抛竿的位置开始。",
    "VolleyballTask": "刷经验和闯关从比赛内开始，周赛从选人界面开始。录制内容与单项任务共用。",
    "DSDFarmTask": "从可与目标交互的位置开始。",
    "BagelAITools": "自动模式会按勾选项发帖、回帖或点赞。文案助手模式使用 F1 启停。",
}


class TaskListTab(DailyRoutineTab):
    icon = "layers"

    def __init__(self):
        super().__init__()
        self.setObjectName("NteTaskListTab")
        # The host reads this configuration after constructing its plugin tabs.
        size = og.config["window_size"]
        size["min_width"] = min(size["min_width"], 960)
        size["min_height"] = min(size["min_height"], 600)
        QTimer.singleShot(0, self, self._fit_pages)

    def _fit_pages(self):
        if self._disposed:
            return
        window = self.window()
        if window is not self:
            window.setMinimumSize(min(960, window.minimumWidth()), min(600, window.minimumHeight()))
        # The two inner panes scroll independently. Bound the outer view so a
        # large settings form cannot push the action bar below a short window.
        for page in {self, *window.findChildren(DailyRoutineTab)}:
            page.viewport().installEventFilter(self)
            page.view.setMaximumHeight(page.viewport().height())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            page = watched.parent()
            if isinstance(page, DailyRoutineTab) and page.viewport() is watched:
                page.view.setMaximumHeight(event.size().height())
        return super().eventFilter(watched, event)

    def tr(self, message):
        if message == "日常任务":
            return LIST_NAME
        if message == "Include in this daily routine":
            return "加入任务列表"
        return super().tr(message)

    def get_task(self, cls):
        return super().get_task(TaskListTask if cls is DailyRoutineTask else cls)

    def _show_detail(self):
        super()._show_detail()
        if self.selected_task_id is not None:
            hint = START_HINTS.get(self.selected_task_id.removeprefix("onetime."))
            if hint:
                self.detail_description.setText(hint)
                self.detail_description.show()
