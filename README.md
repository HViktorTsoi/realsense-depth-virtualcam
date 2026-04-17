# RealSense Depth Virtual Camera

Turn an Intel RealSense D455 depth stream into a colorized virtual webcam for live streaming, video calls, and more.

![Python](https://img.shields.io/badge/Python-3.8+-blue)
![License](https://img.shields.io/badge/License-MIT-green)
![Platform](https://img.shields.io/badge/Platform-Linux-lightgrey)

## Features

- **Depth colorization** — 83 matplotlib colormaps, switchable in real time
- **Virtual webcam** — outputs to `/dev/video10` via v4l2loopback; works with OBS, Zoom, Feishu, browsers, etc.
- **Web control panel** — adjust depth range, colormap, and effects from any browser
- **Proximity RGB overlay** — when an object (e.g. a face) is close to the camera, the center region switches to the RGB color image
- **Lightweight beauty filter** — skin smoothing, brightness enhancement, warm tone shift
- **Slim mode** — adjustable aspect ratio compression for a slimming effect
- **Timestamp overlay** — date and time burned into every frame
- **Persistent config** — all settings auto-saved to `depth_stream_config.json`

## Requirements

- Linux with kernel module `v4l2loopback`
- Intel RealSense D455 (other D400-series cameras may also work)
- Python 3.8+

## Installation

```bash
# Install v4l2loopback (Ubuntu/Debian)
sudo apt install v4l2loopback-dkms

# Install Python dependencies
pip install pyrealsense2 opencv-python numpy matplotlib flask
```

## Quick Start

### 1. Load the virtual webcam kernel module

```bash
sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="RealSense_Depth"
```

### 2. Run

```bash
python3 depth_stream.py
```

The script will:
- Stream colorized depth to `/dev/video10` (YUYV 640x480 @ 15 fps)
- Start the web control panel at **http://localhost:4689**

### 3. Use

| Application | How to select |
|---|---|
| OBS Studio | Sources > Video Capture Device > "RealSense_Depth" |
| Zoom / Feishu / Meet | Camera settings > "RealSense_Depth" |
| Browser (WebRTC) | Allow camera > choose "RealSense_Depth" |

## Web Control Panel

Open **http://localhost:4689** in a browser.

| Control | Description |
|---|---|
| Depth range sliders | Set min/max depth (mm) for stable colorization |
| Colormap selector | Choose from 83 matplotlib colormaps |
| RGB overlay threshold | Center region shows RGB when average depth < threshold |
| RGB rect size | Size of the center overlay region (px) |
| Beauty level | Skin smoothing + brightness + warm tone (0–100%) |
| Slim ratio | Horizontal compression for slimming effect (0.70–1.00) |
| Aligned RGB toggle | Use depth-aligned RGB (precise) or raw RGB (natural) |

All changes are automatically persisted to `depth_stream_config.json`.

## Configuration

Settings are stored in `depth_stream_config.json` and loaded on startup:

```json
{
  "colormap": "turbo",
  "depth_min": 200,
  "depth_max": 6000,
  "rgb_threshold": 500,
  "rgb_rect_size": 200,
  "rgb_use_aligned": false,
  "beauty_level": 50,
  "slim_ratio": 0.90
}
```

## Technical Notes

See [NOTES.md](NOTES.md) for detailed notes on v4l2loopback quirks, struct alignment, pixel format compatibility, and other pitfalls encountered during development.

## License

This project is licensed under the [MIT License](LICENSE).
