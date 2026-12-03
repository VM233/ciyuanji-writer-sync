from __future__ import annotations

import argparse
import json
import sys
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Lock

from manuscript import (
    PARALLEL_PAGE_CHOICES, Chapter, Config, SyncError, body_text, exclusive, heading, load_state,
    read_manuscript, save_state, select_chapters,
)
from writer import (
    AttachmentEditConflict, Catalog, LoginRequired, RateLimited, ReadInterrupted, Rejected, Remote,
    Writer, number, start_worker, start_writer,
)

CHECKED = {"draft", "published", "listed"}
READBACK_ADJUSTMENTS = {"masked": "回读有星号遮蔽", "space_adjusted": "回读少了部分行内空格"}
WAITING_REVIEW = {"1", "3"}
SERIAL_CHECK_BATCH_SIZE = 18


class UnconfirmedWrite(SyncError):
    pass


def index_remote(rows: tuple[Remote, ...], local: dict[int, Chapter]) -> dict[int, Remote]:
    by_title: dict[str, list[int]] = {}
    for chapter in local.values():
        by_title.setdefault(chapter.title, []).append(chapter.number)
    found: dict[int, Remote] = {}
    ids = set()
    for row in rows:
        if row.id in ids:
            raise SyncError("后台目录内出现了重复的条目 ID。")
        ids.add(row.id)
        parsed = heading(row.name)
        matches = by_title.get(row.name.strip(), [])
        if not parsed and len(matches) != 1:
            continue
        chapter_number = parsed[0] if parsed else matches[0]
        if chapter_number in found:
            raise SyncError(f"后台有多条第{chapter_number}章，需核对后再同步。")
        found[chapter_number] = row
    return found


def choose_volume(catalog: Catalog, wanted: str, current_id: int | None):
    if current_id is not None:
        matches = [volume for volume in catalog.volumes if volume.id == current_id]
    elif wanted:
        matches = [volume for volume in catalog.volumes if volume.title == wanted]
    elif len(catalog.volumes) == 1:
        matches = list(catalog.volumes)
    else:
        matches = [volume for volume in catalog.volumes if volume.title == "正文"]
    if len(matches) != 1:
        raise SyncError("无法唯一确定分卷，请在配置中填写 volume，或为本次命令提供 --volume。")
    return matches[0]


def content_digest(chapter: Chapter, name: str, content: str) -> str | None:
    parsed = heading(name)
    if parsed and parsed[0] == chapter.number:
        return Chapter(parsed[0], parsed[1], body_text(content)).digest
    if name.strip() == chapter.title:
        return Chapter(chapter.number, chapter.title, body_text(content)).digest
    return None


def readback_adjustments(chapter: Chapter, name: str, content: str) -> tuple[int, int]:
    if heading(name) != (chapter.number, chapter.title) and name.strip() != chapter.title:
        return 0, 0
    expected = chapter.body
    position = masked = removed_spaces = 0
    for char in body_text(content):
        while position < len(expected) and expected[position] == " " and char != " ":
            position += 1
            removed_spaces += 1
        if position == len(expected):
            return 0, 0
        if expected[position] != char:
            if char != "*" or expected[position].isspace():
                return 0, 0
            masked += 1
        position += 1
    return (masked, removed_spaces) if position == len(expected) else (0, 0)


