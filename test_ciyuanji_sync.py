import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ciyuanji_sync import SyncRun, content_digest, index_remote, make_parser
from manuscript import Chapter, Config, SyncError, heading, load_state, read_manuscript, select_chapters
from writer import Catalog, Content, LoginRequired, Remote, Volume, Writer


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
        self.assertIsNone(state["pending"])
        self.assertEqual({"hash": self.chapter.digest, "status": "draft", "remote_id": 19}, state["chapters"]["1"])
        self.writer.inspect.assert_called_once_with(self.draft)

    def test_wrong_draft_receipt_preserves_pending_result(self):
        self.writer.inspect.return_value = Content(self.chapter.name, "另一版正文", 7, False)
        with self.assertRaisesRegex(SyncError, "回读"):
            self.run.process(self.chapter, "sync")
        state = load_state(self.config.state_file, 1)
        self.assertEqual({}, state["chapters"])
        self.assertEqual(19, state["pending"]["remote_id"])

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
        self.assertIsNone(state["pending"])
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
        self.assertIsNone(load_state(self.config.state_file, 1)["pending"])

    def test_publish_command_requires_selected_chapters_and_confirmation(self):
        from ciyuanji_sync import execute

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "text.txt"
            path.write_text("第1章 开篇\n第一段。", encoding="utf-8")
            cfg = Config(path, self.config.state_file, self.config.profile_dir, 1, "示例", "正文", None, 8)
            args = make_parser().parse_args(["publish", "--chapters", "1"])
            with self.assertRaisesRegex(SyncError, "confirm-publish"):
                execute(args, cfg)


if __name__ == "__main__":
    unittest.main()
