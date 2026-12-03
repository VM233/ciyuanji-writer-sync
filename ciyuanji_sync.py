from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from manuscript import (
    Chapter, Config, SyncError, body_text, exclusive, heading, load_state, read_manuscript, save_state,
    select_chapters,
)
from writer import Catalog, LoginRequired, Rejected, Remote, Writer, number, start_writer

CHECKED = {"draft", "published", "submitted", "listed"}
WAITING_REVIEW = {"1", "3"}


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


class SyncRun:
    def __init__(self, writer: Writer, config: Config, local: dict[int, Chapter], state: dict,
                 volume: str, recheck: bool):
        self.writer = writer
        self.config = config
        self.local = local
        self.state = state
        self.volume = volume
        self.recheck = recheck

    def refresh(self) -> None:
        self.catalog = self.writer.catalog()
        self.drafts = index_remote(self.catalog.drafts, self.local)
        self.published = index_remote(self.catalog.published, self.local)

    def request(self, action):
        try:
            return action()
        except Exception as exc:
            if not isinstance(exc, LoginRequired) and not self.writer.needs_login():
                raise
            self.writer.bind(self.config)
            self.refresh()
            return action()

    def initialize(self) -> None:
        for attempt in range(2):
            try:
                self.refresh()
                return
            except LoginRequired:
                if attempt:
                    raise
                self.writer.bind(self.config)

    def record(self, chapter: Chapter, status: str, remote: Remote | None, *, clear_pending: bool = False) -> None:
        self.state["chapters"][str(chapter.number)] = {
            "hash": chapter.digest, "status": status, "remote_id": remote.id if remote else None,
        }
        if clear_pending:
            self.state["pending"] = None
        save_state(self.config.state_file, self.state)

    def resolve_pending(self, retry: bool) -> None:
        pending = self.state.get("pending")
        if not pending:
            return
        number = pending.get("number")
        if type(number) is not int or number not in self.local or pending.get("mode") not in {"sync", "publish"}:
            raise SyncError("有一条未确认的提交记录。请先核对其章号和本地章节。")
        chapter = self.local[number]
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
                    self.state["pending"] = None
                    save_state(self.config.state_file, self.state)
                print(f"第{number}章上次操作已从后台回读确认。", flush=True)
                return
        if retry:
            self.state["pending"] = None
            save_state(self.config.state_file, self.state)
            print(f"已按本次指令解除第{number}章的待确认记录。", flush=True)
            return
        raise SyncError(f"第{number}章上次写入结果待确认。工具已复查后台。"
                        "如已人工确认可重试，请加 --retry-unconfirmed。")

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

    def process(self, chapter: Chapter, mode: str) -> None:
        self.resolve_pending(False)
        published = self.published.get(chapter.number)
        remote = published or self.drafts.get(chapter.number)
        record = self.state["chapters"].get(str(chapter.number), {})
        if record.get("status") == "submitted" and published is None:
            print(f"第{chapter.number}章已有平台受理回执，等待进入已发目录。", flush=True)
            return
        if (mode == "sync" and not self.recheck and record.get("hash") == chapter.digest
                and remote and record.get("remote_id") == remote.id and record.get("status") in CHECKED
                and heading(remote.name) == (chapter.number, chapter.title)):
            print(f"第{chapter.number}章已同步。", flush=True)
            return
        current = self.writer.inspect(remote) if remote else None
        current_hash = content_digest(chapter, current.name, current.text) if current else None
        if current_hash == chapter.digest:
            if published or mode == "sync":
                status = self.publication_status(published) if published else "draft"
                self.record(chapter, status, remote)
                print(f"第{chapter.number}章后台已有相同的{'已发章节' if published else '草稿'}。", flush=True)
                return
        if (record.get("status") == "submitted" and published and published.review != "5"
                and record.get("hash") != current_hash):
            print(f"第{chapter.number}章已有平台受理回执，等待当前版本可回读。", flush=True)
            return
        if published:
            if mode == "sync":
                print(f"第{chapter.number}章已发版本有差异，可通过 publish 提交修订。", flush=True)
                return
            if published.review in WAITING_REVIEW or published.shielded:
                print(f"第{chapter.number}章处于审核或屏蔽状态，需等后台状态明确后再修改。", flush=True)
                return
            if published.review not in {"2", "5"}:
                raise SyncError(f"第{chapter.number}章的后台审核状态无法确认。")
        volume = choose_volume(self.catalog, self.volume, current.volume_id if current else None)
        prepared = self.writer.prepare(chapter, remote, volume, publish=mode == "publish")
        self.state["pending"] = {
            "number": chapter.number, "hash": chapter.digest, "mode": mode,
            "remote_id": remote.id if remote and (mode == "sync" or published) else None,
        }
        save_state(self.config.state_file, self.state)
        try:
            receipt = self.writer.write(prepared)
        except (Rejected, LoginRequired) as exc:
            if isinstance(exc, Rejected) or exc.rejected_request:
                self.state["pending"] = None
                save_state(self.config.state_file, self.state)
            raise

        if mode == "publish":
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
            return

        stored = receipt.get("draft")
        returned_id = stored.get("draftId") if isinstance(stored, dict) else None
        if returned_id is not None:
            returned_id = number(returned_id, "已保存草稿 ID")
            self.state["pending"]["remote_id"] = returned_id
            save_state(self.config.state_file, self.state)
        self.drafts = index_remote(self.writer.draft_list(), self.local)
        confirmed = self.drafts.get(chapter.number)
        if (confirmed is None or (returned_id is not None and confirmed.id != returned_id)
                or (remote is not None and confirmed.id != remote.id)):
            raise SyncError(f"后台没有回读到第{chapter.number}章的对应草稿。")
        after = self.writer.inspect(confirmed)
        if after.volume_id != volume.id or content_digest(chapter, after.name, after.text) != chapter.digest:
            raise SyncError(f"第{chapter.number}章草稿回读的标题、正文或分卷与本地不符。")
        self.record(chapter, "draft", confirmed, clear_pending=True)
        print(f"第{chapter.number}章已保存到草稿箱并回读。", flush=True)


