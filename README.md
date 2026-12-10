# MusicDownload

**简体中文** · [English](README.en.md)

> 把下载下来的加密歌曲还原成能直接播放的格式（QQ 音乐 `.mflac`/`.mgg`、网易云 `.ncm`、
> 酷狗 `.kgm`/`.kgma`/`.vpr`/`.kgg`），并且能按歌名歌手自动配上 LRC 歌词。
>
> 代码里的包名 / 命令名是 `qmcstudio`（沿用开发时的命名），仓库名是 MusicDownload，两者是同一个东西。

**⚠️ 本项目仅供学习、研究与技术交流使用，禁止用于任何商业目的。** 请只处理你自己合法获得、
拥有合法使用权的文件；转换所得的音频与歌词版权归原权利人所有。完整条款见
[第 11 节 免责声明](#11-免责声明)。许可证：[MIT 正文 + 非商业附加条款](LICENSE)。

零第三方依赖（纯 Python 标准库），命令行 + 本地网页界面两套入口。
`ffmpeg`、`frida` 都是可选增强：有就用，没有也能跑。

---

## ⚠️ AI 生成声明

**本仓库的代码、测试与文档由 AI 生成，不是人工逐行编写的。**

| 项目 | 说明 |
|---|---|
| 生成模型 | **DeepSeek**（运行于 DeepSeek Harness 桌面端；本机运行记录里标注的模型名为 `deepseek-flash`） |
| 生成时间 | 2026-12-08，一次连续对话 |
| 生成方式 | 操作者提出需求（"转换已下载歌曲的格式 + 搜索歌词"、"参考这两个仓库"、"这个 exe 好像支持酷狗，学习一下"）→ 模型读公开实现、写代码、写测试、跑验证 → 操作者审核并决定发布 |
| 算法来源 | 全部来自下方 [第 10 节](#10-参考过的仓库与出处) 列出的**公开仓库与公开规范**；没有反编译任何闭源程序，也没有使用这些工具的代码 |
| 代码状态 | 279 个单元测试 + 10 项端到端自检全部通过（`python -m unittest discover -s tests`、`python -m qmcstudio selftest`）；但这不等于"绝对没有 bug"，发现问题请开 issue |
| 许可证 | [MIT 正文 + 非商业附加条款](LICENSE)（版权人：近江汐莉） |

也就是说：**代码可信度请以测试和你自己的试听为准**，不要因为"看起来完整"就假设它一定正确。

---

## 1. 它解决什么问题

```
下载目录  ──┐
            ├─► 解密（QMC v1/v2 · Map/RC4 · EKey v1/v2 · NCM · KGM v2 · KGG）
            │            │
            │            └─► 嗅探真实格式（不信扩展名）──► 输出 FLAC / MP3 / OGG / M4A
            │                                                        │
            └─► 读内嵌标签 ──► 按「歌手 - 歌名」重命名 ◄───────────────┘
                                     │
                                     └─► 搜索歌词 ──► 同名 .lrc / 写进标签
```

| 能力 | 说明 |
|---|---|
| **QQ 音乐解密** | `.mflac` `.mflac0` `.mflac1` `.mgg` `.mgg0` `.mgg1` `.mggl` `.mmp4` `.qmcflac` `.qmcogg` `.qmc0/2/3/4/6/8` `.tkm` `.bkc*`，以及十六进制扩展名（如 `666c6163` 即 flac）等 |
| **网易云解密** | `.ncm`（含内嵌元数据与封面，会一起写回文件） |
| **酷狗解密** | `.kgm` `.kgma` `.vpr`（密钥在文件头，**完全离线**）与 `.kgg`（需客户端密钥库） |
| **不信扩展名** | 解密后按文件头嗅探真实格式；`.mflac` 里装的是 mp3 也能判对 |
| **自动重命名** | 从文件内部标签取「歌手 / 歌名 / 专辑 / 音轨号」，模板可自定义 |
| **写元数据** | MP3 写 ID3v2.3（含封面、歌词），FLAC 重建 VorbisComment + PICTURE |
| **歌词搜索** | QQ 音乐与网易云两个源，支持中日文关键词、翻译合并成双语 LRC |
| **批量匹配歌词** | 扫一个目录，逐首搜、逐首写同名 `.lrc`，匹配度低的宁可不写 |
| **可选校验** | 有 ffmpeg 时可让 ffprobe/ffmpeg 完整解码一遍，确认"真的能播" |
| **界面多语言** | 简体中文 / English / 日本語，右上角切换并记住选择；`serve --lang ja` 可指定默认语言 |
| **关于页** | 内置「关于」标签页：版本、开发者、生成模型、许可证全文（可直接展开看）、仓库地址、致谢列表 |

不支持：酷我 KWM（`.kwm`）—— 会明确提示"暂不支持"，而不是输出一个坏文件。

![格式转换](docs/screenshot-convert.png)

![歌词](docs/screenshot-lyrics.png)

![关于](docs/screenshot-about.png)

---

## 2. 原理

### 2.1 这些"加密"其实是什么

三家都是**同一类东西**：音频数据在文件里被一串"密钥流"逐字节异或（或异或再过一个
查表变换）打乱，播放器拿到密钥就能还原。所以解密 = 复现那条密钥流，再把字节异或回去。
没有真正的密码学强度、也不需要联网——**唯一的难点是"密钥从哪来"**。

| 平台 | 关键参数在哪 | 环境 |
|---|---|---|
| QQ 音乐 v1（老格式） | 程序里写死的 128 字节静态密钥 | 不需要任何外部数据 |
| QQ 音乐 v2（`.mflac`/`.mgg`） | 文件尾部内嵌 EKey → 派生出主密钥 | 多数文件离线可解 |
| 网易云 `.ncm` | 头部 key 区（AES 加密）→ 17 字节之后就是主密钥 | 离线可解 |
| 酷狗 `.kgm`/`.kgma`/`.vpr` | 文件头 28..44 的 16 字节密钥 | 离线可解 |
| 酷狗 `.kgg` | 文件里只有哈希，真密钥在客户端密钥库 | 需要 `kgg.key` |

### 2.2 QQ 音乐：尾部元数据 + EKey + 两条密码

**第一步：切掉尾巴。** QQ 音乐在音频数据之后追加了一段元数据，不同客户端不一样：

| 尾部类型 | 结构 | 带密钥吗 |
|---|---|---|
| `PcV1Legacy`（PC 经典 `.mflac`/`.mgg`） | `EKey 字符串 + 4 字节小端长度` | 带 |
| `QTag`（安卓） | `ekey,resource_id,2` + 4 字节大端长度 + `QTag` | 带 |
| `STag`（安卓） | `resource_id,2,media_mid` + 4 字节大端长度 + `STag` | 不带 |
| `PcV2MusicEx`（PC 新版） | 0xC0 字节载荷 + 长度 + 版本 + `musicex\0` | 不带 |

**第二步：EKey → 主密钥。** EKey 是 base64，解出来是 `8 字节头部 + TEA 密文`；TEA 密钥
由一张 8 字节固定表和这 8 字节头部交错拼成。新客户端还有一层
`base64("QQMusic EncV2,Key:")` 前缀的双层 TEA。**注意解出来的前 8 字节就是主密钥的
前 8 字节**，不是丢弃的头部。

**第三步：按主密钥长度选密码。**
* ≤300 字节 → **Map**：把主密钥"压缩"成 128 字节（`idx = (i*i+71214) % len`，再循环移位），
  然后按 v1 的偏移规则异或；
* >300 字节 → **分段 RC4**：状态长度等于密钥长度（不是 256）的变体 RC4 生成 0x1600 字节
  密钥流，每 `0x1400` 字节换一次起始偏移（`segment_key` 由密钥散列算出来）。

**v1 那个偏移规则是这套格式最坑的地方**：

```
明文[pos] = 密文[pos] ^ key[f(pos)]     f(pos) = (pos if pos <= 0x7FFF else pos % 0x7FFF) % 128
```

也就是说第 `0x8000` 个字节用的密钥下标是 **1**，不是 0。写错这一处，整首歌后半段全变样。

### 2.3 网易云：AES 包住的密钥 + RC4 盒表

```
[8]  "CTENFDAM"    [2] 空
[4]  key_len   → 逐字节 ^0x64 → AES-128-ECB(core_key) 解密 → 去 PKCS#7 → 去掉 17 字节
                 "neteasecloudmusic" 前缀 → 剩下的就是 RC4 密钥
[4]  meta_len  → 逐字节 ^0x63 → 去掉 "163 key(Don't modify):" → base64 → AES-128-ECB
                 → 去 "music:" → JSON（歌名/歌手/专辑/封面）
[5]  空（4 字节 crc + 1 字节空位）
[4]  image_space  [4] image_size  [封面] [对齐填充]
[..] 音频：用 RC4 密钥做标准 KSA，再按 box[i] = s[(s[i] + s[(i + s[i]) & 0xFF]) & 0xFF]
     生成 256 字节盒表，第 i 个音频字节异或 box[(i + 1) & 0xFF]（跳过 box[0]）
```

封面区有**两个**长度字段，两者之差是对齐填充；只读一个会把音频起点算错。

### 2.4 酷狗：文件头密钥 + 双查表 + 一层线性映射

`.kgm`/`.kgma`/`.vpr` 是同一套 "KGM v2" 封装：`[0:16]` 魔数、`[16:20]` 头长、
`[28:44]` 16 字节密钥，之后是音频。音频第 `pos` 字节：

```
明文 = T(密文) ^ T(key[pos % 17]) ^ T(tableV2[pos % 272] ^ maskV1(pos >> 4))
# .vpr 再异或一次 VprMaskDiff[pos % 17]
T(x)    = x ^ ((x & 0x0F) << 4)
maskV1(o): while o >= 0x11: v ^= table1[o % 272]; o >>= 4
                            v ^= table2[o % 272]; o >>= 4
```

`.kgg`（v5）不一样：`[16:20]` 头长、`[20:24]` 版本必须为 5、`[68:..]` 是一段"音频哈希"，
真正的主密钥要从客户端密钥库（`ShareFileItems(EncryptionKeyId, EncryptionKey)`，即
`kgg.key`）按哈希查出来；查到后音频体用的其实是 **QMC2** 密码（和 QQ 音乐同一套）。

### 2.5 怎么知道输出该是什么格式

**不信扩展名。** 解密后取头部样本，依次尝试：跳过 ID3v2 / APETAGEX / 末尾 `TAG` 前缀 →
比对魔数（`fLaC`/`OggS`/`RIFF..WAVE`/`MAC `/`FRM8`/EBML/`ftyp`）→ ADTS 同步字 →
MP3 连续帧扫描（`0xFFFB` 之类，要求至少 3 帧连着合法，避免把随机数据误判成 mp3）。
样本不够时返回"还需要更多字节"，由调用方补读，而不是硬猜。

### 2.6 元数据与重命名

解密后先读文件**内部**标签（MP3 的 ID3v2、FLAC 的 VorbisComment），因为 QQ 音乐下载下来的
文件名经常是 `F0M0000xxxx.mflac` 这种，真正的歌手歌名藏在标签里（加密状态下读不到）。
拿到标签后按模板重命名，必要时把标签/封面/歌词**写回**：MP3 重建 ID3v2.3（文本全 UTF-16），
FLAC 重建元数据块（STREAMINFO 必须留在第一位，音频帧区逐字节原样拷贝）。
所有写入都是"临时文件 → 原子替换"，失败不会毁掉原文件。

### 2.7 歌词

两个公开只读接口，不需要登录：

* **QQ 音乐**：搜索用 `smartbox_new.fcg`（联想搜索，**不需要签名**；`musicu.fcg` 的桌面
  搜索接口现在返回空列表，需要 sign，走不通），歌词用 `fcg_query_lyric_new.fcg`，
  返回 base64 编码的 LRC，可能带 `trans` 翻译。
* **网易云**：搜索用 `cloudsearch/pc`，歌词用 `api/song/lyric`；直连失败时回退到 `weapi`
  （自己实现 AES-128-CBC 两层 + RSA，见 `aes.py`）。

拿到候选后按"标题 + 歌手"做归一化相似度排序（全半角/大小写/标点都折掉），
低于阈值就**不写**——宁缺毋滥。翻译按时间戳合并成 `原文 // 译文` 的双语行；
`[起始,时长]文本` 这种 QQ 增强格式会先转成标准 LRC。**两个源都搜不到的冷门歌怎么补，见[附录 A](#附录-a搜不到歌词怎么办自己补歌词)。**

### 2.8 为什么坚持纯标准库

AES、TEA、RC4、MD5 这些需要的东西都自己实现（`aes.py` / `tea.py` / `cipher.py`），
好处是：拷到任何有 Python 3.9+ 的机器上就能跑，不用 pip、不用装编译环境。
正确性靠官方测试向量 + 与成熟实现做随机差分来保证（见第 8 节）。

---

## 3. 快速开始

### 只想点几下

双击 `启动.bat`（或 `python run.py`），浏览器会打开本地界面：

* **格式转换**：填目录 → ① 扫描文件 → ② 开始转换，表格里实时看每个文件的结果。
* **歌词**：搜歌名 → 点结果预览 LRC → 保存；或者"批量匹配"扫一遍目录全部补上 `.lrc`。

界面只监听 `127.0.0.1`，并且每次启动生成随机 token，别的网页无法调用。

**界面语言**在右上角的下拉框里切换（简体中文 / English / 日本語），选择会记在浏览器里；
想换默认语言就用 `python -m qmcstudio serve --lang ja`，或者设环境变量
`QMCSTUDIO_LANG=en`。接口的错误提示也会跟着请求的语言走（`X-QMC-Lang` 头或 `?lang=`）。
命令行的输出目前仍是中文——`--help` 与运行日志都没做翻译，界面才是多语言的部分。

### 想用 `qmcstudio` 命令（可选）

```powershell
python -m pip install -e .
qmcstudio doctor
```

不安装也能用，所有命令换成 `python -m qmcstudio ...` 即可。

### 命令行

```powershell
# 看环境（有没有 ffmpeg / frida / 密钥库，两个歌词源通不通）
python -m qmcstudio doctor

# 只扫描，看看文件被识别成什么（不动文件）
python -m qmcstudio scan "C:\Users\你\Music\VipSongsDownload"

# 转换到指定目录，并校验输出能播
python -m qmcstudio convert "C:\Users\你\Music\VipSongsDownload" -o D:\Music\out --verify

# 转换 + 顺便抓歌词（双语），重名自动加序号
python -m qmcstudio convert .\下载 -o .\out --lrc --lrc-translate

# 转成 mp3（给不支持 ogg 的车机/播放器）
python -m qmcstudio convert .\下载 -o .\out --transcode mp3

# 酷狗：.kgm/.kgma/.vpr 不需要任何密钥；.kgg 要客户端密钥库
python -m qmcstudio convert .\酷狗下载 -o .\out
python -m qmcstudio convert .\酷狗下载 -o .\out --kgg-keys D:\kgg.key

# 只给已有音频补歌词
python -m qmcstudio lyrics apply D:\Music\out --translate

# 搜歌词、看某个 ID 的歌词、存成文件
python -m qmcstudio lyrics search "夜に駆ける"
python -m qmcstudio lyrics show --id 003WFMXk4O5ywc --source qq
python -m qmcstudio lyrics fetch --id 003WFMXk4O5ywc --source qq -o 夜に駆ける.lrc

# 平台上根本没有歌词的歌：自己补（纯文本打轴 → 挂到音频旁边）
python -m qmcstudio lyrics wrap 冷门歌词.txt -o 歌名.lrc --interval 2.5
python -m qmcstudio lyrics shift 歌名.lrc --by -0.4
python -m qmcstudio lyrics attach 歌名.flac 歌名.lrc --embed
```

### 自检（推荐先跑一次）

```powershell
python -m qmcstudio selftest
```

它会现场造 10 个样本（用真实 FLAC/MP3/OGG 加密成各家格式），再解密回来**逐字节比对**，
最后用 ffmpeg 完整解码确认可播。看到 10/10 就说明这台机器上一切正常：

```
[✓] plain_v1.tkm         → mp3   字节一致；mp3 / mp3 / 0.5s
[✓] pc_map.mflac         → flac  字节一致；flac / flac / 0.5s
[✓] android_rc4.mgg      → ogg   字节一致；ogg / vorbis / 0.5s
[✓] pc_rc4.qmcflac       → flac  字节一致；flac / flac / 0.5s
[✓] nokey_stag.qmc0      → 按预期失败：NeedKeyError
[✓] netease.ncm          → mp3   字节一致；mp3 / mp3 / 0.5s
[✓] kugou_kgm.kgm        → mp3   字节一致；mp3 / mp3 / 0.5s
[✓] kugou_vip.vpr        → flac  字节一致；flac / flac / 0.5s
[✓] kugou_new.kgg        → ogg   字节一致；ogg / vorbis / 0.5s
[✓] garbage.qmc3         → 按预期失败：DecryptError
```

---

## 4. 密钥从哪来

QMC v2 的流密码需要"主密钥"，主密钥又从 EKey 派生。工具按下面顺序找：

1. **文件内嵌**（最常见）——PC 客户端下载的 `.mflac` / `.mgg` 尾部就带 EKey。
   **这条路径完全离线。**
2. **手动指定** —— `-k/--ekey` 或界面里的"手动 EKey"。
3. **本地密钥库** —— `-K/--keydb` 指向
   - QQ 音乐安卓端的 `player_process_db`（SQLite，自动识别
     `audio_file_ekey_table` / `EKeyFileInfo` / `p2p_cache_info_table` 几种表结构），
   - 或者一个纯文本 EKey 列表（每行 `文件名<TAB>ekey` 或一行一个 ekey）。
   文件名/MID 匹配不到时，`--try-all-keys` 会拿库里所有密钥逐个试解头部字节。
4. **借客户端解密**（Windows）—— `--frida`：把 `QQMusicCommon.dll` 里的
   `EncAndDesMediaFile` 调起来，让正在运行的 QQ 音乐客户端自己解密。
   需要 `pip install frida` + 客户端在跑。
5. **v1 静态密钥** —— 老格式（`.tkm`、部分 `.qmc0/3`）本来就用固定密钥，不需要 EKey。

`STag` / `PcV2MusicEx` 这两种尾巴只带元数据不带密钥，属于第 3、4 步的场景，
出错信息会明确说出来，而不是给你一个坏文件。

酷狗 `.kgg` 同理：`--kgg-keys` 指向明文 `kgg.key`（含 `ShareFileItems` 表）。
只读**明文**库；如果手里是客户端加密状态的 `KGMusicV3.db`，需要先导出——这里不做
"看着能跑但结果不可信"的实现。

---

## 5. 网页界面接口

`python -m qmcstudio serve [--port 8765] [--host 127.0.0.1] [--app-window]`

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/` | 单页界面（内联 token） |
| GET | `/api/state` | 环境信息、默认目录、歌词源、支持的格式 |
| GET | `/api/browse?path=` | 列目录（界面里的"浏览…"） |
| POST | `/api/scan` | 扫描待处理文件 |
| POST | `/api/convert` | 建转换任务 → `jobId` |
| GET | `/api/job/<id>` | 任务进度（前端每 400ms 轮询） |
| POST | `/api/job/<id>/cancel` | 取消 |
| POST | `/api/lyrics/search` | 搜索歌词 |
| POST | `/api/lyrics/fetch` | 取某首歌的歌词 |
| POST | `/api/lyrics/save` | 存 `.lrc`（`embed: true` 时同时写进音频标签） |
| POST | `/api/lyrics/import` | 读本地 LRC/TXT 文件 |
| POST | `/api/lyrics/wrap` | 纯文本歌词按间隔打时间戳 |
| POST | `/api/lyrics/shift` | 整体平移时间轴 |
| POST | `/api/lyrics/auto` | 批量匹配 |
| POST | `/api/preview` | 读某个音频的标签/时长 |
| POST | `/api/reveal` | 资源管理器定位 |

所有 `/api` 都要带 `X-QMC-Token`（页面里已经写好），端口默认只绑本机。

---

## 6. 项目结构

```
qmcstudio/
  aes.py         纯 Python AES-128/192/256（ECB/CBC）+ PKCS#7 + 网易云 RSA
  tea.py         腾讯 TEA 变种 CBC（EKey 用）
  cipher.py      QMC v1 静态变换、v2 Map / 分段 RC4、NCM 盒表
  ekey.py        EKey v1 / v2 → 主密钥
  container.py   文件尾部元数据：STag / QTag / PcV2MusicEx / PcV1Legacy
  sniff.py       音频格式嗅探（含 ID3/APE 前缀跳过、MP3 帧扫描）
  qmc.py         QQ 音乐解密编排（密钥来源选择 + 流式解密）
  ncm.py         网易云 NCM（含流式版本）
  kgm.py         酷狗 KGM v2 / VPR / KGG（密钥库、流式解密、造样本）
  tags.py        ID3v2 / VorbisComment 读写 + 封面
  pipeline.py    转换流水线（扫描 → 解密 → 命名 → 标签 → 校验）
  lyrics.py      歌词搜索、LRC 规范化、翻译合并、文件名猜测、相似度匹配
  keysdb.py      密钥库（SQLite / 文本）
  i18n.py        界面文案（zh / en / ja），前端与接口共用同一份表
  probe.py       ffprobe/ffmpeg 校验（可选）
  frida_bridge.py + frida_hook.js   借客户端解密（可选）
  samples.py     合成样本（--selftest 与测试都用它）
  cli.py         命令行
  server.py      HTTP 服务
  web/index.html 单页前端（零依赖）
tests/           单元测试（含与参考实现的差分校验）
```

---

## 7. 性能

在开发机上实测（20–40 MB 的文件，纯 Python 实现，没有 C 扩展）：

| 格式 | 吞吐 | 40MB 用时 |
|---|---|---|
| QMC v1 / Map | ~280 MB/s | 0.14 s |
| QMC v2 RC4 | ~270 MB/s | 0.15 s |
| KGM v2 | ~57 MB/s | 0.70 s |
| NCM | 与 KGM 同量级 | — |

做法是"能交给 C 层就别用 Python 循环"：异或用大整数一次算完、逐字节映射用
`bytes.translate`、周期性密钥流用切片乘法、跨步赋值用它自己的步长参数。

---

## 8. 测试

```powershell
# 全部离线测试（279 个）
python -m unittest discover -s tests -v

# 连真实接口的歌词测试（可选）
$env:QMC_LIVE=1; python -m unittest tests.test_lyrics.TestLive -v
```

测试覆盖的重点：

* **密码学**：AES 用 FIPS-197 / NIST SP800-38A 官方向量，还与 pycryptodomex 做随机差分；
  TEA 用 300 组随机长度往返；QMC v1 的偏移语义、KGM 的密钥流都用一个"逐字节教科书版"
  实现按 16/17/271/272/4096/4352 边界和 1MB 偏移对拍。
* **差分校验**：QMC 与酷狗都再和**另一份独立实现**（`ref/qmc_py`、`ref/kgm_py`）
  在随机输入上比对，两边一致才算过。
* **端到端**：造样本 → 解密 → 逐字节比对，且用 ffprobe/ffmpeg 完整解码确认可播。
* **元数据**：写标签后 **音频区逐字节不变**、FLAC 的 STREAMINFO 不动、ffprobe 能读到标签。
* **流水线**：重名策略、临时文件清理、删源开关、转码、失败原因是否说清楚。
* **界面**：JS 引用的每个元素/接口都真实存在；路径不写进内联 `onclick`。
* **多语言**：三种语言每条文案都不缺、占位符一致；HTML/JS 里引用的每个词条键都真实存在
  （否则界面上会出现裸键名）。

---

## 9. 几个实现上的坑（踩过才有这条）

* **v1 偏移不是简单取模**：`offset > 0x7FFF` 时先对 `0x7FFF` 取模再对 128 取模，
  所以第 `0x8000` 个字节用的密钥下标是 1。
* **EKey 解出来的前 8 字节属于主密钥**。构造测试 EKey 时必须让头部等于主密钥的前 8 字节，
  否则解出来的密钥会变味（第一版造样本就栽在这）。
* **NCM 封面区有两个长度字段**，只读一个会把音频起点算错。
* **NCM 音频流跳过盒表第 0 项**：第 `i` 个字节用 `box[(i+1) & 0xFF]`。
* **酷狗的 `T(x)` 只作用在密文一侧**，所以它**不是** XOR 自反的对称变换：
  解密是 `T(密文) ^ 流`，加密必须写 `T(明文 ^ 流)`。第一版按"XOR 自反"写，往返测试立刻炸。
* **FLAC 写标签要保住 STREAMINFO 在第一位**，音频帧区必须原样拷过去。
* **Windows 上替换文件前要先关句柄**：`os.replace` 遇到仍被打开的目标会报
  `PermissionError`，所以写标签一律是"先开临时文件 → 写完 → 关源 → 替换"。
* **Frida 17 里顶层调 `Module.*` 会吞掉 `rpc.exports`**，注入脚本必须惰性初始化。
* **QQ 音乐的桌面搜索接口（`musicu.fcg` + `DoSearchForQQMusicDesktop`）现在返回空列表**，
  需要签名；不带签名的 `smartbox_new.fcg` 仍然可用，所以搜索走联想接口。

---

## 10. 参考过的仓库与出处

开发过程中**实际访问/克隆/读过源码**的仓库（链接为原始地址）：

| 仓库 | 从它那里学到了什么 |
|---|---|
| [luyikk/qqmusic_decrypt](https://github.com/luyikk/qqmusic_decrypt) | Frida 调 `QQMusicCommon.dll` 的 `EncAndDesMediaFile` 借客户端解密。本项目的 `frida_bridge.py` + `frida_hook.js` 按这个思路重写，并加了导出符号精确匹配与惰性初始化 |
| [jitwxs/163MusicLyrics](https://github.com/jitwxs/163MusicLyrics) | QQ 音乐 / 网易云的搜索与歌词接口、`weapi`（AES-CBC + RSA）流程。`lyrics.py` 按同样接口约定实现，另加了翻译合并与相似度匹配 |
| [mzj3920/qqmusic-decrypt](https://github.com/mzj3920/qqmusic-decrypt) | 一份完整的纯 Python QMC 实现（含 Rust 测试向量）。本仓库把它放在 `ref/qmc_py` 作为**差分校验的第二实现**；v1/v2/EKey/尾部结构的具体规则都拿它核对过 |
| [HowenXu/qmc-decrypt](https://github.com/HowenXu/qmc-decrypt) | 同族的另一份实现，交叉比对 QMC v2 的 Map/RC4 细节 |
| [HRuiCcc/music-geshizhuanhuan](https://github.com/HRuiCcc/music-geshizhuanhuan) | `formats/ncm.py` 与 `ciphers.py`：确认 NCM 头部各字段顺序、`core_key`/`meta_key` 常量、盒表推导与"跳过 box[0]"的语义 |
| [0x77fe/AudioDecrypt](https://github.com/0x77fe/AudioDecrypt) | 工程名 `MusicDecryptor`（Qt 6 + TagLib + OpenSSL），Windows 上那个 `MusicDecryptor.V2.1.exe` 基本就是它编译出来的。**酷狗算法与四张掩码表**来自它的 `Private/KGM.cpp`、`Private/KGG.cpp`，并用脚本程序化导出、再与下面那份实现逐字节核对 |
| [onavcn/kugou-audio-unlock](https://github.com/onavcn/kugou-audio-unlock) | 独立的纯 Python 酷狗实现，`tests/test_kgm.py` 拿它做差分校验；两张表与全部常量都逐字节一致 |
| [jadepeng/musicDecryptor](https://github.com/jadepeng/musicDecryptor) | 同名但不同项目（C# 版，酷狗缓存转 mp3），查证"那个 exe 不是它"的过程中读过 |
| [yllhwa/decrypt-mflac-frida](https://github.com/yllhwa/decrypt-mflac-frida) | 最早的 Frida 借壳思路（上面多个项目都引用了它） |
| unlock-music（`unlock-music/unlock-music`、`ix64/unlock-music`） | QMC v1/v2、EKey、NCM 这套规范的**事实标准**。GitHub 上的仓库已被 DMCA 下架（访问返回 `Repository access blocked`），所以本仓库没有引用它的代码，只按社区转述的规范实现，并用上文那几份开源实现交叉验证 |

另外，酷狗 `.kgg` 密钥库的两条已知路线（客户端加密库 vs 明文 `ShareFileItems` 表）在
上述项目的文档里都有描述；本仓库只实现后者，并在文档里写明了原因。

---

---

## 附录 A：搜不到歌词怎么办（自己补歌词）

先说结论：**没办法把歌词"上传"到 QQ 音乐服务器。** 曲库没有公开的歌词投稿接口，
客户端里只有"歌词报错 / 纠错"这类反馈入口（登录后提交，人工审核），第三方工具代劳不了。

但"播放时能看见歌词"这件事，本地是可以解决的：QQ 音乐 PC 端播放**本地文件**时会优先用
音频同目录下的**同名 `.lrc`**（也可以在客户端的歌词菜单里手动关联本地歌词）；歌词嵌进
FLAC / MP3 的标签里同样能显示。所以只要把歌词放到文件旁边就行。

工具里对应三条命令 / 三个按钮，覆盖从"一句话都没有"到"时间轴歪了"的各种情况：

| 你想做的 | 界面（歌词 → 预览与保存） | 命令行 |
|---|---|---|
| 纯文本歌词打时间轴 | 填间隔 → 「按此间隔打轴」 | `lyrics wrap 歌词.txt -o 歌名.lrc --interval 2.5 --start 1.0` |
| 导入现成的 LRC / TXT | 「浏览…」→「导入」 | `lyrics attach 歌.flac 歌词.lrc` |
| 整体快了/慢了 | 「−0.5s」/「+0.5s」 | `lyrics shift 歌名.lrc --by -0.4` |
| 落到音频旁边 | 填「关联音频」→「保存歌词」 | `lyrics attach 歌.flac 歌词.lrc` |
| 同时写进标签 | 勾「同时写进音频标签」 | 同上加 `--embed` |

几个实用细节：

* **打轴是均分**，只保证歌词能动；要逐句对齐就手动改时间戳——LRC 就是每行前面加
  `[mm:ss.xx]`，任何文本编辑器都能改，工具里的 ±0.5s 只是省得你逐行算。
* **同一句可以挂多个时间戳**：`[00:02.10][01:15.30]副歌重复` 这样播放到两处都会显示。
* **编码**：导入时自动识别 UTF-8（含 BOM）、UTF-16、GB18030；保存可选
  `utf-8` / `utf-8-sig` / `gbk`（有些车载和老播放器只认 GBK）。
* **改完不必重新解密**：`.lrc` 是独立文件，改多少次都不影响音频。

---

## 11. 免责声明

**本项目（含代码、文档、示例）仅供学习、研究与技术交流使用，禁止用于任何商业目的。**

一句话概括功能边界：工具只做两件事——把**本地已有文件**换一个能播的格式、按歌名歌手找歌词；
它不下载音源、不登录账号、不解锁任何在线内容。

具体约定如下：

1. **不提供、不分发音源。**
   本工具不下载、不抓取、不内置任何音频或歌词内容，只对**用户本机已有的文件**做格式解析与
   转换（把加密封装还原成原始音频流）。所有文件始终留在使用者自己的设备上。

2. **文件来源由使用者自行负责。**
   使用者必须确保所处理的文件是**合法获得、拥有合法使用权**的（例如通过官方客户端付费下载、
   购买的数字专辑等）。本工具既不判断、也无法判断文件的来源与授权状态。

3. **禁止任何形式的商业使用。**
   不得将本工具、其源码或经其转换得到的文件用于任何商业目的，包括但不限于：
   转码后出售或出租、作为商业软件/收费服务的一部分、用于内容平台的商业化分发与流量变现、
   二次打包销售、作为付费教程或培训的配套工具批量分发等。

4. **不得传播转换结果。**
   加密音频所承载的音乐作品、歌词、封面等内容的著作权归原权利人（唱片公司、词曲作者、
   平台等）所有。转换只是把"你自己设备上的文件"恢复成可播放形态，**不改变其版权归属**；
   请勿将转换后的文件上传、分享或以任何形式向公众提供。

5. **不绕过付费与授权。**
   本工具不提供任何账号、会员、付费墙或地区限制的绕过能力；它不联网取密钥、不伪造授权，
   遇到"文件里没有密钥"的情况只会如实报错。

6. **按"现状"提供，不承担担保与责任。**
   本项目不附带任何明示或暗示的担保（包括但不限于适销性、特定用途适用性、无侵权）。
   因使用或无法使用本工具造成的任何直接或间接损失（数据损坏、文件丢失、账号或设备问题等），
   作者与贡献者不承担责任；因违反所在地法律法规或侵犯第三方权益而产生的一切后果，
   由使用者自行承担。

7. **权利通知。**
   本仓库只包含自行编写的源代码、测试与对**公开文件格式**的技术分析，不包含任何受版权保护的
   音频、歌词、封面，也不包含任何第三方程序的代码或二进制文件（`ref/` 目录中的参考实现
   仅用于本地差分测试，已被 `.gitignore` 排除，不在仓库内）。
   若权利人认为本项目内容侵犯其合法权益，请通过 Issue 联系，会及时处理。

8. **未成年人请在监护人知情的情况下使用。**

如果你不同意上述任何一条，请不要使用本项目。

---

## 许可证与链接

* [MIT License + Additional Terms（许可证正文为英文）](LICENSE) —— Copyright (c) 2026 近江汐莉
* 英文版说明：[README.en.md](README.en.md)
* 项目源码：<https://github.com/xiaomu4326/MusicDownload>