class SyncRun:
    def __init__(self, writer: Writer, config: Config, local: dict[int, Chapter], state: dict,
                 volume: str, recheck: bool, state_lock=None):
        self.writer = writer
        self.config = config
        self.local = local
        self.state = state
        self.volume = volume
        self.recheck = recheck
        self.state_lock = state_lock if state_lock is not None else Lock()
        self.waited_for_platform = False

    def for_writer(self, writer: Writer) -> SyncRun:
        run = SyncRun(writer, self.config, self.local, self.state, self.volume, self.recheck, self.state_lock)
        run.catalog, run.drafts, run.published = self.catalog, self.drafts, self.published
        return run

    def refresh(self) -> None:
        self.catalog = self.writer.catalog()
        self.drafts = index_remote(self.catalog.drafts, self.local)
        self.published = index_remote(self.catalog.published, self.local)

    def wait_for_platform(self, error: RateLimited) -> None:
        if self.waited_for_platform:
            raise error
        self.waited_for_platform = True
        print(f"次元姬请求过于频繁。等待 {error.seconds} 秒后继续。", flush=True)
        time.sleep(error.seconds)

    def request(self, action):
        retried_login = False
        retried_read = False
        while True:
            try:
                return action()
            except RateLimited as exc:
                self.wait_for_platform(exc)
            except ReadInterrupted:
                if retried_read:
                    raise
                retried_read = True
            except Exception as exc:
                if retried_login or (not isinstance(exc, LoginRequired) and not self.writer.needs_login()):
                    raise
                retried_login = True
                self.writer.bind(self.config)
            self.initialize()

    def initialize(self) -> None:
        retried_login = False
        retried_read = False
        while True:
            try:
                self.refresh()
                return
            except RateLimited as exc:
                self.wait_for_platform(exc)
            except ReadInterrupted:
                if retried_read:
                    raise
                retried_read = True
            except LoginRequired:
                if retried_login:
                    raise
                retried_login = True
                self.writer.bind(self.config)

    def record(self, chapter: Chapter, status: str, remote: Remote | None, *, clear_pending: bool = False) -> None:
        key = str(chapter.number)
        with self.state_lock:
            self.state["chapters"][key] = {
                "hash": chapter.digest, "status": status, "remote_id": remote.id if remote else None,
            }
            if clear_pending:
                self.state["pending"].pop(key, None)
            save_state(self.config.state_file, self.state)

    def pending(self, chapter: Chapter) -> dict | None:
        with self.state_lock:
            entry = self.state["pending"].get(str(chapter.number))
            return entry.copy() if entry else None

    def record_pending(self, chapter: Chapter, entry: dict | None) -> None:
        key = str(chapter.number)
        with self.state_lock:
            if entry is None:
                self.state["pending"].pop(key, None)
            else:
                self.state["pending"][key] = entry.copy()
            save_state(self.config.state_file, self.state)

    def record_adjusted_readback(self, chapter: Chapter, remote: Remote, name: str, text: str,
                                 *, clear_pending: bool = False) -> bool:
        masked, spaces = readback_adjustments(chapter, name, text)
        if not (masked or spaces):
            return False
        self.record(chapter, "masked" if masked else "space_adjusted", remote, clear_pending=clear_pending)
        changes = []
        if masked:
            changes.append(f"{masked} 个字符显示为星号")
        if spaces:
            changes.append(f"少了 {spaces} 个行内空格")
        kind = "草稿" if remote.kind == "draft" else "已发修订"
        print(f"第{chapter.number}章已回读{kind}，{'、'.join(changes)}。", flush=True)
        return True

    def resolve_pending(self, chapter: Chapter, retry: bool = False) -> None:
        pending = self.pending(chapter)
        if not pending:
            return
        number = chapter.number
        entries = self.drafts if pending["mode"] == "sync" else self.published
        existing = entries.get(number)
        if existing and (not pending.get("remote_id") or pending["remote_id"] == existing.id):
            current = self.writer.inspect(existing)
            same = content_digest(chapter, current.name, current.text) == pending.get("hash")
            if same:
                status = "draft" if pending["mode"] == "sync" else self.publication_status(existing)
                if pending["hash"] == chapter.digest:
                    self.record(chapter, status, existing, clear_pending=True)
                else:
                    self.record_pending(chapter, None)
                print(f"第{number}章上次操作已从后台回读确认。", flush=True)
                return
            if (pending["mode"] == "sync" and pending["hash"] == chapter.digest
                    and existing.id == pending.get("remote_id")
                    and (existing.volume_id is None or current.volume_id == existing.volume_id)):
                if self.record_adjusted_readback(chapter, existing, current.name, current.text, clear_pending=True):
                    return
        if retry:
            self.record_pending(chapter, None)
            print(f"已按本次指令解除第{number}章的待确认记录。", flush=True)
            return
        raise UnconfirmedWrite(f"第{number}章上次写入结果待确认。"
                               "核对后台后，可用 --retry-unconfirmed 重试该章。")

    @staticmethod
    def publication_status(remote: Remote) -> str:
        return "published" if remote.review == "2" and not remote.shielded else "listed"

    def check(self, chapter: Chapter) -> None:
        remote = self.published.get(chapter.number) or self.drafts.get(chapter.number)
        if remote is None:
            print(f"第{chapter.number}章 · 后台未找到 · {chapter.title}", flush=True)
            return
        current = self.writer.inspect(remote)
        same = content_digest(chapter, current.name, current.text) == chapter.digest
        kind = "草稿" if remote.kind == "draft" else "已发目录"
        print(f"第{chapter.number}章 · {kind} · {'与本地一致' if same else '有差异'} · {chapter.title}", flush=True)

    def cached_sync_message(self, chapter: Chapter) -> str | None:
        remote = self.published.get(chapter.number) or self.drafts.get(chapter.number)
        key = str(chapter.number)
        with self.state_lock:
            if key in self.state["pending"]:
                return None
            record = self.state["chapters"].get(key, {})
        if (self.recheck or record.get("hash") != chapter.digest
                or remote is None or record.get("remote_id") != remote.id):
            return None
        status = record.get("status")
        if (status in READBACK_ADJUSTMENTS and heading(remote.name) == (chapter.number, chapter.title)
                and (remote.kind == "draft" or self.publication_status(remote) == "published")):
            kind = "草稿" if remote.kind == "draft" else "已发修订"
            return f"{kind}已确认，{READBACK_ADJUSTMENTS[status]}"
        if status == "submitted":
            if remote.review == "5":
                return "当前版本审核未通过，待修改"
            if remote.review == "3":
                return "当前版本机审拒绝，等待最终审核"
            if remote.review in WAITING_REVIEW or remote.shielded:
                return "当前版本已提交审核，等待后台回读"
            return None
        if status == "listed" and self.publication_status(remote) == "published":
            return None
        if status in CHECKED and heading(remote.name) == (chapter.number, chapter.title):
            if remote.review in WAITING_REVIEW:
                return "当前版本在审核中"
            if remote.review == "5":
                return "当前版本审核未通过，待修改"
            return "已同步"
        return None

    def process(self, chapter: Chapter, mode: str) -> None:
        self.resolve_pending(chapter)
        published = self.published.get(chapter.number)
        remote = published or self.drafts.get(chapter.number)
        with self.state_lock:
            record = self.state["chapters"].get(str(chapter.number), {})
        if record.get("status") == "submitted" and published is None:
            print(f"第{chapter.number}章已有平台受理回执，等待进入已发目录。", flush=True)
            return
        message = self.cached_sync_message(chapter) if mode == "sync" else None
        if message:
            print(f"第{chapter.number}章{message}。", flush=True)
            return
        current = self.writer.inspect(remote) if remote else None
        current_hash = content_digest(chapter, current.name, current.text) if current else None
        if current_hash == chapter.digest:
            if published or mode == "sync":
                status = self.publication_status(published) if published else "draft"
                self.record(chapter, status, remote)
                print(f"第{chapter.number}章后台已有相同的{'已发章节' if published else '草稿'}。", flush=True)
                return
        if (mode == "sync" and current and record.get("remote_id") == remote.id
                and record.get("hash") == chapter.digest
                and (record.get("status") == "submitted" or record.get("status") in READBACK_ADJUSTMENTS)
                and (remote.kind == "draft" or self.publication_status(remote) == "published")):
            if self.record_adjusted_readback(chapter, remote, current.name, current.text):
                return
        if record.get("status") == "submitted" and published and record.get("remote_id") == published.id:
            if published.review == "5" and mode == "sync" and record.get("hash") == chapter.digest:
                print(f"第{chapter.number}章当前版本审核未通过，待修改。", flush=True)
                return
            if published.review != "5" and record.get("hash") != current_hash:
                print(f"第{chapter.number}章已有平台受理回执，等待当前版本可回读。", flush=True)
                return
        if published:
            if published.review in WAITING_REVIEW or published.shielded:
                print(f"第{chapter.number}章处于审核或屏蔽状态，需等后台状态明确后再修改。", flush=True)
                return
            if published.review not in {"2", "4", "5"}:
                raise SyncError(f"第{chapter.number}章的后台审核状态无法确认。")
        volume = choose_volume(self.catalog, self.volume, current.volume_id if current else None)
        submitting = published is not None or mode == "publish"
        prepared = self.writer.prepare(chapter, remote, volume, publish=submitting)
        pending = {
            "hash": chapter.digest, "mode": "publish" if submitting else "sync",
            "remote_id": remote.id if remote and (not submitting or published) else None,
        }
        self.record_pending(chapter, pending)
        try:
            receipt = self.writer.write(prepared)
        except (Rejected, LoginRequired) as exc:
            if isinstance(exc, Rejected) or exc.rejected_request:
                self.record_pending(chapter, None)
            raise

        if submitting:
            # A positive writer response proves submission even if the review queue is not readable yet.
            self.record(chapter, "submitted", published, clear_pending=True)
            print(f"第{chapter.number}章已提交审核。", flush=True)
            self.refresh()
            refreshed = self.published.get(chapter.number)
            if refreshed and self.publication_status(refreshed) == "published":
                after = self.writer.inspect(refreshed)
                if content_digest(chapter, after.name, after.text) == chapter.digest:
                    self.record(chapter, "published", refreshed)
                    print(f"第{chapter.number}章已在后台回读到当前发布版本。", flush=True)
                else:
                    self.record_adjusted_readback(chapter, refreshed, after.name, after.text)
            return

        stored = receipt.get("draft")
        returned_id = stored.get("draftId") if isinstance(stored, dict) else None
        if returned_id is not None:
            returned_id = number(returned_id, "已保存草稿 ID")
            pending["remote_id"] = returned_id
            self.record_pending(chapter, pending)
        self.drafts = index_remote(self.writer.draft_list(), self.local)
        confirmed = self.drafts.get(chapter.number)
        if (confirmed is None or (returned_id is not None and confirmed.id != returned_id)
                or (remote is not None and confirmed.id != remote.id)):
            raise SyncError(f"后台没有回读到第{chapter.number}章的对应草稿。")
        after = self.writer.inspect(confirmed)
        if after.volume_id != volume.id:
            raise UnconfirmedWrite(f"第{chapter.number}章草稿的分卷回读不符，需核对。")
        if content_digest(chapter, after.name, after.text) != chapter.digest:
            if self.record_adjusted_readback(chapter, confirmed, after.name, after.text, clear_pending=True):
                return
            raise UnconfirmedWrite(f"第{chapter.number}章草稿的标题或正文回读不符，需核对。")
        self.record(chapter, "draft", confirmed, clear_pending=True)
        print(f"第{chapter.number}章已保存到草稿箱并回读。", flush=True)


