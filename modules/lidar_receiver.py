#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WALL-E Lidar Receiver

Receives point packets from the Unitree L2 over UDP on the wired lidar
network, converts them to points in the robot frame (x right, y forward,
z up, origin on the floor under the robot centre), removes returns from the
robot's own body, thins them, and streams compact binary frames to the
WebSocket clients that have asked for them.

Packet layout follows unitree_lidar_protocol.h from Unitree's unilidar_sdk2
(BSD 3-Clause): a 12 byte header (0x55 0xAA 0x05 0x0A, type, size), the
packet body, and a 12 byte tail (crc32, ack, reserve, 0x00 0xFF).
"""

import asyncio
import logging
import math
import socket
import struct
import time
import zlib
from pathlib import Path
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import numpy as np

from modules.task_utils import spawn

logger = logging.getLogger(__name__)

HEADER = b"\x55\xaa\x05\x0a"
TAIL = b"\x00\xff"
HEADER_SIZE = 12
TAIL_SIZE = 12
POINT_PACKET_TYPE = 102
USER_CMD_PACKET_TYPE = 100
USER_CMD_STANDBY = 2          # value 0 starts the motor, 1 puts the lidar in standby
IMU_PACKET_TYPE = 104
POINTS_PER_PACKET = 300

# Offsets inside a point packet (header included), matching LidarPointDataPacket
OFF_SEQ = 12
OFF_CALIB = 64              # a_axis_dist, b_axis_dist, theta_bias, alpha_bias, beta, xi, range_bias, range_scale
OFF_LINE = 96               # h_start, h_step, scan_period, range_min, range_max, angle_min, angle_inc, time_inc
OFF_POINT_NUM = 128
OFF_RANGES = 132
OFF_INTENSITIES = OFF_RANGES + 2 * POINTS_PER_PACKET
POINT_PACKET_MIN = OFF_INTENSITIES + POINTS_PER_PACKET + TAIL_SIZE

# Offsets inside an IMU packet (header included), matching LidarImuDataPacket:
# DataInfo (16 bytes), quaternion[4], angular_velocity[3], linear_acceleration[3]
OFF_IMU_QUAT = 28
OFF_IMU_GYRO = 44
OFF_IMU_ACCEL = 56
IMU_PACKET_MIN = OFF_IMU_ACCEL + 12 + TAIL_SIZE
GRAVITY_MS2 = 9.80665

FRAME_MAGIC = b"LDR2"
# magic, seq, stamp, point count, flags, reserved, body yaw (rad), head pan (deg), head tilt (-1..1)
FRAME_HEADER = struct.Struct("<4sIdIHHfff")
FLAG_ZLIB = 1
FLAG_YAW = 2
FLAG_HEAD = 4
FLAG_PARKED = 8
FLAG_BRAKE = 16
FLAG_BRAKE_LIMITING = 32
FLAG_SPEED = 64
FLAG_BRAKE_HOLDING = 128
SPEED_SHIFT = 8         # bits 8-15 of the flags hold the forward speed in cm/s when FLAG_SPEED is set
DRIVE_INPUT_MAX_AGE_S = 0.5
BRAKE_GAP_CLEAR = 0xFFFF
RECENT_BATCHES = 10
FLOOR_SEARCH_DEG = 12.0
RECEIVE_BUFFER_BYTES = 4 * 1024 * 1024

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    "lidar_ip": "10.44.0.62",
    "host_ip": "10.44.0.1",
    "bind_ip": "0.0.0.0",
    "lidar_port": 6101,
    "host_port": 6201,
    "mount": {
        "position_m": [0.0, 0.5, 0.22],
        "rotation_deg": [-90.0, 0.0, 0.0],
    },
    "body_box_m": {"min": [-0.45, -0.45, -0.05], "max": [0.45, 0.45, 1.4]},
    "range_m": [0.1, 15.0],
    "floor_cut_m": 0.06,
    "active": True,
    "brake": {
        "enabled": True,
        "forward_positive": True,
        "top_speed_mps": 1.0,
        "half_width_m": 0.43,
        "margin_m": 0.1,
        "max_z_m": 1.5,
        "cone_deg": 45.0,
        "lookahead_m": 4.0,
        "min_points": 6,
        "reaction_s": 0.35,
        "decel_mps2": 1.5,
        "buffer_m": 0.25,
        "max_age_s": 0.4,
        "alert_interval_s": 1.0,
    },
    "voxel_m": 0.05,
    "stream_hz": 10,
    "compress": True,
    "raw_capture_packets": 0,
    "standby_when_idle": True,
    "idle_grace_s": 15.0,
    "imu": {
        "enabled": True,
        "gyro_units": "rad_s",
        "yaw_deadband_dps": 1.5,
        "bias_time_s": 5.0,
        "tilt_warn_deg": 12.0,
        "tilt_failsafe_deg": 20.0,
        "tilt_hold_s": 0.5,
        "bump_g": 0.6,
        "bump_cooldown_s": 1.0,
    },
    "head_lag": {
        "enabled": True,
        "hold_gaze": True,
        "max_offset_deg": 35.0,
        "catch_up_delay_s": 0.25,
        "catch_up_time_s": 0.6,
        "invert": False,
    },
    "level": {
        "min_floor_points": 400,
        "max_correction_deg": 20.0,
        "max_rms_m": 0.03,
        "max_body_tilt_deg": 3.0,
    },
}


def _merge(defaults: Dict, overrides: Dict) -> Dict:
    out = dict(defaults)
    for key, value in (overrides or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _rotation(roll_deg: float, pitch_deg: float, yaw_deg: float) -> np.ndarray:
    """Rz(yaw) @ Ry(pitch) @ Rx(roll), angles in degrees."""
    r, p, y = (math.radians(a) for a in (roll_deg, pitch_deg, yaw_deg))
    rx = np.array([[1, 0, 0], [0, math.cos(r), -math.sin(r)], [0, math.sin(r), math.cos(r)]])
    ry = np.array([[math.cos(p), 0, math.sin(p)], [0, 1, 0], [-math.sin(p), 0, math.cos(p)]])
    rz = np.array([[math.cos(y), -math.sin(y), 0], [math.sin(y), math.cos(y), 0], [0, 0, 1]])
    return rz @ ry @ rx


def parse_point_packet(data: bytes) -> Optional[np.ndarray]:
    """Points in the sensor frame (metres) from one L2 point packet, as in parseFromPacketToPointCloud."""
    if len(data) < POINT_PACKET_MIN:
        return None
    a_axis, b_axis, theta_bias, alpha_bias, beta, xi, range_bias, range_scale = struct.unpack_from("<8f", data, OFF_CALIB)
    h_start, h_step, _, range_min, range_max, angle_min, angle_inc, _ = struct.unpack_from("<8f", data, OFF_LINE)
    (point_num,) = struct.unpack_from("<I", data, OFF_POINT_NUM)
    n = min(int(point_num), POINTS_PER_PACKET)
    if n == 0:
        return np.zeros((0, 3), dtype=np.float32)

    raw = np.frombuffer(data, dtype="<u2", count=n, offset=OFF_RANGES).astype(np.float32)
    idx = np.arange(n, dtype=np.float32)
    rng = range_scale * (raw + range_bias)
    keep = (raw >= 1) & (rng >= range_min) & (rng <= range_max)
    if not keep.any():
        return np.zeros((0, 3), dtype=np.float32)
    rng, idx = rng[keep], idx[keep]

    alpha = angle_min + alpha_bias + idx * angle_inc
    theta = h_start + theta_bias + idx * h_step
    sb, cb, sx, cx = math.sin(beta), math.cos(beta), math.sin(xi), math.cos(xi)
    sa, ca = np.sin(alpha), np.cos(alpha)
    a = (-cb * sx + sb * cx * sa) * rng + b_axis
    b = ca * cx * rng
    c = (sb * sx + cb * cx * sa) * rng
    st, ct = np.sin(theta), np.cos(theta)
    return np.stack([ct * a - st * b, st * a + ct * b, c + a_axis], axis=1).astype(np.float32)


def encode_frame(points: np.ndarray, seq: int, compress: bool = True, yaw: Optional[float] = None,
                 head: Optional[Tuple[float, float]] = None, parked: bool = False,
                 brake_gap: Optional[float] = None, brake_clear: bool = False,
                 brake_limiting: bool = False, brake_holding: bool = False,
                 speed_mps: Optional[float] = None) -> bytes:
    """Binary frame: header + int16 millimetre xyz, zlib compressed when asked.
    The header also carries the body's integrated yaw and the head pose when known, a flag
    while WALL-E is known to be standing still, and the auto-brake gap in centimetres
    (BRAKE_GAP_CLEAR for a clear path) while auto-braking is watching, flagged when it would hold
    forward drive below full speed and when it is holding back the driver's input right now.
    The commanded forward speed goes in the top byte of the flags when known."""
    mm = np.clip(np.round(points * 1000.0), -32767, 32767).astype("<i2")
    payload = mm.tobytes()
    flags = 0
    if compress:
        payload = zlib.compress(payload, 1)
        flags |= FLAG_ZLIB
    if yaw is not None:
        flags |= FLAG_YAW
    if head is not None:
        flags |= FLAG_HEAD
    if parked:
        flags |= FLAG_PARKED
    gap_cm = 0
    if brake_clear:
        flags |= FLAG_BRAKE
        gap_cm = BRAKE_GAP_CLEAR
    elif brake_gap is not None:
        flags |= FLAG_BRAKE
        gap_cm = int(min(BRAKE_GAP_CLEAR - 1, max(0, round(brake_gap * 100))))
        if brake_limiting:
            flags |= FLAG_BRAKE_LIMITING
        if brake_holding:
            flags |= FLAG_BRAKE_HOLDING
    if speed_mps is not None:
        flags |= FLAG_SPEED | (int(min(255, max(0, round(speed_mps * 100)))) << SPEED_SHIFT)
    pan, tilt = head if head is not None else (0.0, 0.0)
    return FRAME_HEADER.pack(FRAME_MAGIC, seq & 0xFFFFFFFF, time.time(), len(points), flags, gap_cm,
                             float(yaw or 0.0), float(pan), float(tilt)) + payload


def standby_packet(standby: bool) -> bytes:
    """User control packet that stops (standby) or starts the L2's rotation, as the SDK builds it:
    header, command type and value, then a CRC over the 8 command bytes and the 0x00 0xFF tail."""
    data = struct.pack("<II", USER_CMD_STANDBY, 1 if standby else 0)
    header = HEADER + struct.pack("<II", USER_CMD_PACKET_TYPE, HEADER_SIZE + len(data) + TAIL_SIZE)
    return header + data + struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, 0) + b"\x00\x00" + TAIL


def rotation_to_euler(r: np.ndarray) -> Tuple[float, float, float]:
    """(roll, pitch, yaw) in degrees for a matrix built as Rz(yaw) @ Ry(pitch) @ Rx(roll)."""
    pitch = math.asin(max(-1.0, min(1.0, -float(r[2, 0]))))
    roll = math.atan2(float(r[2, 1]), float(r[2, 2]))
    yaw = math.atan2(float(r[1, 0]), float(r[0, 0]))
    return math.degrees(roll), math.degrees(pitch), math.degrees(yaw)


def _align(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Smallest rotation taking unit vector a onto unit vector b."""
    v = np.cross(a, b)
    c = float(np.dot(a, b))
    if np.linalg.norm(v) < 1e-9:
        return np.eye(3)
    vx = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])
    return np.eye(3) + vx + vx @ vx / (1.0 + c)


