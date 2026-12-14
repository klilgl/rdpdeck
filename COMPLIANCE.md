# 第三方二进制合规说明（FFmpeg / GPLv3）

本文件说明 RdpDeck **发布包**（`RdpDeck-*-win-x64.zip`）里随附的 FFmpeg 运行时
DLL 的许可状况，以及分发者（本项目的发布者）履行的 GPLv3 义务。源码仓库本身
**不包含**这些二进制（见 `.gitignore`）。

RdpDeck 自有代码仍然是 **MIT**（`LICENSE`）。GPLv3 只覆盖随包分发的 FFmpeg
二进制及其对应源码，不改变 RdpDeck 源码的许可；两者只是并列放入同一个发布包
（GPLv3 §5 末段 "aggregate" 条款）。

---

## 1. 随包的是哪个 FFmpeg 构建

| 项目 | 值 |
|---|---|
| 文件 | `native/runtime/avcodec-63.dll`、`avformat-63.dll`、`avutil-61.dll`、`swscale-10.dll`、`swresample-7.dll` |
| 版本资源 | `ProductVersion = 9.1-full_build-www.gyan.dev`，`FileVersion = 63.24.100` |
| 构建提供者 | [gyan.dev FFmpeg builds](https://www.gyan.dev/ffmpeg/builds/) |
| 许可 | **GPLv3** |

依据 [gyan.dev/ffmpeg/builds](https://www.gyan.dev/ffmpeg/builds/) 的官方说明：

> "All builds are 64-bit, static and licensed as GPLv3; the release full
> variant is also available as a shared build with development files."

即：gyan.dev 的主构建（essentials / full，含 shared 变体）全部为 **GPLv3**；
只有其 tools 补充工具包是 LGPLv3。发布包里的 `*_dll` 属于 full 系列的 shared
构建，因此按 **GPLv3** 分发，而不是早期文档误写的 LGPL。

> 本项目**没有修改** FFmpeg 源码，使用的是 gyan.dev 提供的原样构建
> （GPLv3 §5 要求：未修改则无需声明修改，也不必提供修改说明）。

---

## 2. 对应源码（Corresponding Source）

FFmpeg 9.1（"Gauss"）release 构建对应的上游 commit：

```
74e4393595cf2b5857f0da925c4e0dd74ea306e5
```

获取方式（任选其一，均为上游官方渠道）：

- 官方签名源码包：<https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz>
  （签名 `.asc` / `.pq.asc` 同目录；公钥 <https://ffmpeg.org/ffmpeg-devel.asc>）
- GitHub 按 commit 归档：
  <https://codeload.github.com/FFmpeg/FFmpeg/zip/74e4393595cf2b5857f0da925c4e0dd74ea306e5>
- Git：`git clone https://git.ffmpeg.org/ffmpeg.git && git checkout 74e4393`

**构建脚本与外部库清单**：gyan.dev 的每个构建包内都带有 `README.txt`，其中列出
该构建完整的 `configure` 参数与所有外部库版本（GPLv3 §1 要求的 "控制编译与安装
的脚本"）。该文件随对应构建包分发，可从
<https://www.gyan.dev/ffmpeg/builds/> 或历史归档
<https://www.gyan.dev/ffmpeg/builds/packages/> 获取；需要时也可按下节联系方式索取。

full 构建静态链接了 libx264、libx265 等 GPL 外部库。这些库的源码获取方式同样
记录在上述 `README.txt` 中，并可按上游项目主页获取；如无法自行获取，按下节方式
向本项目索取。

---

## 3. 书面要约（GPLv3 §6b）

发布者承诺：**自本发布包发布之日起至少三年内**（且不短于为该版本提供支持或备件
的期间），向任何持有本软件目标代码副本的第三方，提供上述 FFmpeg 对应源码
（含构建所需的 `README.txt` / configure 信息）的**机器可读副本**，收费不超过
实际执行源码分发的物理成本。

索取方式：在 <https://github.com/klilgl/rdpdeck/issues> 提出（标题注明
"FFmpeg source offer"），或通过仓库 README 中的联系方式。

> 说明：gyan.dev 本身不提供 §6b 式书面要约，只提供指向精确 commit 的源码指引，
> 因此不能依赖 GPLv3 §6c 的"转交要约"途径；本要约由 RdpDeck 发布者自行作出。
> 上游构建问题可联系 `builds@gyan.dev`。

---

## 4. 许可证全文

GPLv3 全文随本仓库与发布包提供：`LICENSE-GPLv3.txt`
（原始来源 <https://www.gnu.org/licenses/gpl-3.0.txt>，逐字复制未经修改）。

---

## 5. 接收者须知

- 你可以再分发这些 FFmpeg DLL，但必须同样遵守 GPLv3：随附许可证全文，并提供
  或书面承诺提供对应源码。
- RdpDeck 自有代码（MIT）与 FFmpeg（GPLv3）是两个独立的作品；把 RdpDeck 的
  MIT 代码与这些 DLL 一起分发时，MIT 部分**不会**被 GPLv3 传染（§5 aggregate）。
  但若你把 RdpDeck 源码与 FFmpeg 静态链接成一个单一二进制，则该二进制整体受
  GPLv3 约束。
- 本项目**不随包分发**任何微软二进制（`termsrv.dll`、Windows 更新包）。

---

## 6. 想避免 GPLv3？自己构建一个 LGPL 版 FFmpeg

如果你只再分发解码能力、不需要 x264/x265 等 GPL 组件，可以自建一个最小
**LGPL** 共享库构建来替换 `native/runtime/` 里的 FFmpeg DLL：

```bash
./configure --enable-shared --disable-static --disable-programs \
            --disable-doc --disable-everything \
            --enable-decoder=h264 --enable-decoder=aac \
            --enable-parser=h264 --enable-parser=aac \
            --enable-swscale --enable-swresample --enable-protocol=file
make -j
```

（`--disable-everything` + 只开 RDPGFX 实际用到的解码器；不加 x264/x265 等 GPL
组件即保持 LGPL。具体开关以 FreeRDP 实际编解码需求为准。）

这样做同时能把 `avcodec-63.dll` 从约 97 MB 降到十几 MB。
替换后请同步更新 `NOTICES.md` 与发布说明中的许可表述。
