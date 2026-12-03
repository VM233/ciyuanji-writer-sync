from __future__ import annotations

import contextlib
import html
import inspect
import json
import math
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from manuscript import Chapter, Config, SyncError, body_text, exclusive

ORIGIN = "https://author.ciyuanji.com"
API = "/api/author/cms/"
TIMEOUT = 12_000
VOLUMES = "volume/getAppVolumeListByBookId"
DRAFTS = "chapter/getChapterDraftListByBookId"
PUBLISHED = "chapter/getAppChapterListByVolumeId"
DRAFT_DETAIL = "chapter/getChapterDraftById"
CHAPTER_DETAIL = "chapter/getAuthorChapterContentById"
SAVE = "chapter/saveOrPublishChapter"
UPDATE = "chapter/updateAuthorChapter"


class LoginRequired(SyncError):
    def __init__(self, *, rejected_request: bool = False):
        super().__init__("次元姬登录已过期。")
        self.rejected_request = rejected_request


class Rejected(SyncError):
    """The platform returned an explicit refusal."""


class RateLimited(Rejected):
    def __init__(self, retry_after: str | None):
        super().__init__("次元姬请求过于频繁，请稍后再试。")
        self.seconds = 60
        if retry_after and re.fullmatch(r"[0-9]+", retry_after.strip()):
            self.seconds = max(1, int(retry_after))
        elif retry_after:
            try:
                retry_at = parsedate_to_datetime(retry_after)
                self.seconds = max(1, math.ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass


class ReadInterrupted(SyncError):
    pass


class AttachmentEditConflict(SyncError):
    pass


def number(value, label: str) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    raise SyncError(f"后台返回的{label}无效。")


def session_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme, parsed.netloc) == ("https", "author.ciyuanji.com")


def label_pattern(label: str):
    return re.compile(r"^\s*" + r"\s*".join(map(re.escape, label)) + r"\s*$")


@dataclass(frozen=True)
class Volume:
    id: int
    title: str
    count: int


@dataclass(frozen=True)
class Remote:
    id: int
    name: str
    kind: str
    volume_id: int | None
    review: str = ""
    shielded: bool = False


@dataclass(frozen=True)
class Catalog:
    volumes: tuple[Volume, ...]
    drafts: tuple[Remote, ...]
    published: tuple[Remote, ...]


@dataclass(frozen=True)
class Content:
    name: str
    text: str
    volume_id: int
    has_media: bool


@dataclass(frozen=True)
class Prepared:
    action: object
    endpoint: str
    path: str
    chapter_name: str
    remote_id: int | None


