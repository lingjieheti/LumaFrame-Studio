# 仅用 GPU 逐帧测光

片库制作 4K 双层杜比视界时，需要根据 HDR 基础画面计算峰值亮度（MaxCLL）和最大帧平均亮度（MaxFALL）。在片库的「片库杜比视界逐帧测光」选择「仅 GPU」，可强制通过 NVIDIA NVDEC 解码并用 CUDA 逐帧计算。这项设置在下次启动时继续生效，已开始的测光沿用启动该步骤时读取的选项。

```powershell
LumaFrameStudio.exe --library light-policy gpu-only
LumaFrameStudio.exe --library light-policy
LumaFrameStudio.exe --library light-policy auto
```

GPU 测光目前支持已验证的 Windows 配置（单张 NVIDIA GeForce RTX 5080、621.47 驱动和 Ryzen 7 9800X3D）。软件核验组件和设备，再用内置测试片段在 GPU 上复核逐帧结果。支持的画面是 3840×2160、10 位、有限范围的 PQ BT.2020，色度采样位置为左上（topleft），有效区域为整幅或左右各裁 480 像素。逐帧结果用于原有的亮度取整和成片验收流程。逐镜杜比视界分析是独立步骤，使用原有流程。

「等待显卡测光资源」表示测光槽位、显卡负载或显存尚未满足启动条件。等到资源就绪后，进度会显示「GPU 逐帧测光」、处理帧数和速度。若画面格式超出验证范围，或者亮度接近可能改变元数据的取整边界，任务进入复核。重试时可继续使用通过校验的基础画面。
