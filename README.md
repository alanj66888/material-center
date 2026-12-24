# 素材中心 · Material Center 1.4.0

直接连接已有本地或 NAS 素材文件夹，保留目录结构，浏览、预览、检索和归类，无需上传素材。

**源码公开，欢迎非商业用途的共创。本项目不是允许商业使用的 OSI 开源项目。** 自有代码、文档与项目方提供的图标按 [PolyForm Noncommercial 1.0.0](LICENSE) 提供。未经许可，不授权用于收费售卖、商业服务、商业剪辑接单，以及公司/工作室的内部生产、经营或商业研发。具体权利以 LICENSE 为准。第三方组件保留各自许可证，见 [第三方声明](THIRD_PARTY_NOTICES.md)。

## 原生桌面版（开发预览）

Windows x64 桌面使用 [Microsoft WinUI 3](https://learn.microsoft.com/zh-cn/windows/apps/winui/winui3/) 与 C# / XAML 绘制界面。支持原生文件夹选择器、系统主题、右键菜单、跨应用拖放、缩略图与列表。关闭「含子文件夹」时，中央浏览区直接列出当前范围内的子目录，含空目录。右侧可播放音视频，F11 切换全窗口播放。左右分栏、目录和标签区的分隔比例、卡片字段、缩略图大小和应用图标都随工作区保存。重启会按原素材恢复滚动位置和有效选择，即使新素材改变了排序。滚回最近浏览的位置会复用已解码的缩略图。索引、收藏、预览缓存和 NAS 共享标签沿用现有数据和协议。请先退出旧桌面版再打开新版。

WinUI 网格和列表中，单击选中素材，双击打开应用内快速预览。按 Enter 或选择右键菜单中的「打开原文件」可用系统默认程序打开原素材。右键可试听音频、复制原文件、复制路径和重命名。同一文件夹内单选或多选后，「显示更多选项」会对所选文件打开 Windows 文件菜单。跨目录多选可按源文件夹打开系统菜单，也可用 Ctrl+C 一次复制全部选中项。快速预览可用方向键连续换片，已有封面会立即显示。视频开播后会短暂准备浏览方向上的下一条视频，切换时可直接播放已就绪的下一条，或接着读取它正在生成的分段。连续切换时优先准备最终停留的素材。

Windows 兼容播放会根据可用逻辑处理器数和本机缓存的素材编码信息分配解码线程。高分辨率 HEVC 在至少 32 个可用逻辑处理器的设备上使用 6 个解码线程，普通视频的兼容解码仍按可用处理器数使用 1 或 2 个线程。安装在机械盘且本机用户缓存位于固态盘时，详情、缩略图和兼容播放可以共用经校验的随包解码器副本，视频仍从原路径读取。封面读取和快速预览可与播放并行。

在 Windows x64 上安装 .NET 10 SDK，并在原生 Python 3.14 虚拟环境中执行：

```powershell
python -m pip install --only-binary=:all: -r desktop/requirements-native.txt
python packaging/build_winui.py
python packaging/smoke_winui.py --executable releases/native/winui-x64/MaterialCenter/MaterialCenter.WinUI.exe
```

启动 `releases/native/winui-x64/MaterialCenter/MaterialCenter.WinUI.exe`，分发时请保留整个目录。自动构建的 Windows 和 Apple Silicon 包附带 FFmpeg、构建记录和对应源码，直接支持视频缩略图、滑动预览和兼容播放。常见音视频由系统播放器直接解码，需要兼容处理的视频按段送给播放器。已完成的分段缓存可复用。本地分发前可用 `python packaging/build_winui.py --require-media` 检查随包解码器，随包 FFmpeg 使用 dav1d 在无 AV1 硬解时解码。Windows x64 组件可在装有 MinGW-w64、make、nasm、Meson、Ninja 和 pkg-config 的 Linux 上运行 `python3 packaging/prepare_ffmpeg.py win-x64` 准备。开发构建也可以使用系统 FFmpeg 或 `SUCAIYU_FFMPEG`。

冒烟测试使用本机 FFmpeg 生成隔离样片。`--stream --bundled-media` 验证程序只用随包解码器完成边解码边播、定位、取消和缓存复用。`--large` 验证 12 万项浏览，`--covers` 验证缩略图复用，`--grid-cache unc` 验证整库缩略图缓存、快速跳转和离线重启，`--resume-view` 验证重启后恢复浏览位置，`--unc` 验证本机 SMB 共享协作。

Windows 支持用 UNC 路径、映射盘和 `smb://` 链接连接 NAS。同一个共享目录复用原索引、当前打开的位置和未保存的标签草稿。首次连接或在离线提示中点「重试连接」时，若共享要求认证，由 Windows 打开登录窗口。`--share-addresses` 通过本机 SMB 和临时映射盘验证地址复用，`--share-login` 使用模拟登录结果验证取消登录、账号冲突和重连后保存标签草稿。

### Apple Silicon Mac 和上一版 Windows 桌面端

这一版用 wxWidgets 的桌面控件，运行时不加载网页、Electron 或 WebView。目标为 Windows x64 和 Apple Silicon（M 系列）macOS 14+，使用各系统的文件夹选择器、菜单、剪贴板和文件拖放。

Windows 界面按 Windows 11 的 Fluent 设计整理为命令栏、导航、素材列表和预览详情；主题跟随系统，开启对比度主题时采用系统配色。Mac 使用系统菜单和窗口原生工具栏，macOS 26 及以上由系统绘制新版控件外观。

原生版支持连接和重扫文件夹、连续滚动、网格与列表切换、搜索筛选、收藏和编辑共享标签。重启会记住展开的目录、分栏宽度和缩略图大小。可以从网格空白处拖出选择框，按住 Ctrl/⌘ 则追加到已有选择；也可以用 Shift 连选或 Ctrl/⌘+A 选择当前结果（最多 5,000 项）。选中后可批量添加标签、复制路径、把原文件拖到剪辑或设计软件，或移入回收站。Mac 也可以从 Finder 把本机或 NAS 文件夹直接拖到素材中央区，已索引的目录会直接打开。左侧「回收站」可搜索、预览并还原选中素材，原位置的同名文件不会被覆盖。

Mac 首次连接可直接输入 SMB 地址，例如 `smb://NAS/素材库`，由 macOS 处理登录。应用记住共享地址，启动时先静默尝试恢复，需登录时可在原素材库点「重试连接」。用 `python packaging/smoke_native.py --smb-connect` 模拟挂载位置变化和重启恢复，Windows 上可加 `unc` 让索引通过本机 SMB 读写。

WinUI 和 SwiftUI 桌面版双击素材可打开快速预览，左右键沿当前结果切换素材。右侧可直接播放选中的音视频，右键可打开原文件、在系统中定位或复制路径。拖动主窗口的分隔线可调整两侧栏宽度、目录和标签区比例，以及预览和详情区高度。在视频封面上左右移动可看不同时间的画面。Windows 的普通图片封面以短动效显示，系统关闭动画时立即显示。

原生端在后台为在线素材库准备小尺寸缩略图，底部显示缓存进度。首次缓存后，跳转到尚未浏览的文件夹和离线浏览都可直接读取本机磁盘上的缩略图。用 `python packaging/smoke_native.py --thumbnail-cache` 验证，也可在 Windows 加 `unc` 使用本机 SMB 共享。

右侧详情显示尺寸、时长、视频编码、修改时间和原路径，支持的字体与文档还会显示字体或页面信息。网格底部的「显示信息」可切换文件名、格式、标签、大小、尺寸和时长，重启后保留选择。媒体信息按需读取并复用缓存，普通浏览不遍历整库媒体。

标签可以直接在右侧输入，回车保存，或从「…」选择已有标签；Esc 撤销当前草稿。切换素材、后台同步和保存失败不会清空未保存的输入。多选时使用同一输入框批量追加，保留各素材已有标签。右侧收藏按钮更新个人收藏，目录离线时也可使用。

左侧「查找文件夹」只筛目录，保留匹配项的上级目录和当前浏览位置；上方搜索框搜索当前范围内的素材。浏览区的后退、前进和上一级按钮可沿目录与筛选历史导航，位置栏「…」可直接跳到上级目录。Windows 快捷键为 Alt+←、Alt+→、Alt+↑，Ctrl+Shift+F 聚焦目录查找。当前会话会恢复历史位置的筛选、滚动和有效选中项。

选中单个视频或音频后，可直接用右侧的播放、进度和音量控件，切换素材或打开大预览时停止侧栏播放。当前页已经显示过的缩略图留在内存，滚回去不用重读；已有的本机缩略图成批加载，并提前读取相邻区域。首次生成未缓存的缩略图仍会读取素材。

用原生 Python 3.14 创建并激活虚拟环境。在 Windows 上构建 WinUI 版：

```sh
python -m pip install --only-binary=:all: -r desktop/requirements-native.txt
python packaging/build_winui.py
python packaging/smoke_winui.py
```

Windows 应用位于 `releases/native/winui-x64/MaterialCenter/MaterialCenter.WinUI.exe`。运行时需要保留同目录的依赖。

在 Apple Silicon Mac 上选用带 macOS 26 SDK 的 Xcode，再构建 SwiftUI 和 AppKit 版：

```sh
python -m pip install --only-binary=:all: -r desktop/requirements-native.txt
python packaging/prepare_ffmpeg.py mac-arm64
python packaging/build_native.py --require-media
python packaging/smoke_macos.py
```

Mac 应用位于 `releases/native/mac-swiftui-arm64/MaterialCenter.app`。构建会核验主程序和随包素材服务均为 arm64，并校验签名。新应用继续读同一份本机素材索引，首次打开会读取旧版的工作区偏好，随后将浏览状态保存到独立的 SwiftUI 工作区。旧 wxPython 测试可以使用 `build_native.py --legacy-wx` 和 `smoke_native.py`。

原生工作区的布局、数据分工、Web 功能对齐和验收顺序见[原生工作区与 NAS 素材库设计](docs/native-workspace.md)。用 `python packaging/smoke_native.py --continuous` 验证 12 万项的连续滚动与缩放。用 `--workspace` 在单台机器验证重启和离线恢复。Mac 原生端会恢复当前目录的搜索、筛选、滚动位置和选中素材，用 `--resume-view` 验证列表和缩略图视图在排序位置改变后仍能找回原素材。用 `--source-watch` 验证 Mac 客户端的目录自动更新。Windows 上可加 `unc` 通过本机 SMB 测试，验证外部改名、批量新增与重连补查。

## 安装旧版

从 [GitHub Releases](https://github.com/alanj66888/material-center/releases) 下载：

- **Mac**：Apple M 系列，macOS **13 或以上**。DMG 打开后将应用拖入 Applications。
- **Windows**：Windows 10/11 x64。安装 ZIP 解压后运行其中的 EXE 向导。

先退出旧版再更新。资料库目录继续沿用旧名称以保留索引、收藏和标签：Mac 为 `~/Library/Application Support/素材屿`；Windows 为 `%APPDATA%\素材屿`。卸载程序不删除原素材或资料库。备份时退出应用，复制整个资料库目录。

程序未进行商业发行者签名。Windows 实机安装、显示效果与真实 NAS 双机并发仍需实际环境验收。

## 旧版功能

- 连接已有目录，关闭“显示子文件夹素材”时显示直属文件夹与素材，支持空文件夹。
- 搜索名称/路径/标签，收藏、批量标签，文件夹名称与数量排序。
- 视频缩略图左右滑动定位，双击预览自动播放，下方切换附近素材；音频单击试听。
- 选择展示时长、大小、尺寸；左右侧栏和目录/标签区域可拖动调整。
- 素材区空白处拖动框选，靠近边缘自动滚动；Shift 跨页连选，Ctrl/⌘ 追加选择；单次最多选择 5000 项。
- 可预览的临时回收站，支持还原。移入回收站会移动实际文件；还原不覆盖同名文件。如果共享盘无法安全地放回文件，素材会留在回收站。永久删除需明确确认。
- Windows 和 macOS 识别到 NAS 网络卷后会自动启用共享标签，需对素材库的隐藏管理目录有写权限。新库索引提交或共享盘重新连接时，后台立即检查共享标签，素材列表可以同时浏览。收到共享标签目录的变更通知后也会立即同步，并保留约 2 秒的定期检查来补齐漏报。实际延迟取决于 NAS，收藏仍在本机。
- 跟随系统/浅色/深色外观和运行中图标选择。安装图标固定为蓝紫版本。
- 桌面版可拖缩略图到文件管理器或支持的剪辑软件。Mac 既有原文件拖放经过用户验证，Windows 仍需实机验收。

## 设计稿预览

PDF 和保存了 PDF 兼容数据的 Illustrator 多画板文件，可在右侧预览和快速预览中逐页查看，也可输入页码或画板编号直接跳转。关闭兼容选项的 Illustrator 工程可显示保存时内嵌的作品缩略图。Windows 或 Mac 本机安装了 Illustrator 时，可点「生成画板预览」查看完整画板。首次使用时，macOS 会请求允许素材中心控制 Illustrator。生成的画板和已查看的页面保存在本机，素材库离线时仍可打开。

DXF 图纸支持文本和二进制版本。检查器和快速预览可以按名称切换模型空间与图纸布局，包括图纸视口中的二维模型。图纸样式缺少东亚字符时，会尝试使用系统上有相应字形的字体。已浏览的布局与缩略图缓存可离线打开。内置预览适用于 32 MiB 以内的图纸，外链图片显示占位框，外部参照及三维实体的完整显示由 CAD 软件处理。

桌面版可使用随包的 LibreDWG 预览 DWG 的二维图纸。转换器从原位置读取图纸，以原版本导出 DXF 到本机预览缓存，同版本的后续预览可复用。DWG 原件与转换结果适用上述文件大小上限。本地打包前运行 `python packaging/prepare_libredwg.py win-x64` 或 `python packaging/prepare_libredwg.py mac-arm64` 准备转换器和源码。

3MF 可查看打印场景中的模型、组件、三角面和不同观察角度。支持包内分开的模型部件、实例变换、基础材料色、色组与 PNG／JPEG 贴图。相同坐标与采样方式的多层贴图可叠加到单色底材或色组上。网格有内嵌封面时优先使用封面，已打开的视角可离线查看。打印切片、刀路和切片软件的专有设置需要原应用处理。

USD、USDA、USDC 和 USDZ 支持网格缩略图、三角面详情与切换观察角度。预览合成素材库内的相对图层引用，支持场景变换、可见性、实例化引用和基础色。USDZ 另支持包内 PNG/JPEG 底色贴图。带骨架、混合形状、变换或网格点关键帧的场景可在时间轴上播放和定位。Windows 在预览会话中暂存参与合成的模型图层，贴图按需从包内读取，原文件在播放期间仍可重命名。已查看的视角与画面可从本机缓存打开。

PSD、PSB 和使用 Photoshop 文档结构的 PDD 可查看合成图、尺寸、位深和色彩模式。桌面端通过「图层」按需浏览图层顺序、分组和隐藏状态，选择有画面的图层即可查看透明预览。合成图按区段直接读取。超大画布可从 RAW、RLE、ZIP 和带预测的 ZIP 合成区生成缩小预览。RAW 和 RLE 按行读取，ZIP 分段解码。超出预览预算时可使用已保存的 JPEG 或旧版未压缩缩略图。图层列表跳过像素数据，选择图层后按文件偏移读取所需通道，每次预览最多读取 128 MiB 的压缩通道。已加载的列表和画面可离线查看。Krita、OpenRaster、Sketch 和 Adobe 动态图形模板 MOGRT 可查看文件中保存的合成图或缩略图。

Photoshop 模板 `.psdt` 可使用相同的合成图和图层预览。Illustrator 模板 `.ait` 可翻阅保存的 PDF 兼容画板，缺少兼容画板时可显示内嵌缩略图，或通过本机 Illustrator 生成预览。IFF 位图、SGI（含 RGB、RGBA、BW）、PCX、PAM、PNM 系列和 PFM 可作为图片筛选并预览，其中 PFM 使用普通屏幕色彩范围。

Krita 的 `.kra` 和 OpenRaster 的 `.ora` 可在检查器与快速预览中打开「图层」，查看分组和隐藏状态，按需打开保存的像素、SVG 和适用的像素蒙版。单层预览保留画布位置及像素透明度，合成图使用文件中已经保存的渲染结果。网格优先读取文件内的小缩略图，浏览过的图层列表和画面可离线查看。Krita 浮点/HDR 图层、实时滤镜和动画时间线可通过原应用查看。

Sketch 的 `.sketch` 先显示工程保存的封面。检查器和快速预览可按页面和名称选择单独的画板或组件，也可输入编号跳转。画板按需绘制，支持常见路径、填充、渐变、内嵌图片、文字和可解析的组件实例。浏览过的画板及列表保存在本机，可在 NAS 离线时查看。文字使用本机字体，复杂布尔形状、混合效果和完整原型交互可通过原应用查看。

Adobe XD 的 `.xd` 可在检查器和快速预览按名称或编号打开画板。打开目录时读取工程保存的索引，选择画板后绘制本地矢量、嵌入图片、文字、遮罩、渐变和可解析的组件实例。没有独立画板的部分旧工程可打开自由画布。已看过的画板可离线查看。缺失的字体、工程外引用和完整原型交互由 Adobe XD 处理。

Figma 本地副本 `.fig` 支持在检查器和快速预览翻阅整页及单独画板。网格优先使用内嵌封面，打开画板时按需读取包里的图像资源。已查看的画面可离线打开。文字使用本机字体，云端素材、在线着色器与原型交互需在 Figma 内查看。手动构建原生包时，在对应系统用 `python packaging/prepare_jpegxl.py win-x64 --decoder fig` 或 `python packaging/prepare_jpegxl.py mac-arm64 --decoder fig` 准备随包解码器。

CorelDRAW 的 CDR／CDT 支持网格封面和翻阅文件内保存的页面预览。支持 ZIP 文档包内的 PNG／BMP，以及旧版 RIFF 文件内保存的位图。预览直接读取所需位图，已浏览的页面可离线查看。无预览数据的工程可以打开原文件，或在同目录保存 `工程.cdr.preview.png`。

InDesign 的 INDD 和 INDT 模板可在右侧和快速预览中翻阅文件内保存的页面。IDML 可用随包排版器直接绘制首页并逐页查看，支持母版、文字、矢量形状、内嵌图片和同一素材库已索引的链接图片。工程原路径找不到时，会尝试工程旁的 `Links` 目录及同目录素材。首次打开时登记链接，选中工程时监听对应文件。换图后会刷新预览并保留当前页，已生成的页面可离线查看。文字使用本机字体，丢失或库外的链接显示占位。Windows 或 Mac 本机装有 InDesign 时，也可用原应用生成完整页面预览。首次调用 InDesign 时，macOS 会请求自动化权限。在 InDesign 的文件处理设置中可选择保存预览的页数和大小。

手动构建原生包时，在对应系统用 `python packaging/prepare_jpegxl.py win-x64 --decoder idml` 或 `python packaging/prepare_jpegxl.py mac-arm64 --decoder idml` 准备随包排版器。HEIC／HEIF、DPX 单帧和 Radiance HDR 可在图片预览中查看，HDR 使用普通屏幕预览。

H.264（`.h264`）、HEVC（`.h265`、`.hevc`）、H.266／VVC（`.266`、`.h266`、`.vvc`）、MPEG-2 裸流（`.m2v`）、IVF 和 AV1 OBU 可生成首帧缩略图，并通过兼容流播放。原文件的时间戳和时长取决于封装。MP2、E-AC-3、WavPack 和 TTA 可走兼容音频预览。现有素材库升级时自动补齐这些格式的分类。

原生版可预览 OpenEXR、JPEG XL、JPEG-LS 和 JPEG XR（含 WDP、HDP）。OpenEXR 线性颜色映射到普通屏幕，可查看第一部分的 RGB／亮度画面；Deep EXR 需要合成软件。

GIF、动画 WebP、APNG、AVIF 和 JPEG XL 可在原生预览中按需播放。GIF 使用原始动画数据。其余格式以全彩 PNG 帧缓存播放，保留预览分辨率下的半透明和每帧时长。已缓存的动图可以离线播放。原生发布前使用本机 Rust 工具链运行 `python packaging/prepare_jpegxl.py win-x64` 或 `python packaging/prepare_jpegxl.py mac-arm64` 准备随包解码器，两个命令分别在对应系统上运行。

桌面端可在 AEP、AET 和 AEPX 的「合成与图层」查看合成尺寸、帧率、时长、图层入出点及引用路径，也可进入预合成。本机装有 After Effects 时，可选择合成内帧号并点「预览画面」，由 Adobe 渲染器生成该帧。已浏览的时间线与已生成的画面保存在本机，离线时也能查看。也可将已导出的 PNG 放在工程旁，例如为 `片头.aep` 保存 `片头.aep.preview.png`。

「播放合成」使用本机 After Effects 生成完整合成，再转换为桌面播放器可用的 MP4，保留 Adobe 输出中的音轨。工程和引用素材直接从原位置读取。生成期间可转入后台，完成后再次点击会从本机播放缓存，NAS 断开也可播放已生成的合成。引用素材单独更新后，可以用播放入口旁的刷新按钮重新生成。

Premiere Pro 工程可展开「序列与轨道」，切换序列、单独查看视频或音频轨道、进入嵌套序列。片段会显示在序列中的位置、源入出点和引用路径，有转场、变速或停用状态时也会显示。本机安装了 Premiere Pro 时，可从序列选择帧号并点「预览画面」。素材中心用本机临时工程生成所选帧，直接读取源素材。正在编辑的 Premiere Pro 会话需先退出。已打开的时间线和已经生成的帧可离线查看。

达芬奇 Resolve 的 `.drp` 可查看工程内嵌封面、切换时间线、筛选视频和音频轨道，并进入工程里的 Fusion 或复合片段。在 `.dra` 归档文件夹内可直接选中 `project.drp` 查看。封面和已打开的时间线可离线查看。需要看合成效果时，可播放同目录的渲染视频或在达芬奇打开原工程。

点「播放序列」可生成所选序列的 H.264/AAC 本机预览，生成期间可切换素材，回到序列后可继续等待或播放已生成的版本。已缓存的序列也可离线播放。引用素材更新后，可通过「播放序列」的右键菜单重新生成。

Final Cut Pro 的 FCPXML 交换文件可查看主故事线、连接片段、素材路径和角色，也可打开复合片段或切换多机位角度，展开查看标记及备注。遇到 `.fcpxmld` 导出包时，进入目录后选择其中的 `Info.fcpxml`。浏览过的故事线可离线打开。

After Effects、Premiere Pro 和 Final Cut Pro XML 可播放工程旁的 MP4、MOV、M4V、MKV、WebM、MXF、AVI 和 MPEG 预览。例如将 `片头.aep.preview.mxf` 放在工程旁，即可在预览栏播放。MOGRT 使用模板内嵌的预览视频。没有静态封面时会显示视频首帧。相邻预览文件被替换或移除时，索引更新后会刷新对应工程的缩略图。

Adobe Animate 的 ZIP 结构 `.fla` 和同目录带有 `DOMDocument.xml` 的 `.xfl` 可以查看舞台尺寸、帧率、场景名、层数和帧数，并按场景预览保存的起始帧。支持纯色和线性／径向渐变矢量、静态图层遮罩、普通文字、符号透明度，以及平铺或裁切的位图填充。预览可读取工程中的原始 PNG／JPEG，或常见的内嵌 JPEG 和无损位图数据。松散 XFL 从同目录下已索引的 `LIBRARY` 和 `bin` 读取资源，索引更新后按资源版本刷新预览。预览使用本机字体。复杂特效、图库外部依赖和旧版 Flash 工程可在原应用查看，也可通过 `工程.fla.preview.png`、`工程.xfl.preview.mov` 等相邻文件查看已输出的画面。

Animate 场景可打开「关键帧」查看工程保存的帧号。选择后按需绘制舞台，已经打开的关键帧和目录可离线查看。图形符号根据其播放模式和起始帧显示相应的符号帧，完整补间和运行时效果可通过 Animate 或已导出的预览查看。

Blender 的 `.blend` 可查看保存的封面、文件版本和压缩类型。支持未压缩、gzip 和 Zstandard 工程。需要查看完整场景时，可通过「打开原文件」进入 Blender。工程没有保存封面时，也可以在旁边放置 `.preview.png` 或 `.preview.mp4`。

Cinema 4D 的 `.c4d` 可显示随工程保存的 JPEG 封面。封面用于网格、文件夹、详情和快速预览，并缓存在本机供离线查看。已经渲染的视频可放在工程旁，例如 `场景.c4d.preview.mov`，从预览栏直接播放；工程缺少封面时会用视频首帧。可以通过「打开原文件」在 Cinema 4D 查看完整场景。

GIMP 的 `.xcf` 可查看画布、文件版本、色彩模式和位深，也可单独打开图层，包括隐藏图层。支持常见 RGB、灰度和索引色瓦片，以及未压缩、RLE 和 zlib 数据。可用的画布、图层目录和已打开的单层预览缓存在本机。复杂混合模式、可见图层组、滤镜、特殊色彩配置和大型画布可由本机 GIMP 3 渲染，也可放置 `工程.xcf.preview.png` 作为封面。

Clip Studio Paint 的 `.clip` 可直接显示工程保存的合成图、画布尺寸、DPI、图层分组和隐藏状态。带有可读取像素数据的图层可以单独查看原始图层像素。需要查看实时蒙版、矢量或动画时间线时，可用「打开原文件」进入 Clip Studio Paint。已浏览的合成图、图层目录和单层画面可离线查看。

Procreate 的 `.procreate` 使用工程保存的缩略图显示网格。检查器和快速预览可读取存档合成像素、画布尺寸、DPI、图层分组和隐藏状态，还能单独查看图层及其蒙版。单层画面显示保存的像素，工程合成图保留 Procreate 保存的效果。支持 LZO、LZ4 和混合存档，已浏览的画面和图层目录可离线查看。

工程内有录像时，可点击「播放绘制过程」。选择和滚动素材时只读取静态预览及其索引，点播放才按顺序读取工程内的视频。拼接保持原始视频编码，生成的预览保存在本机，可在 NAS 离线时重播。

Affinity 的 `.af`、`.afdesign`、`.afphoto` 和 `.afpub` 支持查看工程保存的合成预览、工程格式版本、图层分组和画板目录。带有可读取的 RGB 像素的图层可以单独查看。合成图按工程内的预览索引读取，查看过的画面和层级缓存在本机。需要逐页查看排版结果或查看实时效果时，可用「打开原文件」进入 Affinity。可在同目录放置 `工程.af.preview.png` 等文件以提供指定的预览。

构建原生包时，用 `python packaging/prepare_jpegxl.py win-x64 --decoder affinity` 或 `python packaging/prepare_jpegxl.py mac-arm64 --decoder affinity` 准备 Affinity 图层解码器。

OBJ、STL、带面的 PLY 和内嵌几何的 GLB 2.0 会生成网格封面，显示顶点数和三角面数。Windows 与 Mac 原生检查器可按 45° 转动视角，已经查看的视角保存在本机。GLB 预览支持底色、顶点颜色、内嵌 PNG/JPEG 底色贴图及透明遮罩。半透明近似为遮罩，完整光照材质和动画可在原建模软件中查看。网格预览上限为 32 MiB 和 25 万三角面，复杂场景可回退到中性着色。

glTF 2.0 的 `.gltf` 支持素材库内分开存放的几何缓冲，也支持数据 URI、缓冲区内贴图和常见稀疏顶点。`.gltf` 和 `.glb` 可预览 Draco、Meshopt（KHR 和 EXT）压缩三角网格，以及 PNG、JPEG、WebP 和 KTX2（Basis Universal ETC1S／UASTC）底色贴图。KTX2 有合适的 MIP 层时直接按预览尺寸解码，保留底色和透明通道。模型与资源的关联保存在本机索引，重扫或收到文件变化后，单独替换相邻外部缓冲或贴图也会刷新模型封面。Windows 快速预览也可按 45° 转动已支持的网格格式。已查看的视角可离线打开。手动构建原生包时，在对应系统运行 `python packaging/prepare_jpegxl.py win-x64 --decoder meshopt` 或 `python packaging/prepare_jpegxl.py mac-arm64 --decoder meshopt`，再用 `--decoder basisu` 在同一系统准备贴图解码器。

`.fbx` 可预览 ASCII 和二进制文件中的网格、模型层级变换和底色。支持内嵌贴图及素材库内相对路径引用的底色贴图。首次生成预览时登记外链，贴图文件单独变更后即可更新封面和旋转视角。带关键帧的 FBX 可切换动画片段、拖动时间轴查看骨骼变形或播放，已生成的姿态可离线读取。仅含曲线或相机的工程需在创作软件中查看。手动构建原生包时，同样使用 `--decoder fbx` 准备随包解码器。

带动画的 `.gltf` 和 `.glb` 也可在原生预览及快速预览中切换片段、拖动时间轴和播放。支持节点位移、旋转及缩放、骨骼蒙皮和形变目标，保留原模型底色与贴图。当前视角的姿态按素材版本保存在本机，能离线读取。

原生包内置 Rust 网格光栅化库，用于三维封面和动画姿态的底色、贴图、遮罩及深度绘制。手动构建时，在 Windows x64 运行 `python packaging/prepare_jpegxl.py win-x64 --decoder mesh-raster`，在 Apple Silicon 运行 `python packaging/prepare_jpegxl.py mac-arm64 --decoder mesh-raster`。

## 大素材库与 NAS

每页读取 160 条，最多缓存 8 页，中央网格与目录树只绘制可见部分。选择项和附近预览会单独保留；选择上限不会限制素材库总数量。

日常列出素材使用本机 SQLite 索引，不逐个探测 NAS 文件。名称和大小排序可直接沿索引读取，深页只取当前页的完整文件记录。目录和标签数量在写入索引时一起更新，打开大库或修改标签后无需重新汇总所有素材。已有索引升级时会一次性补建统计。新增/移动/改名后右键重新扫描。扫描在后台遍历，完成后统一发布；失败时保留上一份完整索引。扫描中可继续浏览和打标签。重启后先用本机索引打开上次的目录，再补查当前这一层和新发现的子目录。

本机最多同时生成 2 个普通预览，另有 1 个名额供主动打开的预览使用。兼容视频最多转换 1 个，队列有上限。打开的素材优先于后台缩略图；相同预览复用一次解码，离开视口且无人等待的任务会被跳过，正在进行的视频抽帧也会取消。缓存超过约 6 GiB 时清理较旧内容；正在生成或近期使用的缓存暂不清理，可能临时超过配额。

已用生成的 120,000 条本地索引验证分页、深层滚动与跨页预览。目录摘要约 81 KB、160 条一页约 65 KB，旧全量约 48 MB。这不是实际 NAS 吞吐、窗口帧率或素材数量上限。双击素材会先打开预览，随后加载附近素材。已有缩略图时可先显示缩略图，再加载原图。可见缩略图会在有限并发内等待首次解码，离开视口会取消尚未用到的图片请求；大 JPEG 优先以较低分辨率解码后生成缩略图。首次抽帧、RAW 解码、兼容视频转码与原片播放仍受 NAS 带宽、时延和编码影响。

NAS 共享标签与回收内容保存在根目录隐藏的 `.material-center` 目录。请一并备份，不要随意删除。在同一素材库内改名或移动时，应用会为身份已确认的素材迁移共享标签。断线后补查或手动重扫时，文件系统提供的编号也可用来识别原文件，接续本机收藏和共享标签。旧索引会在下次成功扫描时开始记录文件编号。对确认是同一素材的改名和移动，两端会继续复用本机已有的缩略图。共享盘暂时只读时，迁移会在后台等待重试。

## 1.4.0 许可迁移与格式变化

PDF/AI/SVG 改用 PDFium/resvg，移除 PyMuPDF、MuPDF 和 Ghostscript。字体样张、DNG/RAW、常见视频与 MTS 仍受支持，不能保证所有私有格式、相机型号、加密或损坏文件都能解码。

- PDF 与包含 PDF 兼容内容的 AI：预览首页。
- SVG/SVGZ：静态渲染，禁用外部文件/网络资源引用。
- EPS/旧 AI/PostScript：只读取已有内嵌预览；不执行 PostScript。没有兼容内容时保留文件索引并提示转换，不展示误导性破图。
- XPS/OXPS：可收录，暂无内置完整渲染，请转换为 PDF。
- 兼容 H.264 视频使用 macOS VideoToolbox 或 Windows Media Foundation；Windows N/缺少媒体组件的系统可能需要安装系统媒体功能。

Mac 最低版本提高到 macOS 13（PDFium 组件要求）。旧 1.3.0 安装包未按本次非商用分发方案整理，不作为本仓库的公开发行物。

## 源码运行与验证

Python 3.11+，Node 18+。创建并激活虚拟环境：

```sh
python -m pip install -r requirements.txt
python server.py
```

需要 FFmpeg：可使用自己安装的版本，或运行下面的自编译脚本后设置 `SUCAIYU_MEDIA_LIBS` 指向对应目录。发行构建不使用 imageio-ffmpeg 中的预编译二进制。

```sh
python -m unittest discover -s tests -p 'test_*.py'
npm install
npm test
python tests/benchmark_catalog.py
```

测试仅使用生成的样片与索引，不需要真实 NAS。源码默认索引目录为 `.library`；可用 `SUCAIYU_DATA_DIR` 指向独立测试目录。不要把这些数据提交到仓库。

## 发行构建

在 Apple M 系列 Mac 上构建，需 Swift 工具链、Python 3.11、PyInstaller 5.13、Windows 运行环境和 NSIS 工具集。下载、验证与构建脚本位于 `packaging/`：

```sh
python packaging/prepare_release_media.py
python packaging/prepare_ffmpeg.py mac-arm64
python packaging/prepare_ffmpeg.py win-x64
python packaging/prepare_icons.py
python packaging/prepare_source_bundle.py
python packaging/download_runtimes.py
python packaging/build_release.py mac
python packaging/build_release.py windows
python packaging/build_windows_installer.py
python packaging/verify_release.py
```

多媒体组件在 `.build/release-media-noncommercial/`，由系统架构选择载入。保留第三方许可证、对应源码附件与构建配置；不允许将整个安装包中的第三方内容误标为非商用。

## 参与共创

使用 [Issues](https://github.com/alanj66888/material-center/issues) 报告问题或讨论需求；Fork 后提交 Pull Request。请先阅读 [贡献指南](CONTRIBUTING.md) 与 [安全说明](SECURITY.md)。没有额外邀请的人也可以提交 PR，但不能直接修改主仓库。请勿提交真实素材、NAS 地址、标签数据库、缓存或凭据。
