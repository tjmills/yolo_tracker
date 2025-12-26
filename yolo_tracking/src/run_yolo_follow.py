from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path

import numpy as np
import requests
import torch

try:
    from supervision import Detections
    from ultralytics import YOLO  # type: ignore
except ImportError as e:
    raise ImportError(
        "Missing YOLO deps. Install extras, e.g. pip install '.[yolo_vision]'"
    ) from e

from huggingface_hub import hf_hub_download
from reachy_mini import ReachyMini
from reachy_mini.utils import create_head_pose

logger = logging.getLogger("reachy_yolo_follow")


DEFAULT_TARGET = "person"
DEFAULT_MODEL_FILE = "yolov8n.pt"


@dataclass
class Config:
    target_label: str = DEFAULT_TARGET
    conf_thresh: float = 0.7
    model_repo: str = ""
    model_filename: str = DEFAULT_MODEL_FILE
    hz: float = 15.0

    smooth_alpha: float = 0.85
    kp_yaw: float = 2.5
    kp_pitch: float = 2.0

    max_yaw_deg: float = 55.0
    max_pitch_deg: float = 25.0

    deadband_px: int = 18
    lost_timeout_s: float = 1.0

    scan_yaw_amp_deg: float = 20.0
    scan_period_s: float = 6.0
    scan_pitch_deg: float = 5.0


def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


class YoloDetector:
    def __init__(self, model_repo: str, model_filename: str, device: str) -> None:
        model_path = model_filename
        if model_repo:
            try:
                token = os.getenv("HF_TOKEN")
                model_path = hf_hub_download(
                    repo_id=model_repo,
                    filename=model_filename,
                    token=token,
                )
                logger.info("Downloaded YOLO model from %s/%s", model_repo, model_filename)
            except Exception as e:
                logger.warning(
                    "Failed to download YOLO model from HF (%s). Falling back to %s.",
                    e,
                    model_filename,
                )
                model_path = model_filename

        self.model = YOLO(model_path).to(device)
        logger.info("Loaded YOLO weights=%s device=%s", model_path, device)

    def detect(self, frame: np.ndarray) -> tuple[Detections, dict[int, str]]:
        results = self.model(frame, verbose=False)
        return Detections.from_ultralytics(results[0]), results[0].names


def pick_best_detection(
    detections: Detections,
    class_names: dict[int, str],
    target_label: str,
    conf_thresh: float,
) -> np.ndarray | None:
    if detections.xyxy.shape[0] == 0:
        return None
    if detections.confidence is None or detections.class_id is None:
        return None

    mask = detections.confidence >= conf_thresh
    if target_label:
        target = target_label.lower()
        class_ids = np.asarray(detections.class_id, dtype=int)
        name_mask = np.array(
            [class_names.get(int(cid), "").lower() == target for cid in class_ids],
            dtype=bool,
        )
        mask = mask & name_mask

    if not np.any(mask):
        return None

    indices = np.where(mask)[0]
    boxes = detections.xyxy[indices]
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    best_idx = indices[np.argmax(areas)]
    return detections.xyxy[best_idx]


def _configure_macos_gstreamer_env() -> None:
    # Only relevant when running on macOS host (not inside Linux container).
    if sys.platform != "darwin":
        return

    prefixes = [Path("/opt/homebrew"), Path("/usr/local")]
    for prefix in prefixes:
        lib_dir = prefix / "lib"
        gi_dir = lib_dir / "girepository-1.0"
        gst_dir = lib_dir / "gstreamer-1.0"
        if not lib_dir.exists():
            continue

        if os.environ.get("DYLD_LIBRARY_PATH") is None and (lib_dir / "libglib-2.0.0.dylib").exists():
            os.environ["DYLD_LIBRARY_PATH"] = str(lib_dir)
        if os.environ.get("GI_TYPELIB_PATH") is None and gi_dir.exists():
            os.environ["GI_TYPELIB_PATH"] = str(gi_dir)
        if os.environ.get("GST_PLUGIN_PATH") is None and gst_dir.exists():
            os.environ["GST_PLUGIN_PATH"] = str(gst_dir)


