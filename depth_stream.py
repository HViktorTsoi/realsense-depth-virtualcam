#!/usr/bin/env python3
"""
RealSense D455 深度图 -> Color Map -> 虚拟摄像头 (/dev/video10)
带 Web 控制面板 (http://localhost:4689)

前置条件:
  sudo modprobe v4l2loopback devices=1 video_nr=10 card_label="RealSense_Depth"
"""

import os
import json
import time
import struct
import fcntl
import threading
from datetime import datetime
import numpy as np
import cv2
import pyrealsense2 as rs
import matplotlib.pyplot as plt
from flask import Flask, request, jsonify, Response

# ---- 常量 ----
VIRTUAL_DEV = "/dev/video10"
WIDTH = 640
HEIGHT = 480
FPS = 15
WEB_PORT = 4689
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "depth_stream_config.json")

# ---- 可用 colormap 列表 ----
COLORMAPS = sorted([c for c in plt.colormaps() if not c.endswith("_r")])

# ---- 默认配置 ----
DEFAULT_CONFIG = {
    "colormap": "turbo",
    "depth_min": 200,
    "depth_max": 6000,
    "rgb_threshold": 500,    # mm, 中心区域平均深度低于此值时显示 RGB
    "rgb_rect_size": 200,    # 中心 RGB 矩形的边长 (像素)
    "rgb_use_aligned": False, # True=用深度对齐的RGB, False=用原始RGB(更自然)
    "beauty_level": 50,       # 美颜强度 0-100
    "slim_ratio": 0.9,        # 水平缩放比例, 1.0=原始, <1显瘦
}


