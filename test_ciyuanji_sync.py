import json
import tempfile
import unittest
from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Barrier, Event, Lock
from unittest import mock

from ciyuanji_sync import SyncRun, content_digest, index_remote, main, make_parser, readback_adjustments, run_parallel
from manuscript import Chapter, Config, SyncError, heading, load_state, read_manuscript, save_state, select_chapters
from writer import Catalog, Content, LoginRequired, Prepared, RateLimited, ReadInterrupted, Rejected, Remote, SAVE, Volume, Writer


class ManuscriptTests(unittest.TestCase):
    def test_save_state_retries_a_transient_windows_replace_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = load_state(path, 1)
            replace = Path.replace
            sharing_error = PermissionError("state file temporarily unavailable")
            sharing_error.winerror = 5
            attempts = iter((False, True))

            def interrupted_replace(source, target):
                if not next(attempts):
                    raise sharing_error
                return replace(source, target)

            with (
                mock.patch.object(Path, "replace", autospec=True, side_effect=interrupted_replace),
                mock.patch("manuscript.time.sleep") as wait,
            ):
                save_state(path, state)
            wait.assert_called_once_with(0.1)
            self.assertTrue(path.is_file())
            self.assertEqual(load_state(path, 1), state)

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

    def test_readback_adjustments_accept_only_asterisks_and_removed_spaces(self):
        chapter = Chapter(1, "开篇", "【@同伴 到吗？】\n旧词。")
        self.assertEqual((2, 1), readback_adjustments(chapter, chapter.name, "【@同伴到吗？】\n**。"))
        self.assertEqual((0, 0), readback_adjustments(chapter, chapter.name, "【@同伴来吗？】\n**。"))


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

    def test_new_draft_save_refuses_to_overwrite_a_selected_existing_draft(self):
        page = mock.Mock(url="https://author.ciyuanji.com/writing/draft/1")
        page.locator.return_value.input_value.return_value = "8"
        portal = Writer(page, 15)
        action = mock.Mock()
        prepared = Prepared(action, SAVE, "/writing/draft/1", "第2章 示例", None)
        with self.assertRaisesRegex(Rejected, "编辑器目标发生变化"):
            portal.write(prepared)
        action.click.assert_not_called()

    def test_read_timeout_can_retry_without_treating_a_write_as_repeatable(self):
        page = mock.Mock(url="https://author.ciyuanji.com/")
        portal = Writer(page, 15)
        with mock.patch("writer.time.monotonic", side_effect=[0, 13]), self.assertRaises(ReadInterrupted):
            portal._wait_data("chapter/getChapterDraftById", 0)
        with mock.patch("writer.time.monotonic", side_effect=[0, 13]), self.assertRaises(SyncError) as failure:
            portal._wait_data(SAVE, 0, method="POST")
        self.assertNotIsInstance(failure.exception, ReadInterrupted)


