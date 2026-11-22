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
from typing import Any, Dict, Optional, Set

import numpy as np

from modules.task_utils import spawn

logger = logging.getLogger(__name__)

HEADER = b"\x55\xaa\x05\x0a"
TAIL = b"\x00\xff"
HEADER_SIZE = 12
TAIL_SIZE = 12
POINT_PACKET_TYPE = 102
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

FRAME_MAGIC = b"LDR1"
FRAME_HEADER = struct.Struct("<4sIdIH2x")   # magic, seq, stamp, point count, flags
FLAG_ZLIB = 1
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
    "voxel_m": 0.05,
    "stream_hz": 10,
    "compress": True,
    "raw_capture_packets": 0,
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


def encode_frame(points: np.ndarray, seq: int, compress: bool = True) -> bytes:
    """Binary frame: header + int16 millimetre xyz, zlib compressed when asked."""
    mm = np.clip(np.round(points * 1000.0), -32767, 32767).astype("<i2")
    payload = mm.tobytes()
    flags = 0
    if compress:
        payload = zlib.compress(payload, 1)
        flags |= FLAG_ZLIB
    return FRAME_HEADER.pack(FRAME_MAGIC, seq & 0xFFFFFFFF, time.time(), len(points), flags) + payload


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
        self._rot = _rotation(*mount["rotation_deg"]).astype(np.float32)
        self._pos = np.array(mount["position_m"], dtype=np.float32)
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
        self._counts = {"packets": 0, "points": 0, "bad": 0, "crc": 0, "frames": 0, "dropped": 0, "bytes": 0}
        self._rates = {"packets_per_s": 0.0, "points_per_s": 0.0, "frames_per_s": 0.0, "kbytes_per_s": 0.0}
        self._rate_mark = time.monotonic()
        self._crc_warned = False
        self._capture_left = int(self.config.get("raw_capture_packets", 0) or 0)
        self._capture_path = Path("logs/lidar_raw.bin")

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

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
        logger.info(f"Lidar receiver listening on {bind[0]}:{bind[1]} for L2 at {self.config['lidar_ip']}")

    async def stop(self):
        if self._frame_task:
            self._frame_task.cancel()
            self._frame_task = None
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
        if zlib.crc32(packet[:packet_size - TAIL_SIZE]) & 0xFFFFFFFF != crc:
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
            pts = parse_point_packet(packet)
            if pts is not None and len(pts):
                self._pending.append(pts)
                self._counts["points"] += len(pts)
        elif packet_type == IMU_PACKET_TYPE and packet_size >= 44 + TAIL_SIZE:
            self.imu_quaternion = struct.unpack_from("<4f", packet, 28)

    # ---------- frames ----------

    def _to_robot(self, pts: np.ndarray) -> np.ndarray:
        p = pts @ self._rot.T + self._pos
        lo, hi = self.config["range_m"]
        d = np.linalg.norm(pts, axis=1)
        inside = np.all((p >= self._box_min) & (p <= self._box_max), axis=1)
        return p[(d >= lo) & (d <= hi) & ~inside]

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
            if not self.subscribers:
                continue
            pts = self._thin(self._to_robot(np.concatenate(batch)))
            self._seq += 1
            frame = encode_frame(pts, self._seq, bool(self.config.get("compress", True)))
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
            "listening": self.transport is not None,
            "connected": self.is_connected(),
            "lidar_ip": self.source_ip or self.config["lidar_ip"],
            "packets_per_s": round(self._rates["packets_per_s"], 1),
            "points_per_s": int(self._rates["points_per_s"]),
            "frames_per_s": round(self._rates["frames_per_s"], 1),
            "kbytes_per_s": round(self._rates["kbytes_per_s"], 1),
            "crc_errors": self._counts["crc"],
            "watching": len(self.subscribers),
            "error": self.last_error,
        }
