# 次元姬章节同步与发布

使用 [次元姬作者后台](https://author.ciyuanji.com/) 同步 TXT 章节。工具通过已登录的浏览器操作工作台，可同步草稿、提交已发修订和发布新章。

## 准备

需要 Python 3.10+ 和 Playwright。Windows 默认使用 Edge。macOS 或 Linux 可安装 Playwright Chromium，或在配置里指定已安装的浏览器 channel。

```powershell
python -m pip install -r requirements-ciyuanji-sync.txt
Copy-Item -LiteralPath ciyuanji_sync_config.example.json -Destination ciyuanji_sync_config.json
```

在逐书配置中填入作品的数字 `book_id` 和完整 `book_name`。也可以把书号设为 `null`，程序按准确书名匹配账号中的作品。`manuscript` 可指向整稿 TXT，或每章一个 TXT 的目录。章首如「第12章 春日」或「第十二章 春日」。

`volume` 是新稿的目标分卷。已有章节沿用后台所在分卷。未指定时会选择唯一的分卷，或名称唯一的「正文」。也可用 `--volume` 为某批新稿指定分卷。所有配置路径相对 JSON 文件。

## 使用

```powershell
python -B -X utf8 ciyuanji_sync.py
python -B -X utf8 ciyuanji_sync.py plan --chapters 3,8,12-20
python -B -X utf8 ciyuanji_sync.py check --chapters 3,8,12-20 --jobs 3
python -B -X utf8 ciyuanji_sync.py sync --chapters 12-20 --jobs 3
python -B -X utf8 ciyuanji_sync.py publish --chapters 12-20 --confirm-publish
```

- 菜单中选择核对、同步或发布后，工具先检查作者后台的登录状态。需要登录时，在专用窗口完成登录，回到命令窗口即可继续选择章节。直接执行在线命令时，登录后会继续处理命令指定的章节。登录等待默认 300 秒，可在逐书配置中调整。
- 需要查书号时，可用 `login` 命令列出当前账号的作品。
- `plan` 按本地指纹列出待核对章。`check` 默认核对作品、分卷和目录。指定章号后还会读取后台标题和正文。
- `sync` 把新章或有变动的草稿存到草稿箱，并回读核对。已发章节的标题或正文有变动时，会在原章节提交修订审核，并按平台回执逐章登记。在审或被屏蔽的章节会提示等待状态更新。
- `publish` 提交所选章节和修订审核。已发目录状态可回读时会展示结果，收到提交回执即记录，以便复查和续跑。发布命令须明确选择章号或 `--all`，并传入 `--confirm-publish`。
- 批量核对和已发章节同步默认使用最多 3 个工作标签页，所有标签页共用作者登录。草稿使用单页逐章保存和回读。短范围核对默认使用单页，通过 `--jobs 1` 到 `--jobs 4` 可指定当次并行数，也可以设置逐书配置的 `parallel_pages`。登录过期时，重新登录后继续未完成的章节。遇到平台限流时，本批等待后切回单页继续。`publish` 按章号依次提交。
- 同步记录按作品保存在 `.ciyuanji-sync/`，每章回读确认后登记。需要忽略本地同步指纹时使用 `--recheck`。上一笔写入回执无法确认时，下一次先从后台回读。仍无法确认的章节会单独提示，其他章节继续同步。可在后台核对后用 `--retry-unconfirmed` 重试指定章节。
- 回读时，工具会记录后台显示的星号遮蔽和行内空格差异。已发修订会待审核状态确认后登记回读结果。

正文按逐段纯文本处理。只改章名时沿用编辑器里的原文与附件。若原文带配图或书籍引用，工具会先逐段核对，只替换能一一对上的纯文字段落。涉及附件段落或增删段落时，会提示该章待同步，并继续处理本批其他章节。

本机可用 `ciyuanji_sync_config.local.json` 覆盖同目录逐书配置。将 `.ciyuanji-sync/` 和本机配置加入小说仓库的忽略规则。