def run_parallel(run: SyncRun, chapters: list[Chapter], pages: int, action) -> None:
    endpoint, book_id = run.writer.endpoint, run.writer.book_id
    if not endpoint or book_id is None:
        raise SyncError("并行任务缺少已登录的作者会话。")

    remaining = chapters
    retried_login = False
    retried_read = False
    while remaining:
        count = min(pages, len(remaining))
        if count > 1:
            print(f"使用 {count} 个工作标签页处理 {len(remaining)} 章。", flush=True)
        queue = deque(remaining)
        completed = set()
        queue_lock = Lock()
        failures = []

        def stop_dispatch():
            with queue_lock:
                queue.clear()

        def drain(worker):
            try:
                while True:
                    with queue_lock:
                        if not queue:
                            return
                        chapter = queue.popleft()
                    action(worker, chapter)
                    with queue_lock:
                        completed.add(chapter.number)
            except BaseException as exc:
                stop_dispatch()
                if (isinstance(exc, Exception) and not isinstance(exc, (LoginRequired, RateLimited))
                        and worker.writer.needs_login()):
                    raise LoginRequired() from exc
                raise

        def work():
            with ExitStack() as cleanup:
                try:
                    writer = cleanup.enter_context(start_worker(endpoint, book_id, run.config.login_timeout))
                except BaseException:
                    stop_dispatch()
                    raise
                drain(run.for_writer(writer))

        # The owner already opened the book's directory. Keep it working while the other tabs start.
        with ThreadPoolExecutor(max_workers=max(1, count - 1)) as pool:
            try:
                futures = [pool.submit(work) for _ in range(count - 1)]
                try:
                    drain(run.for_writer(run.writer))
                except Exception as exc:
                    failures.append(exc)
                for future in as_completed(futures):
                    try:
                        future.result()
                    except Exception as exc:
                        failures.append(exc)
            except BaseException:
                stop_dispatch()
                raise
        if not failures:
            return
        failure = next((item for item in failures if not isinstance(item, (LoginRequired, RateLimited, ReadInterrupted))), None)
        if failure is not None:
            raise failure
        limits = [item for item in failures if isinstance(item, RateLimited)]
        if limits:
            run.wait_for_platform(max(limits, key=lambda item: item.seconds))
            pages = 1
            print("限流恢复后用单页继续本批剩余章节。", flush=True)
        login_failure = next((item for item in failures if isinstance(item, LoginRequired)), None)
        if login_failure is not None:
            if retried_login:
                raise login_failure
            retried_login = True
            run.writer.bind(run.config)
        read_failure = next((item for item in failures if isinstance(item, ReadInterrupted)), None)
        if read_failure is not None:
            if retried_read:
                raise read_failure
            retried_read = True
        remaining = [chapter for chapter in remaining if chapter.number not in completed]
        if not remaining:
            return
        run.initialize()


