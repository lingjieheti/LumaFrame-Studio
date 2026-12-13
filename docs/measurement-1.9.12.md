# 1.9.12 实测与适用范围

## RTX 超分前的 10 位输入

在有限范围 BT.709 SDR、expand 映射和 RTX 超分组合下，Vulkan 在写出中间表面前完成 PQ 取整，按整帧坐标应用 16×16 有序抖动。通过六色探针检查后直接写出 RGB10A2，显卡回读量从每像素 6 字节减到 4 字节。探针未通过则沿用 RGB16 和 zscale。没有更改编码质量、GOP 或验收标准。

用五帧 1080p H.264 实拍素材的 31,104,000 个 RGB 分量，对照同一亮度输入、双精度 [ST 2084 公式](https://www.itu.int/dms_pubrec/itu-r/rec/bt/R-REC-BT.2100-3-202502-I%21%21PDF-E.pdf#page=6) 和固定坐标的单线程 [zimg 有序抖动](https://github.com/sekrit-twc/zimg/blob/master/src/zimg/depth/dither.cpp)。1.9.11 与新版的平均绝对误差分别为 0.025719 和 0.000402 个 10 位码值，与参考不同的分量从 799,958 降到 12,495，最大偏差均为 1。这里只衡量进超分器前的取整精度，不能据此推算观看体验或恢复出的细节。

同机三组 720 帧配对测试，不计单文件启动探针约 1.15 秒。此段处理的 CPU 用时中位数由 10.70 秒降至 7.78 秒，实际耗时中位数从 10.77 秒变为 11.69 秒。两次更快、一次更慢，尚无稳定的耗时优势。

## UHD 逐镜分析

Windows 单卡 RTX 5080，驱动 621.47。至少 480 帧的 3840×2160 HEVC 裸流，有限范围 10 位 4:2:0、BT.2020 非恒定亮度、PQ、色度左上对齐，排除标记为交错的片源。开始前检查剩余显存至少 4096 MiB，GPU、显存带宽、解码和编码利用率分别低于 65%、70%、65% 和 75%。不满足条件时沿用原解码方式，MaxRGB 仍用显卡计算。

在 [FFmpeg 的 NVIDIA 硬件解码流程](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.1/ffmpeg-with-nvidia-gpu/index.html)中，P010 下载后恢复探测确认的色度位置。全幅保留 P010。左右各裁 480 列时，先各去掉 448 列，保留两侧各 32 列给 Spline36 插值，转换后再去掉余量。保留所有有效像素和帧。测试中提高裁边分支的滤镜线程数会改变统计结果，因此使用通过逐帧比对的 3 线程配置。全幅采用 4 线程。

在有其他任务同时运行的机器上，分别取三段 480 帧素材。两段裁边素材按 ABBA 和 BAAB 顺序测试，全幅按 ABBABAAB 顺序，A 为 1.9.11，B 为新版。下表为中位数，耗时包含准入检查、解码、颜色转换、读回和逐帧统计，另行生成 RPU 做一致性验证。

| 素材 | 旧版耗时 → 新版（秒） | FFmpeg CPU 用时（秒） | 前台窗口响应 P95（毫秒） |
| --- | ---: | ---: | ---: |
| 左右黑边，片段一 | 23.58 → 15.75 | 58.03 → 22.75 | 1.18 → 0.90 |
| 左右黑边，片段二 | 37.39 → 19.00 | 61.63 → 24.31 | 1.48 → 0.92 |
| 全画幅 | 14.15 → 14.25 | 49.17 → 12.17 | 1.46 → 1.30 |

16 次测试均未出现窗口消息超时。各片段逐帧亮度、切镜记录、镜头划分和最终 RPU 字节均与对应旧版结果一致。全幅测试期间系统负载有变化，单次耗时介于 9.58 至 18.48 秒。不能把局部耗时变化套用到整集转制或所有设备。

可用自有的同规格 HEVC 裸流复核，左右各 480 列黑边时使用第二条命令。工具交错运行两条路径并核对逐帧结果和 RPU，测试用的固定亮度参数仅用于隔离逐镜分析的影响。

```powershell
python -B tools/verify_scene_decode.py "full.hevc" 480
python -B tools/verify_scene_decode.py "pillarbox.hevc" 480 --pillarbox
```

## 其他候选方案

[NVIDIA Video Codec SDK 13.1](https://developer.nvidia.com/blog/nvidia-video-codec-sdk-13-1-zero-copy-transcode-av1-b-frames-and-frame-accurate-seek) 提供零拷贝转码接口。本版保留了用于颜色转换和分析的下载步骤，仍有 CPU 参与。[FlashVSR+](https://github.com/OpenImagingLab/FlashVSR_Plus) 和 [压缩域在线视频超分](https://openaccess.thecvf.com/content/CVPR2026/papers/Wang_Compressed-Domain-Aware_Online_Video_Super-Resolution_CVPR_2026_paper.pdf) 属于后续评估方向。本轮没有运行这些模型，尚无本机并发负载下的显存、细节保真和跨帧稳定性证据。
