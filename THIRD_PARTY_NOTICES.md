# 第三方组件与分发说明

**项目的非商用限制仅适用于项目自有内容，不能限制第三方组件按其原许可证授予的权利。** 以下组件不改用 PolyForm Noncommercial。

| 组件 | 固定版本 | 许可与用途 |
| --- | --- | --- |
| pypdfium2 / PDFium | 5.14.0 | Python 绑定选择 BSD-3-Clause；PDFium 及其依赖保留轮包中的 BSD、Apache、MIT、FTL 等原声明，用于 PDF 与 PDF 兼容 AI。 |
| resvg_py / resvg | 0.5.0 / 0.48.1 | MIT 包装；resvg 0.48.1 选择 MIT（该版为 MIT/Apache 双许可），用于静态 SVG。 |
| Pillow | 13.0.0 | HPND/PIL 及随附依赖许可，用于图片和字体样张。 |
| imagecodecs | 2026.11.11 | BSD-3-Clause；用于 OpenEXR、JPEG XL、JPEG-LS、JPEG XR 和 Procreate 的压缩瓦片。随包保留 libjxl、OpenEXR、CharLS、JXRLIB、LZ4 和 lzokay 等上游声明。 |
| jxl-oxide | 0.12.6 | MIT 或 Apache-2.0；随包 Rust 动图解码器用于解析 JPEG XL 的帧、时长和循环。间接依赖与许可文本存于解码器旁的 `build.json` 和 `licenses`。 |
| craft-affinity | 0.1.0（5b39b00） | MIT 或 Apache-2.0；随包 Rust 解码器用于 Affinity 工程的图层目录和部分像素图层。依赖版本与上游许可文本存于解码器旁的 `build.json` 和 `licenses`。 |
| figstudio-fig / figstudio-render | b6dcd62 | Apache-2.0。随包 Rust 解码器用于读取 Figma 本地副本的页面、画板和保存的资源。依赖版本与许可文本存于解码器旁的 `build.json` 和 `licenses`。 |
| Paged IDML 排版器 | v0.48.0（529767d） | MPL-2.0。随包 Rust 程序使用未经修改的上游排版代码绘制 IDML 页面。依赖版本与许可文本存于解码器旁的 `build.json` 和 `licenses`。[上游对应源码](https://github.com/paged-media/core/tree/529767d1c4b24e0d5acfe1b3f231cb0054a2bfbc) |
| rawpy / LibRaw | 0.28.0 / 0.22.2 | 包装 MIT，LibRaw 选择 LGPL-2.1-or-later，使用独立可替换的动态库；不包含 GPL demosaic packs。 |
| NumPy | 2.3.5 | BSD-3-Clause 及随附数学库声明。 |
| FontTools / Brotli / pypinyin | 4.61.1 / 1.2.1 / 0.55.0 | MIT / MIT / MIT。 |
| psd-tools / py-aep | 1.27.0 / 0.21.0 | MIT。用于 Photoshop 合成预览和 After Effects 工程结构读取。 |
| attrs / PyYAML / uharfbuzz | 26.1.0 / 6.0.3 / 0.57.0 | 保留轮包许可及 HarfBuzz 声明。 |
| trimesh | 5.2.2 | MIT。用于读取 OBJ、STL、PLY、glTF 和 GLB 网格几何。 |
| DracoPy / Draco | 2.2.0 / 随轮包版本 | Apache-2.0。用于解码 glTF 的 Draco 压缩几何。 |
| ezdxf / pyparsing / typing_extensions | 1.4.5 / 3.3.3 / 4.16.0 | MIT / MIT / PSF。用于读取和绘制 DXF，随包保留轮包许可。 |
| LibreDWG | 0.14 | GPL-3.0-or-later。独立命令行程序读取 DWG 并写出标准 DXF，程序旁随附上游完整源码、COPYING 与校验记录。 |
| OpenUSD / mapbox-earcut | 26.11 / 2.1.0 | 使用随轮包提供的 Tomorrow Open Source Technology License 1.0、依赖声明及 ISC 许可，用于 USD 场景读取与多边形剖分。 |
| meshopt / meshoptimizer | 0.7.0 / 1.3 | Rust 绑定选择 MIT，C++ 库使用 MIT。用于解码 glTF 的 Meshopt 压缩缓冲。依赖版本与许可文本随解码器分发。 |
| Basis Universal / Zstandard | `basisu_c_sys` 0.9.1 对应的源码快照 | Basis Universal 使用 Apache-2.0，Zstandard 选用其随附 BSD 许可。仅编译快照中的 C/C++ 解码器，用于 glTF 的 KTX2 贴图。源码来源、SHA256 与许可文本随解码器分发。 |
| ufbx | 0.23.2 | 选择 MIT。用于预览 FBX 网格和内嵌素材。源码来源、SHA256 与许可文本随解码器分发。 |
| HTTPX | 0.28.1 | BSD-3-Clause，用于可取消的流式模型请求。随附依赖的许可证保留在各自的 wheel 元数据中。 |
| FFmpeg（独立程序） | 9.1 | LGPL-2.1-or-later；从官方源码自编译，禁用 GPL、nonfree 和 version3，使用系统 H.264 编码器；未静态链接到本项目程序。 |
| dav1d | 1.5.3 | BSD-2-Clause。随 FFmpeg 编译，用于 AV1 软件解码。原许可与源码压缩包保存在同一组件目录。 |
| CPython / Electron | 发行脚本所固定的版本 | PSF / MIT 及 Electron 随附 Chromium 等第三方许可。 |
| wxPython / wxWidgets | 4.3.2 / 3.3.4 | wxWindows Library Licence；用于原生桌面控件。 |
| PyInstaller | 6.22.3 | GPL-2.0-or-later，包含允许分发构建应用的特别例外。 |

发行包保留各 wheel 的 `.dist-info` 许可目录、FFmpeg 的 LGPL 正文和上游声明、CPython 与 Electron 自带许可。PDFium 的构建许可在其 dist-info 的 `licenses/data/` 目录。

## 对应源码

每次公开发布必须同时提供 `third-party-sources-<版本>.tar.xz`，其中含与分发版本匹配的 FFmpeg 9.1 官方源码、rawpy 0.28.0（包含 LibRaw 源码）及 LibRaw 0.22.2 官方源码，以及来源 URL、SHA256 与本项目构建脚本。所有第三方源码仍按其原许可提供，不适用本项目的非商用限制。

随包 FFmpeg 使用 ProRes RAW SDR 预览补丁，Windows 版本还使用 Media Foundation 软件编码线程补丁。随包的上游源码原档、`prepare_ffmpeg.py`、`ffmpeg_raw_preview.h` 和 `vendor/<架构>/ffmpeg/build.json` 中的配置记录可用于重建。LibRaw 可使用同 ABI 的自行编译库替换，保留相应接口与原声明即可。允许为调试这类 LGPL 组件的修改而按上游许可进行必要的逆向工程；本项目许可不限制上游授予的权利。

## 1.4.0 移除的组件

发行包不包含 PyMuPDF、MuPDF 或 Ghostscript。PDF/SVG 已替换渲染器。纯 PostScript、缺少内嵌预览的 EPS/AI 及 XPS 不再提供完整渲染；请用原制作软件导出 PDF/SVG 或带预览的 EPS。未修改任何原素材。

## 上游

- https://github.com/pypdfium2-team/pypdfium2
- https://github.com/linebender/resvg/tree/v0.48.1
- https://github.com/baseplate-admin/resvg-py
- https://github.com/letmaik/rawpy
- https://www.libraw.org/
- https://ffmpeg.org/
- https://www.videolan.org/projects/dav1d.html
- https://github.com/tirr-c/jxl-oxide
