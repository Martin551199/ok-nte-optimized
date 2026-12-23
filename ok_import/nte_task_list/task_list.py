"""A separate, schedulable list using the installed daily routine's order and settings stores."""

from copy import deepcopy
from dataclasses import replace
from time import monotonic, time

from ok import TaskDisabledException
from src.tasks.daily.DailyRoutineTask import (
    DailyRoutineEntry,
    DailyRoutineTask,
    _DailyTaskSchema,
    _RoutineStatus,
    routine_has_active_tasks,
)


LIST_NAME = "任务列表"
DURATION = "运行时长（分钟）"
CONTINUOUS = {"WhirlwindTask", "VolleyballTask", "FishFrenzyTask"}


class TaskListTask(DailyRoutineTask):
    TASK_CONFIGS_FILE_NAME = "TaskListTaskConfigs"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = LIST_NAME
        self.description = (
            "勾选后拖动左侧手柄排序。点击任务设置参数，点击右上角的开始按钮，或按 Alt+F10 顺序执行。"
            "定时运行请在「计划任务」选择「任务列表」。请先确认各任务的起点。"
        )
        self.support_schedule_task = True
        self._deadline = None
        self._time_reached = False

    @staticmethod
    def default_items():
        # Entries depend on the tasks available in the current game language.
        return []

    def entries_by_id(self):
        daily = super().entries_by_id()
        daily_classes = {entry.task_class for entry in daily.values()}
        entries = {}
        for task in self.executor.onetime_tasks:
            cls = type(task)
            if not cls.__module__.startswith("src.tasks.onetime.") or not task.visible:
                continue
            if cls in daily_classes:
                continue
            key = "onetime." + cls.__name__
            entries[key] = DailyRoutineEntry(key, cls)
        for key, entry in daily.items():
            entries[key] = replace(entry, enabled_by_default=False)
        return entries

    def daily_task_schema(self, task_id, task):
        if not task_id.startswith("onetime."):
            return super().daily_task_schema(task_id, task)
        # Some controls store bound callbacks (including the recorder reset button).
        # Keep those attached to their original objects, including their thread locks.
        defaults = deepcopy(task.default_config)
        descriptions = dict(task.config_description)
        types = dict(task.config_type)
        for values in (defaults, descriptions, types):
            values.pop("Exit After Task", None)
        if self.CONF_ROUNDS in defaults:
            defaults[self.CONF_ROUNDS] = 1
            descriptions[self.CONF_ROUNDS] = "完成指定轮数后执行下一项。"
            types[self.CONF_ROUNDS] = {"min": 1}
        if type(task).__name__ in CONTINUOUS or type(task).__name__ == "BagelAITools":
            defaults[DURATION] = 10
            descriptions[DURATION] = "到时切换下一项。"
            if type(task).__name__ == "BagelAITools":
                descriptions[DURATION] = "仅在文案助手模式下计时。"
            types[DURATION] = {"min": 1}
        return _DailyTaskSchema(defaults, descriptions, types)

    def do_run(self):
        ids = self.queue_batch_status()
        if not ids:
            self.log_info("任务列表为空，请先勾选任务。")
            return False
        tasks = {key: self.task_for_id(key) for key in ids}
        if routine_has_active_tasks(task for task in tasks.values() if task is not None):
            self.log_warning("列表中已有任务运行或排队，请稍后重试。")
            return False

        self.scene.set_logged_in(False)
        for index, (key, task) in enumerate(tasks.items(), 1):
            if not self.enabled:
                raise TaskDisabledException()
            self.info_set("列表进度", f"{index} / {len(tasks)}")
            self._execute_routine_item(key, task)
        self._print_result()
        return _RoutineStatus.FAILED not in self.task_status.values()

    def _print_result(self, interrupted=False):
        sections = [f"【{self.name}】" + ("已中断" if interrupted else "执行结束")]
        for status, label in (
            (_RoutineStatus.SUCCESS, "成功"),
            (_RoutineStatus.FAILED, "失败"),
            (_RoutineStatus.SKIPPED, "跳过"),
        ):
            names = []
            for key, result in self.task_status.items():
                if result == status:
                    task = self.task_for_id(key)
                    names.append(task.name if task else key)
            self.info_set(label, "、".join(names) or "无")
            if names:
                sections.append(f"{label} {len(names)} 项  " + "、".join(names))
        failed = interrupted or _RoutineStatus.FAILED in self.task_status.values()
        notify = failed or not self.config.get(self.CONF_BOT_ON_FAILURE, True)
        report = "\n".join(sections)
        if notify:
            self.log_bot_info(report)
        else:
            self.log_info(report)

    def _run_routine_task(self, task_id, task, *, single_request=None):
        if not task_id.startswith("onetime."):
            return super()._run_routine_task(task_id, task, single_request=single_request)

        # Ordinary tasks have their own start screens. Returning to the world here
        # would close a selected cafe stage, music screen or open shop.
        if task.enabled or task.running:
            self.task_status[task_id] = _RoutineStatus.SKIPPED
            return
        if single_request is not None:
            single_request.started = True
        self.task_status[task_id] = _RoutineStatus.RUNNING
        self.info_set("当前任务", task.name)
        task.info_clear()
        try:
            with self._active_task_context(task_id, task):
                result = self._run_standalone(task)
        except TaskDisabledException:
            raise
        except Exception as error:
            self.task_status[task_id] = _RoutineStatus.FAILED
            task.info_set("Error", str(error))
            raise
        self.task_status[task_id] = result

    def _run_standalone(self, task):
        rounds = task.config.get(self.CONF_ROUNDS)
        if rounds is not None and rounds < 1:
            raise ValueError("在任务列表中，循环次数至少为 1。")
        minutes = task.config.get(DURATION)
        if type(task).__name__ == "BagelAITools" and not task.config.get(task.CONF_HELPER_MODE):
            minutes = None
        if minutes is not None and minutes < 1:
            raise ValueError("持续任务的运行时长至少为 1 分钟。")
        self._deadline = monotonic() + 60 * minutes if minutes else None
        self._time_reached = False
        previous_start = task.start_time
        # The parent owns the executor queue and the pause/stop buttons. The
        # heist pickup worker also checks both flags on the child itself.
        task.start_time = time()
        task._enabled = task.running = True
        try:
            self._sync_interval(task)
            try:
                result = task.run()
            except TaskDisabledException:
                if not self._time_reached:
                    raise
                result = True
            if not self.enabled or not task.enabled:
                raise TaskDisabledException()
            if result is False or task.info.get("Error") or task.info.get(self.INFO_FAILED_COUNT):
                return _RoutineStatus.FAILED
            if rounds and not task.info.get(self.INFO_SUCCESS_COUNT):
                return _RoutineStatus.SKIPPED
            return _RoutineStatus.SUCCESS
        finally:
            task._enabled = task.running = False
            task.start_time = previous_start
            self._deadline = None

    def _sync_interval(self, task):
        interval = task.sleep_check_interval
        if self._deadline is not None and (interval < 0 or interval > 0.5):
            interval = 0.5
        self.sleep_check_interval = interval

    def sleep_check(self):
        task = self._active_routine_task
        if task is None:
            return super().sleep_check()
        if not self.enabled or (task.running and not task.enabled):
            raise TaskDisabledException()
        if self._deadline is not None and monotonic() >= self._deadline:
            self._time_reached = True
            raise TaskDisabledException()
        if task.sleep_check_interval >= 0:
            task.sleep_check()
        self._sync_interval(task)
