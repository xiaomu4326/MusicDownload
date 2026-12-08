"""多语言文案（简体中文 / English / 日本語）。

设计成一个扁平字典 ``KEY -> {lang: text}``，网页界面和命令行共用同一份：

* 网页：``/api/i18n?lang=en`` 把整表发给前端，前端按 ``data-i18n`` 属性替换文本；
* 命令行：``--lang`` 或环境变量 ``QMCSTUDIO_LANG``，通过 :func:`t` 取文案。

文案里的 ``{name}`` 是占位符，:func:`t` 会按关键字替换。缺翻译时回退到中文，
再缺就原样返回键名（便于发现遗漏，而不是静默吞掉）。
"""

from __future__ import annotations

import os

#: 支持的语言，顺序即界面里的显示顺序
LANGUAGES: dict[str, str] = {
    "zh": "简体中文",
    "en": "English",
    "ja": "日本語",
}

DEFAULT_LANGUAGE = "zh"

#: 环境变量名（命令行/服务默认语言）
ENV_VAR = "QMCSTUDIO_LANG"

# 每条：键 -> (中文, English, 日本語)
_RAW: dict[str, tuple[str, str, str]] = {
    # ------------------------------------------------------------------ 通用
    "app.title": ("QMC Studio · 音乐解密与歌词",
                  "QMC Studio · Music decryption & lyrics",
                  "QMC Studio · 音楽の復号と歌詞"),
    "app.subtitle": ("解密 + 歌词", "decrypt + lyrics", "復号 + 歌詞"),
    "app.lang": ("界面语言", "Language", "表示言語"),
    "common.browse": ("浏览…", "Browse…", "参照…"),
    "common.copy": ("复制", "Copy", "コピー"),
    "common.ok": ("确定", "OK", "OK"),
    "common.close": ("关闭", "Close", "閉じる"),
    "common.waiting": ("（等待开始）", "(waiting to start)", "（開始待ち）"),
    "common.empty": ("（空）", "(empty)", "（空）"),
    "common.unknown": ("未知", "unknown", "不明"),
    # ------------------------------------------------------------------ 标签页
    "tab.convert": ("格式转换", "Convert", "形式変換"),
    "tab.lyrics": ("歌词", "Lyrics", "歌詞"),
    # ------------------------------------------------------------------ 顶部徽标
    "badge.keys": ("密钥库", "Key DB", "キーDB"),
    "badge.ffmpeg": ("ffmpeg", "ffmpeg", "ffmpeg"),
    "badge.frida": ("Frida", "Frida", "Frida"),
    "badge.notFound": ("未发现", "not found", "未検出"),
    "badge.verify": ("可校验", "verify ready", "検証可"),
    "badge.notInstalled": ("未安装", "not installed", "未インストール"),
    "badge.clientRunning": ("客户端运行中", "client running", "クライアント起動中"),
    "badge.clientClosed": ("客户端未开", "client not running", "クライアント停止中"),
    "badge.count": ("{n} 条", "{n} entries", "{n} 件"),
    # ------------------------------------------------------------------ 转换
    "convert.title": ("要处理的音乐", "Music to process", "処理する音楽"),
    "convert.hint": ("QQ 音乐（mflac / mgg / qmc* / tkm / bkc*）· 网易云 ncm · 酷狗（kgm / kgma / vpr / kgg）",
                     "QQ Music (mflac / mgg / qmc* / tkm / bkc*) · NetEase ncm · Kugou (kgm / kgma / vpr / kgg)",
                     "QQ音楽（mflac / mgg / qmc* / tkm / bkc*）· NetEase ncm · 酷狗（kgm / kgma / vpr / kgg）"),
    "convert.sourceLabel": ("源目录或文件（多个用 ; 分隔）",
                            "Source folder or file (separate several with ;)",
                            "ソースのフォルダーまたはファイル（複数は ; 区切り）"),
    "convert.sourcePlaceholder": ("例如 C:\\Users\\你\\Music\\VipSongsDownload",
                                  "e.g. C:\\Users\\you\\Music\\VipSongsDownload",
                                  "例: C:\\Users\\you\\Music\\VipSongsDownload"),
    "convert.outLabel": ("输出目录（留空＝与原文件同目录）",
                         "Output folder (empty = next to the source file)",
                         "出力先フォルダー（空欄＝元ファイルと同じ場所）"),
    "convert.outPlaceholder": ("例如 D:\\Music\\解密输出",
                               "e.g. D:\\Music\\decrypted",
                               "例: D:\\Music\\decrypted"),
    "convert.recursive": ("递归子目录", "Include subfolders", "サブフォルダーも含める"),
    "convert.writeTags": ("写入元数据（歌手/专辑/封面）",
                          "Write metadata (artist / album / cover)",
                          "メタデータを書き込む（アーティスト／アルバム／ジャケット）"),
    "convert.verify": ("转换后校验可播放（需 ffmpeg）",
                       "Verify the output plays (needs ffmpeg)",
                       "変換後に再生できるか検証（ffmpeg が必要）"),
    "convert.tryAllKeys": ("用密钥库逐个试解", "Try every key in the database",
                           "キーDB の鍵を順に試す"),
    "convert.keepName": ("保留原文件名", "Keep the original file name", "元のファイル名を保つ"),
    "convert.deleteSource": ("成功后删除加密源文件", "Delete the encrypted source after success",
                             "成功後に暗号化ファイルを削除"),
    "convert.frida": ("无密钥时借 QQ 音乐客户端（Frida）",
                      "Borrow the QQ Music client when no key is found (Frida)",
                      "鍵が無いとき QQ音楽クライアントを使う（Frida）"),
    "convert.advanced": ("高级选项", "Advanced options", "詳細オプション"),
    "convert.template": ("重命名模板", "Rename template", "リネームのテンプレート"),
    "convert.conflict": ("重名处理", "On name conflict", "同名時の処理"),
    "convert.conflictSuffix": ("自动加序号（推荐）", "Auto-number (recommended)", "連番を付ける（推奨）"),
    "convert.conflictSkip": ("跳过已存在", "Skip existing", "既存をスキップ"),
    "convert.conflictOverwrite": ("直接覆盖", "Overwrite", "上書き"),
    "convert.transcode": ("转码（可选，需要 ffmpeg）", "Transcode (optional, needs ffmpeg)",
                          "トランスコード（任意・ffmpeg が必要）"),
    "convert.transcodeNone": ("不转码（保持原格式）", "No transcoding (keep the format)",
                              "変換しない（元の形式を保つ）"),
    "convert.transcodeMp3": ("转成 MP3", "Convert to MP3", "MP3 に変換"),
    "convert.transcodeFlac": ("转成 FLAC", "Convert to FLAC", "FLAC に変換"),
    "convert.transcodeM4a": ("转成 M4A", "Convert to M4A", "M4A に変換"),
    "convert.transcodeWav": ("转成 WAV", "Convert to WAV", "WAV に変換"),
    "convert.ekey": ("手动 EKey（一般不用填）", "Manual EKey (rarely needed)", "手動 EKey（通常不要）"),
    "convert.ekeyPlaceholder": ("文件里没内嵌密钥时才有用",
                                "Only useful when the file carries no key",
                                "ファイルに鍵が無いときだけ使う"),
    "convert.keydb": ("QQ 音乐密钥库 / EKey 列表（可选）",
                      "QQ Music key DB / EKey list (optional)",
                      "QQ音楽のキーDB / EKey リスト（任意）"),
    "convert.keydbPlaceholder": ("player_process_db 或 ekey.txt", "player_process_db or ekey.txt",
                                 "player_process_db または ekey.txt"),
    "convert.kggKeys": ("酷狗 kgg 密钥库（只有 .kgg 需要；.kgm/.kgma/.vpr 免密钥）",
                        "Kugou kgg key DB (only .kgg needs it; .kgm/.kgma/.vpr are key-free)",
                        "酷狗 kgg キーDB（必要なのは .kgg のみ／.kgm・.kgma・.vpr は鍵不要）"),
    "convert.kggKeysPlaceholder": ("kgg.key（含 ShareFileItems 表的 SQLite）",
                                   "kgg.key (SQLite with a ShareFileItems table)",
                                   "kgg.key（ShareFileItems テーブル入りの SQLite）"),
    "convert.scan": ("① 扫描文件", "① Scan files", "① ファイルをスキャン"),
    "convert.start": ("② 开始转换", "② Start converting", "② 変換を開始"),
    "convert.cancel": ("取消", "Cancel", "キャンセル"),
    # ------------------------------------------------------------------ 文件列表
    "list.title": ("文件列表", "Files", "ファイル一覧"),
    "list.empty": ("先扫描一下，看看目录里有什么。",
                   "Scan first to see what is in the folder.",
                   "まずスキャンしてフォルダーの中身を確認してください。"),
    "list.thFile": ("文件", "File", "ファイル"),
    "list.thStatus": ("状态", "Status", "状態"),
    "list.thResult": ("结果", "Result", "結果"),
    "list.thOut": ("输出", "Output", "出力"),
    "list.reveal": ("定位", "Show", "表示"),
    "list.noConvertible": ("这个目录里没有可转换的文件。",
                           "Nothing convertible in this folder.",
                           "このフォルダーに変換できるファイルはありません。"),
    "list.scanned": ("（还没开始转换）", "(not started yet)", "（未開始）"),
    "list.scannedCount": ("识别到 {n} 个文件", "{n} files found", "{n} 件見つかりました"),
    "list.progress": ("{done}/{total} · 正在处理 {current} · {elapsed}s",
                      "{done}/{total} · processing {current} · {elapsed}s",
                      "{done}/{total} · 処理中 {current} · {elapsed}秒"),
    # ------------------------------------------------------------------ 状态词
    "status.pending": ("待处理", "pending", "待機"),
    "status.running": ("处理中", "running", "処理中"),
    "status.converted": ("完成", "done", "完了"),
    "status.skipped": ("跳过", "skipped", "スキップ"),
    "status.failed": ("失败", "failed", "失敗"),
    "status.cancelled": ("已取消", "cancelled", "中止"),
    # ------------------------------------------------------------------ 日志
    "log.title": ("日志", "Log", "ログ"),
    # ------------------------------------------------------------------ 歌词：搜索
    "lyrics.searchTitle": ("搜索歌词", "Search lyrics", "歌詞を検索"),
    "lyrics.keywordPlaceholder": ("歌名 / 歌手，例如 夜に駆ける YOASOBI",
                                  "Title / artist, e.g. Yoru ni Kakeru YOASOBI",
                                  "曲名／アーティスト　例: 夜に駆ける YOASOBI"),
    "lyrics.search": ("搜索", "Search", "検索"),
    "lyrics.sourceQQ": ("QQ 音乐", "QQ Music", "QQミュージック"),
    "lyrics.sourceNetease": ("网易云音乐", "NetEase Music", "NetEase ミュージック"),
    "lyrics.useAudio": ("用选中的音频文件搜索", "Search using the selected audio file",
                        "選択した音声ファイルで検索"),
    "lyrics.hitsEmpty": ("输入关键词，回车搜索。", "Type a keyword and press Enter.",
                         "キーワードを入力して Enter。"),
    "lyrics.searching": ("搜索中…", "Searching…", "検索中…"),
    "lyrics.none": ("没搜到。", "Nothing found.", "見つかりませんでした。"),
    # ------------------------------------------------------------------ 歌词：预览
    "lyrics.previewTitle": ("预览与保存", "Preview & save", "プレビューと保存"),
    "lyrics.textPlaceholder": ("选中搜索结果后，这里显示 LRC 内容；搜不到时可以直接在这里粘贴/编写",
                               "Pick a search result to show its LRC here; if nothing is found, paste or type lyrics directly",
                               "検索結果を選ぶとここに LRC が表示されます。見つからない場合は直接貼り付け／入力できます"),
    "lyrics.importPlaceholder": ("从本地 LRC / TXT 文件导入…",
                                 "Import from a local LRC / TXT file…",
                                 "ローカルの LRC / TXT から読み込む…"),
    "lyrics.import": ("导入", "Import", "読み込み"),
    "lyrics.intervalTitle": ("每行之间的间隔秒数", "Seconds between lines", "行間の秒数"),
    "lyrics.autoTimestamp": ("按此间隔打轴", "Space lines at this interval", "この間隔でタイムスタンプ"),
    "lyrics.minus05": ("−0.5s", "−0.5s", "−0.5秒"),
    "lyrics.plus05": ("+0.5s", "+0.5s", "+0.5秒"),
    "lyrics.mergeTrans": ("合并翻译（双语行）", "Merge translation (bilingual lines)",
                          "翻訳を統合（対訳行）"),
    "lyrics.embedTag": ("同时写进音频标签", "Also write into the audio tags", "音声タグにも書き込む"),
    "lyrics.overwriteLrc": ("覆盖已有 .lrc", "Overwrite an existing .lrc", "既存の .lrc を上書き"),
    "lyrics.targetLabel": ("保存到（留空＝与音频同名 .lrc）",
                           "Save to (empty = .lrc named after the audio)",
                           "保存先（空欄＝音声と同名の .lrc）"),
    "lyrics.targetPlaceholder": ("D:\\Music\\某首歌.lrc", "D:\\Music\\some-song.lrc", "D:\\Music\\some-song.lrc"),
    "lyrics.audioLabel": ("关联音频（可选）", "Linked audio (optional)", "紐づける音声（任意）"),
    "lyrics.audioPlaceholder": ("选择音频文件，会自动算 .lrc 路径",
                                "Pick an audio file and the .lrc path is filled in",
                                "音声ファイルを選ぶと .lrc のパスを自動計算します"),
    "lyrics.encoding": ("编码", "Encoding", "文字コード"),
    "lyrics.encUtf8": ("UTF-8（推荐）", "UTF-8 (recommended)", "UTF-8（推奨）"),
    "lyrics.encUtf8bom": ("UTF-8 带 BOM（老播放器）", "UTF-8 with BOM (old players)",
                          "UTF-8（BOM 付き・古いプレイヤー向け）"),
    "lyrics.encGbk": ("GBK（部分车载/老软件）", "GBK (some car units / old software)",
                      "GBK（一部のカーナビや古いソフト向け）"),
    "lyrics.save": ("保存歌词", "Save lyrics", "歌詞を保存"),
    "lyrics.audioInfo": ("看音频信息", "Audio info", "音声情報"),
    "lyrics.batchTitle": ("批量匹配", "Batch match", "一括マッチング"),
    "lyrics.batchHint": ("扫一个目录，逐首搜索并写入同名 .lrc",
                         "Scan a folder, search each track and write same-name .lrc files",
                         "フォルダーを走査し、1曲ずつ検索して同名 .lrc を書き出します"),
    "lyrics.batchDir": ("音频目录", "Audio folder", "音声フォルダー"),
    "lyrics.batchDirPlaceholder": ("例如 D:\\Music\\解密输出", "e.g. D:\\Music\\decrypted",
                                   "例: D:\\Music\\decrypted"),
    "lyrics.batchTranslate": ("合并翻译", "Merge translation", "翻訳を統合"),
    "lyrics.batchEmbed": ("写进音频标签", "Write into tags", "タグに書き込む"),
    "lyrics.batchStart": ("开始匹配", "Start matching", "マッチング開始"),
    "lyrics.batchIdle": ("还没有开始。", "Not started yet.", "まだ開始していません。"),
    "lyrics.info": ("共 {total} 行，其中 {timed} 行带时间戳",
                    "{total} lines, {timed} with timestamps",
                    "全 {total} 行、うち {timed} 行にタイムスタンプ"),
    "lyrics.infoLast": ("，最后一行 {stamp}", ", last line {stamp}", "、最終行 {stamp}"),
    # ------------------------------------------------------------------ 目录选择器
    "picker.titleDir": ("选择文件夹", "Choose a folder", "フォルダーを選択"),
    "picker.titleFile": ("选择文件", "Choose a file", "ファイルを選択"),
    "picker.confirm": ("选择这个文件夹", "Use this folder", "このフォルダーを選択"),
    "picker.up": ("↑ 上级", "↑ Up", "↑ 上へ"),
    "picker.empty": ("空目录", "Empty folder", "空のフォルダー"),
    "picker.pickFileFirst": ("请点一个文件；或者用「选择这个文件夹」把当前目录填进去",
                             "Click a file, or use \"Use this folder\" to fill in the current folder",
                             "ファイルをクリックするか、「このフォルダーを選択」で現在のフォルダーを入力してください"),
    # ------------------------------------------------------------------ 提示消息
    "toast.scanning": ("扫描中…", "Scanning…", "スキャン中…"),
    "toast.needDir": ("先填一个目录", "Enter a folder first", "先にフォルダーを入力してください"),
    "toast.scanFirst": ("先扫描", "Scan first", "先にスキャンしてください"),
    "toast.cancelled": ("已请求取消", "Cancellation requested", "中止をリクエストしました"),
    "toast.jobDone": ("任务结束：成功 {ok}，失败 {bad}", "Job finished: {ok} done, {bad} failed",
                      "完了：成功 {ok} 件、失敗 {bad} 件"),
    "toast.needKeyword": ("输入关键词", "Type a keyword", "キーワードを入力してください"),
    "toast.loading": ("加载中…", "Loading…", "読み込み中…"),
    "toast.noLyric": ("（这首歌没有歌词）", "(no lyrics for this song)", "（この曲に歌詞はありません）"),
    "toast.loaded": ("已载入：{title}", "Loaded: {title}", "読み込みました：{title}"),
    "toast.noContent": ("没有歌词内容", "No lyric content", "歌詞の内容がありません"),
    "toast.saved": ("已保存：{path}", "Saved: {path}", "保存しました：{path}"),
    "toast.savedEmbedded": ("已保存并写进音频标签：{path}",
                            "Saved and embedded into the audio tags: {path}",
                            "保存し、音声タグにも書き込みました：{path}"),
    "toast.embedFailed": ("歌词已保存，但写标签失败：{err}",
                          "Lyrics saved, but writing tags failed: {err}",
                          "歌詞は保存しましたが、タグ書き込みに失敗しました：{err}"),
    "toast.needLrcFile": ("先用「浏览…」选一个 LRC 或 TXT 文件",
                          "Pick an LRC or TXT file with \"Browse…\" first",
                          "先に「参照…」で LRC か TXT を選んでください"),
    "toast.imported": ("已导入 {n} 行{kind}", "Imported {n} lines{kind}", "{n} 行を読み込みました{kind}"),
    "toast.importedTimed": ("（带时间戳）", " (with timestamps)", "（タイムスタンプあり）"),
    "toast.importedPlain": ("（纯文本，建议先打轴）", " (plain text — add timestamps first)",
                            "（プレーンテキスト。先にタイムスタンプを付けてください）"),
    "toast.pasteFirst": ("先粘贴歌词文本", "Paste lyrics first", "先に歌詞を貼り付けてください"),
    "toast.wrapped": ("已按每行 {n}s 打轴，共 {lines} 行；播放后可用 ±0.5s 微调",
                      "Timestamps applied at {n}s per line for {lines} lines; fine-tune with ±0.5s while playing",
                      "{n} 秒間隔で {lines} 行にタイムスタンプを付けました。再生しながら ±0.5秒で調整できます"),
    "toast.shifted": ("时间轴平移 {by}s", "Timeline shifted by {by}s", "タイムラインを {by} 秒ずらしました"),
    "toast.needAudio": ("先选一个音频文件", "Pick an audio file first", "先に音声ファイルを選んでください"),
    "toast.needAutoDir": ("填一个目录", "Enter a folder", "フォルダーを入力してください"),
    "toast.needTarget": ("要指定保存路径，或者选一个音频文件",
                         "Specify a save path, or pick an audio file",
                         "保存先を指定するか、音声ファイルを選んでください"),
    "toast.failed": ("操作失败：{err}", "Failed: {err}", "失敗しました：{err}"),
    # ------------------------------------------------------------------ 服务端消息
    "srv.tokenInvalid": ("token 无效，请从启动时给出的链接打开",
                         "Invalid token — open the URL printed at startup",
                         "トークンが無効です。起動時に表示された URL から開いてください"),
    "srv.notFound": ("接口不存在", "Unknown endpoint", "不明なエンドポイント"),
    "srv.badJson": ("请求体不是合法 JSON", "Request body is not valid JSON",
                    "リクエスト本文が JSON ではありません"),
    "srv.tooLarge": ("请求体过大", "Request body too large", "リクエスト本文が大きすぎます"),
    "srv.jobMissing": ("任务不存在", "Job not found", "ジョブが見つかりません"),
    "srv.needPaths": ("请填写要扫描的目录", "Enter the folder(s) to scan", "スキャンするフォルダーを入力してください"),
    "srv.needFiles": ("没有要转换的文件", "Nothing to convert", "変換するファイルがありません"),
    "srv.needKeyword": ("请输入关键词", "Enter a keyword", "キーワードを入力してください"),
    "srv.needSongId": ("缺少歌曲 ID", "Missing song id", "曲 ID がありません"),
    "srv.needPath": ("缺少路径", "Missing path", "パスがありません"),
    "srv.pathMissing": ("路径不存在", "Path does not exist", "パスが存在しません"),
    "srv.fileMissing": ("文件不存在", "File does not exist", "ファイルが存在しません"),
    "srv.needLyrics": ("没有歌词内容", "No lyric content", "歌詞の内容がありません"),
    "srv.badNumber": ("间隔/起点必须是数字", "Interval and start must be numbers",
                      "間隔と開始位置は数値で指定してください"),
    "srv.badShift": ("平移量必须是数字", "The shift must be a number", "ずらす量は数値で指定してください"),
    "srv.needSaveTarget": ("要指定保存路径，或者选一个音频文件（会存成同名 .lrc）",
                           "Specify a target path, or pick an audio file (a same-name .lrc is written)",
                           "保存先を指定するか、音声ファイルを選んでください（同名 .lrc を作ります）"),
    "srv.writeFailed": ("写入失败：{err}", "Write failed: {err}", "書き込みに失敗しました：{err}"),
    "srv.readFailed": ("读取失败：{err}", "Read failed: {err}", "読み込みに失敗しました：{err}"),
    "srv.outDirFailed": ("输出目录建不出来：{err}", "Cannot create the output folder: {err}",
                         "出力フォルダーを作成できません：{err}"),
    "srv.openFailed": ("打开失败：{err}", "Open failed: {err}", "開けませんでした：{err}"),
    "srv.noAudio": ("目录里没有音频文件", "No audio files in this folder", "このフォルダーに音声ファイルがありません"),
    "srv.internal": ("内部错误：{err}", "Internal error: {err}", "内部エラー：{err}"),
    # ------------------------------------------------------------------ 命令行
    "cli.usageNote": ("提示：CLI 的 --help 文案保持中文；这里显示的是运行结果。",
                      "Note: --help text stays in Chinese; this is the run output.",
                      "注：--help の説明は中国語のままです（ここは実行結果です）。"),
    "cli.done": ("完成：成功 {ok}，跳过 {skipped}，失败 {failed}，用时 {elapsed}s",
                 "Done: {ok} converted, {skipped} skipped, {failed} failed in {elapsed}s",
                 "完了：成功 {ok} 件、スキップ {skipped} 件、失敗 {failed} 件、{elapsed} 秒"),
    "cli.noFiles": ("没有找到需要转换的文件。", "No files to convert.", "変換するファイルが見つかりません。"),
    "cli.supportedExt": ("支持的后缀：{exts}", "Supported extensions: {exts}", "対応拡張子：{exts}"),
    "cli.outDir": ("输出目录：{path}", "Output folder: {path}", "出力先：{path}"),
    "cli.outDirSame": ("输出目录：与原文件相同", "Output folder: next to the source file", "出力先：元ファイルと同じ場所"),
    "cli.total": ("共 {n} 个文件", "{n} files", "全 {n} 件"),
    "cli.skippedPlain": ("已经是可直接播放的格式，无需转换",
                         "Already playable, nothing to do", "すでに再生可能な形式です"),
    "cli.unsupported": ("暂不支持 {ext}（当前支持 QQ 音乐 QMC、网易云 NCM、酷狗 KGM/KGMA/VPR/KGG）",
                        "{ext} is not supported yet (supported: QQ Music QMC, NetEase NCM, Kugou KGM/KGMA/VPR/KGG)",
                        "{ext} は未対応です（対応：QQ音楽 QMC、NetEase NCM、酷狗 KGM/KGMA/VPR/KGG）"),
    "cli.noKey": ("缺少解密密钥", "Missing decryption key", "復号鍵がありません"),
    "cli.lyricFound": ("歌词：{label}", "Lyrics: {label}", "歌詞：{label}"),
    "cli.lyricEmbedded": ("已写入音频标签", "Written into the audio tags", "音声タグに書き込みました"),
    "cli.lyricNone": ("歌词：{msg}", "Lyrics: {msg}", "歌詞：{msg}"),
    "cli.interrupted": ("已中断。", "Interrupted.", "中断しました。"),
    "cli.cancelled": ("已取消", "Cancelled", "中止しました"),
    "cli.langSet": ("界面语言：{lang}", "Language: {lang}", "表示言語：{lang}"),
}