def fit_floor(points: np.ndarray, up: np.ndarray, sensor_z: float, min_points: int) -> Optional[Dict[str, Any]]:
    """Find the floor in front of the robot: the flattest large surface below the sensor, facing within
    FLOOR_SEARCH_DEG of up. Trying many small planes and keeping the one that holds the most points leaves
    out walls, furniture and the robot's own shell, even when the saved mount angle is well out.
    Returns the plane normal (pointing up), a point on it, RMS residual and inlier count."""
    if points is None or len(points) == 0:
        return None
    d = np.hypot(points[:, 0], points[:, 1])
    sel = points[(d > 0.5) & (d < 3.0) & (points[:, 1] > 0.0) & (points[:, 2] < sensor_z + 0.5)]
    if len(sel) < min_points:
        return None
    _, first = np.unique(np.floor(sel / 0.04).astype(np.int32), axis=0, return_index=True)
    spots = sel[first]
    if len(spots) < 50:
        return None
    rng = np.random.default_rng(0)
    sample = spots if len(spots) <= 3000 else spots[rng.choice(len(spots), 3000, replace=False)]
    corners = sample[rng.integers(0, len(sample), size=(600, 3))]
    normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    size = np.linalg.norm(normals, axis=1)
    keep = size > 0.02
    normals, origins = normals[keep] / size[keep, None], corners[keep, 0]
    normals *= np.where(normals @ up < 0, -1.0, 1.0)[:, None]
    facing = normals @ up > math.cos(math.radians(FLOOR_SEARCH_DEG))
    normals, origins = normals[facing], origins[facing]
    if len(normals) == 0:
        return None
    held = [np.count_nonzero(np.abs((sample - o) @ n) < 0.02) for n, o in zip(normals, origins)]
    best = int(np.argmax(held))
    normal, centre = normals[best], origins[best]
    for tolerance in (0.04, 0.03, 0.03, 0.03):
        on = spots[np.abs((spots - centre) @ normal) < tolerance]
        if len(on) < 50:
            return None
        centre = on.mean(axis=0)
        normal = np.linalg.svd(on - centre, full_matrices=False)[2][2]
        normal = normal if normal @ up >= 0 else -normal
    resid = (sel - centre) @ normal
    resid = resid[np.abs(resid) < 0.05]
    if len(resid) < min_points:
        return None
    return {"normal": normal, "centre": centre, "rms": float(np.sqrt(np.mean(resid ** 2))), "points": int(len(resid))}