def _log_remote_media_hints() -> None:
    try:
        version = metadata.version("reachy-mini")
    except metadata.PackageNotFoundError:
        version = "unknown"
    logger.warning(
        "reachy-mini=%s. Wireless camera uses WebRTC; if camera fails in container you may "
        "need extra system deps or to run tracking on the host.",
        version,
    )


def wait_for_backend_ready_or_die(dashboard_url: str, timeout_s: float) -> None:
    """
    Fast, explicit readiness check.
    If backend never becomes ready, the Zenoh client will look like a "can't connect" hang.
    """
    end = time.time() + timeout_s
    status_url = dashboard_url.rstrip("/") + "/api/daemon/status"
    last = None

    while time.time() < end:
        r = requests.get(status_url, timeout=3)
        r.raise_for_status()
        d = r.json()
        last = d

        backend = (d or {}).get("backend_status") or {}
        ready = bool(backend.get("ready"))
        last_alive = backend.get("last_alive")

        if ready and last_alive is not None:
            logger.info("Daemon backend is READY (last_alive=%s)", last_alive)
            return

        logger.info(
            "Daemon backend not ready yet (ready=%s last_alive=%s). Waiting...",
            ready,
            last_alive,
        )
        time.sleep(0.5)

    # Fail with a clear error payload
    raise RuntimeError(
        "Reachy daemon backend never became ready within timeout.\n"
        f"dashboard_url={dashboard_url}\n"
        f"last_status={last}\n"
        "Fix on robot/dashboard side: backend_status.ready must become true (hardware backend alive)."
    )


def run_tracking_loop(mini: ReachyMini, cfg: Config, stop_event: threading.Event | None) -> None:
    device = "cuda" if torch.cuda.is_available() else "cpu"
    detector = YoloDetector(cfg.model_repo, cfg.model_filename, device=device)

    sdx, sdy = 0.0, 0.0
    yaw_deg, pitch_deg = 0.0, 0.0

    last_seen = 0.0
    dt = 1.0 / cfg.hz
    t0 = time.time()

    logger.info("Starting tracking loop (target=%s conf=%.2f hz=%.1f)", cfg.target_label, cfg.conf_thresh, cfg.hz)

    while True:
        if stop_event is not None and stop_event.is_set():
            logger.info("Stop requested; exiting.")
            return

        loop_start = time.time()

        frame = mini.media.get_frame()
        if frame is None:
            # With WebRTC, frames may start as None briefly.
            continue

        h, w = frame.shape[:2]
        cx, cy = w / 2, h / 2

        detections, class_names = detector.detect(frame)
        bbox = pick_best_detection(detections, class_names, cfg.target_label, cfg.conf_thresh)

        if bbox is not None:
            last_seen = time.time()

            tx = (bbox[0] + bbox[2]) / 2
            ty = (bbox[1] + bbox[3]) / 2
            dx_px = tx - cx
            dy_px = ty - cy

            if abs(dx_px) < cfg.deadband_px:
                dx_px = 0.0
            if abs(dy_px) < cfg.deadband_px:
                dy_px = 0.0

            dx = dx_px / (w / 2)
            dy = dy_px / (h / 2)

            sdx = cfg.smooth_alpha * sdx + (1 - cfg.smooth_alpha) * dx
            sdy = cfg.smooth_alpha * sdy + (1 - cfg.smooth_alpha) * dy

            yaw_deg += cfg.kp_yaw * sdx
            pitch_deg += cfg.kp_pitch * (-sdy)
        else:
            if time.time() - last_seen > cfg.lost_timeout_s:
                t = time.time() - t0
                yaw_deg = cfg.scan_yaw_amp_deg * math.sin(2 * math.pi * t / cfg.scan_period_s)
                pitch_deg = cfg.scan_pitch_deg

        yaw_deg = clamp(yaw_deg, -cfg.max_yaw_deg, cfg.max_yaw_deg)
        pitch_deg = clamp(pitch_deg, -cfg.max_pitch_deg, cfg.max_pitch_deg)

        pose = create_head_pose(
            z=0.0,
            roll=0.0,
            pitch=pitch_deg,
            yaw=yaw_deg,
            degrees=True,
            mm=True,
        )
        mini.set_target(head=pose)

        elapsed = time.time() - loop_start
        if elapsed < dt:
            time.sleep(dt - elapsed)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Reachy Mini YOLO follower (single-file runner)")
    ap.add_argument("--robot-ip", default=os.getenv("REACHY_ROBOT_IP", "192.168.86.30"))
    ap.add_argument("--dashboard-port", type=int, default=int(os.getenv("REACHY_DASHBOARD_PORT", "8000")))

    ap.add_argument("--timeout", type=float, default=float(os.getenv("REACHY_TIMEOUT", "30")))
    ap.add_argument("--ready-timeout", type=float, default=float(os.getenv("REACHY_READY_TIMEOUT", "20")))
    ap.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))

    ap.add_argument("--target", default=os.getenv("TARGET_TRACKING_LABEL", DEFAULT_TARGET))
    ap.add_argument("--conf", type=float, default=float(os.getenv("TARGET_TRACKING_CONF", "0.7")))
    ap.add_argument("--model-repo", default=os.getenv("TARGET_TRACKING_MODEL_REPO", ""))
    ap.add_argument("--model-file", default=os.getenv("TARGET_TRACKING_MODEL_FILE", DEFAULT_MODEL_FILE))
    ap.add_argument("--hz", type=float, default=float(os.getenv("TARGET_TRACKING_HZ", "15.0")))

    ap.add_argument(
        "--media",
        default=os.getenv("REACHY_MEDIA_BACKEND", "webrtc"),
        choices=["webrtc", "gstreamer", "default", "default_no_video", "no_media"],
        help="Media backend. In containers, 'no_media' helps debug control-plane; 'webrtc' needed for frames.",
    )
    return ap.parse_args()


