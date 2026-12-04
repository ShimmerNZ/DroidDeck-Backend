#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Log level groups shared by the Steam Deck Settings screen and the backend.

The Deck sends one level per group; each group sets the Python loggers of
the backend modules that belong to it. Levels are kept in
hardware_config.json under hardware.logging so they survive a restart.
"""

import logging
from typing import Dict, List, Optional

LEVEL_NAMES = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")

LOG_GROUPS: Dict[str, List[str]] = {
    "camera": ["modules.camera_proxy", "modules.lidar_receiver"],
    "servo": [
        "modules.hardware_service", "modules.motion_system", "modules.shared_serial_manager",
        "modules.nema23_controller", "modules.servo_utils",
    ],
    "controller": ["modules.controller_input_handler", "modules.bluetooth_controller"],
    "scenes": [
        "modules.scene_engine", "modules.audio_controller", "modules.audio_utils",
        "modules.bottango_watcher", "modules.bottango_live_driver", "bottango_converter",
    ],
    "attention": ["modules.attention_controller", "modules.head_motion"],
    "network": ["modules.websocket_handler", "web.webapp"],
}


def _level(name) -> Optional[int]:
    name = str(name or "").upper()
    return getattr(logging, name) if name in LEVEL_NAMES else None


def apply_log_levels(debug_level: Optional[str], module_debug: Optional[Dict[str, str]]) -> List[str]:
    """Set the root level and each known group's loggers; returns what was applied"""
    applied = []
    root = _level(debug_level)
    if root is not None:
        logging.getLogger().setLevel(root)
        applied.append(f"global={debug_level.upper()}")
    for group, level_name in (module_debug or {}).items():
        level = _level(level_name)
        if level is None or group not in LOG_GROUPS:
            continue
        for logger_name in LOG_GROUPS[group]:
            logging.getLogger(logger_name).setLevel(level)
        applied.append(f"{group}={level_name.upper()}")
    return applied


def saved_log_levels(hardware_config: Dict) -> Dict:
    """The logging section of a loaded hardware_config.json, or an empty dict"""
    if not isinstance(hardware_config, dict):
        return {}
    section = hardware_config.get("hardware", {}).get("logging", {})
    return section if isinstance(section, dict) else {}
