# LumaFrame Studio 的第三方组件

从源码构建 Windows x64 版时，在项目根目录运行 `py -3.12 tools/fetch_tools.py`。脚本只使用 Python 标准库；解压 7z 需要已安装的 7-Zip。每次安装均验证完整下载的 SHA-256，再按文件清单提取到 `bin`、`shaders` 和 `licenses`。镜像缓存可用 `--cache` 指定，缓存文件同样经过校验。Python 包版本见 `requirements-build.txt`。[下载清单与完整校验值](tools/fetch_tools.py) · [7-Zip](https://www.7-zip.org/)

## 媒体程序和着色器

双层 FEL 合成组件在构建时通过 `tools/fetch_fel.py` 单独下载和校验。发布包随附独立解释器、VapourSynth R73、FFMS2 5.0、FelBaker 1.0.0 和运行库清单。Windows 用户无需安装系统 Python、AviSynth 或 VapourSynth。[源代码、构建和许可清单](licenses/fel-components.md)

| 组件 | 项目使用的文件与许可 | 版本、源码与版权说明 |
|---|---|---|
| FFmpeg / FFprobe 8.1 | Gyan Windows x64 full 静态构建，GPLv3。Windows 安装程序从 Gyan 获取独立的 ffmpeg.exe 与 ffprobe.exe，许可在 `licenses/FFmpeg.txt` | [8.1 原始二进制](https://github.com/GyanD/codexffmpeg/releases/tag/8.1) · [Gyan 指定的 FFmpeg 源码 9047fa1b08](https://github.com/FFmpeg/FFmpeg/tree/9047fa1b08) · [构建类型与第三方库清单](https://www.gyan.dev/ffmpeg/builds/#libraries) |
| 独立测光程序及 FFmpeg 8.1 共享库 | 独立的 `light_native.exe`、`light_gpu.exe` 及其自有 CUDA 内核采用 GPLv3。Gyan full shared 运行库采用 GPLv3。GPU 路径调用 Windows 上已安装的 NVIDIA 驱动。安装程序单独获取和校验六个共享库。缺少运行库或 CPU 不兼容时，使用原有 FFmpeg 测光流程 | [源码、许可证及重建说明](licenses/light-native.md) · [共享库上游发行包](https://github.com/GyanD/codexffmpeg/releases/download/8.1/ffmpeg-8.1-full_build-shared.7z) |
| dovi_tool / dolby_vision 2.3.4 | RPU 解析、编辑、生成和回读。两者均为 MIT，版权属 quietvoid，见 `licenses/dovi_tool-LICENSE.txt` 和 `licenses/libdovi-LICENSE.txt` | [发行包](https://github.com/quietvoid/dovi_tool/releases/tag/2.3.4) · [含 Rust 依赖锁文件的源码](https://github.com/quietvoid/dovi_tool/tree/2.3.4) |
| hdr10plus_tool 1.7.2 | 片库队列提取和校验 HDR10+ 动态元数据。MIT，版权 2025 quietvoid，随附 `licenses/hdr10plus_tool-LICENSE.txt` | [对应版本源码及许可](https://github.com/quietvoid/hdr10plus_tool/tree/1.7.2) · [Windows 发行包](https://github.com/quietvoid/hdr10plus_tool/releases/tag/1.7.2) |
| MKVToolNix 104.0 | 使用 mkvmerge.exe 封装 Matroska。上游附 GNU GPLv2 及组件声明，位于 `bin/mkvtoolnix/doc` | [版本对应源码](https://mkvtoolnix.download/sources/mkvtoolnix-104.0.tar.xz) · [Windows 发行目录](https://mkvtoolnix.download/windows/releases/104.0/) |
| NVEncC 9.41 x64 | NVEncC64.exe，rigaya 的 NVEnc 代码为 MIT，其他组件依各自条款。完整上游声明见 `licenses/NVEnc-license.txt`，原文采用日文 Windows 编码 | [上游 9.41 源码](https://github.com/rigaya/NVEnc/tree/9.41) · [发布包](https://github.com/rigaya/NVEnc/releases/tag/9.41) · [构建说明](https://github.com/rigaya/NVEnc/blob/9.41/Build.en.md) |
| NVEncC 使用的 FFmpeg 9.0.1 DLL | 发布包内六个独立共享库，分别为 avcodec、avdevice、avfilter、avformat、avutil、swresample。各自的运行时许可函数返回 LGPL version 3 or later。见 `licenses/NVEnc-components.txt` 及 `licenses/NVEnc-FFmpeg-LGPL-3.0.txt` | [rigaya 的对应源码、依赖与补丁包](https://github.com/rigaya/ffmpeg_dlls_for_hwenc/releases/download/20260812/ffmpeg_lgpl_src_20260812.7z) · [构建脚本](https://github.com/rigaya/build_scripts) |
| NVIDIA Image Scaling | NVEncC 内的 NIS 缩放路径。NVIDIA Corporation，MIT，见 `licenses/NVIDIA-Image-Scaling-LICENSE.txt` | [NVIDIA 源码与许可](https://github.com/NVIDIAGameWorks/NVIDIAImageScaling/tree/35e13ba316c98eeecf16f37eae70ce88019911f6) |
| FSRCNNX 1.1 | 使用 igv 的可直接编辑 GLSL 源文件 `shaders/FSRCNNX_x2_16-0-4-1.glsl`。该文件头指定 LGPL-3.0-or-later，版权 2017–2021 igv。训练项目 1.1 根目录另有 MIT 文本。两份文本分别在 `licenses/FSRCNNX-LGPLv3.txt` 和 `licenses/FSRCNNX-training-license.txt` | [原始 GLSL 发布文件](https://github.com/igv/FSRCNN-TensorFlow/releases/tag/1.1) · [1.1 训练源码](https://github.com/igv/FSRCNN-TensorFlow/tree/1.1) |

安装时可复用与原包逐字节一致的本机工具，或将 Gyan 的原版 7z 放在安装程序旁离线使用。校验值如下。

| 文件 | SHA-256 |
|---|---|
| ffmpeg-8.1-full_build.7z | `4dcbe10fa72bffa3e976d09cf3335f53a2716a8041af7a047609898fe6019069` |
| ffmpeg-8.1-full_build-shared.7z（可选测光运行库） | `e57f02cea8b22b7ff81fb0b2ec9f6d7edb6144e84e3c0026cea0fe6dfb28e03d` |
| ffmpeg.exe | `d1e2a156261ecc675081943197a85f08f2868784a0af499171ede89353edad31` |
| ffprobe.exe | `70872c3ffbc43d0b2c570f9837f54d6e9a832f4ca25463e9735b6a3ec0621478` |

可以运行 `bin/ffmpeg.exe -buildconf` 查看配置。项目用到其中的 libplacebo 图像处理、zimg 像素转换和 x265 编码。上表中的 Gyan 链接指明 FFmpeg 本体版本。[FFmpeg 许可说明](https://ffmpeg.org/legal.html) · [libplacebo](https://code.videolan.org/videolan/libplacebo) · [zimg](https://github.com/sekrit-twc/zimg) · [x265](https://github.com/Multicorewareinc/x265)

## 桌面运行环境和构建工具

| 组件 | 用途与许可 | 对应源码 |
|---|---|---|
| Qt / PySide6-Essentials / shiboken6 6.9.3 | 开源 Qt for Python 桌面窗口、绑定和动态库。Essentials 与 shiboken6 的包声明提供 LGPL-3.0-only、GPL-2.0-only 或 GPL-3.0-only 选项；本项目使用开放源代码的 LGPLv3 方式。见 `licenses/Qt-LGPL-3.0.txt`、`licenses/Qt-GPL-3.0.txt` 及各模块的第三方说明。兼容的 Qt/PySide 动态库可以替换 | [Qt 6.9.3 源码包](https://download.qt.io/archive/qt/6.9/6.9.3/single/qt-everywhere-src-6.9.3.tar.xz) · [PySide / shiboken 6.9.3 源码](https://github.com/qtproject/pyside-pyside-setup/tree/v6.9.3) · [Qt for Python 许可与致谢](https://doc.qt.io/qtforpython-6/licenses.html) |
| CPython 3.12.10 | Python 解释器及标准库。PSF 与历史组件许可见 `licenses/Python-3.12.10.txt` | [CPython v3.12.10](https://github.com/python/cpython/tree/v3.12.10) |
| PyInstaller 6.16.0 | Windows 独立目录打包。GPL 及 bootloader 特例的原文见 `licenses/PyInstaller-6.16.0.txt` | [PyInstaller v6.16.0](https://github.com/pyinstaller/pyinstaller/tree/v6.16.0) |
| Inno Setup 6、7-Zip | 分别生成 Windows 安装程序、解开上游压缩包；源码构建时由构建者安装 | [Inno Setup 许可](https://jrsoftware.org/files/is/license.txt) · [7-Zip 许可](https://www.7-zip.org/license.txt) |

## 自动逐镜调色使用的 ITM-LUT 模型

`LumaFrame-Cinema-LUT-v1.zip` 随完整安装版提供，用于自动逐镜调色选中的镜头。模型来自 Cheng Guo、Leidong Fan、Qian Zhang、Hanyuan Liu、Kanglin Liu 和 Xiuhua Jiang 的 ITM-LUT。转换采用作者提交 `05efa83199a08649a2f3f3355d94e2cee624f774` 的 `params.pth` 和 `network.py`，把三个权重预测分支导出为 ONNX，把训练好的三维 LUT 基底按小端 float32 保存。上游项目根目录提供 MPL-2.0 许可，模型包附 `ITM-LUT-MPL-2.0.txt`。[固定版本的模型、网络和许可](https://github.com/AndreGuo/ITMLUT/tree/05efa83199a08649a2f3f3355d94e2cee624f774)

模型包使用 Microsoft ONNX Runtime 1.20.1 Windows x64 CPU 版，附 `ONNXRuntime-LICENSE.txt`（MIT）、`ONNXRuntime-notices.txt`、推理辅助程序的 C++ 源码及 `SOURCES.txt`。导入时逐文件核验 SHA-256。着色器、保护曲线及镜头分析在本项目中提供。[ONNX Runtime 对应版本](https://github.com/microsoft/onnxruntime/tree/v1.20.1)

开发者可通过 `python tools/build_cinema_model.py <ITM-LUT源码目录> <onnxruntime_c_api.h路径> <输出目录>` 复现模型转换。构建使用 Windows x64、MinGW-w64 的 `g++`、支持 ONNX 导出的 PyTorch、ONNX 及 ONNX Runtime 1.20.1 CPU。脚本校验作者权重、网络和 ORT 头文件，并输出模型 ZIP 与逐文件摘要。[转换脚本](tools/build_cinema_model.py) · [ORT 1.20.1 官方头文件](https://github.com/microsoft/onnxruntime/blob/v1.20.1/include/onnxruntime/core/session/onnxruntime_c_api.h)

## 可选 NVIDIA RTX Video Effects

选择 RTX AI 模式后，软件从 NVIDIA 的 Python 包索引获取 `nvidia_vfx-0.2.0.0-cp312-abi3-win_amd64.whl`，约 416 MiB。校验值为 `cebaa12411f7e22b39293205c5c4d07b8073d14ca1e0e7727ee4375207a36445`。该包和模型按 NVIDIA 上游专有条款使用，运行库在用户机器上缓存并保留其声明。GPU 驱动及 Windows 系统运行库由各自供应商提供。[NVIDIA 包索引](https://pypi.nvidia.com/nvidia-vfx/) · [NVIDIA VFX 文档](https://docs.nvidia.com/maxine/vfx/latest/Filters/VideoSuperResolution.html)

## 可选 TMDB 片库资料

This product uses the TMDB API but is not endorsed or certified by TMDB.

1.9.0 的片库队列默认使用本地 NFO 与配图。用户显式启用在线补全并提供自己的 API Read Access Token 后，程序通过 TMDB 的 HTTPS API 查询已绑定的作品 ID，通过官方图像 CDN 获取缺失的海报、背景或剧照。导出记录列出本次采用的资料或图片地址及条款。影片资料与图片仅在需要时下载到用户选择的输出目录。安装包内的 `assets/tmdb-logo.svg` 是用于署名的官方标志，保留 TMDB 官方开发者文档使用的原始文件。[官方开发者文档标志](https://files.readme.io/29c6fee-blue_short.svg) · [图片接口说明](https://developer.themoviedb.org/docs/image-basics)

TMDB 的 API 与图像使用适用其服务条款。官方允许按要求署名的非商业 API 使用，商业使用应向 TMDB 申请相应授权。软件中的「关于 TMDB」提供服务署名。[API 条款](https://www.themoviedb.org/api-terms-of-use) · [官方授权与署名说明](https://developer.themoviedb.org/docs/faq) · [TMDB](https://www.themoviedb.org/)

Dolby Vision、NVIDIA、GeForce、RTX 和 Qt 等名称与标识属于各自权利人。杜比测试素材的出处与复现方法见[验证记录](docs/dolby-validation.md)，发行物仅包含本项目代码和所列组件。