def table(lang: str | None = None) -> dict[str, str]:
    """返回某种语言的扁平文案表（缺项回退中文）。"""
    code = normalize(lang)
    return {key: values[_INDEX[code]] or values[0] for key, values in _RAW.items()}


_INDEX = {"zh": 0, "en": 1, "ja": 2}


def normalize(lang: str | None) -> str:
    """把 ``en-US`` / ``ja_JP`` / ``English`` 这类写法归一成 ``en`` / ``ja`` / ``zh``。"""
    if not lang:
        return DEFAULT_LANGUAGE
    text = str(lang).strip().lower().replace("_", "-")
    if text.startswith("zh") or text in ("chinese", "cn", "中文"):
        return "zh"
    if text.startswith("en") or text in ("english", "英语", "英語"):
        return "en"
    if text.startswith("ja") or text in ("japanese", "日语", "日本語"):
        return "ja"
    return DEFAULT_LANGUAGE


def detect(explicit: str | None = None) -> str:
    """确定当前语言：显式指定 > 环境变量 > 系统 locale > 默认中文。"""
    if explicit:
        return normalize(explicit)
    env = os.environ.get(ENV_VAR) or os.environ.get("LC_ALL") or os.environ.get("LANG")
    return normalize(env)


def t(key: str, lang: str | None = None, **variables) -> str:
    """取一条文案；缺项回退中文，再缺返回键名本身。"""
    values = _RAW.get(key)
    if values is None:
        return key
    text = values[_INDEX[normalize(lang)]] or values[0]
    if variables:
        for name, value in variables.items():
            text = text.replace("{" + name + "}", str(value))
    return text


def language_label(lang: str) -> str:
    return LANGUAGES.get(normalize(lang), LANGUAGES[DEFAULT_LANGUAGE])