class _LidarProtocol(asyncio.DatagramProtocol):
    def __init__(self, receiver: "LidarReceiver"):
        self.receiver = receiver

    def datagram_received(self, data: bytes, addr):
        self.receiver.handle_packet(data, addr)

    def error_received(self, exc):
        self.receiver.last_error = str(exc)


class LidarReceiver:
    """UDP receiver for the Unitree L2 plus the binary point stream to the Deck."""

    def __init__(self, hardware_config: Dict[str, Any]):
        section = (hardware_config or {}).get("hardware", {}).get("lidar", {})
        self.config = _merge(DEFAULT_CONFIG, section)
        mount = self.config["mount"]
        self.set_mount(mount["position_m"], mount["rotation_deg"])
        box = self.config["body_box_m"]
        self._box_min = np.array(box["min"], dtype=np.float32)
        self._box_max = np.array(box["max"], dtype=np.float32)

        self.transport = None
        self.subscribers: Set[Any] = set()
        self._in_flight: Dict[Any, asyncio.Task] = {}
        self._pending = []
        self._frame_task: Optional[asyncio.Task] = None
        self._seq = 0

        self.source_ip: Optional[str] = None
        self.last_packet_time = 0.0
        self.last_error: Optional[str] = None
        self.imu_quaternion = None
        self.pose_source: Optional[Callable[[], Optional[Tuple[float, float]]]] = None
        self.driving_source: Optional[Callable[[], Optional[bool]]] = None
        self.tilt_callbacks: List[Callable[[str, float], None]] = []
        self.brake_callbacks: List[Callable[[float, float], None]] = []
        self.clearance_m: Optional[float] = None
        self._clearance_time = 0.0
        self._last_brake_alert = 0.0
        self._drive_fraction = 0.0
        self._drive_time = 0.0
        self._brake_hold_time = 0.0
        self.bump_callbacks: List[Callable[[float], None]] = []
        self._recent: deque = deque(maxlen=RECENT_BATCHES)
        self._imu_time = 0.0
        self._imu_count = 0
        self._imu_rate = 0.0
        self._gyro_scale = 1.0 if self.config["imu"].get("gyro_units", "rad_s") == "rad_s" else math.pi / 180.0
        self._gyro_bias = np.zeros(3)
        self._gravity = None
        self.yaw_rate = 0.0
        self.yaw = 0.0
        self.tilt_deg = 0.0
        self.accel_g = 0.0
        self._tilt_level = "ok"
        self._tilt_since = 0.0
        self._last_bump = 0.0
        self.last_level: Optional[Dict[str, Any]] = None
        self.motion_enabled: Optional[Callable[[], bool]] = None
        self._last_point_time = 0.0
        self._spin_wanted: Optional[bool] = None
        self._last_needed = 0.0
        self._last_command = 0.0
        self._power_task: Optional[asyncio.Task] = None
        self._counts = {"packets": 0, "points": 0, "bad": 0, "crc": 0, "frames": 0, "dropped": 0, "bytes": 0}
        self._rates = {"packets_per_s": 0.0, "points_per_s": 0.0, "frames_per_s": 0.0, "kbytes_per_s": 0.0}
        self._rate_mark = time.monotonic()
        self._crc_warned = False
        self._capture_left = int(self.config.get("raw_capture_packets", 0) or 0)
        self._capture_path = Path("logs/lidar_raw.bin")

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    @property
    def active(self) -> bool:
        """The Lidar screen's on/off switch: when off the L2 never spins and auto-braking is off."""
        return bool(self.config.get("active", True))

    def set_active(self, active: bool):
        self.config["active"] = bool(active)
        logger.info(f"Lidar switched {'on' if active else 'off'}")
        self.update_power()

    async def start(self):
        if not self.enabled:
            logger.info("Lidar receiver disabled in hardware_config.json")
            return
        loop = asyncio.get_running_loop()
        bind = (self.config["bind_ip"], int(self.config["host_port"]))
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BUFFER_BYTES)
            sock.bind(bind)
            sock.setblocking(False)
            self.transport, _ = await loop.create_datagram_endpoint(lambda: _LidarProtocol(self), sock=sock)
        except OSError as e:
            self.last_error = str(e)
            logger.error(f"Lidar receiver could not listen on {bind[0]}:{bind[1]}: {e}")
            return
        if self._capture_left:
            self._capture_path.parent.mkdir(parents=True, exist_ok=True)
            self._capture_path.write_bytes(b"")
            logger.info(f"Lidar raw capture: saving the first {self._capture_left} packets to {self._capture_path}")
        self._frame_task = spawn(self._frame_loop(), name="lidar_frames")
        self._power_task = spawn(self._power_loop(), name="lidar_power")
        logger.info(f"Lidar receiver listening on {bind[0]}:{bind[1]} for L2 at {self.config['lidar_ip']}")

    async def stop(self):
        if self._frame_task:
            self._frame_task.cancel()
            self._frame_task = None
        if self._power_task:
            self._power_task.cancel()
            self._power_task = None
        if self.transport:
            self.transport.close()
            self.transport = None
        self.subscribers.clear()
        self._in_flight.clear()

    # ---------- packets ----------

    def handle_packet(self, data: bytes, addr):
        if len(data) < HEADER_SIZE + TAIL_SIZE or data[:4] != HEADER:
            self._counts["bad"] += 1
            return
        packet_type, packet_size = struct.unpack_from("<II", data, 4)
        if packet_size > len(data) or packet_size < HEADER_SIZE + TAIL_SIZE or data[packet_size - 2:packet_size] != TAIL:
            self._counts["bad"] += 1
            return
        packet = data[:packet_size]
        (crc,) = struct.unpack_from("<I", packet, packet_size - TAIL_SIZE)
        body = packet[HEADER_SIZE:packet_size - TAIL_SIZE]
        if (zlib.crc32(body) & 0xFFFFFFFF != crc
                and zlib.crc32(packet[:packet_size - TAIL_SIZE]) & 0xFFFFFFFF != crc):
            self._counts["crc"] += 1
            if not self._crc_warned:
                self._crc_warned = True
                logger.warning("Lidar packet CRC mismatch - accepting packets, check the raw capture if points look wrong")

        self.source_ip = addr[0]
        self.last_packet_time = time.monotonic()
        self._counts["packets"] += 1
        if self._capture_left > 0:
            self._capture_left -= 1
            with open(self._capture_path, "ab") as f:
                f.write(struct.pack("<I", len(packet)) + packet)

        if packet_type == POINT_PACKET_TYPE:
            self._last_point_time = self.last_packet_time
            pts = parse_point_packet(packet)
            if pts is not None and len(pts):
                self._pending.append(pts)
                self._counts["points"] += len(pts)
        elif (packet_type == IMU_PACKET_TYPE and packet_size >= IMU_PACKET_MIN
              and self.config["imu"].get("enabled", True)):
            self.imu_quaternion = struct.unpack_from("<4f", packet, OFF_IMU_QUAT)
            gyro = np.array(struct.unpack_from("<3f", packet, OFF_IMU_GYRO), dtype=np.float64)
            accel = np.array(struct.unpack_from("<3f", packet, OFF_IMU_ACCEL), dtype=np.float64)
            self.handle_imu(gyro, accel, time.monotonic())

    # ---------- motor ----------

    def _spin_needed(self) -> bool:
        """The lidar is needed while someone watches the Lidar screen or the tracks are enabled."""
        if not self.active:
            return False
        if not self.config.get("standby_when_idle", True):
            return True
        if self.subscribers:
            return True
        try:
            return bool(self.motion_enabled and self.motion_enabled())
        except Exception:
            return True

    def update_power(self):
        """Start or stop the rotation to match what's needed, and re-send if the lidar didn't follow.
        Rotation keeps going for idle_grace_s after the last need so quick toggles don't cycle the motor."""
        if self.transport is None:
            return
        now = time.monotonic()
        needed = self._spin_needed()
        if needed:
            self._last_needed = now
        grace = float(self.config.get("idle_grace_s", 15.0))
        want = needed or (self.active and self._last_needed > 0 and now - self._last_needed < grace)
        points_flowing = now - self._last_point_time < 2.0
        changed = want != self._spin_wanted
        stuck = now - self._last_command > 5.0 and want != points_flowing
        if not (changed or stuck):
            return
        self._spin_wanted = want
        self._last_command = now
        addr = (self.source_ip or self.config["lidar_ip"], int(self.config["lidar_port"]))
        try:
            self.transport.sendto(standby_packet(not want), addr)
        except OSError as e:
            logger.warning(f"Lidar {'start' if want else 'standby'} command failed: {e}")
            return
        if changed:
            logger.info(f"Lidar {'starting rotation' if want else 'going to standby'} ({addr[0]}:{addr[1]})")
        else:
            logger.debug(f"Lidar {'start' if want else 'standby'} command re-sent")

    async def _power_loop(self):
        while True:
            self.update_power()
            await asyncio.sleep(1.0)

    # ---------- auto-brake ----------

    def _brake_frame_fields(self) -> Dict[str, Any]:
        if not self.brake_watching():
            return {}
        gap = self.brake_gap()
        if gap is None:
            return {"brake_clear": True}
        allowed = self.allowed_speed_fraction()
        return {"brake_gap": gap, "brake_limiting": allowed is not None and allowed < 1.0,
                "brake_holding": time.monotonic() - self._brake_hold_time < DRIVE_INPUT_MAX_AGE_S}

    def forward_speed(self) -> Optional[float]:
        """Commanded forward speed in m/s (0 when stopped, turning on the spot or reversing).
        None when the track state isn't known."""
        if self.driving_source is None:
            return None
        try:
            driving = self.driving_source()
        except Exception:
            return None
        if driving is None:
            return None
        if not driving or time.monotonic() - self._drive_time > DRIVE_INPUT_MAX_AGE_S:
            return 0.0
        return self._drive_fraction * float(self.config["brake"]["top_speed_mps"])

    def _brake_strip(self) -> Dict[str, float]:
        """The strip auto-brake watches and the figures behind its stopping distance, for the Deck to draw."""
        cfg = self.config["brake"]
        return {
            "half_width_m": float(cfg["half_width_m"]) + float(cfg["margin_m"]),
            "front_m": float(self._box_max[1]),
            "reaction_s": float(cfg["reaction_s"]),
            "decel_mps2": float(cfg["decel_mps2"]),
            "buffer_m": float(cfg["buffer_m"]),
        }

    def _update_clearance(self, pts: np.ndarray):
        """Free distance ahead of WALL-E's front edge along a corridor as wide as the tracks plus a margin.
        The min_points-th nearest return counts, so a few stray points don't stop him. Only returns within
        cone_deg above or below the sensor's level count, which leaves out his own frame, shell and head."""
        cfg = self.config["brake"]
        front = float(self._box_max[1])
        half = float(cfg["half_width_m"]) + float(cfg["margin_m"])
        sel = pts[(np.abs(pts[:, 0]) <= half) & (pts[:, 1] > front)
                  & (pts[:, 1] < front + float(cfg["lookahead_m"])) & (pts[:, 2] <= float(cfg["max_z_m"]))]
        slope = math.tan(math.radians(min(89.0, max(1.0, float(cfg["cone_deg"])))))
        sel = sel[np.abs(sel[:, 2] - self._pos[2]) <= slope * (sel[:, 1] - self._pos[1])]
        need = max(1, int(cfg["min_points"]))
        if len(sel) < need:
            self.clearance_m = None
        else:
            self.clearance_m = float(np.partition(sel[:, 1], need - 1)[need - 1] - front)
        self._clearance_time = time.monotonic()

    def brake_watching(self) -> bool:
        """Auto-braking is switched on and has fresh lidar data."""
        cfg = self.config["brake"]
        return (self.enabled and self.active and bool(cfg.get("enabled", True))
                and time.monotonic() - self._clearance_time <= float(cfg["max_age_s"]))

    def brake_gap(self) -> Optional[float]:
        """Room left before auto-brake stops forward drive completely: 0 means it won't move forward.
        None for a clear path."""
        if self.clearance_m is None:
            return None
        return max(0.0, self.clearance_m - float(self.config["brake"]["buffer_m"]))

    def allowed_speed_fraction(self) -> Optional[float]:
        """Fastest forward speed, as a fraction of top speed, that can still stop before the obstacle ahead.
        None when there's no limit: lidar off, braking disabled, no fresh data, or a clear path."""
        cfg = self.config["brake"]
        if not (self.enabled and self.active and cfg.get("enabled", True)):
            return None
        if time.monotonic() - self._clearance_time > float(cfg["max_age_s"]) or self.clearance_m is None:
            return None
        room = self.clearance_m - float(cfg["buffer_m"])
        if room <= 0:
            return 0.0
        a, tr = float(cfg["decel_mps2"]), float(cfg["reaction_s"])
        v = a * (-tr + math.sqrt(tr * tr + 2 * room / a))
        return min(1.0, v / float(cfg["top_speed_mps"]))

    def limit_forward(self, forward: float, speed_factor: float = 1.0) -> float:
        """Cap a forward drive input (-1..1, before the crowd speed factor) to what can stop in time.
        Reversing and turning are never limited."""
        limited = self._cap_forward(forward, speed_factor)
        sign = 1.0 if self.config["brake"].get("forward_positive", True) else -1.0
        self._drive_time = time.monotonic()
        self._drive_fraction = min(1.0, max(0.0, limited * sign * speed_factor))
        if limited != forward:
            self._brake_hold_time = self._drive_time
        return limited

    def _cap_forward(self, forward: float, speed_factor: float) -> float:
        cfg = self.config["brake"]
        sign = 1.0 if cfg.get("forward_positive", True) else -1.0
        ahead = forward * sign
        if ahead <= 0:
            return forward
        allowed = self.allowed_speed_fraction()
        if allowed is None or speed_factor <= 0:
            return forward
        cap = allowed / speed_factor
        if ahead <= cap:
            return forward
        now = time.monotonic()
        if now - self._last_brake_alert >= float(cfg["alert_interval_s"]):
            self._last_brake_alert = now
            logger.info(f"Auto-brake: obstacle {self.clearance_m:.2f} m ahead, forward limited to {allowed * 100:.0f}%")
            for callback in self.brake_callbacks:
                try:
                    callback(self.clearance_m, allowed)
                except Exception as e:
                    logger.error(f"Lidar brake callback error: {e}")
        return max(0.0, cap) * sign

    # ---------- mount ----------

    def reload_config(self, hardware_config: Dict[str, Any]):
        """Apply a reloaded hardware_config: mount, body crop box and every other lidar setting."""
        section = (hardware_config or {}).get("hardware", {}).get("lidar", {})
        config = _merge(DEFAULT_CONFIG, section)
        box = config["body_box_m"]
        self._box_min = np.array(box["min"], dtype=np.float32)
        self._box_max = np.array(box["max"], dtype=np.float32)
        self.config = config
        mount = config["mount"]
        self.set_mount(mount["position_m"], mount["rotation_deg"])
        logger.info("Lidar config reloaded: mount position %s rotation %s",
                    mount["position_m"], mount["rotation_deg"])

    def set_mount(self, position_m, rotation_deg):
        """Apply a sensor mounting position (metres) and rotation (roll, pitch, yaw degrees)."""
        self.config["mount"] = {"position_m": [float(v) for v in position_m],
                                "rotation_deg": [float(v) for v in rotation_deg]}
        self._rot = _rotation(*self.config["mount"]["rotation_deg"]).astype(np.float32)
        self._pos = np.array(self.config["mount"]["position_m"], dtype=np.float32)

    def level_floor(self) -> Dict[str, Any]:
        """Work out the mount tilt and height from the floor in front of the robot.
        Returns the corrected mount, or an error, without applying or saving it.
        The floor is checked against gravity, both seen by the sensor, so a lidar that has moved
        since it was last calibrated can still be levelled."""
        lv = self.config["level"]
        if not self._recent:
            return {"ok": False, "error": "No lidar data yet"}
        sensor_pts = np.concatenate(list(self._recent)).astype(np.float64)
        rot = self._rot.astype(np.float64)
        pos = self._pos.astype(np.float64)
        robot_pts = sensor_pts @ rot.T + pos
        up = np.array([0.0, 0.0, 1.0])
        gravity = self._gravity if self.imu_fresh() else None
        if gravity is not None:
            up = gravity / max(1e-6, float(np.linalg.norm(gravity)))
        fit = fit_floor(robot_pts, up, float(pos[2]), int(lv["min_floor_points"]))
        if fit is None:
            return {"ok": False, "error": "Not enough clear floor in front of WALL-E"}
        if fit["rms"] > lv["max_rms_m"]:
            return {"ok": False, "error": f"Floor isn't flat enough (spread {fit['rms'] * 100:.1f} cm)"}
        if gravity is not None:
            slope = math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(fit["normal"], up))))))
            if slope > lv["max_body_tilt_deg"]:
                return {"ok": False, "error": f"Floor and gravity differ by {slope:.1f} deg"}
        correction = _align(fit["normal"], np.array([0.0, 0.0, 1.0]))
        angle = math.degrees(math.acos(max(-1.0, min(1.0, float(fit["normal"][2])))))
        if angle > lv["max_correction_deg"]:
            return {"ok": False, "error": f"Correction of {angle:.1f} deg is too large; check the mount"}
        new_rot = correction @ rot
        height = float((pos - fit["centre"]) @ fit["normal"])
        new_pos = [float(pos[0]), float(pos[1]), height]
        roll, pitch, yaw = rotation_to_euler(new_rot)
        return {"ok": True, "position_m": [round(v, 4) for v in new_pos],
                "rotation_deg": [round(roll, 3), round(pitch, 3), round(yaw, 3)],
                "corrected_deg": round(angle, 2), "height_m": round(new_pos[2], 3),
                "floor_points": fit["points"], "rms_cm": round(fit["rms"] * 100, 2)}

    # ---------- imu ----------

    def parked(self) -> bool:
        """True only when WALL-E is known to be still: the tracks aren't being driven and,
        if the IMU is on, it isn't turning."""
        if self.driving_source is None:
            return False
        try:
            driving = self.driving_source()
        except Exception:
            return False
        if driving is None or driving:
            return False
        return not (self.imu_fresh() and self.yaw_rate != 0.0)

    def imu_fresh(self) -> bool:
        return bool(self.config["imu"].get("enabled", True)) and time.monotonic() - self._imu_time < 0.5

    def handle_imu(self, gyro_sensor: np.ndarray, accel_sensor: np.ndarray, now: float):
        """Turn rate, integrated yaw, tilt from gravity, and bump detection, in the robot frame."""
        cfg = self.config["imu"]
        dt = min(0.1, now - self._imu_time) if self._imu_time else 0.0
        self._imu_time = now
        self._imu_count += 1
        rot = self._rot.astype(np.float64)
        gyro = rot @ (gyro_sensor * self._gyro_scale)
        accel = rot @ accel_sensor
        norm = float(np.linalg.norm(accel))
        if norm > 3.0:
            accel = accel / GRAVITY_MS2
            norm /= GRAVITY_MS2
        self.accel_g = norm

        if self._gravity is None:
            self._gravity = accel.copy()
        if dt > 0:
            k = min(1.0, dt / 0.2)
            high = accel - self._gravity
            self._gravity += (accel - self._gravity) * k
            still = abs(norm - 1.0) < 0.05 and float(np.linalg.norm(gyro - self._gyro_bias)) < math.radians(3.0)
            if still:
                self._gyro_bias += (gyro - self._gyro_bias) * min(1.0, dt / max(0.1, cfg["bias_time_s"]))
            rate = float(gyro[2] - self._gyro_bias[2])
            if abs(math.degrees(rate)) < cfg["yaw_deadband_dps"]:
                rate = 0.0
            self.yaw_rate = rate
            self.yaw = (self.yaw + rate * dt + math.pi) % (2 * math.pi) - math.pi
            self._check_bump(float(np.linalg.norm(high)), now)

        g = self._gravity / max(1e-6, float(np.linalg.norm(self._gravity)))
        self.tilt_deg = math.degrees(math.acos(max(-1.0, min(1.0, float(g[2])))))
        self._check_tilt(now)

    def _check_tilt(self, now: float):
        cfg = self.config["imu"]
        if self.tilt_deg >= cfg["tilt_failsafe_deg"]:
            level = "failsafe"
        elif self.tilt_deg >= cfg["tilt_warn_deg"]:
            level = "warn"
        else:
            level = "ok"
        if level == "ok":
            self._tilt_since = 0.0
            if self._tilt_level != "ok":
                self._tilt_level = "ok"
                logger.info(f"Lidar IMU: body level again ({self.tilt_deg:.1f} deg)")
                self._notify_tilt("ok")
            return
        if not self._tilt_since:
            self._tilt_since = now
        if level != self._tilt_level and now - self._tilt_since >= cfg["tilt_hold_s"]:
            self._tilt_level = level
            logger.warning(f"Lidar IMU: body tilted {self.tilt_deg:.1f} deg ({level})")
            self._notify_tilt(level)

    def _notify_tilt(self, level: str):
        for callback in self.tilt_callbacks:
            try:
                callback(level, self.tilt_deg)
            except Exception as e:
                logger.error(f"Lidar tilt callback error: {e}")

    def _check_bump(self, jolt_g: float, now: float):
        cfg = self.config["imu"]
        if jolt_g < cfg["bump_g"] or now - self._last_bump < cfg["bump_cooldown_s"]:
            return
        self._last_bump = now
        logger.info(f"Lidar IMU: bump of {jolt_g:.2f} g")
        for callback in self.bump_callbacks:
            try:
                callback(jolt_g)
            except Exception as e:
                logger.error(f"Lidar bump callback error: {e}")

    # ---------- frames ----------

    def _to_robot(self, pts: np.ndarray) -> np.ndarray:
        p = pts @ self._rot.T + self._pos
        lo, hi = self.config["range_m"]
        d = np.linalg.norm(pts, axis=1)
        inside = np.all((p >= self._box_min) & (p <= self._box_max), axis=1)
        floor = p[:, 2] < float(self.config.get("floor_cut_m", 0.06))
        return p[(d >= lo) & (d <= hi) & ~inside & ~floor]

    def _thin(self, pts: np.ndarray) -> np.ndarray:
        voxel = float(self.config.get("voxel_m", 0.05))
        if voxel <= 0 or len(pts) == 0:
            return pts
        _, first = np.unique(np.floor(pts / voxel).astype(np.int32), axis=0, return_index=True)
        return pts[np.sort(first)]

    async def _frame_loop(self):
        interval = 1.0 / max(1.0, float(self.config.get("stream_hz", 10)))
        while True:
            await asyncio.sleep(interval)
            self._update_rates()
            if not self._pending:
                continue
            batch, self._pending = self._pending, []
            raw = np.concatenate(batch)
            self._recent.append(raw)
            robot_pts = self._to_robot(raw)
            self._update_clearance(robot_pts)
            if not self.subscribers:
                continue
            pts = self._thin(robot_pts)
            self._seq += 1
            head = None
            if self.pose_source is not None:
                try:
                    head = self.pose_source()
                except Exception:
                    head = None
            frame = encode_frame(pts, self._seq, bool(self.config.get("compress", True)),
                                 yaw=self.yaw if self.imu_fresh() else None, head=head, parked=self.parked(),
                                 speed_mps=self.forward_speed(),
                                 **self._brake_frame_fields())
            self._counts["frames"] += 1
            for ws in list(self.subscribers):
                task = self._in_flight.get(ws)
                if task is not None and not task.done():
                    self._counts["dropped"] += 1
                    continue
                self._counts["bytes"] += len(frame)
                self._in_flight[ws] = spawn(self._send(ws, frame), name="lidar_send")

    async def _send(self, ws, frame: bytes):
        try:
            await ws.send(frame)
        except Exception:
            self.unsubscribe(ws)

    def _update_rates(self):
        now = time.monotonic()
        span = now - self._rate_mark
        if span < 1.0:
            return
        c = self._counts
        self._imu_rate = self._imu_count / span
        self._imu_count = 0
        self._rates = {
            "packets_per_s": c["packets"] / span,
            "points_per_s": c["points"] / span,
            "frames_per_s": c["frames"] / span,
            "kbytes_per_s": c["bytes"] / span / 1024.0,
        }
        if c["bad"] or c["dropped"]:
            logger.debug(f"Lidar: {c['bad']} bad packets, {c['dropped']} frames dropped in the last {span:.1f}s")
        for key in ("packets", "points", "frames", "bytes", "bad", "dropped"):
            c[key] = 0
        self._rate_mark = now

    # ---------- clients ----------

    def subscribe(self, ws):
        self.subscribers.add(ws)
        logger.info(f"Lidar stream started for a client ({len(self.subscribers)} watching)")
        self.update_power()

    def unsubscribe(self, ws):
        if ws in self.subscribers:
            self.subscribers.discard(ws)
            logger.info(f"Lidar stream stopped for a client ({len(self.subscribers)} watching)")
        self._in_flight.pop(ws, None)

    def is_connected(self) -> bool:
        return self.last_packet_time > 0 and time.monotonic() - self.last_packet_time < 2.0

    def status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "active": self.active,
            "clearance_m": None if self.clearance_m is None else round(self.clearance_m, 2),
            "brake_gap_m": None if self.brake_gap() is None else round(self.brake_gap(), 2),
            "brake_strip": self._brake_strip(),
            "listening": self.transport is not None,
            "connected": self.is_connected(),
            "lidar_ip": self.source_ip or self.config["lidar_ip"],
            "packets_per_s": round(self._rates["packets_per_s"], 1),
            "points_per_s": int(self._rates["points_per_s"]),
            "frames_per_s": round(self._rates["frames_per_s"], 1),
            "kbytes_per_s": round(self._rates["kbytes_per_s"], 1),
            "crc_errors": self._counts["crc"],
            "watching": len(self.subscribers),
            "spinning": time.monotonic() - self._last_point_time < 2.0,
            "standby": self._spin_wanted is False,
            "error": self.last_error,
            "mount": self.config["mount"],
            "imu": {
                "connected": self.imu_fresh(),
                "rate_hz": round(self._imu_rate, 1),
                "tilt_deg": round(self.tilt_deg, 1),
                "tilt_level": self._tilt_level,
                "yaw_rate_dps": round(math.degrees(self.yaw_rate), 1),
                "accel_g": round(self.accel_g, 3),
            },
            "last_level": self.last_level,
        }
