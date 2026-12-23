import re
import unicodedata

from ok import WaitFailedException

from src.Labels import Labels


CITY_VITALITY_BOX = (0.699, 0.024, 0.768, 0.088)
HOBBIES_MENU_BOX = (0.42, 0.32, 0.62, 0.54)
HOBBIES_LIST_BOX = (0.015, 0.12, 0.97, 0.92)
DESTINATION_BOX = (0.78, 0.055, 0.969, 0.156)
HOBBIES_TITLE = re.compile(r"都市[闲閒]趣")
COUNTER = re.compile(r"(?<!\d)(\d+)/(\d+)(?!\d)")


def first_text(task, region, match):
    return next(iter(task.ocr(*region, match=match)), None)


def open_hobby_map(task, entry_name, destination_name, *, entry_box=HOBBIES_LIST_BOX):
    """Open a city's hobby entry and wait for its named map panel."""
    task.openF5panel()
    menu = task.wait_until(
        lambda: first_text(task, HOBBIES_MENU_BOX, HOBBIES_TITLE), time_out=5
    )
    if menu is None:
        raise WaitFailedException("都市大亨中未找到「都市闲趣」。")
    task.operate_click(menu, down_time=0.06, after_sleep=0.5)
    entry = task.wait_until(lambda: first_text(task, entry_box, entry_name), time_out=6)
    if entry is None:
        raise WaitFailedException("都市闲趣中未找到该任务入口。")
    task.operate_click(entry, down_time=0.06, after_sleep=0.5)
    return bool(task.wait_until(
        lambda: task.find_one(Labels.map_zoom_in)
        and first_text(task, DESTINATION_BOX, destination_name),
        time_out=8,
        settle_time=0.35,
    ))


def parse_counter(text):
    normalized = unicodedata.normalize("NFKC", text)
    if normalized.count("/") != 1:
        return None
    compact = re.sub(r"[\s,]", "", normalized)
    matches = COUNTER.findall(compact)
    if len(matches) != 1:
        return None
    current, limit = map(int, matches[0])
    return (current, limit) if limit > 0 else None


def read_counter(task, region, *, label=None):
    boxes = task.ocr(*region, threshold=0.62)
    if label is not None:
        title = next((box for box in boxes if label.search(box.name)), None)
        if title is None:
            return None
        y = title.center()[1]
        boxes = [box for box in boxes if abs(box.center()[1] - y) <= title.height * 0.7]
    return parse_counter(" ".join(box.name for box in sorted(boxes, key=lambda box: box.x)))