def make_parser():
    parser = argparse.ArgumentParser(description="次元姬章节同步与发布")
    parser.add_argument("--config", type=Path, default=Path("ciyuanji_sync_config.json"), help="逐书 JSON 配置")
    modes = parser.add_subparsers(dest="mode")
    modes.add_parser("login", help="登录作者后台并查看作品书号")
    for mode, description in {
        "plan": "按本地指纹预览待同步章", "check": "只读核对后台作品和章节",
        "sync": "将改动保存到草稿箱", "publish": "发布指定章节或提交已发修订审核",
    }.items():
        command = modes.add_parser(mode, help=description)
        targets = command.add_mutually_exclusive_group()
        targets.add_argument("--all", action="store_true", help="选择全部章节")
        targets.add_argument("--chapters", metavar="2,5,8-12", help="指定章号或范围")
        if mode in {"sync", "publish"}:
            command.add_argument("--volume", help="为新稿指定后台分卷名")
            command.add_argument("--recheck", action="store_true", help="重新回读所选章节")
            command.add_argument("--retry-unconfirmed", action="store_true", help="核查后台后，允许重试未确认的写入")
        if mode == "publish":
            command.add_argument("--confirm-publish", action="store_true", help="明确提交发布或修订审核")
    return parser


def choose_interactive(parser, config: Path):
    print("1 核对后台\n2 同步草稿\n3 发布或提交修订\n4 登录和查看书号\n0 退出")
    modes = {"1": "check", "2": "sync", "3": "publish", "4": "login"}
    mode = modes.get(input("请选择操作：").strip())
    if not mode:
        return None
    if mode == "login":
        return parser.parse_args(["--config", str(config), mode])
    selection = input("输入章号或范围，如 2,5,8-12。回车选择全部：").strip()
    args = ["--config", str(config), mode, "--chapters", selection] if selection else [
        "--config", str(config), mode, "--all"
    ]
    if mode == "publish":
        if input("本次会提交平台审核。输入「发布」继续：").strip() != "发布":
            return None
        args.append("--confirm-publish")
    return parser.parse_args(args)


def execute(args, config: Config) -> int:
    if args.mode == "login":
        with start_writer(config) as writer:
            for book in writer.login():
                print(f"{book.get('bookId')}  {book.get('bookName')}")
        return 0

    local = read_manuscript(config.source)
    selected = select_chapters(local, args.chapters)
    if args.mode == "plan":
        state = load_state(config.state_file, config.book_id)
        planned = [c for c in selected if state["chapters"].get(str(c.number), {}).get("hash") != c.digest]
        print(f"选中 {len(selected)} 章，按本地记录待核对 {len(planned)} 章。")
        for chapter in planned:
            print(chapter.name)
        if state.get("pending"):
            print(f"还有第{state['pending'].get('number')}章写入结果待确认。")
        return 0
    if args.mode == "publish" and (not args.confirm_publish or not (args.all or args.chapters)):
        raise SyncError("发布需指定 --chapters 或 --all，并传入 --confirm-publish。")

    with exclusive(config.state_file.parent / "sync.lock"), start_writer(config) as writer:
        book = writer.bind(config)
        state = load_state(config.state_file, writer.book_id)
        run = SyncRun(writer, config, local, state, getattr(args, "volume", "") or config.volume,
                      getattr(args, "recheck", False))
        run.initialize()
        print(f"已核对《{book.get('bookName')}》书号 {writer.book_id}。本地 {len(local)} 章，"
              f"已发目录 {len(run.catalog.published)} 章，草稿 {len(run.catalog.drafts)} 章。", flush=True)
        if args.mode == "check":
            if args.all or args.chapters:
                for chapter in selected:
                    run.request(lambda: run.check(chapter))
            return 0
        run.request(lambda: run.resolve_pending(getattr(args, "retry_unconfirmed", False)))
        for chapter in selected:
            run.request(lambda: run.process(chapter, args.mode))
    return 0


def main(argv=None) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    try:
        if not args.mode:
            args = choose_interactive(parser, args.config)
            if args is None:
                return 0
        return execute(args, Config.load(args.config))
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