def make_parser():
    parser = argparse.ArgumentParser(description="次元姬章节同步与发布")
    parser.add_argument("--config", type=Path, default=Path("ciyuanji_sync_config.json"), help="逐书 JSON 配置")
    modes = parser.add_subparsers(dest="mode")
    modes.add_parser("login", help="查询当前账号的作品与书号")
    for mode, description in {
        "plan": "按本地指纹预览待同步章", "check": "只读核对后台作品和章节",
        "sync": "同步新稿到草稿箱并提交已发章节修订", "publish": "发布指定章节或提交已发修订审核",
    }.items():
        command = modes.add_parser(mode, help=description)
        targets = command.add_mutually_exclusive_group()
        targets.add_argument("--all", action="store_true", help="选择全部章节")
        targets.add_argument("--chapters", metavar="2,5,8-12", help="指定章号或范围")
        if mode in {"check", "sync"}:
            command.add_argument("--jobs", type=int, choices=PARALLEL_PAGE_CHOICES, help="并行工作标签页数")
        if mode in {"sync", "publish"}:
            command.add_argument("--volume", help="为新稿指定后台分卷名")
            command.add_argument("--recheck", action="store_true", help="重新回读所选章节")
            command.add_argument("--retry-unconfirmed", action="store_true", help="核查后台后，允许重试未确认的写入")
        if mode == "publish":
            command.add_argument("--confirm-publish", action="store_true", help="明确提交发布或修订审核")
    return parser


