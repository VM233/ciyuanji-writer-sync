import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest import mock

from ciyuanji_sync import SyncRun, content_digest, index_remote, make_parser, run_parallel
from manuscript import Chapter, Config, SyncError, heading, load_state, read_manuscript, select_chapters
from writer import Catalog, Content, LoginRequired, RateLimited, ReadInterrupted, Remote, Volume, Writer


class ManuscriptTests(unittest.TestCase):
    def test_single_file_and_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "章节.txt"
            path.write_text("前言\n====第1章 春日====\n\n 春回大地。\n第十二章 夏雨\n夏雨长。\n", encoding="utf-8")
            chapters = read_manuscript(path)
        self.assertEqual([1, 12], list(chapters))
        self.assertEqual("春回大地。", chapters[1].body)
        self.assertEqual([1, 12], [c.number for c in select_chapters(chapters, "12,1")])
        self.assertEqual((101, "第２次见面"), heading("第一百零一章 第２次见面"))
        with self.assertRaisesRegex(SyncError, "缺少章节"):
            select_chapters(chapters, "1-3")

    def test_remote_alias_and_duplicate_number(self):
        chapter = Chapter(3, "访客", "访客来了。")
        remote = Remote(1, "第三章 访客", "published", 7, "2")
        self.assertEqual({3: remote}, index_remote((remote,), {3: chapter}))
        self.assertEqual(chapter.digest, content_digest(chapter, remote.name, "  访客来了。\n"))
        with self.assertRaisesRegex(SyncError, "多条"):
            index_remote((remote, Remote(2, "第3章 访客", "published", 7)), {3: chapter})

    def test_version_one_pending_record_is_migrated_per_chapter(self):
        old_pending = {"number": 3, "mode": "sync", "hash": "b" * 64, "remote_id": 12}
        original = {"version": 1, "book_id": 1, "chapters": {"1": {"hash": "a" * 64, "status": "draft"}},
                    "pending": old_pending}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps(original), encoding="utf-8")
            upgraded = load_state(path, 1)
        self.assertEqual(upgraded["version"], 2)
        self.assertEqual(upgraded["pending"], {"3": old_pending})
        self.assertEqual(upgraded["chapters"], original["chapters"])


class LoginTests(unittest.TestCase):
    def test_login_wait_reuses_same_page_and_then_binds(self):
        page = mock.Mock(url="about:blank")
        writer = Writer(page, 15)
        page.locator.return_value.text_content.return_value = json.dumps({
            "props": {"pageProps": {"bookList": [{"bookId": 1, "bookName": "示例"}]}}
        })

        def goto(*args, **kwargs):
            page.url = "https://author.ciyuanji.com/login"

        def wait_for_url(*args, **kwargs):
            self.assertEqual(15000, kwargs["timeout"])
            page.url = "https://author.ciyuanji.com/"

        page.goto.side_effect = goto
        page.wait_for_url.side_effect = wait_for_url
        config = mock.Mock(book_id=1, book_name="示例")
        self.assertEqual({"bookId": 1, "bookName": "示例"}, writer.bind(config))
        self.assertEqual(1, writer.book_id)
        page.wait_for_url.assert_called_once()

    def test_platform_rate_limit_response_uses_requested_wait(self):
        page = mock.Mock(url="https://author.ciyuanji.com/")
        portal = Writer(page, 15)
        response = mock.Mock(status=200, ok=True, headers={"retry-after": "7"})
        response.json.return_value = {"code": "400", "ok": False, "msg": "请求过于频繁，请稍后再试。"}
        with self.assertRaises(RateLimited) as limited:
            portal._data(response)
        self.assertEqual(7, limited.exception.seconds)

    def test_late_response_from_previous_view_does_not_claim_a_new_request(self):
        page = mock.Mock(url="https://author.ciyuanji.com/")
        portal = Writer(page, 15)
        address = "https://author.ciyuanji.com/api/author/cms/chapter/getChapterDraftById"
        old = mock.Mock(url=address, method="GET")
        current = mock.Mock(url=address, method="GET")
        portal._remember_request(old)
        opened = portal.sequence
        portal._remember_request(current)
        expired = mock.Mock(url=address, request=old, status=429)
        valid = mock.Mock(url=address, request=current, status=200, ok=True)
        valid.json.return_value = {"code": "200", "ok": True, "data": {"chapterDraft": {"draftId": 8}}}
        portal._remember(expired)
        portal._remember(valid)
        self.assertEqual({"chapterDraft": {"draftId": 8}}, portal._wait_data("chapter/getChapterDraftById", opened))
        expired.json.assert_not_called()

    def test_detail_rate_limit_is_handled_before_waiting_for_the_editor(self):
        page = mock.Mock(url="https://author.ciyuanji.com/writing/draft/1")
        page.locator.return_value.input_value.return_value = "0"
        portal = Writer(page, 15)
        portal.section = "draft"
        draft = Remote(8, "第2章 示例", "draft", 7)
        with (
            mock.patch("playwright.sync_api.expect") as expect,
            mock.patch.object(portal, "_wait_data", side_effect=RateLimited("1")),
            self.assertRaises(RateLimited),
        ):
            portal.inspect(draft)
        expect.return_value.to_have_value.assert_not_called()

    def test_interrupted_read_can_be_reopened_but_write_is_unconfirmed(self):
        from playwright.sync_api import Error as PlaywrightError

        page = mock.Mock(url="https://author.ciyuanji.com/")
        portal = Writer(page, 15)
        response = mock.Mock(url=self.__class__.__name__ + "/getChapterDraftById", status=200, ok=True)
        response.json.side_effect = PlaywrightError("Protocol error: No resource with given identifier found")
        with self.assertRaises(ReadInterrupted):
            portal._data(response)
        with self.assertRaises(PlaywrightError):
            portal._data(response, writing=True)


class SyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.config = Config(base / "draft.txt", base / "state.json", base / "profile",
                             1, "示例", "正文", None, 8)
        self.chapter = Chapter(1, "开篇", "第一段。\n第二段。")
        self.volume = Volume(7, "正文", 0)
        self.draft = Remote(19, self.chapter.name, "draft", 7)
        self.public = Remote(23, self.chapter.name, "published", 7, "2")
        self.writer = mock.Mock(spec=Writer)
        self.writer.needs_login.return_value = False
        self.writer.catalog.return_value = Catalog((self.volume,), (), ())
        self.writer.draft_list.return_value = (self.draft,)
        self.writer.inspect.return_value = Content(self.chapter.name, self.chapter.body, 7, False)
        self.writer.write.return_value = {"draft": {"draftId": 19}}
        self.run = SyncRun(self.writer, self.config, {1: self.chapter}, load_state(self.config.state_file, 1), "", False)
        self.run.initialize()

    def test_only_confirmed_draft_is_recorded(self):
        self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual({}, state["pending"])
        self.assertEqual({"hash": self.chapter.digest, "status": "draft", "remote_id": 19}, state["chapters"]["1"])
        self.writer.inspect.assert_called_once_with(self.draft)

    def test_wrong_draft_receipt_preserves_pending_result(self):
        self.writer.inspect.return_value = Content(self.chapter.name, "另一版正文", 7, False)
        with self.assertRaisesRegex(SyncError, "回读"):
            self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual({}, state["chapters"])
        self.assertEqual(19, state["pending"]["1"]["remote_id"])

    def test_expired_login_rebinds_and_resumes_original_action(self):
        self.writer.write.side_effect = [
            LoginRequired(rejected_request=True), {"draft": {"draftId": 19}},
        ]
        self.run.request(lambda: self.run.process(self.chapter, "sync"))
        self.writer.bind.assert_called_once_with(self.config)
        self.assertEqual(2, self.writer.write.call_count)
        self.assertEqual("draft", load_state(self.config.state_file, 1)["chapters"]["1"]["status"])

    def test_existing_published_content_is_never_replaced_by_sync(self):
        self.run.published = {1: self.public}
        self.writer.inspect.return_value = Content(self.chapter.name, "旧版正文。", 7, False)
        self.run.process(self.chapter, "sync")
        self.writer.prepare.assert_not_called()
        self.writer.write.assert_not_called()

    def test_publication_receipt_prevents_duplicate_submission(self):
        self.writer.write.return_value = {}
        self.run.process(self.chapter, "publish")
        state = load_state(self.config.state_file, 1)
        self.assertEqual("submitted", state["chapters"]["1"]["status"])
        self.assertEqual({}, state["pending"])
        self.run.process(self.chapter, "publish")
        self.writer.write.assert_called_once()

    def test_uncertain_save_is_not_sent_again_without_readback(self):
        self.writer.write.side_effect = SyncError("回执超时")
        with self.assertRaisesRegex(SyncError, "回执超时"):
            self.run.process(self.chapter, "sync")
        with self.assertRaisesRegex(SyncError, "上次写入结果待确认"):
            self.run.process(self.chapter, "sync")
        self.writer.write.assert_called_once()

    def test_refresh_can_adopt_draft_after_interruption(self):
        self.writer.write.side_effect = SyncError("回执超时")
        with self.assertRaises(SyncError):
            self.run.process(self.chapter, "sync")
        self.writer.catalog.return_value = Catalog((self.volume,), (self.draft,), ())
        self.run.refresh()
        self.run.process(self.chapter, "sync")
        self.writer.write.assert_called_once()
        self.assertEqual({}, load_state(self.config.state_file, 1)["pending"])

    def test_publish_command_requires_selected_chapters_and_confirmation(self):
        from ciyuanji_sync import execute

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "text.txt"
            path.write_text("第1章 开篇\n第一段。", encoding="utf-8")
            cfg = Config(path, self.config.state_file, self.config.profile_dir, 1, "示例", "正文", None, 8)
            args = make_parser().parse_args(["publish", "--chapters", "1"])
            with self.assertRaisesRegex(SyncError, "confirm-publish"):
                execute(args, cfg)


class ParallelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name)
        self.config = Config(base / "draft.txt", base / "state.json", base / "profile",
                             1, "示例", "正文", None, 8)
        self.chapters = {number: Chapter(number, f"章节{number}", "一段正文。") for number in (1, 2, 3)}
        self.volume = Volume(7, "正文", 0)
        self.owner = mock.Mock(spec=Writer)
        self.owner.endpoint = "local"
        self.owner.book_id = 1
        self.owner.catalog.return_value = Catalog((self.volume,), (), ())
        self.run = SyncRun(self.owner, self.config, self.chapters, load_state(self.config.state_file, 1), "", False)
        self.run.initialize()

    def test_successful_tab_keeps_receipt_when_other_tab_loses_its_receipt(self):
        both_writing = Barrier(2, timeout=3)
        failed_tab_closing = Event()
        started = {}

        def configure(writer, key):
            writer.needs_login.return_value = False

            def prepare(chapter, *args, **kwargs):
                started[key] = chapter.number
                return chapter

            def save(chapter):
                both_writing.wait()
                if key == "worker":
                    raise SyncError("回执超时")
                self.assertTrue(failed_tab_closing.wait(3))
                return {"draft": {"draftId": 19}}

            writer.prepare.side_effect = prepare
            writer.write.side_effect = save
            writer.draft_list.side_effect = lambda: (Remote(19, self.chapters[started[key]].name, "draft", 7),)
            writer.inspect.side_effect = lambda remote: Content(remote.name, self.chapters[started[key]].body, 7, False)

        @contextmanager
        def open_tab(*args):
            writer = mock.Mock(spec=Writer)
            configure(writer, "worker")
            try:
                yield writer
            except SyncError:
                failed_tab_closing.set()
                raise

        configure(self.owner, "owner")
        with (
            mock.patch("ciyuanji_sync.start_worker", side_effect=open_tab),
            self.assertRaisesRegex(SyncError, "回执超时"),
        ):
            run_parallel(self.run, list(self.chapters.values()), 2, lambda run, chapter: run.process(chapter, "sync"))
        current = load_state(self.config.state_file, 1)
        self.assertEqual({str(started["worker"])}, set(current["pending"]))
        self.assertEqual("draft", current["chapters"][str(started["owner"])]["status"])
        self.assertCountEqual(started.values(), [1, 2])

    def test_owner_relogs_once_and_resumes_only_unfinished_chapters(self):
        both_running = Barrier(2, timeout=3)
        failed_tab_closing = Event()
        call_lock = Lock()
        calls = []

        @contextmanager
        def open_tab(*args):
            try:
                yield mock.Mock(spec=Writer)
            except LoginRequired:
                failed_tab_closing.set()
                raise

        def action(run, chapter):
            generation = self.owner.bind.call_count
            owned = run.writer is self.owner
            with call_lock:
                calls.append((generation, chapter.number, owned))
            if generation == 0:
                both_running.wait()
                if not owned:
                    raise LoginRequired()
                self.assertTrue(failed_tab_closing.wait(3))

        with mock.patch("ciyuanji_sync.start_worker", side_effect=open_tab):
            run_parallel(self.run, list(self.chapters.values()), 2, action)
        self.owner.bind.assert_called_once_with(self.config)
        failed = next(number for generation, number, owned in calls if generation == 0 and not owned)
        self.assertCountEqual([number for generation, number, _ in calls if generation == 1], [failed, 3])

    def test_rate_limit_waits_once_and_finishes_in_the_owner_tab(self):
        both_running = Barrier(2, timeout=3)
        failed_tab_closing = Event()
        attempted = []

        @contextmanager
        def open_tab(*args):
            try:
                yield mock.Mock(spec=Writer)
            except RateLimited:
                failed_tab_closing.set()
                raise

        def action(run, chapter):
            owned = run.writer is self.owner
            waited = self.run.waited_for_platform
            attempted.append((chapter.number, owned, waited))
            if not waited:
                both_running.wait()
                if not owned:
                    raise RateLimited("7")
                self.assertTrue(failed_tab_closing.wait(3))

        with (
            mock.patch("ciyuanji_sync.start_worker", side_effect=open_tab) as opening,
            mock.patch("ciyuanji_sync.time.sleep") as sleep,
        ):
            run_parallel(self.run, list(self.chapters.values()), 2, action)
        opening.assert_called_once()
        sleep.assert_called_once_with(7)
        self.owner.bind.assert_not_called()
        failed = next(number for number, owned, waited in attempted if not owned and not waited)
        self.assertCountEqual([number for number, owned, waited in attempted if owned and waited], [failed, 3])

    def test_retrying_one_uncertain_chapter_preserves_other_pending_records(self):
        for number in (1, 2):
            chapter = self.chapters[number]
            self.run.record_pending(chapter, {"mode": "sync", "hash": chapter.digest, "remote_id": None})
        self.run.resolve_pending(self.chapters[1], retry=True)
        self.assertEqual({"2"}, set(load_state(self.config.state_file, 1)["pending"]))


if __name__ == "__main__":
    unittest.main()