class InteractiveEntryTests(unittest.TestCase):
    def test_operation_waits_for_login_before_asking_for_chapters(self):
        config = Config(Path("manuscript"), Path("state.json"), Path("profile"),
                        1, "示例", "正文", None, 15)
        chapter = Chapter(2, "访客", "访客来了。")
        remote = Remote(8, chapter.name, "published", 7, "2")

        for choice in ("1", "3"):
            with self.subTest(choice=choice):
                steps = []
                page = mock.Mock(url="about:blank")
                portal = Writer(page, config.login_timeout)
                page.locator.return_value.text_content.return_value = json.dumps({
                    "props": {"pageProps": {"bookList": [{"bookId": 1, "bookName": "示例"}]}}
                })

                def goto(*args, **kwargs):
                    steps.append("打开后台")
                    page.url = "https://author.ciyuanji.com/login"

                def finish_login(*args, **kwargs):
                    steps.append("登录完成")
                    page.url = "https://author.ciyuanji.com/"

                def input_result(prompt):
                    if "操作" in prompt:
                        steps.append("选择操作")
                        return choice
                    if "章号" in prompt:
                        steps.append("选择章节")
                        return "2"
                    steps.append("取消发布")
                    return ""

                def read_catalog():
                    steps.append("读取目录")
                    return Catalog((Volume(7, "正文", 1),), (), (remote,))

                page.goto.side_effect = goto
                page.wait_for_url.side_effect = finish_login
                with (
                    redirect_stdout(StringIO()) as console,
                    mock.patch("builtins.input", side_effect=input_result),
                    mock.patch.object(Config, "load", return_value=config),
                    mock.patch("ciyuanji_sync.exclusive", return_value=nullcontext()),
                    mock.patch("ciyuanji_sync.start_writer", return_value=nullcontext(portal)) as start,
                    mock.patch("ciyuanji_sync.read_manuscript", return_value={2: chapter}),
                    mock.patch("ciyuanji_sync.load_state", return_value={"chapters": {}, "pending": {}}),
                    mock.patch.object(portal, "catalog", side_effect=read_catalog),
                    mock.patch.object(portal, "inspect", return_value=Content(chapter.name, chapter.body, 7, False)) as inspect,
                ):
                    self.assertEqual(0, main([]))

                expected = ["选择操作", "打开后台", "登录完成", "选择章节"]
                self.assertNotIn("4 登录", console.getvalue())
                start.assert_called_once()
                if choice == "1":
                    self.assertEqual(expected + ["读取目录"], steps)
                    inspect.assert_called_once_with(remote)
                else:
                    self.assertEqual(expected + ["取消发布"], steps)
                    inspect.assert_not_called()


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
        self.writer.prepare.assert_called_once_with(self.chapter, None, self.volume, publish=False)
        self.writer.inspect.assert_called_once_with(self.draft)

    def test_wrong_draft_receipt_preserves_pending_result(self):
        self.writer.inspect.return_value = Content(self.chapter.name, "另一版正文", 7, False)
        with self.assertRaisesRegex(SyncError, "回读"):
            self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual({}, state["chapters"])
        self.assertEqual(19, state["pending"]["1"]["remote_id"])

    def test_sync_records_masked_draft_without_repeating_the_same_write(self):
        self.writer.inspect.return_value = Content(self.chapter.name, "第一段。\n第二*。", 7, False)
        self.run.process(self.chapter, "sync")
        self.writer.catalog.return_value = Catalog((self.volume,), (self.draft,), ())
        self.run.refresh()
        self.run.process(self.chapter, "sync")
        self.assertEqual("masked", self.run.state["chapters"]["1"]["status"])
        self.assertEqual({}, self.run.state["pending"])
        self.writer.write.assert_called_once()

    def test_expired_login_rebinds_and_resumes_original_action(self):
        self.writer.write.side_effect = [
            LoginRequired(rejected_request=True), {"draft": {"draftId": 19}},
        ]
        self.run.request(lambda: self.run.process(self.chapter, "sync"))
        self.writer.bind.assert_called_once_with(self.config)
        self.assertEqual(2, self.writer.write.call_count)
        self.assertEqual("draft", load_state(self.config.state_file, 1)["chapters"]["1"]["status"])

    def test_sync_submits_dirty_published_revision_once_even_if_directory_keeps_old_title(self):
        old = Remote(self.public.id, "第1章 旧标题", "published", self.volume.id, "2")
        self.run.published = {1: old}
        self.writer.inspect.return_value = Content(old.name, "旧版正文。", 7, False)
        reviewing = Remote(old.id, old.name, old.kind, old.volume_id, "1")
        self.writer.catalog.return_value = Catalog((self.volume,), (), (reviewing,))
        self.writer.write.return_value = {}

        self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual({}, state["pending"])
        self.assertEqual(
            {"hash": self.chapter.digest, "status": "submitted", "remote_id": old.id}, state["chapters"]["1"],
        )
        self.assertIn("已提交审核", self.run.cached_sync_message(self.chapter))
        self.run.process(self.chapter, "sync")
        self.writer.prepare.assert_called_once_with(self.chapter, old, self.volume, publish=True)
        self.writer.write.assert_called_once()
        self.writer.draft_list.assert_not_called()

    def test_sync_leaves_identical_published_version_alone(self):
        self.run.published = {1: self.public}
        self.run.process(self.chapter, "sync")
        self.assertEqual("published", self.run.state["chapters"]["1"]["status"])
        self.writer.prepare.assert_not_called()
        self.writer.write.assert_not_called()

    def test_sync_rechecks_submitted_revision_when_catalog_returns_a_published_chapter(self):
        self.run.published = {1: self.public}
        self.run.record(self.chapter, "submitted", self.public)
        self.run.process(self.chapter, "sync")
        self.writer.inspect.assert_called_once_with(self.public)
        self.assertEqual("published", self.run.state["chapters"]["1"]["status"])
        self.writer.write.assert_not_called()

    def test_sync_confirms_a_published_revision_with_platform_masking(self):
        self.run.published = {1: self.public}
        self.run.record(self.chapter, "submitted", self.public)
        self.writer.inspect.return_value = Content(self.chapter.name, "第一段。\n第二*。", 7, False)
        self.run.process(self.chapter, "sync")
        self.assertEqual("masked", self.run.state["chapters"]["1"]["status"])
        self.writer.write.assert_not_called()

    def test_sync_saves_an_editable_state_four_revision_without_marking_it_published(self):
        editable = Remote(self.public.id, self.public.name, "published", 7, "4")
        self.run.published = {1: editable}
        self.writer.catalog.return_value = Catalog((self.volume,), (), (editable,))
        self.writer.inspect.return_value = Content(self.chapter.name, "需要同步的旧稿。", 7, False)
        self.run.process(self.chapter, "sync")
        self.writer.prepare.assert_called_once_with(self.chapter, editable, self.volume, publish=True)
        self.writer.write.assert_called_once()
        self.assertEqual("submitted", self.run.state["chapters"]["1"]["status"])

    def test_sync_keeps_dirty_chapters_pending_while_under_review_or_shielded(self):
        self.writer.inspect.return_value = Content(self.chapter.name, "旧版正文。", 7, False)
        for review, shielded in (("1", False), ("3", False), ("2", True)):
            with self.subTest(review=review, shielded=shielded):
                self.run.published = {1: Remote(self.public.id, self.public.name, "published", 7, review, shielded)}
                self.run.process(self.chapter, "sync")
        self.assertNotIn("1", self.run.state["chapters"])
        self.writer.prepare.assert_not_called()

    def test_sync_recovers_uncertain_revision_in_published_catalog_by_id(self):
        self.run.published = {1: self.public}
        self.writer.inspect.return_value = Content(self.chapter.name, "旧版正文。", 7, False)
        self.writer.write.side_effect = SyncError("回执超时")
        with self.assertRaisesRegex(SyncError, "回执超时"):
            self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual(
            {"hash": self.chapter.digest, "mode": "publish", "remote_id": self.public.id}, state["pending"]["1"],
        )

        self.writer.inspect.return_value = Content(self.chapter.name, self.chapter.body, 7, False)
        self.run.process(self.chapter, "sync")
        self.writer.write.assert_called_once()
        self.assertEqual("published", self.run.state["chapters"]["1"]["status"])
        self.assertEqual({}, self.run.state["pending"])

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

    def test_sync_continues_with_other_chapters_after_an_unconfirmed_write(self):
        second = Chapter(2, "续篇", "本地正文。")
        draft = Remote(20, second.name, "draft", self.volume.id)
        self.writer.book_id = 1
        self.writer.catalog.return_value = Catalog((self.volume,), (draft,), ())
        self.writer.inspect.return_value = Content(second.name, second.body, self.volume.id, False)
        self.run.record_pending(self.chapter, {"hash": self.chapter.digest, "mode": "sync", "remote_id": None})
        with (
            mock.patch.object(Config, "load", return_value=self.config),
            mock.patch("ciyuanji_sync.read_manuscript", return_value={1: self.chapter, 2: second}),
            mock.patch("ciyuanji_sync.start_writer", return_value=nullcontext(self.writer)),
            mock.patch("sys.stderr", new_callable=StringIO) as errors,
        ):
            self.assertEqual(1, main(["sync", "--chapters", "1-2", "--jobs", "1"]))
        self.assertIn("第1章上次写入结果待确认", errors.getvalue())
        state = load_state(self.config.state_file, 1)
        self.assertIn("1", state["pending"])
        self.assertEqual("draft", state["chapters"]["2"]["status"])
        self.writer.write.assert_not_called()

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