# ============================================================
# 配置持久化
# ============================================================
def load_config():
    """从配置文件加载，不存在或解析失败则用默认值"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                cfg = json.load(f)
            print(f"[INFO] 已加载配置: {CONFIG_FILE}")
            return {**DEFAULT_CONFIG, **cfg}
        except Exception as e:
            print(f"[WARN] 配置文件读取失败 ({e})，使用默认值")
    return dict(DEFAULT_CONFIG)


def save_config():
    """将当前状态写入配置文件"""
    cfg = {
        "colormap": state.colormap_name,
        "depth_min": state.depth_min,
        "depth_max": state.depth_max,
        "rgb_threshold": state.rgb_threshold,
        "rgb_rect_size": state.rgb_rect_size,
        "rgb_use_aligned": state.rgb_use_aligned,
        "beauty_level": state.beauty_level,
        "slim_ratio": state.slim_ratio,
    }
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# ============================================================
# 共享状态
# ============================================================
class State:
    colormap_name = "turbo"
    depth_min = 200
    depth_max = 6000
    rgb_threshold = 500
    rgb_rect_size = 200
    rgb_use_aligned = False
    beauty_level = 50
    slim_ratio = 0.9
    preview_jpeg = b""
    center_depth = 0       # 当前中心区域平均深度 (mm), 供 Web 显示

state = State()

# 从配置文件初始化
_cfg = load_config()
state.colormap_name = _cfg["colormap"]
state.depth_min = _cfg["depth_min"]
state.depth_max = _cfg["depth_max"]
state.rgb_threshold = _cfg["rgb_threshold"]
state.rgb_rect_size = _cfg["rgb_rect_size"]
state.rgb_use_aligned = _cfg["rgb_use_aligned"]
state.beauty_level = _cfg["beauty_level"]
state.slim_ratio = _cfg["slim_ratio"]


# ---- 构建 matplotlib colormap LUT ----
def build_lut(cmap_name):
    """从 matplotlib colormap 生成 256 级 BGR LUT"""
    cmap = plt.get_cmap(cmap_name)
    lut = np.zeros((256, 1, 3), dtype=np.uint8)
    for i in range(256):
        r, g, b, _ = cmap(i / 255.0)
        lut[i, 0] = [int(b * 255), int(g * 255), int(r * 255)]
    return lut

current_lut = build_lut(state.colormap_name)

# ---- CLAHE 实例 (复用避免重复创建) ----
clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))

def beautify(roi, level):
    """轻量美颜: 磨皮 + 提亮 + 暖色调, 仅处理小块 ROI
    level: 0-100, 0=无处理, 100=最强
    """
    if level <= 0:
        return roi
    t = level / 100.0  # 0~1 混合比例

    # 1. 磨皮: 小核双边滤波 (对 200x200 的小块很快)
    smooth = cv2.bilateralFilter(roi, d=5, sigmaColor=40 + int(t * 40), sigmaSpace=40 + int(t * 40))

    # 2. 提亮: 在 LAB 空间对 L 通道做 CLAHE
    lab = cv2.cvtColor(smooth, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = clahe.apply(l)
    lab = cv2.merge([l, a, b])
    enhanced = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)

    # 3. 暖色调: 微增红通道, 微减蓝通道
    warm = enhanced.astype(np.int16)
    shift = int(t * 12)
    warm[:, :, 2] = np.clip(warm[:, :, 2] + shift, 0, 255)  # R+
    warm[:, :, 0] = np.clip(warm[:, :, 0] - shift // 2, 0, 255)  # B-
    enhanced = warm.astype(np.uint8)

    # 4. 按 level 混合原图和美颜图
    result = cv2.addWeighted(roi, 1.0 - t, enhanced, t, 0)
    return result


# ============================================================
# Flask Web 控制面板
# ============================================================
app = Flask(__name__)

HTML_PAGE = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>深度流控制面板</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, sans-serif; background: #1a1a2e; color: #eee; padding: 20px; }
  h1 { text-align: center; margin-bottom: 20px; font-size: 1.4em; }
  .container { max-width: 820px; margin: 0 auto; }
  .preview { text-align: center; margin-bottom: 20px; }
  .preview img { max-width: 100%; border-radius: 8px; border: 2px solid #333; }
  .panel { background: #16213e; border-radius: 12px; padding: 20px; margin-bottom: 16px; }
  .panel h2 { font-size: 1em; margin-bottom: 12px; color: #a0c4ff; }
  .slider-group { margin-bottom: 16px; }
  .slider-group label { display: block; margin-bottom: 4px; font-size: 0.9em; }
  .slider-row { display: flex; align-items: center; gap: 12px; }
  .slider-row input[type=range] { flex: 1; accent-color: #4cc9f0; }
  .slider-row .val { min-width: 70px; text-align: right; font-variant-numeric: tabular-nums; color: #4cc9f0; }
  .cmap-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(110px, 1fr)); gap: 6px; max-height: 320px; overflow-y: auto; }
  .cmap-btn { padding: 6px 4px; border: 2px solid transparent; border-radius: 6px; background: #0f3460;
              color: #ccc; cursor: pointer; font-size: 0.8em; text-align: center; transition: all 0.15s; }
  .cmap-btn:hover { background: #1a4a7a; }
  .cmap-btn.active { border-color: #4cc9f0; color: #fff; background: #1a4a7a; }
  .indicator { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
  .indicator.on { background: #4cc9f0; box-shadow: 0 0 6px #4cc9f0; }
  .indicator.off { background: #555; }
  .toggle-row { display: flex; align-items: center; gap: 10px; margin-top: 12px; font-size: 0.9em; }
  .toggle { position: relative; width: 44px; height: 24px; flex-shrink: 0; }
  .toggle input { opacity: 0; width: 0; height: 0; }
  .toggle .slider { position: absolute; inset: 0; background: #555; border-radius: 12px; cursor: pointer; transition: 0.2s; }
  .toggle .slider::before { content: ""; position: absolute; width: 18px; height: 18px; left: 3px; top: 3px;
    background: #fff; border-radius: 50%; transition: 0.2s; }
  .toggle input:checked + .slider { background: #4cc9f0; }
  .toggle input:checked + .slider::before { transform: translateX(20px); }
  .center-info { font-size: 0.85em; color: #aaa; margin-top: 8px; }
  .saved { position: fixed; top: 20px; right: 20px; background: #2d6a4f; color: #fff; padding: 8px 16px;
           border-radius: 8px; font-size: 0.85em; opacity: 0; transition: opacity 0.3s; pointer-events: none; }
  .saved.show { opacity: 1; }
</style>
</head>
<body>
<div class="container">
  <h1>RealSense D455 深度流控制</h1>
  <div class="preview">
    <img id="preview" src="/preview" alt="preview">
  </div>
  <div class="panel">
    <h2>深度范围</h2>
    <div class="slider-group">
      <label>最小深度</label>
      <div class="slider-row">
        <input type="range" id="dmin" min="0" max="10000" step="50" value="DEPTH_MIN_PH">
        <span class="val" id="dmin_val">DEPTH_MIN_PH mm</span>
      </div>
    </div>
    <div class="slider-group">
      <label>最大深度</label>
      <div class="slider-row">
        <input type="range" id="dmax" min="100" max="16000" step="50" value="DEPTH_MAX_PH">
        <span class="val" id="dmax_val">DEPTH_MAX_PH mm</span>
      </div>
    </div>
  </div>
  <div class="panel">
    <h2>近距离 RGB 覆盖</h2>
    <p class="center-info"><span class="indicator" id="rgb_ind"></span>中心深度: <span id="cdepth">--</span> mm</p>
    <div class="slider-group" style="margin-top:12px">
      <label>触发阈值 (中心区域平均深度低于此值时显示 RGB)</label>
      <div class="slider-row">
        <input type="range" id="rgb_thresh" min="100" max="2000" step="10" value="RGB_THRESH_PH">
        <span class="val" id="rgb_thresh_val">RGB_THRESH_PH mm</span>
      </div>
    </div>
    <div class="slider-group">
      <label>RGB 矩形大小</label>
      <div class="slider-row">
        <input type="range" id="rgb_size" min="80" max="480" step="10" value="RGB_SIZE_PH">
        <span class="val" id="rgb_size_val">RGB_SIZE_PH px</span>
      </div>
    </div>
    <div class="slider-group">
      <label>美颜强度</label>
      <div class="slider-row">
        <input type="range" id="beauty" min="0" max="100" step="5" value="BEAUTY_PH">
        <span class="val" id="beauty_val">BEAUTY_PH%</span>
      </div>
    </div>
    <div class="slider-group">
      <label>瘦身比例 (水平缩放)</label>
      <div class="slider-row">
        <input type="range" id="slim" min="0.70" max="1.00" step="0.01" value="SLIM_PH">
        <span class="val" id="slim_val">SLIM_PH</span>
      </div>
    </div>
    <div class="toggle-row">
      <label class="toggle"><input type="checkbox" id="rgb_aligned" RGB_ALIGNED_PH><span class="slider"></span></label>
      <span>使用深度对齐的 RGB (关闭 = 原始 RGB, 更自然)</span>
    </div>
  </div>
  <div class="panel">
    <h2>Colormap</h2>
    <div class="cmap-grid" id="cmaps"></div>
  </div>
</div>
<div class="saved" id="saved">已保存配置</div>
<script>
const CMAPS = CMAPS_PH;
let currentCmap = "CMAP_PH";
let saveTimer = null;

function flashSaved() {
  const el = document.getElementById("saved");
  el.classList.add("show");
  setTimeout(() => el.classList.remove("show"), 1500);
}

// 初始化 colormap 按钮
const grid = document.getElementById("cmaps");
CMAPS.forEach(name => {
  const btn = document.createElement("div");
  btn.className = "cmap-btn" + (name === currentCmap ? " active" : "");
  btn.textContent = name;
  btn.onclick = () => setCmap(name);
  btn.id = "cmap_" + name;
  grid.appendChild(btn);
});

function scheduleSave() {
  if (saveTimer) clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    fetch("/api/save", {method:"POST"}).then(() => flashSaved());
  }, 800);
}

function setCmap(name) {
  fetch("/api/colormap", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({name})})
  .then(r => r.json()).then(d => {
    document.querySelectorAll(".cmap-btn").forEach(b => b.classList.remove("active"));
    document.getElementById("cmap_" + name).classList.add("active");
    currentCmap = name;
    scheduleSave();
  });
}

const dmin = document.getElementById("dmin");
const dmax = document.getElementById("dmax");
const dminVal = document.getElementById("dmin_val");
const dmaxVal = document.getElementById("dmax_val");

function sendDepth() {
  const mn = parseInt(dmin.value), mx = parseInt(dmax.value);
  dminVal.textContent = mn + " mm";
  dmaxVal.textContent = mx + " mm";
  fetch("/api/depth_range", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({min: mn, max: mx})});
  scheduleSave();
}
dmin.addEventListener("input", sendDepth);
dmax.addEventListener("input", sendDepth);

// RGB 覆盖控件
const rgbThresh = document.getElementById("rgb_thresh");
const rgbSize = document.getElementById("rgb_size");
const rgbThreshVal = document.getElementById("rgb_thresh_val");
const rgbSizeVal = document.getElementById("rgb_size_val");

function sendRgb() {
  const th = parseInt(rgbThresh.value), sz = parseInt(rgbSize.value);
  rgbThreshVal.textContent = th + " mm";
  rgbSizeVal.textContent = sz + " px";
  fetch("/api/rgb_overlay", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({threshold: th, rect_size: sz})});
  scheduleSave();
}
rgbThresh.addEventListener("input", sendRgb);
rgbSize.addEventListener("input", sendRgb);

const beauty = document.getElementById("beauty");
const beautyVal = document.getElementById("beauty_val");
beauty.addEventListener("input", () => {
  beautyVal.textContent = beauty.value + "%";
  fetch("/api/beauty", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({level: parseInt(beauty.value)})});
  scheduleSave();
});

const slim = document.getElementById("slim");
const slimVal = document.getElementById("slim_val");
slim.addEventListener("input", () => {
  slimVal.textContent = parseFloat(slim.value).toFixed(2);
  fetch("/api/slim", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({ratio: parseFloat(slim.value)})});
  scheduleSave();
});

const rgbAligned = document.getElementById("rgb_aligned");
rgbAligned.addEventListener("change", () => {
  fetch("/api/rgb_overlay", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({threshold: parseInt(rgbThresh.value), rect_size: parseInt(rgbSize.value), use_aligned: rgbAligned.checked})});
  scheduleSave();
});

// 刷新预览 + 中心深度
setInterval(() => {
  document.getElementById("preview").src = "/preview?" + Date.now();
  fetch("/api/state").then(r=>r.json()).then(d => {
    document.getElementById("cdepth").textContent = d.center_depth;
    const ind = document.getElementById("rgb_ind");
    if (d.center_depth > 0 && d.center_depth < d.rgb_threshold) {
      ind.className = "indicator on";
    } else {
      ind.className = "indicator off";
    }
  });
}, 500);
</script>
</body>
</html>"""

