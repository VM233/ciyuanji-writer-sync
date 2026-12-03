from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

CHAPTER_LINE = re.compile(r"^\s*第\s*([0-9零〇一二两三四五六七八九十百千]+)\s*[章回节话]\s*[:：、]?\s*(.*?)\s*$")
DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
UNITS = {"十": 10, "百": 100, "千": 1000}
DEFAULT_PARALLEL_PAGES = 3
PARALLEL_PAGE_CHOICES = (1, 2, 3, 4)


class SyncError(Exception):
    pass


def chapter_number(digits: str) -> int:
    if digits.isascii():
        return int(digits)
    if all(digit in DIGITS for digit in digits):
        return int("".join(str(DIGITS[digit]) for digit in digits))
    total, value = 0, 0
    for digit in digits:
        if digit in UNITS:
            total += (value or 1) * UNITS[digit]
            value = 0
        else:
            value = DIGITS[digit]
    return total + value


def heading(line: str) -> tuple[int, str] | None:
    # The equality marks are used by some single-file chapter exports.
    text = line.strip()
    if text.startswith("===") and text.endswith("==="):
        text = text.strip("=").strip()
    match = CHAPTER_LINE.fullmatch(text.translate(str.maketrans("０１２３４５６７８９", "0123456789")))
    if not match:
        return None
    digits, _ = match.groups()
    # Keep the author's original punctuation and characters in the title.
    title = text[match.start(2):].strip()
    if digits.isascii() or all(digit in DIGITS or digit in UNITS for digit in digits):
        number = chapter_number(digits)
        if number > 0 and title:
            return number, title
    return None


def body_text(text: str) -> str:
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


@dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    body: str

    @property
    def name(self) -> str:
        return f"第{self.number}章 {self.title}"

    @property
    def digest(self) -> str:
        return hashlib.sha256(f"{self.name}\n{self.body}".encode("utf-8")).hexdigest()

    def matches(self, name: str, content: str) -> bool:
        # Existing author titles may use Chinese numerals instead of Arabic numerals.
        return heading(name) == (self.number, self.title) and body_text(content) == self.body


def read_manuscript(source: Path) -> dict[int, Chapter]:
    chapters: dict[int, Chapter] = {}

    def add(number: int, title: str, lines: list[str], path: Path) -> None:
        body = body_text("\n".join(lines))
        if not body or number in chapters:
            raise SyncError(f"第{number}章正文为空或章号重复。请核对 {path.name}。")
        chapters[number] = Chapter(number, title, body)

    if source.is_dir():
        for path in sorted(source.iterdir()):
            if not path.is_file() or path.suffix.lower() != ".txt":
                continue
            lines = path.read_text(encoding="utf-8-sig").splitlines()
            first = next((i for i, line in enumerate(lines) if line.strip()), None)
            entry = heading(lines[first]) if first is not None else None
            if entry is None:
                raise SyncError(f"{path.name} 的首个非空行缺少「第1章 标题」格式的章首。")
            add(*entry, lines[first + 1:], path)
    elif source.is_file():
        lines = source.read_text(encoding="utf-8-sig").splitlines()
        starts = [(i, item) for i, line in enumerate(lines) if (item := heading(line))]
        for index, (start, (number, title)) in enumerate(starts):
            end = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
            add(number, title, lines[start + 1:end], source)
    if not chapters:
        raise SyncError(f"未在 {source} 读到任何章节。")
    return dict(sorted(chapters.items()))


def select_chapters(chapters: dict[int, Chapter], selection: str | None) -> list[Chapter]:
    if selection is None:
        return list(chapters.values())
    numbers: set[int] = set()
    for token in selection.replace("，", ",").split(","):
        match = re.fullmatch(r"\s*([0-9]+)(?:\s*[-～–—]\s*([0-9]+))?\s*", token)
        if not match:
            raise SyncError("请用 2,5,8-12 格式指定章号。")
        first = int(match[1])
        last = int(match[2] or match[1])
        if first < 1 or first > last or last > max(chapters):
            raise SyncError(f"章号范围无效：{token}")
        numbers.update(range(first, last + 1))
    missing = sorted(numbers - chapters.keys())
    if missing:
        raise SyncError("本地缺少章节 " + "、".join(map(str, missing)))
    return [chapters[number] for number in sorted(numbers)]