def choose_interactive() -> str | None:
    print("1 核对后台\n2 同步章节\n3 发布章节\n0 退出")
    return {"1": "check", "2": "sync", "3": "publish"}.get(input("请选择操作：").strip())


def read_selection(config: Config, selection: str | None) -> tuple[dict[int, Chapter], list[Chapter]]:
    local = read_manuscript(config.source)
    return local, select_chapters(local, selection)


def execute(args, config: Config, *, interactive: bool = False) -> int:
    if args.mode == "login":
        with start_writer(config) as writer:
            for book in writer.login():
                print(f"{book.get('bookId')}  {book.get('bookName')}")
        return 0

    if args.mode == "plan":
        _, selected = read_selection(config, args.chapters)
        state = load_state(config.state_file, config.book_id)
        planned = [c for c in selected if str(c.number) in state["pending"]
                   or state["chapters"].get(str(c.number), {}).get("hash") != c.digest]
        print(f"选中 {len(selected)} 章，按本地记录待核对 {len(planned)} 章。")
        for chapter in planned:
            print(chapter.name)
        if state["pending"]:
            waiting = "、".join(sorted(state["pending"], key=int))
            print(f"还有第{waiting}章写入结果待确认。")
        return 0
    if args.mode == "publish" and not interactive and (not args.confirm_publish or not (args.all or args.chapters)):
        raise SyncError("发布需指定 --chapters 或 --all，并传入 --confirm-publish。")

    scope = None if interactive else read_selection(config, args.chapters)
    check_chapters = interactive or bool(args.all or args.chapters)
    requested_pages = getattr(args, "jobs", None)
    pages = requested_pages or config.parallel_pages
    if args.mode == "publish" or (args.mode == "check" and not check_chapters):
        pages = 1
    if args.mode == "check" and requested_pages is None and scope and len(scope[1]) <= SERIAL_CHECK_BATCH_SIZE:
        pages = 1
    parallel = pages > 1 and (scope is None or len(scope[1]) > 1)
    with exclusive(config.state_file.parent / "sync.lock"), start_writer(config, parallel=parallel) as writer:
        book = writer.bind(config)
        if scope is None:
            selection = input("在此窗口输入章号或范围，如 2,5,8-12。回车选择全部：").strip()
            scope = read_selection(config, selection or None)
            if args.mode == "publish" and input("本次会提交平台审核。输入「发布」继续：").strip() != "发布":
                return 0
        local, selected = scope
        state = load_state(config.state_file, writer.book_id)
        run = SyncRun(writer, config, local, state, getattr(args, "volume", "") or config.volume,
                      getattr(args, "recheck", False))
        run.initialize()
        if args.mode == "check" and requested_pages is None:
            reads = sum(chapter.number in run.published or chapter.number in run.drafts for chapter in selected)
            if reads <= SERIAL_CHECK_BATCH_SIZE:
                pages = 1
        if run.waited_for_platform:
            pages = 1
        print(f"已核对《{book.get('bookName')}》书号 {writer.book_id}。本地 {len(local)} 章，"
              f"已发目录 {len(run.catalog.published)} 章，草稿 {len(run.catalog.drafts)} 章。", flush=True)
        if args.mode == "check" and not check_chapters:
            return 0
        if getattr(args, "retry_unconfirmed", False):
            # The option applies to existing records within the selection, before any new submissions.
            for chapter in selected:
                run.request(lambda: run.resolve_pending(chapter, retry=True))
        if args.mode == "sync":
            pending = []
            for chapter in selected:
                message = run.cached_sync_message(chapter)
                if message:
                    print(f"第{chapter.number}章{message}。", flush=True)
                else:
                    pending.append(chapter)
            selected = pending

        incomplete = Event()

        def action(worker, chapter):
            if args.mode == "check":
                worker.check(chapter)
            else:
                try:
                    worker.process(chapter, args.mode)
                except UnconfirmedWrite as exc:
                    incomplete.set()
                    print(str(exc), file=sys.stderr, flush=True)
                except AttachmentEditConflict as exc:
                    incomplete.set()
                    print(f"第{chapter.number}章待同步。{exc}", file=sys.stderr, flush=True)

        draft_chapters = []
        if pages > 1 and writer.endpoint and args.mode == "sync":
            published_chapters = []
            for chapter in selected:
                batch = published_chapters if chapter.number in run.published else draft_chapters
                batch.append(chapter)
            selected = published_chapters

        use_parallel = pages > 1 and len(selected) > 1 and writer.endpoint
        if use_parallel:
            run_parallel(run, selected, pages, action)
        else:
            if pages > 1 and len(selected) > 1:
                print("浏览器当前无法建立工作标签页，本批使用单页。", flush=True)
            for chapter in selected:
                run.request(lambda: action(run, chapter))
        if draft_chapters:
            if use_parallel:
                run.initialize()
            print(f"使用单个工作页保存并回读 {len(draft_chapters)} 章草稿。", flush=True)
            for chapter in draft_chapters:
                run.request(lambda: action(run, chapter))
    return int(incomplete.is_set())


def main(argv=None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        interactive = args.mode is None
        if interactive:
            mode = choose_interactive()
            if mode is None:
                return 0
            args = parser.parse_args(["--config", str(args.config), mode])
        return execute(args, Config.load(args.config), interactive=interactive)
    except (SyncError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 130
    except Exception as exc:
        if type(exc).__module__.startswith("playwright."):
            print("次元姬页面操作中断。" + str(exc).split("\n", 1)[0], file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