@app.route("/")
def index():
    page = HTML_PAGE
    page = page.replace("DEPTH_MIN_PH", str(state.depth_min))
    page = page.replace("DEPTH_MAX_PH", str(state.depth_max))
    page = page.replace("RGB_THRESH_PH", str(state.rgb_threshold))
    page = page.replace("RGB_SIZE_PH", str(state.rgb_rect_size))
    page = page.replace("BEAUTY_PH", str(state.beauty_level))
    page = page.replace("SLIM_PH", f"{state.slim_ratio:.2f}")
    page = page.replace("RGB_ALIGNED_PH", "checked" if state.rgb_use_aligned else "")
    page = page.replace("CMAPS_PH", str(COLORMAPS))
    page = page.replace("CMAP_PH", state.colormap_name)
    return page

@app.route("/api/colormap", methods=["POST"])
def api_colormap():
    global current_lut
    data = request.get_json()
    name = data.get("name", "turbo")
    if name in COLORMAPS or name + "_r" in plt.colormaps():
        state.colormap_name = name
        current_lut = build_lut(name)
        return jsonify(ok=True, colormap=name)
    return jsonify(ok=False, error="unknown colormap"), 400

@app.route("/api/depth_range", methods=["POST"])
def api_depth_range():
    data = request.get_json()
    state.depth_min = max(0, int(data.get("min", 200)))
    state.depth_max = max(state.depth_min + 100, int(data.get("max", 6000)))
    return jsonify(ok=True, min=state.depth_min, max=state.depth_max)