@dataclass(frozen=True)
class Config:
    source: Path
    state_file: Path
    profile_dir: Path
    book_id: int | None
    book_name: str
    volume: str
    channel: str | None
    login_timeout: int
    parallel_pages: int = DEFAULT_PARALLEL_PAGES

    @classmethod
    def load(cls, path: Path) -> Config:
        path = path.resolve()
        values = load_object(path)
        local = path.with_name(f"{path.stem}.local{path.suffix}")
        if local.is_file():
            values.update(load_object(local))
        book_id = values.get("book_id")
        if book_id is not None and (type(book_id) is not int or book_id <= 0):
            raise SyncError("配置 book_id 必须是正整数，或使用 null 并按完整书名匹配。")
        timeout = values.get("login_timeout_seconds", 300)
        if type(timeout) is not int or timeout <= 0:
            raise SyncError("login_timeout_seconds 必须是正整数。")
        pages = values.get("parallel_pages", DEFAULT_PARALLEL_PAGES)
        if type(pages) is not int or pages not in PARALLEL_PAGE_CHOICES:
            raise SyncError("parallel_pages 必须是 1 到 4 的整数。")
        name, volume = values.get("book_name", ""), values.get("volume", "")
        channel = values.get("browser_channel", "msedge" if os.name == "nt" else None)
        if not isinstance(name, str) or not isinstance(volume, str) or (channel is not None and not isinstance(channel, str)):
            raise SyncError("配置的书名、分卷和浏览器 channel 必须是文字。")
        sources = {}
        for key, default in {
            "manuscript": "章节", "state_file": ".ciyuanji-sync/state.json",
            "profile_dir": ".ciyuanji-sync/browser-profile",
        }.items():
            value = values.get(key, default)
            if not isinstance(value, str) or not value.strip():
                raise SyncError(f"配置项 {key} 必须是有效路径。")
            sources[key] = (path.parent / value).resolve()
        return cls(sources["manuscript"], sources["state_file"], sources["profile_dir"],
                   book_id, name.strip(), volume.strip(), channel, timeout, pages)


def load_object(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise SyncError(f"{path.name} 必须是 JSON 对象。")
    return value


def load_state(path: Path, book_id: int | None) -> dict:
    if not path.exists():
        return {"version": 2, "book_id": book_id, "chapters": {}, "pending": {}}
    state = load_object(path)
    stored_id = state.get("book_id")
    if (state.get("version") not in (1, 2) or not isinstance(state.get("chapters"), dict)
            or (book_id is not None and stored_id != book_id)):
        raise SyncError("同步记录格式或书号不符。请核对逐书配置和状态文件。")
    if state["version"] == 1:
        legacy = state.get("pending")
        if legacy is not None and (not isinstance(legacy, dict) or type(legacy.get("number")) is not int):
            raise SyncError("旧版待确认记录缺少章号。")
        state["pending"] = {str(legacy["number"]): legacy} if legacy is not None else {}
        state["version"] = 2
    if not isinstance(state.get("pending"), dict):
        raise SyncError("同步记录的待确认条目格式不符。")
    for key, row in state["pending"].items():
        if (not key.isdecimal() or int(key) < 1 or not isinstance(row, dict)
                or row.get("mode") not in {"sync", "publish"} or not isinstance(row.get("hash"), str)):
            raise SyncError(f"第{key}章的待确认条目无效。")
    for key, row in state["chapters"].items():
        if not key.isdecimal() or not isinstance(row, dict) or "hash" not in row or "status" not in row:
            raise SyncError(f"第{key}章的同步记录无效。")
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        for attempt in range(4):
            try:
                temporary.replace(path)
                break
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in {5, 32} or attempt == 3:
                    raise
                time.sleep(0.1 * (2 ** attempt))
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def exclusive(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            def acquire():
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        try:
            acquire()
        except OSError as exc:
            raise SyncError(f"已有次元姬操作使用 {path.parent}。") from exc
        try:
            yield
        finally:
            lock.seek(0)
            release()
