# LumaFrame 独立 HDR 测光程序

`bin/light/light_native.exe` 和 `bin/light/light_gpu.exe` 采用 GNU General Public License 第 3 版（SPDX 标识 GPL-3.0-only）。[完整许可文本](FFmpeg.txt)随程序提供。该程序独立运行，通过标准输出传递逐帧统计结果，不提供任何担保。

安装目录中的 `licenses/light-source/light_native.c` 、`licenses/light-source/light_gpu/` 和 `licenses/light-source/build_light.py` 是该程序的完整源码与构建脚本。源代码仓库中的对应文件位于 `tools/`。脚本使用 Python 3.12 标准库、7-Zip 和 Windows x64 MinGW-w64 GCC。参考构建采用 WinLibs UCRT x86_64 GCC 16.1.0。编译基线为 x86-64，仅测量函数启用 AVX2，启动时检查 CPU 和操作系统寄存器支持。

## 重建与校验

从源代码仓库根目录执行以下命令。

```powershell
py -3.12 tools/build_light.py
py -3.12 tools/build_light.py --verify
```

使用安装包附带的源码时，在安装目录运行以下命令，选择可写的输出目录。未安装在 PATH 中的 GCC 和 7-Zip 可用 `--gcc`、`--seven-zip` 指定。离线构建加上 `--archive` 和原版共享库压缩包路径。

```powershell
py -3.12 licenses/light-source/build_light.py --dest "$env:TEMP/LumaFrame-light"
py -3.12 licenses/light-source/build_light.py --dest "$env:TEMP/LumaFrame-light" --verify
```

`bin/light/build.json` 记录构建输入、编译器和程序摘要。启动参数为 `light_native.exe INPUT.hevc FRAMES LEFT TOP WIDTH HEIGHT left|topleft`。每行依次给出从零开始的帧序号、峰值亮度和平均亮度，亮度单位为尼特。仅在进程成功退出且帧数吻合时使用结果。`--check-cpu` 成功返回 0，不支持 AVX2 或操作系统未启用 YMM 时返回 4。

## FFmpeg 共享库

FFmpeg 由 FFmpeg 开发者及贡献者开发。共享库来自 Gyan 的 [FFmpeg 8.1 full shared Windows x64 原始发行包](https://github.com/GyanD/codexffmpeg/releases/download/8.1/ffmpeg-8.1-full_build-shared.7z)。该包的 README 指定 [FFmpeg 提交 9047fa1b08](https://github.com/FFmpeg/FFmpeg/commit/9047fa1b08)，并将构建标为 GPL v3。原包 LICENSE 与随附的 `FFmpeg.txt` 逐字节一致。[构建配置与依赖说明](https://www.gyan.dev/ffmpeg/builds/#libraries)。

Windows 安装程序不内嵌下表的共享库。安装时可从上游获取，或将 `ffmpeg-8.1-full_build-shared.7z` 置于安装程序旁。构建脚本和安装程序检查压缩包与各个 DLL 的 SHA-256。共享库位于单独的 `bin/light` 目录，未与 NVEncC 的运行库混用。

| 文件 | SHA-256 |
|---|---|
| ffmpeg-8.1-full_build-shared.7z | `e57f02cea8b22b7ff81fb0b2ec9f6d7edb6144e84e3c0026cea0fe6dfb28e03d` |
| avcodec-62.dll | `ae026c3a7109f641a3da0ec22a1ba0ed0b31eb1120258e95288bc1d04f3ec445` |
| avfilter-11.dll | `0af186b8a600a1a75ff2201b41edae88b8d49650b871fcb619077d2df6bc5acb` |
| avformat-62.dll | `188e9272fbb48c08c74d9be27d4682dc0b47338645c8286ba4501dd6032b4427` |
| avutil-60.dll | `6c9948e475319c71dbd849618f4fc30189052d3cdf6c6d65812301f8e9b4cff0` |
| swresample-6.dll | `f9e2021e32915432b109a1e0625290bff6f81248165856d952a5f50646530440` |
| swscale-9.dll | `8f657c4ea22a6ccb870a5e4db266f690181100253d8be99c024ea85a6442de64` |

## Windows 可选 GPU 静态测光

1.9.1 为片库 P7 MEL 的 4K BT.2020/PQ Main10 自制基础画面提供可选的 NVDEC/CUDA 初测。初版的设备范围为单卡 GeForce RTX 5080、驱动 621.47 和 Ryzen 7 9800X3D。要求逐行扫描、有限范围、左上色度位置，3840×2160 全幅画面或两侧各 480 像素黑边。每次持有只读文件句柄重新校验画面收据 SHA-256，并将所用片源前八帧分别交给 CPU 与 GPU 校准。各项条件满足才使用 GPU 的逐帧峰值和平均亮度。原有临界帧复测和成品验收继续执行。

助手使用同会话互斥锁和低于正常的 WDDM 调度级别，检查 GPU、显存控制器、编解码器负荷及剩余显存。测量启动时预留 2048 MiB 桌面空间及 1280 MiB 工作空间。持续三次高负载、GPU 故障或行校准不一致时，丢弃此次逐帧统计并回到 CPU。用户取消会立即中止，已验收暂存文件发生变化会终止本次制作。可在启动软件前设置 `LUMAFRAME_GPU_LIGHT=0` 强制 CPU。其他型号和驱动继续使用现有 CPU 路径。

对应源码在 `tools/light_gpu/`（安装包内为 `licenses/light-source/light_gpu/`）。构建脚本从开源 CUDA 内核对应的 PTX 和标准库生成的 Spline36 系数表构建助手，只在运行时从系统加载 NVIDIA 驱动。重新核对 PTX 使用 NVIDIA CUDA Toolkit 12.8.93 的 NVRTC 库及其同目录 builtins。下列命令不会改动 PTX。

```powershell
py -3.12 tools/build_light.py --check-ptx "$env:CUDA_PATH/bin/nvrtc64_120_0.dll"
```

从仓库根目录可用本机已制作的 UHD PQ 裸 HEVC 做全程比较，第二个参数为确切显示帧数；两侧各 480 像素黑边另加 `--crop`。脚本在临时副本上执行，输出行摘要、帧数和两条路径的实测耗时。无需分享媒体。对两段各 480 帧的实际片段，公开版校准后的输出与 AVX2 参考的 960 对数值逐帧相同。两种背景负荷下的绝对耗时会随计算机变化。

```powershell
py -3.12 tools/check_gpu_light.py .\picture.hevc 480
```