@app.route("/api/rgb_overlay", methods=["POST"])
def api_rgb_overlay():
    data = request.get_json()
    state.rgb_threshold = max(100, int(data.get("threshold", state.rgb_threshold)))
    state.rgb_rect_size = max(80, min(480, int(data.get("rect_size", state.rgb_rect_size))))
    if "use_aligned" in data:
        state.rgb_use_aligned = bool(data["use_aligned"])
    return jsonify(ok=True, threshold=state.rgb_threshold, rect_size=state.rgb_rect_size,
                   use_aligned=state.rgb_use_aligned)

@app.route("/api/beauty", methods=["POST"])
def api_beauty():
    data = request.get_json()
    state.beauty_level = max(0, min(100, int(data.get("level", 50))))
    return jsonify(ok=True, level=state.beauty_level)

@app.route("/api/slim", methods=["POST"])
def api_slim():
    data = request.get_json()
    state.slim_ratio = max(0.70, min(1.0, float(data.get("ratio", 0.9))))
    return jsonify(ok=True, ratio=state.slim_ratio)

@app.route("/api/save", methods=["POST"])
def api_save():
    save_config()
    return jsonify(ok=True)

@app.route("/api/state")
def api_state():
    return jsonify(
        colormap=state.colormap_name, depth_min=state.depth_min, depth_max=state.depth_max,
        rgb_threshold=state.rgb_threshold, rgb_rect_size=state.rgb_rect_size,
        rgb_use_aligned=state.rgb_use_aligned, center_depth=int(state.center_depth)
    )

