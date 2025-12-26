# yolo_tracking/src/main.py
from __future__ import annotations

import argparse
import logging
import os
import threading

import requests
from reachy_mini import ReachyMini

from tracker import Config, run_tracking_loop

logger = logging.getLogger("yolo_tracking")


def build_cfg() -> Config:
    return Config(
        target_label=os.getenv("TARGET_TRACKING_LABEL", "person"),
        conf_thresh=float(os.getenv("TARGET_TRACKING_CONF", "0.7")),
        model_repo=os.getenv("TARGET_TRACKING_MODEL_REPO", ""),
        model_filename=os.getenv("TARGET_TRACKING_MODEL_FILE", "yolov8n.pt"),
        hz=float(os.getenv("TARGET_TRACKING_HZ", "15.0")),
        smooth_alpha=0.85,
        kp_yaw=2.5,
        kp_pitch=2.0,
        max_yaw_deg=55.0,
        max_pitch_deg=25.0,
        deadband_px=18,
        lost_timeout_s=1.0,
        scan_yaw_amp_deg=20.0,
        scan_period_s=6.0,
        scan_pitch_deg=5.0,
    )


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log-level", default="INFO")
    ap.add_argument("--timeout", type=float, default=10.0)
    return ap.parse_args()


def main() -> None:
    args = parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s %(levelname)s %(name)s:%(lineno)d | %(message)s",
    )

    cfg = build_cfg()
    stop_event = threading.Event()

    # IMPORTANT: do NOT spawn daemon, do NOT assume localhost
    with ReachyMini(
        timeout=args.timeout,
        localhost_only=False,
        spawn_daemon=False,
        media_backend="webrtc"
    ) as mini:
        logger.info("Connected to Reachy Mini — starting tracking loop")
        run_tracking_loop(mini, cfg, stop_event=stop_event)


if __name__ == "__main__":
    main()
