#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Droid Deck Web Server Module
Flask + Socket.IO web interface bridging browser clients to the backend.
Commands go through the same WebSocket message handler the Steam Deck uses;
only the Bluetooth controller setting and calibration reset are handled here.
"""

import asyncio
import json
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from flask import Flask, jsonify, request, send_from_directory
from flask_socketio import SocketIO, emit

from modules.file_utils import load_json_safe, save_json_atomic

logger = logging.getLogger(__name__)

CAMERA_CONFIG_PATH = Path("configs/camera_config.json")
HARDWARE_CONFIG_PATH = Path("configs/hardware_config.json")
CALIBRATION_PATH = Path("configs/controller_calibration.json")
CAMERA_PROXY_TIMEOUT = 3.0


class _SocketIOClientBridge:
    """Stands in for a Steam Deck WebSocket connection so the backend's
    WebSocket message handler can serve a web client unchanged. Replies the
    handler sends go back to that one Socket.IO client; broadcasts already
    reach every web client through broadcast_message()."""

    def __init__(self, socketio, sid: str, client_ip: Optional[str]):
        self._socketio = socketio
        self.sid = sid
        # The handler reads the client IP to report hotspot signal for it
        self.remote_address = (client_ip or "web", 0)
        self.open = True
        self.closed = False

    async def send(self, message):
        data = json.loads(message) if isinstance(message, (str, bytes)) else message
        self._socketio.emit('backend_message', data, room=self.sid)

    async def close(self, *args, **kwargs):
        self.open = False
        self.closed = True


class DroidDeckWebServer:
    """Web server module for Droid Deck interface"""

    def __init__(self, backend_ref=None, config_dict=None):
        self.backend = backend_ref
        self.config = config_dict or {}
        self.running = False
        self.app = None
        self.socketio = None
        self.web_clients = set()
        # One bridge per Socket.IO client, so the backend handler sees each web
        # client as its own connection (per-connection state such as button edges)
        self._backend_bridges: Dict[str, _SocketIOClientBridge] = {}
        self._client_ips: Dict[str, Optional[str]] = {}
        self.server_thread = None

        # Web config directory
        self.webconfig_dir = Path("webconfig")
        self.webconfig_dir.mkdir(exist_ok=True)
        self.webconfig_file = self.webconfig_dir / "web_config.json"

        # Static files directory
        self.module_dir = Path(__file__).parent
        self.static_dir = self.module_dir / "static"
        self.templates_dir = self.module_dir

        self.load_web_config()
        self.setup_flask_app()

    # ==================== BACKEND ACCESS ====================

    def _backend_loop(self):
        """The backend's running asyncio loop, or None before it has started"""
        loop = getattr(self.backend, "loop", None)
        if loop is not None and loop.is_running():
            return loop
        return None

    def _run_backend(self, coro, timeout: Optional[float] = None):
        """Run a backend coroutine on the backend's own event loop and wait
        for its result.

        Flask and Socket.IO handlers run on their own threads. Backend
        coroutines share locks, tasks and state with the main loop, so they
        must run there; running them on a private loop leaves tasks they
        start on a loop that is closed straight away, and races the mixer tick.
        """
        loop = self._backend_loop()
        if loop is None:
            # Backend loop not running yet (startup or standalone use)
            private = asyncio.new_event_loop()
            try:
                return private.run_until_complete(coro)
            finally:
                private.close()
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # Called on the backend loop itself: waiting would deadlock
            return asyncio.ensure_future(coro, loop=loop)
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout)

    def _forward_to_backend(self, client_sid: str, data: Dict[str, Any]):
        """Hand a web command to the backend's WebSocket message handler -
        the same code path the Steam Deck uses - on the backend's own loop"""
        handler = getattr(self.backend, 'websocket_handler', None)
        loop = self._backend_loop()
        if handler is None or loop is None:
            self.socketio.emit('backend_message', {
                'type': 'error', 'message': 'Backend not ready'
            }, room=client_sid)
            return
        bridge = self._backend_bridges.get(client_sid)
        if bridge is None:
            bridge = _SocketIOClientBridge(self.socketio, client_sid, self._client_ips.get(client_sid))
            self._backend_bridges[client_sid] = bridge
        future = asyncio.run_coroutine_threadsafe(
            handler.handle_message(bridge, json.dumps(data)), loop)

        def _log_failure(done):
            try:
                done.result()
            except Exception as e:
                logger.error(f"Web command '{data.get('type')}' failed: {e}")

        future.add_done_callback(_log_failure)

    # ==================== WEB CONFIG ====================

    def load_web_config(self):
        """Load web-specific configuration"""
        try:
            if self.webconfig_file.exists():
                with open(self.webconfig_file, 'r') as f:
                    self.web_config = json.load(f)
            else:
                self.web_config = self.get_default_web_config()
                self.save_web_config()

            logger.info(f"Web config loaded from {self.webconfig_file}")

        except Exception as e:
            logger.error(f"Failed to load web config: {e}")
            self.web_config = self.get_default_web_config()

    def get_default_web_config(self):
        """Get default web configuration"""
        return {
            "web_server": {
                "host": "0.0.0.0",
                "port": 5000,
                "debug": False
            }
        }

    def save_web_config(self):
        """Save web configuration atomically"""
        try:
            return save_json_atomic(self.webconfig_file, self.web_config)
        except Exception as e:
            logger.error(f"Failed to save web config: {e}")
            return False

    # ==================== FLASK APP ====================

    def setup_flask_app(self):
        """Setup Flask application and routes"""
        self.app = Flask(__name__,
                         static_folder=str(self.static_dir),
                         template_folder=str(self.templates_dir))
        self.app.config['SECRET_KEY'] = 'droid-deck-web-secret'

        # async_mode is deliberately 'threading': eventlet/gevent require
        # stdlib monkey-patching, which cannot coexist with the asyncio
        # backend (websockets server, mixer, scene engine) in this same
        # process. Threading mode on Werkzeug is acceptable for the handful
        # of LAN clients this serves; running a real WSGI server would
        # require splitting the web UI into its own process.
        self.socketio = SocketIO(
            self.app,
            cors_allowed_origins="*",
            async_mode='threading'
        )

        self.setup_routes()
        self.setup_socketio_events()

    def _camera_proxy_base(self) -> str:
        camera_config = load_json_safe(CAMERA_CONFIG_PATH, default={}) or {}
        port = camera_config.get("rebroadcast_port", 8081)
        return f"http://127.0.0.1:{port}"

    def _camera_proxy_get(self, path: str):
        """GET a JSON endpoint on the local camera proxy; None if it does not answer"""
        try:
            with urllib.request.urlopen(self._camera_proxy_base() + path, timeout=CAMERA_PROXY_TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as e:
            logger.debug(f"Camera proxy {path} not available: {e}")
            return None

    def setup_routes(self):
        """Setup Flask routes"""

        @self.app.route('/')
        def index():
            """Serve the main index.html file"""
            return send_from_directory(self.templates_dir, 'index.html')

        @self.app.route('/static/<path:filename>')
        def serve_static(filename):
            """Serve static files"""
            return send_from_directory(self.static_dir, filename)

        @self.app.route('/api/status')
        def get_status():
            return jsonify({
                'web_server': {'running': self.running},
                'backend': {'connected': self.backend is not None},
                'clients': {'connected': len(self.web_clients)}
            })

        @self.app.route('/api/settings')
        def get_settings():
            """Saved values the web Settings screen shows: volume, camera URL, log levels"""
            hardware = (load_json_safe(HARDWARE_CONFIG_PATH, default={}) or {}).get("hardware", {})
            camera = load_json_safe(CAMERA_CONFIG_PATH, default={}) or {}
            return jsonify({
                'volume': hardware.get("audio", {}).get("volume"),
                'esp32_url': camera.get("esp32_url", ""),
                'logging': hardware.get("logging", {}),
            })

        @self.app.route('/api/camera/settings')
        def get_camera_settings():
            """Current ESP32 camera settings, read through the camera proxy"""
            settings = self._camera_proxy_get("/camera/settings")
            if settings is None:
                return jsonify({'error': 'Camera proxy not reachable'}), 503
            return jsonify(settings)

        @self.app.route('/api/camera/status')
        def get_camera_status():
            """Camera proxy stream status"""
            status = self._camera_proxy_get("/stream/status")
            if status is None:
                return jsonify({'error': 'Camera proxy not reachable'}), 503
            return jsonify(status)

    def setup_socketio_events(self):
        """Setup Socket.IO event handlers"""

        @self.socketio.on('connect')
        def handle_connect(auth):
            client_sid = request.sid
            self.web_clients.add(client_sid)
            self._client_ips[client_sid] = request.remote_addr
            logger.info(f"Web client connected: {client_sid} ({request.remote_addr})")
            emit('backend_connected', {'connected': True})

        @self.socketio.on('disconnect')
        def handle_disconnect():
            client_sid = request.sid
            self.web_clients.discard(client_sid)
            self._client_ips.pop(client_sid, None)
            bridge = self._backend_bridges.pop(client_sid, None)
            if bridge is not None:
                bridge.open = False
                bridge.closed = True
            logger.info(f"Web client disconnected: {client_sid}")

        @self.socketio.on('backend_command')
        def handle_backend_command(data):
            client_sid = request.sid
            try:
                cmd_type = data.get('type')
                if not self.backend:
                    emit('backend_message', {
                        'type': 'error',
                        'message': 'Backend initializing, please wait...'
                    })
                    return

                # Web-only features; everything else uses the Steam Deck's handler
                if cmd_type == 'get_bluetooth_status':
                    self._handle_get_bluetooth_status(client_sid)
                elif cmd_type == 'set_bluetooth_enabled':
                    self._handle_set_bluetooth_enabled(client_sid, data)
                elif cmd_type == 'reset_controller_calibration':
                    self._handle_reset_controller_calibration(client_sid)
                else:
                    self._forward_to_backend(client_sid, data)

            except Exception as e:
                logger.error(f"Failed to handle command: {e}")
                emit('backend_message', {'type': 'error', 'message': str(e)})

    # ==================== WEB-ONLY COMMANDS ====================

    def _handle_get_bluetooth_status(self, client_sid):
        """Send the Bluetooth controller setting and connection state"""
        try:
            if self.backend and hasattr(self.backend, 'get_bluetooth_status'):
                status = self.backend.get_bluetooth_status()
                self.socketio.emit('backend_message', {
                    'type': 'bluetooth_status', **status, 'timestamp': time.time()
                }, room=client_sid)
        except Exception as e:
            logger.error(f"Bluetooth status error: {e}")

    def _handle_set_bluetooth_enabled(self, client_sid, data):
        """Turn the Bluetooth controller on or off from the web UI"""
        enabled = bool(data.get('enabled', False))
        if not (self.backend and hasattr(self.backend, 'set_bluetooth_enabled')):
            return

        def bluetooth_thread():
            try:
                status = self._run_backend(self.backend.set_bluetooth_enabled(enabled), timeout=10)
                # Every web client shows the same setting
                self.socketio.emit('backend_message', {
                    'type': 'bluetooth_status', **status, 'timestamp': time.time()
                })
            except Exception as e:
                logger.error(f"Bluetooth toggle error: {e}")
                self.socketio.emit('backend_message', {
                    'type': 'error', 'message': f'Bluetooth toggle failed: {e}'
                }, room=client_sid)

        threading.Thread(target=bluetooth_thread, daemon=True).start()

    def _handle_reset_controller_calibration(self, client_sid):
        """Delete the Bluetooth controller calibration and reset it in memory"""
        try:
            if CALIBRATION_PATH.exists():
                CALIBRATION_PATH.unlink()
            controller = getattr(self.backend, 'bluetooth_controller', None)
            calibration = getattr(controller, 'calibration', None)
            if calibration is not None and hasattr(calibration, 'reset_calibration'):
                calibration.reset_calibration()

            self.socketio.emit('backend_message', {
                'type': 'calibration_reset',
                'success': True,
                'timestamp': time.time()
            }, room=client_sid)
            logger.info("Controller calibration reset from web UI")

        except Exception as e:
            logger.error(f"Reset calibration error: {e}")
            self.socketio.emit('backend_message', {'type': 'error', 'message': str(e)}, room=client_sid)

    # ==================== SERVER LIFECYCLE ====================

    def start(self):
        """Start the web server in a separate thread"""
        if self.running:
            logger.warning("Web server already running")
            return

        self.running = True

        def run_server():
            host = self.web_config.get('web_server', {}).get('host', '0.0.0.0')
            port = self.web_config.get('web_server', {}).get('port', 5000)
            debug = self.web_config.get('web_server', {}).get('debug', False)

            logger.info(f"Starting Droid Deck Web Server on {host}:{port}")

            try:
                self.socketio.run(
                    self.app,
                    host=host,
                    port=port,
                    debug=debug,
                    allow_unsafe_werkzeug=True
                )
            except Exception as e:
                logger.error(f"Web server error: {e}")
                self.running = False

        self.server_thread = threading.Thread(target=run_server, daemon=True)
        self.server_thread.start()

        # Periodic prune of dead Socket.IO session ids. Disconnect events
        # remove entries in the normal case; this catches any that slip
        # through so web_clients cannot grow over a long session.
        self._prune_thread = threading.Thread(target=self._prune_loop, daemon=True)
        self._prune_thread.start()

        logger.info("Droid Deck Web Server started")

    def _prune_loop(self):
        """Background prune of web_clients entries no longer connected"""
        while self.running:
            time.sleep(60.0)
            if not self.running:
                break
            try:
                if not self.socketio or not self.web_clients:
                    continue
                manager = self.socketio.server.manager
                stale = {
                    sid for sid in list(self.web_clients)
                    if not manager.is_connected(sid, '/')
                }
                if stale:
                    self.web_clients -= stale
                    for sid in stale:
                        self._client_ips.pop(sid, None)
                        self._backend_bridges.pop(sid, None)
                    logger.info(f"Pruned {len(stale)} stale web client(s)")
            except Exception as e:
                logger.debug(f"Web client prune error: {e}")

    def stop(self):
        """Stop the web server.

        The Flask-SocketIO server runs in a daemon thread, so it dies with
        the process; setting running=False stops the prune loop and marks
        the server stopped for status queries. socketio.stop() can only be
        called from within a request context, so it is not used here.
        """
        self.running = False
        logger.info("Droid Deck Web Server stopped")

    def broadcast_message(self, message: Dict[str, Any]):
        """Broadcast message to all web clients - called by main backend"""
        if self.socketio and self.web_clients:
            try:
                self.socketio.emit('backend_message', message)
            except Exception as e:
                logger.debug(f"Broadcast error: {e}")