@app.route("/preview")
def preview():
    return Response(state.preview_jpeg, mimetype="image/jpeg")


# ============================================================
# 深度流主循环
# ============================================================
def depth_loop():
    global current_lut

    # ---- 硬件复位 ----
    ctx = rs.context()
    devs = ctx.query_devices()
    if len(devs) > 0:
        print("[INFO] 复位 RealSense...")
        devs[0].hardware_reset()
        time.sleep(3)

    # ---- RealSense 管线 (深度 + 彩色) ----
    pipeline = rs.pipeline()
    cfg = rs.config()
    cfg.enable_stream(rs.stream.depth, WIDTH, HEIGHT, rs.format.z16, FPS)
    cfg.enable_stream(rs.stream.color, WIDTH, HEIGHT, rs.format.bgr8, FPS)
    print(f"[INFO] 启动深度+彩色流 ({WIDTH}x{HEIGHT}@{FPS}fps)")
    profile = pipeline.start(cfg)

    # 深度-彩色对齐
    align = rs.align(rs.stream.depth)

    for _ in range(30):
        pipeline.wait_for_frames()

    # ---- 虚拟摄像头 ----
    VIDIOC_S_FMT = 0xc0d05605
    V4L2_PIX_FMT_YUYV = 0x56595559

    fd = os.open(VIRTUAL_DEV, os.O_WRONLY)
    dev_fd = os.fdopen(fd, "wb", buffering=0)

    # 输出流顺时针旋转90度: 640x480 -> 480x640
    OUT_W, OUT_H = HEIGHT, WIDTH

    # v4l2_format 结构体偏移: type=0, width=8, height=12, pixfmt=16, field=20, bpl=24, sizeimage=28
    fmt = bytearray(208)
    struct.pack_into("I", fmt, 0, 2)  # VIDEO_OUTPUT
    struct.pack_into("I", fmt, 8, OUT_W)
    struct.pack_into("I", fmt, 12, OUT_H)
    struct.pack_into("I", fmt, 16, V4L2_PIX_FMT_YUYV)
    struct.pack_into("I", fmt, 24, OUT_W * 2)
    struct.pack_into("I", fmt, 28, OUT_W * OUT_H * 2)
    fcntl.ioctl(dev_fd, VIDIOC_S_FMT, fmt)
    print(f"[INFO] 虚拟摄像头 {VIRTUAL_DEV} 已就绪")

    frame_count = 0
    try:
        while True:
            frames = pipeline.wait_for_frames()
            aligned = align.process(frames)
            depth_frame = aligned.get_depth_frame()
            color_frame_aligned = aligned.get_color_frame()
            color_frame_raw = frames.get_color_frame()
            if not depth_frame or not color_frame_aligned or not color_frame_raw:
                continue

            depth_image = np.asanyarray(depth_frame.get_data())  # uint16, mm
            color_aligned = np.asanyarray(color_frame_aligned.get_data())  # BGR
            color_raw = np.asanyarray(color_frame_raw.get_data())          # BGR

            # 固定深度范围裁剪 + 归一化
            dmin = state.depth_min
            dmax = state.depth_max
            clipped = np.clip(depth_image, dmin, dmax).astype(np.float32)
            normalized = ((clipped - dmin) / (dmax - dmin) * 255).astype(np.uint8)

            # colormap 着色
            lut = current_lut
            depth_colormap = cv2.applyColorMap(normalized, lut)

            # ---- 中心区域 RGB 覆盖 ----
            rect_sz = state.rgb_rect_size
            half = rect_sz // 2
            cx, cy = WIDTH // 2, HEIGHT // 2
            y1, y2 = cy - half, cy + half
            x1, x2 = cx - half, cx + half

            # 计算中心区域平均深度 (排除深度为0的无效像素)
            center_depth_roi = depth_image[y1:y2, x1:x2]
            valid = center_depth_roi[center_depth_roi > 0]
            avg_depth = int(np.mean(valid)) if len(valid) > 0 else 0
            state.center_depth = avg_depth

            if avg_depth > 0 and avg_depth < state.rgb_threshold:
                # 选择 RGB 源: 对齐版 or 原始版
                rgb_src = color_aligned if state.rgb_use_aligned else color_raw
                roi = rgb_src[y1:y2, x1:x2].copy()
                # 美颜处理
                if state.beauty_level > 0:
                    roi = beautify(roi, state.beauty_level)
                # 瘦身: 垂直缩放后居中贴回 (图像最终会旋转90度，所以缩高度=显瘦)
                sr = state.slim_ratio
                if sr < 1.0:
                    h_roi, w_roi = roi.shape[:2]
                    new_h = int(h_roi * sr)
                    squeezed = cv2.resize(roi, (w_roi, new_h))
                    pad = (h_roi - new_h) // 2
                    canvas = depth_colormap[y1:y2, x1:x2].copy()
                    canvas[pad:pad + new_h, :] = squeezed
                    roi = canvas
                depth_colormap[y1:y2, x1:x2] = roi
                # 画边框提示 RGB 区域激活 (跟随瘦身缩放)
                sr = state.slim_ratio
                if sr < 1.0:
                    pad = (rect_sz - int(rect_sz * sr)) // 2
                    cv2.rectangle(depth_colormap, (x1, y1 + pad), (x2, y2 - pad), (0, 255, 255), 2)
                else:
                    cv2.rectangle(depth_colormap, (x1, y1), (x2, y2), (0, 255, 255), 2)

            # 左上角时间戳
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cv2.putText(depth_colormap, ts, (10, 28),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)

            # 写入虚拟摄像头 (逆时针旋转90度)
            rotated = cv2.rotate(depth_colormap, cv2.ROTATE_90_COUNTERCLOCKWISE)
            yuyv = cv2.cvtColor(rotated, cv2.COLOR_BGR2YUV_YUYV)
            dev_fd.write(yuyv.tobytes())

            # Web 预览
            frame_count += 1
            if frame_count % 3 == 0:
                preview_img = cv2.rotate(depth_colormap, cv2.ROTATE_90_COUNTERCLOCKWISE)
                _, jpeg = cv2.imencode(".jpg", preview_img, [cv2.IMWRITE_JPEG_QUALITY, 70])
                state.preview_jpeg = jpeg.tobytes()

            if frame_count % (FPS * 5) == 0:
                print(f"[INFO] {frame_count} 帧 | {state.colormap_name} | {dmin}-{dmax}mm | 中心:{avg_depth}mm")

    except Exception as e:
        print(f"[ERROR] {e}")
    finally:
        pipeline.stop()
        dev_fd.close()
        print(f"[INFO] 深度流已停止，共 {frame_count} 帧")


if __name__ == "__main__":
    t = threading.Thread(target=depth_loop, daemon=True)
    t.start()

    print(f"[INFO] Web 控制面板: http://localhost:{WEB_PORT}")
    app.run(host="0.0.0.0", port=WEB_PORT, threaded=True)