def main() -> None:
    args = parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s:%(lineno)d | %(message)s",
    )

    dashboard_url = f"http://{args.robot_ip}:{args.dashboard_port}"
    logger.info("dashboard_url=%s", dashboard_url)

    # Fast fail if backend isn't alive. This matches what you observed: backend_status.ready=false.
    wait_for_backend_ready_or_die(dashboard_url, timeout_s=args.ready_timeout)

    cfg = Config(
        target_label=args.target,
        conf_thresh=args.conf,
        model_repo=args.model_repo,
        model_filename=args.model_file,
        hz=args.hz,
    )

    # macOS-only env helper (won't do anything in Linux containers)
    if args.media in ("gstreamer", "webrtc"):
        _configure_macos_gstreamer_env()

    stop_event = threading.Event()

    try:
        with ReachyMini(
            robot_name="reachy_mini",
            localhost_only=False,   # critical for LAN/wireless
            spawn_daemon=False,
            timeout=args.timeout,
            media_backend=args.media,
        ) as mini:
            logger.info("ReachyMini connected. media_backend=%s", args.media)

            if args.media == "no_media":
                raise RuntimeError(
                    "media_backend=no_media: no frames available, so YOLO tracking cannot run.\n"
                    "Use this mode only to validate robot control-plane connectivity.\n"
                    "Re-run with --media webrtc once the camera pipeline works."
                )

            if mini.media.camera is None:
                _log_remote_media_hints()
                raise RuntimeError(
                    f"Camera not initialized (backend={mini.media.backend.value}). "
                    "For wireless version, ensure streaming is enabled on the daemon."
                )

            run_tracking_loop(mini, cfg, stop_event=stop_event)

    except (ModuleNotFoundError, ValueError):
        _log_remote_media_hints()
        raise


if __name__ == "__main__":
    main()
