# RealSense D455 深度流虚拟摄像头 — 调试笔记

## 踩过的坑

### 1. v4l2_format 结构体偏移量

**现象**: OBS 显示分辨率为 480x8192，完全错乱。

**原因**: `struct v4l2_format` 中 `type` 字段（4 字节）与 `fmt` union 之间有 **4 字节的对齐填充**。直觉上以为 union 从偏移 4 开始，实际从偏移 **8** 开始。

```
正确偏移:
  type        = 0
  fmt.pix.width      = 8   (不是 4!)
  fmt.pix.height     = 12
  fmt.pix.pixelformat = 16
  fmt.pix.field      = 20
  fmt.pix.bytesperline = 24
  fmt.pix.sizeimage  = 28
```

**验证方法**: 写一个 C 程序用 `offsetof()` 打印每个字段的实际偏移量，不要靠猜。

### 2. v4l2loopback exclusive_caps=1 与 VIDIOC_S_FMT 不兼容

**现象**: 加了 `exclusive_caps=1` 后所有像素格式的 `VIDIOC_S_FMT` 都返回 `EINVAL`。

**原因**: Ubuntu 22.04 自带的 v4l2loopback 版本（内核 6.5.0-41）在 `exclusive_caps=1` 模式下有 bug，ioctl 设置格式始终失败。

**解决方案**: 不加 `exclusive_caps` 参数。大部分直播软件（OBS、飞书）仍然能识别该设备。如果某些软件不识别，需要升级 `v4l2loopback-dkms`。

### 3. RealSense D455 在 848x480@30fps 下无法读帧

**现象**: `pipeline.start()` 成功，但 `wait_for_frames()` 超时 5 秒无帧返回。

**原因**: USB 带宽不足或设备状态不干净。

**解决方案**:
- 在启动前调用 `hardware_reset()` + `time.sleep(3)` 复位设备
- 降低分辨率和帧率到 640x480@15fps

### 4. pyfakewebcam 与 v4l2loopback 格式不兼容

**现象**: `FakeWebcam()` 构造时 `fcntl.ioctl(VIDIOC_S_FMT)` 报 `EINVAL`。

**原因**: pyfakewebcam 内部硬编码了像素格式和结构体布局，与当前系统的 v4l2loopback 不匹配。

**解决方案**: 不用 pyfakewebcam，直接用 `os.open()` + `fcntl.ioctl()` + `write()` 手动操作 v4l2 设备。

### 5. Python `open('wb')` 打开设备文件的隐患

`open(path, 'wb')` 会带 `O_CREAT | O_TRUNC` 标志，对字符设备可能产生意外行为。应使用 `os.open(path, os.O_WRONLY)` 再用 `os.fdopen()` 包装。

### 6. OpenCV VideoCapture 无法读取 v4l2loopback 设备

**现象**: `cv2.VideoCapture('/dev/video10')` 和 `cv2.VideoCapture(10)` 均失败。

**原因**: OpenCV 4.10 的 V4L2 后端与 v4l2loopback 虚拟设备不兼容（可能是能力协商问题）。

**解决方案**: 用原生 V4L2（`os.open` + `os.read`）读取帧数据，完全正常。OBS 等真实应用不受此影响。

### 7. 深度图颜色跳变

**现象**: 使用 `cv2.normalize(NORM_MINMAX)` 做自动归一化，导致深度范围随场景变化，颜色不断跳变。

**解决方案**: 固定深度范围（如 200mm ~ 6000mm），用 `np.clip()` 裁剪后线性映射到 0-255。

### 8. 改变输出分辨率后下游软件显示乱码

**现象**: 修改脚本把输出分辨率从 640x480 改为 480x640（旋转 90°）后，已经打开的下游软件（腾讯会议、OBS 等）画面变成乱码。

**原因**: 下游软件在首次打开 `/dev/video10` 时会协商并缓存分辨率。之后即使 writer 端重新 S_FMT 设置了新的分辨率，下游仍然按旧分辨率读取字节流，导致解析错位。更麻烦的是 v4l2loopback 的格式状态只要还有 reader 打开就不会刷新。

**解决方案**:
1. 关闭所有下游软件对 `/dev/video10` 的占用（`fuser /dev/video10` 查看）
2. `sudo modprobe -r v4l2loopback && sudo modprobe v4l2loopback ...` 重新加载模块
3. 重启推流脚本，再让下游软件重新打开摄像头

### 9. 旋转方向取决于相机物理安装方向

**现象**: 相机竖置时输出的图像是竖屏的；旋转 90° 顺时针后下游显示上下颠倒。

**原因**: D455 的传感器坐标系与物理安装方向有关，旋转方向需要根据实际安装情况而定，不能一概而论。

**解决方案**: 把旋转方向做成参数或开关，或者直接尝试 `ROTATE_90_CLOCKWISE` 和 `ROTATE_90_COUNTERCLOCKWISE` 两个选项。另外注意，如果做了"瘦身"（水平或垂直缩放），缩放方向也要与旋转方向配合——最终显示出来的"水平方向"才是真正要压缩的方向。

## 推荐的像素格式

| 格式 | 兼容性 | 每像素字节 |
|------|--------|-----------|
| YUYV | 最好，所有软件都支持 | 2 |
| YU12/I420 | 一般 | 1.5 |
| RGB24 | 部分软件不支持 | 3 |

**推荐 YUYV**，是 USB 摄像头的事实标准格式。
