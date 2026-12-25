"""Independent task settings passed to the scheduled OK-NTE process."""

import json
import os
import re
from copy import copy, deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from ok.util.config import Config


PROFILE_ID = re.compile(r"[0-9a-f]{32}")


def task_identifier(task):
    cls = type(task)
    return f"{cls.__module__}.{cls.__name__}"


class ProfileConfig(Config):
    """Use normal settings and validation without writing the source task's JSON."""

    def __init__(self, source, values, *, dynamic_keys=False):
        dict.__init__(self)
        self.default = deepcopy(source.default)
        self.validator = source.validator
        self.dynamic_keys = dynamic_keys
        self.verify_config(deepcopy(values), self.default)

    def save_file(self):
        pass

    def verify_config(self, current, default_config):
        defaults = {key: {} for key in current} if self.dynamic_keys else {}
        defaults.update(default_config)
        return super().verify_config(current, deepcopy(defaults))

    def reconcile(self, entries):
        self.verify_config(self, {key: {} for key in entries})


class ScheduleProfiles:
    def __init__(self, folder=None):
        self.folder = Path(folder or Config.config_folder) / "schedule_profiles"

    def path(self, profile_id):
        if not PROFILE_ID.fullmatch(profile_id or ""):
            raise ValueError("Invalid schedule profile identifier")
        return self.folder / f"{profile_id}.json"

    def load(self, profile_id):
        with self.path(profile_id).open(encoding="utf-8") as file:
            profile = json.load(file)
        if (not isinstance(profile, dict) or not isinstance(profile.get("source"), str)
                or not isinstance(profile.get("config"), dict)
                or not isinstance(profile.get("task_configs"), dict)):
            raise ValueError("Invalid schedule profile")
        return profile

    def save(self, task, profile_id=None):
        profile_id = profile_id or uuid4().hex
        target = self.path(profile_id)
        self.folder.mkdir(parents=True, exist_ok=True)
        payload = {
            "source": task_identifier(task),
            "config": dict(task.config),
            "task_configs": dict(getattr(task, "routine_task_configs", None) or {}),
        }
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.folder, delete=False) as file:
                temporary = Path(file.name)
                json.dump(payload, file, ensure_ascii=False, indent=2)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return profile_id

    def remove(self, profile_id):
        self.path(profile_id).unlink(missing_ok=True)

    def editor_task(self, task, profile_id=None):
        if profile_id:
            profile = self.load(profile_id)
        else:
            profile = {
                "source": task_identifier(task),
                "config": dict(task.config),
                "task_configs": dict(getattr(task, "routine_task_configs", None) or {}),
            }
        editor = copy(task)
        self._apply(editor, profile)
        editor.config_type = dict(task.config_type)
        if 'Exit After Task' in editor.config_type or 'Exit After Task' in editor.config:
            editor.config_type['Exit After Task'] = {'hidden': True}
        return editor

    def apply(self, task, profile_id):
        self._apply(task, self.load(profile_id))
        if 'Exit After Task' in task.config:
            task.config['Exit After Task'] = False  # The Windows action's -e owns this option.

    @staticmethod
    def _apply(task, profile):
        if profile["source"] != task_identifier(task):
            raise ValueError("Schedule profile and task source do not match")
        task.config = ProfileConfig(task.config, profile["config"])
        child_configs = getattr(task, "routine_task_configs", None)
        if child_configs is not None:
            task.routine_task_configs = ProfileConfig(child_configs, profile["task_configs"], dynamic_keys=True)
