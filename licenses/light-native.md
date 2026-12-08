# LumaFrame 独立 HDR 测光程序

`bin/light/light_native.exe` 采用 GNU General Public License 第 3 版（SPDX 标识 GPL-3.0-only）。[完整许可文本](FFmpeg.txt)随程序提供。该程序独立运行，通过标准输出传递逐帧统计结果，不提供任何担保。

安装目录中的 `licenses/light-source/light_native.c` 和 `licenses/light-source/build_light.py` 是该程序的完整源码与构建脚本。源代码仓库中的对应文件位于 `tools/`。脚本使用 Python 3.12 标准库、7-Zip 和 Windows x64 MinGW-w64 GCC。参考构建采用 WinLibs UCRT x86_64 GCC 16.1.0。编译基线为 x86-64，仅测量函数启用 AVX2，启动时检查 CPU 和操作系统寄存器支持。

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