@contextlib.contextmanager
def start_writer(config: Config, *, parallel: bool = False):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SyncError("请先安装 requirements-ciyuanji-sync.txt 中的 Playwright。") from exc
    config.profile_dir.mkdir(parents=True, exist_ok=True)
    with exclusive(config.profile_dir / "ciyuanji.lock"), sync_playwright() as playwright:
        previous_endpoint = profile_endpoint(config.profile_dir) if parallel else None
        launch = {}
        if parallel:
            launch["args"] = ["--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1"]
        context = playwright.chromium.launch_persistent_context(
            str(config.profile_dir), channel=config.channel, headless=False, viewport={"width": 1440, "height": 960},
            **launch,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            endpoint = profile_endpoint(config.profile_dir) if parallel else None
            yield Writer(page, config.login_timeout, endpoint if endpoint != previous_endpoint else None)
        finally:
            context.close()


def profile_endpoint(profile: Path) -> str | None:
    try:
        port, path = (profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()[:2]
    except (OSError, ValueError):
        return None
    if (re.fullmatch(r"[1-9][0-9]{0,4}", port) and int(port) <= 65535
            and re.fullmatch(r"/devtools/browser/[0-9a-fA-F-]+", path)):
        return f"ws://127.0.0.1:{port}{path}"
    return None


@contextlib.contextmanager
def start_worker(endpoint: str, book_id: int, login_timeout: int):
    from playwright.sync_api import sync_playwright

    # A Playwright connection belongs to one thread. The default context keeps the shared author login.
    with sync_playwright() as playwright:
        connect = playwright.chromium.connect_over_cdp
        options = {"timeout": TIMEOUT}
        if "no_defaults" in inspect.signature(connect).parameters:
            options["no_defaults"] = True
        browser = connect(endpoint, **options)
        try:
            if not browser.contexts:
                raise SyncError("工作标签页没有可用的浏览器会话。")
            page = browser.contexts[0].new_page()
            try:
                worker = Writer(page, login_timeout)
                worker.book_id = book_id
                yield worker
            finally:
                with contextlib.suppress(Exception):
                    page.close()
        finally:
            with contextlib.suppress(Exception):
                browser.close()


class Writer:
    def __init__(self, page, login_timeout: int, endpoint: str | None = None):
        self.page = page
        self.login_timeout = login_timeout
        self.endpoint = endpoint
        # Cached author pages can load the chapter but leave its edit controls inactive.
        network = page.context.new_cdp_session(page)
        network.send("Network.enable")
        network.send("Network.setCacheDisabled", {"cacheDisabled": True})
        self.book_id: int | None = None
        self.sequence = 0
        self.view_start = 0
        self.responses: deque = deque(maxlen=120)
        self.request_order = WeakKeyDictionary()
        self.volumes: tuple[Volume, ...] = ()
        self.section: str | None = None
        self.volume_chapters: dict[int, tuple[Remote, ...]] = {}
        page.on("request", self._remember_request)
        page.on("response", self._remember)

    def _remember_request(self, request) -> None:
        url = urlsplit(request.url)
        if session_url(request.url) and url.path.startswith((API + "chapter/", API + "volume/")):
            self.sequence += 1
            self.request_order[request] = self.sequence

    def _remember(self, response) -> None:
        sequence = self.request_order.pop(response.request, None)
        if sequence is not None and session_url(response.url):
            path = urlsplit(response.url).path
            self.responses.append((sequence, path[len(API):], response))

    def _assert_author(self) -> None:
        if not session_url(self.page.url):
            raise SyncError("浏览器离开了次元姬作者后台。")
        if self.needs_login():
            raise LoginRequired()

    def needs_login(self) -> bool:
        return session_url(self.page.url) and urlsplit(self.page.url).path.rstrip("/") == "/login"

    def login(self) -> list[dict]:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        self.section = None
        self.volume_chapters.clear()
        for _ in range(2):
            self.page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=TIMEOUT)
            if urlsplit(self.page.url).path.rstrip("/") == "/login":
                print("请在次元姬窗口登录，登录后当前任务会继续。", flush=True)
                try:
                    self.page.wait_for_url(re.compile(r"^https://author\.ciyuanji\.com/(?:\?.*)?$"),
                                           wait_until="domcontentloaded", timeout=self.login_timeout * 1000)
                except PlaywrightTimeout as exc:
                    raise SyncError("等待次元姬登录超时。重新打开工具可继续。") from exc
            self._assert_author()
            if urlsplit(self.page.url).path == "/":
                initial = self.page.locator("#__NEXT_DATA__").text_content(timeout=TIMEOUT)
                catalog = json.loads(initial or "{}").get("props", {}).get("pageProps", {}).get("bookList")
                if isinstance(catalog, list) and all(isinstance(row, dict) for row in catalog):
                    return catalog
        raise SyncError("登录后未读取到作者的作品列表。")

    def bind(self, config: Config) -> dict:
        books = self.login()
        if config.book_id is not None:
            matches = [b for b in books if str(b.get("bookId")) == str(config.book_id)]
        elif config.book_name:
            matches = [b for b in books if b.get("bookName") == config.book_name]
        else:
            raise SyncError("请在逐书配置填写次元姬书号或完整书名。")
        if len(matches) != 1 or (config.book_name and matches[0].get("bookName") != config.book_name):
            raise SyncError("当前账号的作品与配置中的书号和书名不一致。")
        self.book_id = number(matches[0].get("bookId"), "书号")
        return matches[0]

    def _open(self, section: str) -> int:
        if self.book_id is None:
            raise SyncError("请先绑定作者账号中的作品。")
        path = f"/writing/{section}/{self.book_id}"
        cursor = self.sequence
        self.view_start = cursor
        self.section = None
        self.volume_chapters.clear()
        self.page.goto(ORIGIN + path, wait_until="domcontentloaded", timeout=TIMEOUT)
        self._assert_author()
        if urlsplit(self.page.url).path != path:
            raise SyncError("作者后台打开的书号或页面与配置不一致。")
        self.section = section
        return cursor

    def _data(self, response, *, writing: bool = False) -> dict:
        from playwright.sync_api import Error as PlaywrightError

        if response.status == 429:
            raise RateLimited(response.headers.get("retry-after"))
        if response.status == 401:
            raise LoginRequired(rejected_request=writing)
        if not response.ok:
            raise SyncError(f"次元姬请求失败，HTTP {response.status}。")
        try:
            reply = response.json()
        except PlaywrightError as exc:
            if not writing and "No resource with given identifier found" in str(exc):
                endpoint = urlsplit(response.url).path.rsplit("/", 1)[-1]
                raise ReadInterrupted(f"次元姬页面重载时丢失了 {endpoint} 的回执。") from exc
            raise
        except ValueError as exc:
            self._assert_author()
            raise SyncError("次元姬返回了无法确认的响应。") from exc
        if not isinstance(reply, dict):
            raise SyncError("次元姬返回了无法确认的响应。")
        message = str(reply.get("msg") or "").split("\n", 1)[0][:160]
        if str(reply.get("code")) != "200" or reply.get("ok") is False:
            if re.search(r"(?:请求|操作)(?:过于|太)?频繁", message):
                raise RateLimited(response.headers.get("retry-after"))
            if re.search(r"未登录|请先登录|请重新登录|登录.{0,8}(失效|过期)", message):
                raise LoginRequired(rejected_request=writing)
            self._assert_author()
            kind = Rejected if writing else SyncError
            raise kind(f"次元姬返回 {reply.get('code')}，{message or '请求失败'}。")
        payload = reply.get("data")
        if payload is None or (writing and not isinstance(payload, dict)):
            return {}
        if not isinstance(payload, dict):
            raise SyncError("次元姬的响应资料格式发生变化。")
        return payload

    def _wait_data(self, endpoint: str, after: int, *, method: str = "GET",
                   match=None) -> dict:
        deadline = time.monotonic() + TIMEOUT / 1000
        seen = set()
        while time.monotonic() < deadline:
            for sequence, name, response in tuple(self.responses):
                if sequence <= after or sequence in seen or name != endpoint or response.request.method != method:
                    continue
                seen.add(sequence)
                data = self._data(response, writing=method == "POST")
                if match is None or match(data):
                    return data
            self._assert_author()
            self.page.wait_for_timeout(100)
        error = ReadInterrupted if method == "GET" else SyncError
        raise error(f"等待次元姬「{endpoint.rsplit('/', 1)[-1]}」回执超时。")

    @staticmethod
    def _rows(data: dict, field: str) -> list[dict]:
        rows = data.get(field)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SyncError(f"后台没有返回完整的 {field} 列表。")
        return rows

    def _volume_list(self, after: int) -> tuple[Volume, ...]:
        volumes = []
        for row in self._rows(self._wait_data(VOLUMES, after), "appVolumeList"):
            if number(row.get("bookId"), "分卷所属书号") != self.book_id:
                raise SyncError("分卷所属书号与当前作品不一致。")
            title, count = row.get("title"), row.get("chapterCount")
            if not isinstance(title, str) or not title or type(count) is not int or count < 0:
                raise SyncError("分卷缺少名称或章节数。")
            volumes.append(Volume(number(row.get("volumeId"), "分卷 ID"), title, count))
        if not volumes or len({volume.id for volume in volumes}) != len(volumes):
            raise SyncError("本书分卷为空或分卷 ID 重复。请先在作者后台核对。")
        return tuple(volumes)

    def draft_list(self) -> tuple[Remote, ...]:
        after = self._open("draft")
        self.volumes = self._volume_list(after)
        drafts = []
        for row in self._rows(self._wait_data(DRAFTS, after), "draftListaft"):
            if row.get("bookId") is not None and str(row["bookId"]) != str(self.book_id):
                raise SyncError("草稿列表含其他作品的数据。")
            name = row.get("chapterName")
            if not isinstance(name, str):
                raise SyncError("草稿缺少可识别的章名。")
            volume_id = row.get("volumeId")
            drafts.append(Remote(number(row.get("draftId"), "草稿 ID"), name,
                                 "draft", number(volume_id, "分卷 ID") if volume_id else None))
        return tuple(drafts)

    def _chapter_rows(self, volume: Volume, after: int) -> tuple[Remote, ...]:
        rows = self._rows(self._wait_data(PUBLISHED, after), "chapterList")
        if len(rows) < volume.count:
            raise SyncError(f"分卷《{volume.title}》的已发目录仍不完整，请稍后重试。")
        chapters = []
        for row in rows:
            name = row.get("chapterName")
            if not isinstance(name, str) or not name:
                raise SyncError("已发章节缺少可识别的章名。")
            chapters.append(Remote(number(row.get("chapterId"), "章节 ID"), name, "published",
                                   volume.id, str(row.get("reviewState") or ""), str(row.get("isShield")) == "1"))
        return tuple(chapters)

    def _open_published(self) -> None:
        if self.section == "published":
            return
        after = self._open("published")
        self.volumes = self._volume_list(after)
        first = next((v for v in self.volumes if v.count), None)
        if first:
            self.volume_chapters[first.id] = self._chapter_rows(first, after)

    def _published_volume(self, volume: Volume) -> tuple[Remote, ...]:
        from playwright.sync_api import expect

        self._open_published()
        label = self.page.locator("[class*='published_list_label__']").filter(
            has_text=re.compile(r"^" + re.escape(volume.title) + r"$")
        )
        expect(label).to_have_count(1, timeout=TIMEOUT)
        node = label.locator("xpath=ancestor::*[contains(concat(' ',normalize-space(@class),' '),' ant-tree-treenode ')][1]")
        switcher = node.locator(".ant-tree-switcher")
        if volume.id not in self.volume_chapters:
            after = self.sequence
            if "ant-tree-switcher_open" in (switcher.get_attribute("class") or ""):
                switcher.click(timeout=TIMEOUT)
            switcher.click(timeout=TIMEOUT)
            self.volume_chapters[volume.id] = self._chapter_rows(volume, after)
        elif "ant-tree-switcher_close" in (switcher.get_attribute("class") or ""):
            switcher.click(timeout=TIMEOUT)
        return self.volume_chapters[volume.id]

    def catalog(self) -> Catalog:
        drafts = self.draft_list()
        self._open_published()
        published = []
        for volume in self.volumes:
            if volume.count or volume.id in self.volume_chapters:
                published.extend(self._published_volume(volume))
        return Catalog(self.volumes, drafts, tuple(published))

    def _volume(self, volume_id: int | None) -> Volume:
        volume = next((v for v in self.volumes if v.id == volume_id), None)
        if volume is None:
            raise SyncError("章节所属分卷未在本书的分卷目录中找到。")
        return volume

    def _ready_editor(self, editor: str) -> None:
        self.page.wait_for_function(
            "id => window.tinymce?.get(id)?.initialized", arg=editor, timeout=TIMEOUT
        )

    def inspect(self, remote: Remote) -> Content:
        from playwright.sync_api import expect

        if remote.kind == "draft":
            if self.section != "draft":
                self.draft_list()
            list_class, id_key, endpoint, data_key = "draft_item__", "draftId", DRAFT_DETAIL, "chapterDraft"
            editor = "draft_editor"
        else:
            self._open_published()
            self._published_volume(self._volume(remote.volume_id))
            list_class, id_key, endpoint, data_key = "published_tree_item__", "chapterId", CHAPTER_DETAIL, "chapter"
            editor = "published_editor"
        identity = self.page.locator(f"#{id_key}")
        identity.wait_for(state="attached", timeout=TIMEOUT)
        after = self.view_start
        if identity.input_value(timeout=TIMEOUT) != str(remote.id):
            row = self.page.locator(f"[class*='{list_class}']").get_by_text(remote.name, exact=True)
            expect(row).to_have_count(1, timeout=TIMEOUT)
            # The draft page can start the selected draft's detail request before the first click.
            if remote.kind != "draft":
                after = self.sequence
            row.click(timeout=TIMEOUT)
        def matches(payload):
            detail = payload.get(data_key) or {}
            return str(detail.get(id_key)) == str(remote.id)

        data = self._wait_data(endpoint, after, match=matches)[data_key]
        expect(identity).to_have_value(str(remote.id), timeout=TIMEOUT)
        expect(self.page.locator("#chapterName")).to_have_value(remote.name, timeout=TIMEOUT)
        if data.get("chapterName") != remote.name or not isinstance(data.get("content"), str):
            raise SyncError("打开的编辑器与目录中的标题或正文格式不一致。")
        if data.get("bookId") is not None and str(data["bookId"]) != str(self.book_id):
            raise SyncError("当前编辑器属于其他作品。")
        volume_id = number(data.get("volumeId"), "分卷 ID")
        if remote.volume_id and remote.volume_id != volume_id:
            raise SyncError("章节所在分卷与目录不一致。")
        has_media = bool(data.get("imgList") or data.get("wordList") or re.search(
            r"<(?:img|video|audio|figure|iframe)\b", data["content"], re.I
        ))
        # The detail API returns encoded text. TinyMCE displays the decoded author version.
        self._ready_editor(editor)
        visible = self.page.evaluate(
            """id => {
                const editor = window.tinymce.get(id);
                return {
                    text: editor.getContent({format: 'text'}),
                    media: !!editor.getBody().querySelector('img, video, audio, iframe, figure')
                };
            }""", editor
        )
        expect(identity).to_have_value(str(remote.id), timeout=TIMEOUT)
        return Content(remote.name, visible["text"], volume_id, has_media or visible["media"])

    def _button(self, label: str):
        return self.page.get_by_role("button", name=label_pattern(label))

    def _replace_plain_paragraphs(self, editor: str, previous: list[str], revised: list[str], *, apply: bool) -> None:
        if len(previous) != len(revised):
            raise AttachmentEditConflict("后台章节有附件且段落数量变化，请在原编辑器中核对附件位置。")

        matched = self.page.evaluate(
            """([id, previous, revised, apply]) => {
                const body = window.tinymce.get(id).getBody();
                const paragraphs = Array.from(body.children);
                if (!body.querySelector('img, video, audio, iframe, figure, a')
                    || paragraphs.length !== previous.length
                    || paragraphs.some((paragraph, i) =>
                        paragraph.tagName !== 'P' || paragraph.innerText.trim() !== previous[i])) {
                    return false;
                }
                const edits = paragraphs.flatMap((paragraph, i) => previous[i] === revised[i]
                    ? [] : [[paragraph, revised[i]]]);
                if (edits.some(([paragraph]) => Array.from(paragraph.childNodes)
                    .some(node => node.nodeType !== Node.TEXT_NODE))) {
                    return false;
                }
                if (apply) {
                    for (const [paragraph, text] of edits) {
                        paragraph.replaceChildren(text);
                    }
                }
                return true;
            }""", [editor, previous, revised, apply]
        )
        if not matched:
            raise AttachmentEditConflict("正文改动无法和后台的纯文字段落逐一对照，请在原编辑器中核对附件位置。")

    def prepare(self, chapter: Chapter, remote: Remote | None, volume: Volume,
                *, publish: bool) -> Prepared:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout, expect

        field = self.page.locator("#chapterName")
        editor = "published_editor" if remote and remote.kind == "published" else "draft_editor"
        replace_body = True
        attachment_edit = None
        if remote:
            previous = self.inspect(remote)
            previous_body = body_text(previous.text)
            replace_body = previous_body != chapter.body
            if previous.has_media and replace_body:
                attachment_edit = (previous_body.split("\n"), chapter.body.split("\n"))
                self._replace_plain_paragraphs(editor, *attachment_edit, apply=False)
            if editor == "published_editor":
                try:
                    self._button("修改").click(timeout=TIMEOUT)
                    self._button("保存").wait_for(state="visible", timeout=TIMEOUT)
                except PlaywrightTimeout as exc:
                    self._assert_author()
                    raise ReadInterrupted(f"第{chapter.number}章编辑器未进入修改状态。") from exc
        else:
            if self.section != "draft":
                drafts = self.draft_list()
                if drafts:
                    self.inspect(drafts[0])
            self._ready_editor(editor)
            self._button("新建章节").click(timeout=TIMEOUT)
            expect(self.page.locator("#draftId")).to_have_value(re.compile(r"^0?$"), timeout=TIMEOUT)
            expect(field).to_have_value("", timeout=TIMEOUT)
        self._assert_author()
        if self._volume(volume.id).title != volume.title:
            raise SyncError("当前分卷名称与同步计划不一致。")
        if editor == "draft_editor":
            picker = self.page.locator(".ant-select").filter(has=self.page.locator("#volumeId"))
            selected = picker.locator(".ant-select-selection-item")
            if not selected.count() or selected.inner_text(timeout=TIMEOUT) != volume.title:
                picker.click(timeout=TIMEOUT)
                option = self.page.locator(".ant-select-dropdown:visible .ant-select-item-option").filter(
                    has_text=re.compile(r"^" + re.escape(volume.title) + r"$")
                )
                option.click(timeout=TIMEOUT)
            expect(selected).to_have_text(volume.title, timeout=TIMEOUT)
        self._ready_editor(editor)
        if attachment_edit:
            self._replace_plain_paragraphs(editor, *attachment_edit, apply=True)
        if field.input_value(timeout=TIMEOUT) != chapter.name:
            field.fill(chapter.name, timeout=TIMEOUT)
        html_body = None
        if replace_body and not attachment_edit:
            html_body = "".join(f"<p>{html.escape(line)}</p>" for line in chapter.body.split("\n"))
        readback = self.page.evaluate(
            """([id, content, changed]) => {
                const editor = window.tinymce.get(id);
                if (content !== null) {
                    editor.setContent(content);
                }
                if (changed) {
                    if (typeof editor.dispatch === 'function') editor.dispatch('input');
                    else editor.fire('input');
                }
                return editor.getContent({format: 'text'});
            }""", [editor, html_body, replace_body]
        )
        if body_text(readback) != chapter.body:
            raise SyncError(f"第{chapter.number}章的编辑器正文回读不一致。")
        expect(field).to_have_value(chapter.name, timeout=TIMEOUT)
        path = urlsplit(self.page.url).path
        remote_id = remote.id if remote else None
        if editor == "published_editor":
            return Prepared(self._button("保存"), UPDATE, path, chapter.name, remote_id)
        if not publish:
            return Prepared(self._button("保存"), SAVE, path, chapter.name, remote_id)

        self._button("发布").click(timeout=TIMEOUT)
        dialog = self.page.get_by_role("dialog").filter(has_text="确认章节信息")
        dialog.wait_for(state="visible", timeout=TIMEOUT)
        if dialog.get_by_text(chapter.name, exact=True).count() != 1:
            raise SyncError("发布确认框里的标题和本地章节不一致。")
        if dialog.get_by_text(volume.title, exact=True).count() != 1:
            raise SyncError("发布确认框里的分卷和计划不一致。")
        dialog.get_by_role("radio", name="立即", exact=True).check(timeout=TIMEOUT)
        return Prepared(dialog.get_by_role("button", name=label_pattern("确定")), SAVE, path, chapter.name, remote_id)

    def write(self, prepared: Prepared) -> dict:
        self._assert_author()
        identity_field = "#chapterId" if prepared.endpoint == UPDATE else "#draftId"
        identity = self.page.locator(identity_field).input_value(timeout=TIMEOUT)
        same_id = identity in {"", "0"} if prepared.remote_id is None else identity == str(prepared.remote_id)
        if (urlsplit(self.page.url).path != prepared.path
                or not same_id
                or self.page.locator("#chapterName").input_value(timeout=TIMEOUT) != prepared.chapter_name):
            raise Rejected("编辑器目标发生变化，请重新确认本章。")
        after = self.sequence
        prepared.action.click(timeout=TIMEOUT)
        try:
            return self._wait_data(prepared.endpoint, after, method="POST")
        finally:
            self.section = None
