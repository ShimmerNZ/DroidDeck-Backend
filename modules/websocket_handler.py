#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WebSocket Message Handler for WALL-E Robot Control System
Handles all WebSocket message routing and processing
"""

import asyncio
import weakref
import json
import logging
import time
import os
from typing import Dict, Any, Optional

from modules.attention_controller import AttentionController, MotionMixerGazeOutput as AttentionMotionMixerGazeOutput
from modules.config_store import ConfigStore
from modules.log_levels import LOG_GROUPS, apply_log_levels
from modules.pi_status import PiStatusMonitor
from modules.file_utils import save_json_atomic, load_json_safe
from modules.head_motion import HeadFollower, HeadLag, HEAD_PAN_RANGE_DEG
from modules.battery_profile import build_profile, chemistry_table, normalise_config, public_profile
from modules.task_utils import spawn

logger = logging.getLogger(__name__)

# A track counts as stopped while its output is within this fraction of its range from home
TRACK_STILL_FRACTION = 0.05

HEAD_PAN_CHANNEL = "m1_ch1"
HEAD_TILT_CHANNEL = "m1_ch0"

class WebSocketMessageHandler:
    """
    Centralized WebSocket message handler for WALL-E system.
    Routes messages to appropriate handlers based on message type.
    """
    
    def __init__(self, hardware_service, scene_engine, audio_controller, telemetry_system, backend_ref, controller_input_processor=None):
        self.hardware_service = hardware_service
        self.scene_engine = scene_engine
        self.audio_controller = audio_controller
        self.telemetry_system = telemetry_system
        self.backend = backend_ref  # Reference to main backend for broadcasting
        self.controller_input_processor = controller_input_processor  # For reloading servo home positions
        self.last_navigation_time = 0
        self.navigation_cooldown = 0.3  # debounce navigation commands
        self._imu_active = False  # tracks whether frontend is streaming IMU data
        # Last seen button state for delta filtering, per connection: each
        # connection's frames must only be compared with its own earlier frames
        self._prev_buttons = weakref.WeakKeyDictionary()
        self.config_store = ConfigStore()
        self.pi_status = PiStatusMonitor()
        self._gesture_scene_active = False
        self.attention = AttentionController(
            scene_engine, backend_ref, status_callback=self._broadcast_attention_status)

        # Wire the attention controller to the real head servos when the
        # motion mixer is available. This is also what switches dry_run
        # off, which matters beyond just the gaze output: it's what makes
        # the failsafe check in the controller's standby logic actually
        # apply, and what lets reactions play real scenes instead of only
        # logging what they would have played. Falling back to LoggingGazeOutput
        # (dry-run, log-only) if the mixer isn't available for any reason.
        motion_mixer = getattr(scene_engine, "motion_mixer", None)
        if motion_mixer is not None:
            self.attention.output = AttentionMotionMixerGazeOutput(
                motion_mixer, self.attention._event, self.attention.config,
                is_inverted=self._servo_inverted)
            self.attention.config.dry_run = False
            logger.info("[ATTN] wired to motion mixer - head tracking and reactions are live")
        else:
            logger.warning("[ATTN] motion mixer not available - attention controller stays dry-run")

        self._motion_mixer = motion_mixer
        self.head_lag = None
        self.head_follower = None
        lidar = getattr(backend_ref, "lidar", None)
        if lidar is not None:
            lidar.pose_source = self._head_pose
            lidar.driving_source = self._tracks_driving
            lidar.motion_enabled = lambda: not getattr(self.backend, "failsafe_active", True)
            lidar.tilt_callbacks.append(self._on_lidar_tilt)
            lidar.bump_callbacks.append(self._on_lidar_bump)
            lidar.brake_callbacks.append(self._on_lidar_brake)
            if motion_mixer is not None:
                self.head_follower = HeadFollower(motion_mixer, (HEAD_PAN_CHANNEL, HEAD_TILT_CHANNEL))
                self.head_lag = HeadLag(motion_mixer, lidar, lidar.config["head_lag"],
                                        holding_gaze=self.attention.holding_gaze,
                                        shift_gaze=self.attention.shift_gaze,
                                        is_inverted=self._servo_inverted)
        # Message type routing table
        self.handlers = {
            # Servo control
            "servo": self._handle_servo_command,
            "servo_speed": self._handle_servo_speed_command,
            "servo_acceleration": self._handle_servo_acceleration_command,
            "servo_home_positions": self._handle_servo_home_positions,
            "servo_save_settings": self._handle_servo_save_settings,
            "servo_request_config": self._handle_servo_request_config,
            "get_servo_position": self._handle_get_servo_position,
            "get_all_servo_positions": self._handle_get_all_servo_positions,
            "get_maestro_info": self._handle_get_maestro_info,
            "get_controller_info": self._handle_get_controller_info,
            "start_calibration_mode": self._handle_start_calibration_mode,
            "stop_calibration_mode": self._handle_stop_calibration_mode,
            "save_calibration": self._handle_save_calibration,
            "get_controller_status": self._handle_get_controller_status,
            "save_controller_config": self._handle_save_controller_config,
            "get_controller_config": self._handle_get_controller_config,
            
            # Stepper motor control
            "stepper": self._handle_stepper_command,

            "steamdeck_controller": self._handle_steamdeck_controller,  
            
            # Scene management
            "scene": self._handle_scene_command,
            "scene_stop": self._handle_scene_stop,
            "get_scenes": self._handle_get_scenes,
            "save_scenes": self._handle_save_scenes,
            "test_scene": self._handle_test_scene,
            
            # Audio control
            "audio": self._handle_audio_command,
            "get_audio_files": self._handle_get_audio_files,
            
            # Bottango integration
            "refresh_backend": self._handle_refresh_backend,
            
            # System control
            "emergency_stop": self._handle_emergency_stop,
            "system_status": self._handle_system_status_request,
            "update_camera_config": self._handle_camera_config_update,
            "update_camera_url": self._handle_camera_url_update,
            "update_debug_levels": self._handle_debug_levels_update,
            "set_system_volume": self._handle_set_system_volume,
            "get_battery_config": self._handle_get_battery_config,
            "save_battery_config": self._handle_save_battery_config,
            "get_drive_mode": self._handle_get_drive_mode,
            "set_drive_mode": self._handle_set_drive_mode,
            
            # Gesture detection
            "gesture": self._handle_gesture,
            "tracking": self._handle_tracking,
            "people": self._handle_people,
            "select_person": self._handle_select_person,
            "get_gesture_stats": self._handle_get_gesture_stats,
            
            # Heartbeat
            "heartbeat": self._handle_heartbeat,

            # NEMA stepper motor control
            "nema_move_to_position": self._handle_nema_move_to_position,
            "nema_start_sweep": self._handle_nema_start_sweep,
            "nema_stop_sweep": self._handle_nema_stop_sweep,
            "nema_config_update": self._handle_nema_config_update,
            "nema_home": self._handle_nema_home,
            "nema_enable": self._handle_nema_enable,
            "nema_get_status": self._handle_nema_get_status,

            "navigation": self._handle_navigation_command,

            
            # Mode control
            "failsafe": self._handle_failsafe,
            "get_failsafe_state": self._handle_get_failsafe_state,
            "mode": self._handle_mode_control,
            "clear_maestro_errors": self._handle_clear_maestro_errors,
            "pi_control": self._handle_pi_control,

            # Lidar
            "lidar_stream": self._handle_lidar_stream,
            "get_lidar_status": self._handle_get_lidar_status,
            "lidar_level_floor": self._handle_lidar_level_floor,
            "lidar_set_active": self._handle_lidar_set_active,

            # Remote update
            "server_update": self._handle_server_update,
            "server_rollback": self._handle_server_rollback,
        }
        
        logger.info(f" WebSocket handler initialized with {len(self.handlers)} message types")

        
    async def _handle_steamdeck_controller(self, websocket, data: Dict[str, Any]):
        """Handle steamdeck controller input"""
        try:
            if hasattr(self.backend, 'note_control_frame'):
                self.backend.note_control_frame(websocket)
            axes = data.get("axes", {})
            buttons = data.get("buttons", {})

            # Detect IMU toggle by observing whether imu_roll/imu_pitch are present.
            # The frontend only sends these keys when IMU is enabled, so a transition
            # in their presence is the ground-truth indicator of toggle state.
            imu_now = "imu_roll" in axes or "imu_pitch" in axes
            if imu_now != self._imu_active:
                self._imu_active = imu_now
                if imu_now:
                    logger.info("IMU tilt enabled - receiving imu_roll/imu_pitch data")
                else:
                    logger.info("IMU tilt disabled - imu_roll/imu_pitch data stopped")
            
            
            if not hasattr(self.backend, 'controller_input_processor'):
                logger.error("ERROR: No controller_input_processor available!")
                return
            
            # Process axes (every frame - analog values need continuous processing)
            for axis_name, axis_value in axes.items():
                try:
                    await self.backend.controller_input_processor.process_controller_input(
                        control_name=axis_name,
                        raw_value=axis_value,
                        input_type="axis"
                    )
                except Exception as axis_error:
                    logger.error(f"Error processing axis {axis_name}: {axis_error}")

            
            # Process buttons on state change only. The frontend sends full
            # button state at 50Hz; without this filter every idle button is
            # dispatched through the behaviour registry every frame
            # (~1,000 no-op coroutine calls per second).
            try:
                prev_buttons = self._prev_buttons.setdefault(websocket, {})
            except TypeError:
                prev_buttons = {}
            for button_name, is_pressed in buttons.items():
                if prev_buttons.get(button_name) == is_pressed:
                    continue
                prev_buttons[button_name] = is_pressed

                value = 1.0 if is_pressed else 0.0
                try:
                    await self.backend.controller_input_processor.process_controller_input(
                        control_name=button_name,
                        raw_value=value,
                        input_type="button"
                    )
                except Exception as button_error:
                    logger.error(f"Error processing button {button_name}: {button_error}")
                
                
        except Exception as e:
            logger.error(f"FATAL ERROR in steamdeck handler: {e}", exc_info=True)

    async def handle_message(self, websocket, message: str) -> bool:
        """
        Main message handling entry point.
        
        Args:
            websocket: The WebSocket connection
            message: JSON message string
            
        Returns:
            bool: True if message was handled successfully
        """
        try:
            data = json.loads(message)
            msg_type = data.get("type")
            
            if not msg_type:
                logger.warning("Received message without type field")
                return False
        
            
            # Route to appropriate handler
            handler = self.handlers.get(msg_type)
            if handler:
                await handler(websocket, data)
                return True
            else:
                await self._send_error_response(websocket, f"Unknown message type: {msg_type}")
                return False
                
        except json.JSONDecodeError as e:
            logger.error(f" Invalid JSON received: {e}")
            await self._send_error_response(websocket, "Invalid JSON format")
            return False
        except Exception as e:
            logger.error(f" Error handling message: {e}")
            await self._send_error_response(websocket, f"Message handling error: {str(e)}")
            return False
    
    async def _handle_get_controller_config(self, websocket, data: Dict[str, Any]):
        """Return the backend's controller_config.json to the requesting client"""
        try:
            if not self.config_store.exists("controller_config"):
                await self._send_error_response(websocket, "Controller config not found on backend")
                return

            config = await self.config_store.aload("controller_config", {})

            await self._send_websocket_message(websocket, {
                "type":      "controller_config_data",
                "config":    config,
                "timestamp": time.time()
            })
            logger.info(f"Sent controller config to client ({len(config)} mappings)")

        except Exception as e:
            logger.error(f"Get controller config error: {e}")
            await self._send_error_response(websocket, f"Error reading controller config: {str(e)}")

    async def _handle_save_controller_config(self, websocket, data: Dict[str, Any]):
        """Handle saving controller configuration"""
        try:
            config = data.get("config", {})
            
            if not isinstance(config, dict):
                await self._send_error_response(websocket, "Controller config must be a dictionary")
                return
            
            # Save to backend's config file - atomic write in the executor
            await self.config_store.asave("controller_config", config)
            
            # Reload config in controller input processor
            if hasattr(self.backend, 'controller_input_processor'):
                success = self.backend.controller_input_processor.load_controller_config(config)
                if success:
                    logger.info(f"Reloaded controller config with {len(config)} mappings")
                else:
                    logger.warning("Failed to reload controller config in processor")
            
            await self._send_websocket_message(websocket, {
                "type": "controller_config_saved",
                "success": True,
                "message": f"Controller configuration saved with {len(config)} mappings",
                "timestamp": time.time()
            })
            
            logger.info(f"Controller configuration saved and reloaded")
            
        except Exception as e:
            logger.error(f"Save controller config error: {e}")
            await self._send_error_response(websocket, f"Error saving controller config: {str(e)}")
    
    async def _handle_navigation_command(self, websocket, data: Dict[str, Any]):
        """Handle navigation commands from controller and broadcast to frontend"""
        try:
            
            action = data.get("action")
            
            if not action:
                await self._send_error_response(websocket, "Missing action parameter")
                return
            
            # Validate action
            valid_actions = ['up', 'down', 'left', 'right', 'select', 'exit']
            if action not in valid_actions:
                await self._send_error_response(websocket, f"Invalid action: {action}")
                return
            
            # Broadcast navigation command to all connected clients (especially frontend)
            navigation_message = {
                "type": "navigation",
                "action": action,
                "timestamp": time.time(),
                "source": "controller"
            }
            
            # Broadcast to all clients
            await self.backend.broadcast_message(navigation_message)
            
            logger.debug(f"Broadcasted navigation command: {action}")
            
        except Exception as e:
            logger.error(f"Navigation command error: {e}")
            await self._send_error_response(websocket, f"Navigation error: {str(e)}")

    async def _handle_start_calibration_mode(self, websocket, data: Dict[str, Any]):
        """Start controller calibration mode and streaming"""
        try:
            if hasattr(self.backend, 'bluetooth_controller'):
                # Enable calibration streaming
                self.backend.bluetooth_controller.calibration_streaming = True
                
                await self._send_websocket_message(websocket, {
                    "type": "calibration_mode_started",
                    "success": True,
                    "message": "Calibration streaming enabled"
                })
                
                # Send current controller info
                controller_info = self.backend.bluetooth_controller.get_controller_info()
                await self._send_websocket_message(websocket, {
                    "type": "controller_info",
                    **controller_info
                })
                
                logger.info("Calibration mode started - streaming enabled")
            else:
                await self._send_error_response(websocket, "No bluetooth controller available")
                
        except Exception as e:
            logger.error(f"Start calibration mode error: {e}")
            await self._send_error_response(websocket, f"Calibration mode error: {str(e)}")

    async def _handle_stop_calibration_mode(self, websocket, data: Dict[str, Any]):
        """Stop controller calibration mode"""
        try:
            if hasattr(self.backend, 'bluetooth_controller'):
                # Disable calibration streaming
                self.backend.bluetooth_controller.calibration_streaming = False
                
                await self._send_websocket_message(websocket, {
                    "type": "calibration_mode_stopped",
                    "success": True,
                    "message": "Calibration streaming disabled"
                })
                
                logger.info("Calibration mode stopped - streaming disabled")
            else:
                await self._send_error_response(websocket, "No bluetooth controller available")
                
        except Exception as e:
            logger.error(f"Stop calibration mode error: {e}")
            await self._send_error_response(websocket, f"Stop calibration mode error: {str(e)}")

    async def _handle_get_controller_status(self, websocket, data: Dict[str, Any]):
        """Get current controller connection status"""
        try:
            if hasattr(self.backend, 'bluetooth_controller'):
                controller_info = self.backend.bluetooth_controller.get_controller_info()
                await self._send_websocket_message(websocket, {
                    "type": "controller_status",
                    **controller_info
                })
                
                # If in calibration mode, also send sample data immediately
                if self.backend.bluetooth_controller.calibration_streaming:
                    # Send a sample calibration data packet
                    if hasattr(self.backend.bluetooth_controller, 'joystick') and self.backend.bluetooth_controller.joystick:
                        import pygame
                        pygame.event.pump()
                        
                        sample_data = {
                            "type": "calibration_data",
                            "left_stick_x": self.backend.bluetooth_controller.joystick.get_axis(0) if self.backend.bluetooth_controller.joystick.get_numaxes() > 0 else 0.0,
                            "left_stick_y": -self.backend.bluetooth_controller.joystick.get_axis(1) if self.backend.bluetooth_controller.joystick.get_numaxes() > 1 else 0.0,
                            "right_stick_x": self.backend.bluetooth_controller.joystick.get_axis(2) if self.backend.bluetooth_controller.joystick.get_numaxes() > 2 else 0.0,
                            "right_stick_y": -self.backend.bluetooth_controller.joystick.get_axis(3) if self.backend.bluetooth_controller.joystick.get_numaxes() > 3 else 0.0,
                            "left_trigger": max(0, self.backend.bluetooth_controller.joystick.get_axis(4)) if self.backend.bluetooth_controller.joystick.get_numaxes() > 4 else 0.0,
                            "right_trigger": max(0, self.backend.bluetooth_controller.joystick.get_axis(5)) if self.backend.bluetooth_controller.joystick.get_numaxes() > 5 else 0.0,
                            "timestamp": time.time()
                        }
                        
                        # Add button states
                        for button_id in range(self.backend.bluetooth_controller.joystick.get_numbuttons()):
                            button_name = self.backend.bluetooth_controller.button_map.get(button_id, f"button_{button_id}")
                            sample_data[button_name] = bool(self.backend.bluetooth_controller.joystick.get_button(button_id))
                        
                        # Add D-pad states
                        if self.backend.bluetooth_controller.joystick.get_numhats() > 0:
                            hat_x, hat_y = self.backend.bluetooth_controller.joystick.get_hat(0)
                            sample_data.update({
                                "dpad_up": hat_y > 0,
                                "dpad_down": hat_y < 0,
                                "dpad_left": hat_x < 0,
                                "dpad_right": hat_x > 0,
                            })
                        
                        await self._send_websocket_message(websocket, sample_data)
                        
            else:
                await self._send_websocket_message(websocket, {
                    "type": "controller_status",
                    "connected": False,
                    "controller_name": "No controller service available"
                })
        except Exception as e:
            logger.error(f"Get controller status error: {e}")
            await self._send_error_response(websocket, f"Controller status error: {str(e)}")

    async def _handle_save_calibration(self, websocket, data: Dict[str, Any]):
        """Save calibration data from frontend wizard"""
        try:
            if hasattr(self.backend, 'bluetooth_controller'):
                calibration_data = data.get('calibration', {})
                
                logger.info(f"Received calibration data: {calibration_data}")
                
                # Use the optimized save method
                success = await self.backend.bluetooth_controller.save_calibration(calibration_data)
                
                if success:
                    await self._send_websocket_message(websocket, {
                        "type": "calibration_saved",
                        "success": True,
                        "message": "Calibration data saved successfully"
                    })
                    
                    # Broadcast calibration update to all clients
                    await self.backend.broadcast_message({
                        "type": "calibration_updated",
                        "calibrated": True,
                        "timestamp": time.time()
                    })
                    
                    logger.info("Controller calibration saved and broadcasted")
                else:
                    await self._send_error_response(websocket, "Failed to save calibration data")
            else:
                await self._send_error_response(websocket, "No bluetooth controller available")
                
        except Exception as e:
            logger.error(f"Save calibration error: {e}")
            await self._send_error_response(websocket, f"Save calibration error: {str(e)}")

    # ==================== SERVO CONTROL HANDLERS ====================
    
    async def _handle_servo_command(self, websocket, data: Dict[str, Any]):
        """Handle servo position command"""
        channel_key = data.get("channel")
        position = data.get("pos")
        priority_str = data.get("priority", "normal")
        
        if not channel_key or position is None:
            await self._send_error_response(websocket, "Missing channel or position")
            return
        
        success = await self.hardware_service.set_servo_position(
            channel_key, position, priority_str
        )
        
        if not success:
            await self._send_error_response(websocket, f"Failed to set servo {channel_key}")
    
    async def _handle_servo_speed_command(self, websocket, data: Dict[str, Any]):
        """Handle servo speed setting command"""
        channel_key = data.get("channel")
        speed = data.get("speed")
        
        if not channel_key or speed is None:
            await self._send_error_response(websocket, "Missing channel or speed")
            return
        
        success = await self.hardware_service.set_servo_speed(channel_key, speed)
        if not success:
            await self._send_error_response(websocket, f"Failed to set speed for {channel_key}")
    
    async def _handle_servo_acceleration_command(self, websocket, data: Dict[str, Any]):
        """Handle servo acceleration setting command"""
        channel_key = data.get("channel")
        acceleration = data.get("acceleration")
        
        if not channel_key or acceleration is None:
            await self._send_error_response(websocket, "Missing channel or acceleration")
            return
        
        success = await self.hardware_service.set_servo_acceleration(channel_key, acceleration)
        if not success:
            await self._send_error_response(websocket, f"Failed to set acceleration for {channel_key}")
    
    async def _handle_get_controller_info(self, websocket, data: Dict[str, Any]):
        """Handle controller info request"""
        try:
            controller_info = {}
            
            if hasattr(self.backend, 'bluetooth_controller'):
                controller_info = self.backend.bluetooth_controller.get_controller_info()
            
            await self._send_websocket_message(websocket, {
                "type": "controller_info",
                "controller_info": controller_info,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Error getting controller info: {e}")
            await self._send_error_response(websocket, f"Error getting controller info: {str(e)}")



    async def _handle_get_servo_position(self, websocket, data: Dict[str, Any]):
        """Handle servo position request"""
        channel_key = data.get("channel")
        
        if not channel_key:
            await self._send_error_response(websocket, "Missing channel")
            return
        
        # Use callback to send position when received
        def position_callback(position):
            response = {
                "type": "servo_position",
                "channel": channel_key,
                "position": position,
                "timestamp": time.time()
            }
            # Schedule response in main event loop
            asyncio.run_coroutine_threadsafe(
                self._send_websocket_message(websocket, response),
                asyncio.get_running_loop()
            )
        
        success = await self.hardware_service.get_servo_position(channel_key, position_callback)
        if not success:
            await self._send_error_response(websocket, f"Failed to request position for {channel_key}")

    async def _handle_servo_home_positions(self, websocket, data: Dict[str, Any]):
        """Handle servo home positions notification from frontend and update backend config"""
        maestro = data.get("maestro")
        home_positions = data.get("home_positions", {})
        
        # Convert keys to integers (JSON converts dict keys to strings)
        home_positions = {int(k): v for k, v in home_positions.items()}
        
        logger.info(f"Received home positions update for Maestro {maestro}: {len(home_positions)} channels")
        logger.debug(f"Home positions data: {home_positions}")
        
        # Update backend controller_config.json with center_offset values
        try:
            # Load current controller config
            if not self.config_store.exists("controller_config"):
                logger.warning("Controller config not found")
                await self._send_error_response(websocket, "Controller config file not found")
                return
            controller_config = await self.config_store.aload("controller_config", {})
            
            # Update center_offset for any joystick mappings that target these servos
            updated_count = 0
            logger.debug(f"Checking {len(controller_config)} controller mappings")
            
            for control_name, control_config in controller_config.items():
                behavior = control_config.get('behavior')
                
                # Handle direct_servo behavior
                if behavior == 'direct_servo':
                    target = control_config.get('target')
                    logger.debug(f"Checking {control_name}: target={target}, maestro={maestro}")
                    if target and target.startswith(f"m{maestro}_ch"):
                        channel_num = int(target.split("_ch")[1])
                        logger.debug(f" Channel {channel_num}, checking if in home_positions: {channel_num in home_positions}")
                        if channel_num in home_positions:
                            home_pos = home_positions[channel_num]
                            center_offset = home_pos - 1500
                            control_config['center_offset'] = center_offset
                            updated_count += 1
                            logger.info(f" Updated {control_name} -> {target}: center_offset={center_offset} (home={home_pos})")
                
                # Handle joystick_pair behavior
                elif behavior == 'joystick_pair':
                    x_servo = control_config.get('x_servo')
                    y_servo = control_config.get('y_servo')
                    
                    if x_servo and x_servo.startswith(f"m{maestro}_ch"):
                        channel_num = int(x_servo.split("_ch")[1])
                        if channel_num in home_positions:
                            home_pos = home_positions[channel_num]
                            center_offset = home_pos - 1500
                            control_config['x_center_offset'] = center_offset
                            updated_count += 1
                            logger.info(f" Updated {control_name} X -> {x_servo}: x_center_offset={center_offset}")
                    
                    if y_servo and y_servo.startswith(f"m{maestro}_ch"):
                        channel_num = int(y_servo.split("_ch")[1])
                        if channel_num in home_positions:
                            home_pos = home_positions[channel_num]
                            center_offset = home_pos - 1500
                            control_config['y_center_offset'] = center_offset
                            updated_count += 1
                            logger.info(f" Updated {control_name} Y -> {y_servo}: y_center_offset={center_offset}")
            
            # Save updated config
            if updated_count > 0:
                await self.config_store.asave("controller_config", controller_config)
                logger.info(f"[OK] Updated backend controller_config.json: {updated_count} center offsets applied")
                
                # Reload both controller config and servo home positions
                if self.controller_input_processor:
                    self.controller_input_processor.reload_controller_config()
                    self.controller_input_processor.reload_servo_home_positions()
                    logger.info("[RELOAD] Controller input processor reloaded")
                    
                    # Force servos to new home positions immediately
                    for channel_num, home_pos in home_positions.items():
                        channel_key = f"m{maestro}_ch{channel_num}"
                        await self.hardware_service.set_servo_position(
                            channel_key, home_pos, "high"
                        )
                        logger.info(f" [SERVO] Moved {channel_key} to new home: {home_pos}")
            else:
                logger.info("No controller mappings found to update")
            
            await self._send_websocket_message(websocket, {
                "type": "servo_home_positions_ack", 
                "success": True,
                "maestro": maestro,
                "updated_count": updated_count,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Failed to update backend controller config: {e}")
            await self._send_error_response(websocket, f"Failed to update controller config: {str(e)}")

    async def _handle_servo_save_settings(self, websocket, data: Dict[str, Any]):
        """Handle servo settings save from frontend - saves min, max, home, and name for all servos"""
        maestro = data.get("maestro")
        channels = data.get("channels", {})
        
        # Convert keys to integers (JSON converts dict keys to strings)
        channels = {int(k): v for k, v in channels.items()}
        
        logger.info(f"[SERVO] Received settings save for Maestro {maestro}: {len(channels)} channels")
        logger.debug(f"Settings data: {channels}")
        
        try:
            # Load servo_config.json
            servo_config = await self.config_store.aload("servo_config")
            if servo_config is None:
                logger.warning("Servo config not found, creating new one")
                servo_config = {}
            
            # Update servo config with new settings
            updated_count = 0
            home_positions = {}  # Track home positions for controller config update
            
            for channel_num, settings in channels.items():
                channel_key = f"m{maestro}_ch{channel_num}"
                
                if channel_key not in servo_config:
                    servo_config[channel_key] = {}
                
                # Update all four values
                servo_config[channel_key]["min"] = settings.get("min", 992)
                servo_config[channel_key]["max"] = settings.get("max", 2000)
                servo_config[channel_key]["home"] = settings.get("home", 1500)
                servo_config[channel_key]["name"] = settings.get("name", "")
                
                # Track home position for controller config update
                home_positions[channel_num] = settings.get("home", 1500)
                
                updated_count += 1
                logger.info(f" Updated {channel_key}: min={settings.get('min')}, max={settings.get('max')}, home={settings.get('home')}, name='{settings.get('name')}'")
            
            # Save updated servo config
            await self.config_store.asave("servo_config", servo_config)
            logger.info(f"[OK] Saved servo_config.json: {updated_count} channels updated")
            
            # Also update controller_config.json center offsets (reuse existing logic)
            try:
                controller_config = await self.config_store.aload("controller_config")
                if controller_config is None:
                    raise FileNotFoundError("controller_config.json not found")
                
                offset_count = 0
                for control_name, control_config_data in controller_config.items():
                    # Handle both list (multiple mappings) and dict (single mapping) formats
                    configs_to_update = control_config_data if isinstance(control_config_data, list) else [control_config_data]
                    
                    for control_config in configs_to_update:
                        behavior = control_config.get('behavior')
                        
                        # Handle direct_servo behavior
                        if behavior == 'direct_servo':
                            target = control_config.get('target')
                            if target and target.startswith(f"m{maestro}_ch"):
                                channel_num = int(target.split("_ch")[1])
                                if channel_num in home_positions:
                                    home_pos = home_positions[channel_num]
                                    center_offset = home_pos - 1500
                                    control_config['center_offset'] = center_offset
                                    offset_count += 1
                                    logger.info(f" Updated {control_name} center_offset={center_offset}")
                        
                        # Handle joystick_pair behavior
                        elif behavior == 'joystick_pair':
                            x_servo = control_config.get('x_servo')
                            y_servo = control_config.get('y_servo')
                            
                            if x_servo and x_servo.startswith(f"m{maestro}_ch"):
                                channel_num = int(x_servo.split("_ch")[1])
                                if channel_num in home_positions:
                                    home_pos = home_positions[channel_num]
                                    control_config['x_center_offset'] = home_pos - 1500
                                    offset_count += 1
                            
                            if y_servo and y_servo.startswith(f"m{maestro}_ch"):
                                channel_num = int(y_servo.split("_ch")[1])
                                if channel_num in home_positions:
                                    home_pos = home_positions[channel_num]
                                    control_config['y_center_offset'] = home_pos - 1500
                                    offset_count += 1
                
                if offset_count > 0:
                    await self.config_store.asave("controller_config", controller_config)
                    logger.info(f"[OK] Updated controller_config.json: {offset_count} center offsets")
                    
                    # Reload controller config
                    if self.controller_input_processor:
                        self.controller_input_processor.reload_controller_config()
                        self.controller_input_processor.reload_servo_home_positions()
                        logger.info("[RELOAD] Controller config reloaded")
                        
                        # Force servos to new home positions immediately
                        for channel_num, home_pos in home_positions.items():
                            channel_key = f"m{maestro}_ch{channel_num}"
                            await self.hardware_service.set_servo_position(
                                channel_key, home_pos, "high"
                            )
                            logger.info(f" [SERVO] Moved {channel_key} to new home: {home_pos}")
            
            except Exception as e:
                logger.warning(f"Could not update controller config: {e}")
            
            # Send success response
            await self._send_websocket_message(websocket, {
                "type": "servo_save_settings_ack",
                "success": True,
                "maestro": maestro,
                "channels_updated": updated_count,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Failed to save servo settings: {e}")
            await self._send_error_response(websocket, f"Failed to save settings: {str(e)}")

    async def _handle_servo_request_config(self, websocket, data: Dict[str, Any]):
        """Handle request for servo configuration from frontend - sends backend config"""
        maestro = data.get("maestro")
        
        logger.info(f"[RECV] Received config request for Maestro {maestro}")
        
        try:
            # Load servo_config.json from backend
            servo_config = await self.config_store.aload("servo_config")
            if servo_config is None:
                logger.warning("Servo config not found")
                await self._send_error_response(websocket, "Servo config file not found on backend")
                return
            
            # Filter to requested maestro only (if maestro specified)
            if maestro:
                maestro_config = {
                    key: value 
                    for key, value in servo_config.items() 
                    if key.startswith(f"m{maestro}_") or key == "nema"
                }
            else:
                # Send entire config if no maestro specified
                maestro_config = servo_config
            
            logger.info(f"[SEND] Sending config: {len(maestro_config)} entries")
            
            # Send config back to frontend
            await self._send_websocket_message(websocket, {
                "type": "servo_config_response",
                "maestro": maestro,
                "config": maestro_config,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Failed to send servo config: {e}")
            await self._send_error_response(websocket, f"Failed to load config: {str(e)}")

    async def _handle_nema_move_to_position(self, websocket, data: Dict[str, Any]):
        """Handle NEMA move to position command"""
        try:
            position_cm = data.get("position_cm")
            
            if position_cm is None:
                await self._send_error_response(websocket, "Missing position_cm parameter")
                return
            
            # Create stepper command
            stepper_data = {
                "command": "move_to_position",
                "position_cm": position_cm
            }
            
            response = await self.hardware_service.handle_stepper_command(stepper_data)
            
            # Send response back to client
            await self._send_websocket_message(websocket, {
                "type": "nema_move_response",
                "success": response.get("success", False),
                "message": response.get("message", ""),
                "position_cm": position_cm,
                "timestamp": time.time()
            })
            
            # If successful, broadcast position update to all clients
            if response.get("success"):
                await self.backend.broadcast_message({
                    "type": "nema_position_update",
                    "position_cm": position_cm,
                    "timestamp": time.time()
                })
            
        except Exception as e:
            logger.error(f"NEMA move position error: {e}")
            await self._send_error_response(websocket, f"NEMA move error: {str(e)}")

    async def _handle_nema_start_sweep(self, websocket, data: Dict[str, Any]):
        """Handle NEMA start sweep command"""
        try:
            min_cm = data.get("min_cm")
            max_cm = data.get("max_cm")
            acceleration = data.get("acceleration", 800)
            normal_speed = data.get("normal_speed", 800)
            
            if min_cm is None or max_cm is None:
                await self._send_error_response(websocket, "Missing min_cm or max_cm parameters")
                return
            
            # Validate sweep parameters
            if min_cm >= max_cm:
                await self._send_error_response(websocket, "Invalid sweep range: min_cm must be less than max_cm")
                return
            
            # Start the actual sweep via hardware service
            logger.info(f"NEMA sweep started: {min_cm} to {max_cm} cm")
            
            # Send command to hardware service to start sweeping
            sweep_response = await self.hardware_service.handle_stepper_command({
                "command": "start_sweep",
                "min_cm": min_cm,
                "max_cm": max_cm
            })
            
            if not sweep_response.get("success", False):
                await self._send_error_response(websocket, f"Failed to start sweep: {sweep_response.get('message', 'Unknown error')}")
                return
            
            # Broadcast sweep status
            await self.backend.broadcast_message({
                "type": "nema_sweep_status",
                "sweeping": True,
                "min_cm": min_cm,
                "max_cm": max_cm,
                "timestamp": time.time()
            })
            
            await self._send_websocket_message(websocket, {
                "type": "nema_sweep_started",
                "success": True,
                "min_cm": min_cm,
                "max_cm": max_cm,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"NEMA start sweep error: {e}")
            await self._send_error_response(websocket, f"NEMA sweep error: {str(e)}")

    async def _handle_nema_stop_sweep(self, websocket, data: Dict[str, Any]):
        """Handle NEMA stop sweep command"""
        try:
            logger.info("NEMA sweep stopped")
            
            # Send stop command to hardware service
            stop_response = await self.hardware_service.handle_stepper_command({
                "command": "stop_sweep"
            })
            
            # Broadcast sweep stopped status
            await self.backend.broadcast_message({
                "type": "nema_sweep_status",
                "sweeping": False,
                "timestamp": time.time()
            })
            
            await self._send_websocket_message(websocket, {
                "type": "nema_sweep_stopped",
                "success": True,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"NEMA stop sweep error: {e}")
            await self._send_error_response(websocket, f"NEMA stop sweep error: {str(e)}")

    async def _handle_nema_config_update(self, websocket, data: Dict[str, Any]):
        """Handle NEMA configuration update"""
        try:
            config = data.get("config")
            
            if not config:
                await self._send_error_response(websocket, "Missing config data")
                return
            
            # Log the configuration update
            logger.info(f"NEMA configuration updated: {config}")
            
            # Create stepper command to update configuration
            stepper_data = {
                "command": "update_config",
                "config": config
            }
            
            # Send to hardware service
            response = await self.hardware_service.handle_stepper_command(stepper_data)
            
            await self._send_websocket_message(websocket, {
                "type": "nema_config_updated",
                "success": response.get("success", False),
                "config": config,
                "message": response.get("message", ""),
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"NEMA config update error: {e}")
            await self._send_error_response(websocket, f"NEMA config error: {str(e)}")


    async def _handle_nema_home(self, websocket, data: Dict[str, Any]):
        """Handle NEMA homing command"""
        try:
            # Create stepper command for homing
            stepper_data = {
                "command": "home"
            }
            
            response = await self.hardware_service.handle_stepper_command(stepper_data)
            
            await self._send_websocket_message(websocket, {
                "type": "nema_home_response",
                "success": response.get("success", False),
                "message": response.get("message", ""),
                "timestamp": time.time()
            })
            
            # If successful, broadcast homing complete
            if response.get("success"):
                await self.backend.broadcast_message({
                    "type": "nema_homing_complete",
                    "success": True,
                    "timestamp": time.time()
                })
            
        except Exception as e:
            logger.error(f"NEMA home error: {e}")
            await self._send_error_response(websocket, f"NEMA home error: {str(e)}")

    async def _handle_nema_enable(self, websocket, data: Dict[str, Any]):
        """Handle NEMA enable/disable command"""
        try:
            enabled = data.get("enabled", True)
            
            # Create stepper command
            stepper_data = {
                "command": "enable" if enabled else "disable"
            }
            
            response = await self.hardware_service.handle_stepper_command(stepper_data)
            
            await self._send_websocket_message(websocket, {
                "type": "nema_enable_response",
                "success": response.get("success", False),
                "enabled": enabled,
                "message": response.get("message", ""),
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"NEMA enable error: {e}")
            await self._send_error_response(websocket, f"NEMA enable error: {str(e)}")

    async def _handle_nema_get_status(self, websocket, data: Dict[str, Any]):
        """Handle NEMA status request"""
        try:
            # Create stepper command for status
            stepper_data = {
                "command": "get_status"
            }
            
            response = await self.hardware_service.handle_stepper_command(stepper_data)
            
            if response.get("success") and "status" in response:
                # Send comprehensive status
                status = response["status"]
                await self._send_websocket_message(websocket, {
                    "type": "nema_status",
                    "status": {
                        "state": status.get("state", "unknown"),
                        "homed": status.get("homed", False),
                        "enabled": status.get("enabled", False),
                        "position_cm": status.get("position_cm", 0.0),
                        "target_cm": status.get("target_cm", 0.0),
                        "limit_switch": status.get("limit_switch", False),
                        "safe_position": status.get("safe_position", True)
                    },
                    "timestamp": time.time()
                })
            else:
                await self._send_error_response(websocket, "Failed to get NEMA status")
            
        except Exception as e:
            logger.error(f"NEMA get status error: {e}")
            await self._send_error_response(websocket, f"NEMA status error: {str(e)}")

    async def _handle_get_all_servo_positions(self, websocket, data: Dict[str, Any]):
        """Handle request for all servo positions"""
        maestro_num = data.get("maestro", 1)
            
        maestro_info = await self.hardware_service.get_maestro_info(maestro_num)
        actual_channels = maestro_info.get("channels", 18) if maestro_info else 18

        # Store the current event loop
        current_loop = asyncio.get_running_loop()
        
        def batch_callback(positions_dict):
            """Synchronous callback that schedules async work safely"""
            response = {
                "type": "all_servo_positions",
                "maestro": maestro_num,
                "positions": positions_dict,
                "total_channels": 18,
                "successful_reads": len(positions_dict) if positions_dict else 0,
                "timestamp": time.time()
            }
            
            # Use call_soon_threadsafe to schedule the coroutine safely
            def send_response():
                spawn(self._send_websocket_message(websocket, response))
            
            current_loop.call_soon_threadsafe(send_response)
        
        success = await self.hardware_service.get_all_servo_positions(maestro_num, batch_callback)
        if not success:
            await self._send_error_response(websocket, f"Failed to request positions from Maestro {maestro_num}")


    async def _handle_get_maestro_info(self, websocket, data: Dict[str, Any]):
        """Handle maestro information request"""
        maestro_num = data.get("maestro", 1)
        
        try:
            info = await self.hardware_service.get_maestro_info(maestro_num)
            if info:
                response = {
                    "type": "maestro_info",
                    "maestro": maestro_num,
                    **info,
                    "timestamp": time.time()
                }
                await self._send_websocket_message(websocket, response)
            else:
                await self._send_error_response(websocket, f"Failed to get info for Maestro {maestro_num}")
        except Exception as e:
            logger.error(f"Get maestro info error: {e}")
            await self._send_error_response(websocket, f"Error getting Maestro {maestro_num} info: {str(e)}")

    async def _handle_get_servo_position(self, websocket, data: Dict[str, Any]):
        """Handle servo position request"""
        channel_key = data.get("channel")
        
        if not channel_key:
            await self._send_error_response(websocket, "Missing channel")
            return
        
        # Store the current event loop
        current_loop = asyncio.get_running_loop()
        
        def position_callback(position):
            """Synchronous callback that schedules async work safely"""
            response = {
                "type": "servo_position",
                "channel": channel_key,
                "position": position,
                "timestamp": time.time()
            }
            
            # Use call_soon_threadsafe to schedule the coroutine safely
            def send_response():
                spawn(self._send_websocket_message(websocket, response))
            
            current_loop.call_soon_threadsafe(send_response)
        
        success = await self.hardware_service.get_servo_position(channel_key, position_callback)
        if not success:
            await self._send_error_response(websocket, f"Failed to request position for {channel_key}")
    
    # ==================== STEPPER MOTOR HANDLERS ====================
    
    async def _handle_stepper_command(self, websocket, data: Dict[str, Any]):
        """Handle stepper motor control commands"""
        try:
            response = await self.hardware_service.handle_stepper_command(data)
            
            await self._send_websocket_message(websocket, {
                "type": "stepper_response",
                "command": data.get("command"),
                "success": response.get("success", False),
                "message": response.get("message", ""),
                "status": response.get("status", {}),
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Stepper command error: {e}")
            await self._send_error_response(websocket, f"Stepper error: {str(e)}")
    
    # ==================== SCENE MANAGEMENT HANDLERS ====================
    

    async def _handle_scene_command(self, websocket, data):
        """Play a scene by name"""
        scene_name = data.get("scene_name")
        if not scene_name:
            await self._send_error_response(websocket, "Missing scene name")
            return

        # Fire-and-forget so we don't block controller message handling
        spawn(self.scene_engine.play_scene(scene_name))

        # Immediate ack so the UI gets feedback
        await self._send_websocket_message(websocket, {
            "type": "scene_queued",
            "scene_name": scene_name,
            "timestamp": time.time()
        })

    
    async def _handle_scene_stop(self, websocket, data: Dict[str, Any]):
        """Stop the playing scene (audio stops, servos return to neutral)"""
        try:
            await self.scene_engine.stop_current_scene()
        except Exception as e:
            logger.error(f"Scene stop error: {e}")
            await self._send_error_response(websocket, f"Scene stop error: {str(e)}")

    async def _handle_get_scenes(self, websocket, data: Dict[str, Any]):
        """Handle request for scene list"""
        try:
            scenes = await self.scene_engine.get_scenes_list()
            
            response = {
                "type": "scene_list",
                "scenes": scenes,
                "count": len(scenes),
                "timestamp": time.time()
            }
            
            await self._send_websocket_message(websocket, response)
            logger.info(f"[SERVO] Sent {len(scenes)} scenes to client")
            
        except Exception as e:
            logger.error(f"Failed to get scenes: {e}")
            await self._send_error_response(websocket, f"Error loading scenes: {str(e)}")
    
    async def _handle_save_scenes(self, websocket, data: Dict[str, Any]):
        """Handle saving scenes configuration"""
        try:
            scenes = data.get("scenes", [])
            
            if not isinstance(scenes, list):
                await self._send_error_response(websocket, "Scenes data must be a list")
                return
            
            # Validate scenes data
            for i, scene in enumerate(scenes):
                if not isinstance(scene, dict):
                    await self._send_error_response(websocket, f"Scene {i} must be a dictionary")
                    return
                if not scene.get("label", "").strip():
                    await self._send_error_response(websocket, f"Scene {i} must have a non-empty label")
                    return
            
            # Save scenes
            success = await self.scene_engine.save_scenes(scenes)
            
            response = {
                "type": "scenes_saved",
                "success": success,
                "count": len(scenes) if success else 0,
                "message": "Scenes saved successfully" if success else "Failed to save scenes",
                # Saved scenes carry their calculated durations back to the frontend
                "scenes": scenes if success else [],
                "timestamp": time.time()
            }
            
            await self._send_websocket_message(websocket, response)
            
            # Broadcast to all clients that scenes were updated
            if success:
                await self.backend.broadcast_message({
                    "type": "scenes_updated",
                    "count": len(scenes),
                    "timestamp": time.time()
                })
            
        except Exception as e:
            logger.error(f"Failed to save scenes: {e}")
            await self._send_error_response(websocket, f"Error saving scenes: {str(e)}")
    
    async def _handle_test_scene(self, websocket, data: Dict[str, Any]):
        """Handle scene testing request"""
        scene = data.get("scene", {})
        if not isinstance(scene, dict):
            await self._send_error_response(websocket, "Error testing scene: invalid scene data")
            return
        # Runs as a task so the handler stays free for control frames while the scene plays
        spawn(self._run_scene_test(websocket, scene))

    async def _run_scene_test(self, websocket, scene: Dict[str, Any]):
        """Play an unsaved scene and report the result to the requesting client"""
        scene_name = scene.get("label", "Test Scene")
        try:
            success = await self.scene_engine.test_scene(scene)
            await self._send_websocket_message(websocket, {
                "type": "scene_tested",
                "scene_name": scene_name,
                "success": success,
                "timestamp": time.time()
            })
        except Exception as e:
            logger.error(f"Failed to test scene: {e}")
            await self._send_error_response(websocket, f"Error testing scene: {str(e)}")
    
    # ==================== AUDIO CONTROL HANDLERS ====================
    
    async def _handle_audio_command(self, websocket, data: Dict[str, Any]):
        """Handle audio control commands"""
        command = data.get("command")
        
        try:
            if command == "play":
                track = data.get("track")
                if track:
                    success = self.audio_controller.play_track(track)
                    logger.info(f" Audio play '{track}': {'[OK]' if success else ' '}")
                    if not success:
                        await self._send_error_response(websocket, f"Failed to play track: {track}")
                else:
                    await self._send_error_response(websocket, "Missing track parameter")
                    
            elif command == "stop":
                self.audio_controller.stop()
                logger.info(" Audio stopped")
                
            elif command == "volume":
                volume = data.get("volume", 0.5)
                self.audio_controller.set_volume(volume)
                logger.info(f" Audio volume set to {volume}")
                
            else:
                await self._send_error_response(websocket, f"Unknown audio command: {command}")
                
        except Exception as e:
            logger.error(f"Audio command error: {e}")
            await self._send_error_response(websocket, f"Audio error: {str(e)}")
    
    async def _handle_get_audio_files(self, websocket, data: Dict[str, Any]):
        """Handle request for available audio files"""
        try:
            audio_files = self.audio_controller.get_playlist()
            
            response = {
                "type": "audio_files",
                "files": audio_files,
                "count": len(audio_files),
                "timestamp": time.time()
            }
            
            await self._send_websocket_message(websocket, response)
            logger.info(f"Sent {len(audio_files)} audio files to client")
            
        except Exception as e:
            logger.error(f"Failed to get audio files: {e}")
            await self._send_error_response(websocket, f"Error loading audio files: {str(e)}")
    
    async def _handle_refresh_backend(self, websocket, data: Dict[str, Any]):
        """Handle refresh request - return audio files and Bottango scenes"""
        try:
            # Get audio files
            audio_files = self.audio_controller.get_playlist()
            
            # Get Bottango scenes from registry
            bottango_scenes = await self._get_bottango_scenes()
            
            response = {
                "type": "backend_refresh_response",
                "audio_files": audio_files,
                "bottango_scenes": bottango_scenes,
                "timestamp": time.time()
            }
            
            await self._send_websocket_message(websocket, response)
            logger.info(f"Sent refresh response: {len(audio_files)} audio files, {len(bottango_scenes)} Bottango scenes")
            
        except Exception as e:
            logger.error(f"Error handling refresh_backend: {e}")
            await self._send_websocket_message(websocket, {
                "type": "backend_refresh_response",
                "audio_files": [],
                "bottango_scenes": [],
                "timestamp": time.time()
            })
    
    async def _get_bottango_scenes(self) -> list:
        """Return available Bottango scenes. Every scene file is read and
        parsed, so the scan runs on a worker thread to keep the event loop
        (and the 50Hz motion mixer) free."""
        return await asyncio.to_thread(self._scan_bottango_scenes)

    def _scan_bottango_scenes(self) -> list:
            """Return available Bottango scene files from the scenes/ folder.

            configs/scenes_registry.json can be stale if scenes are copied/created after startup.
            To ensure the Scene screen sees all available scenes, scan scenes/*.json directly.
            """
            from pathlib import Path
            scenes_dir = Path("scenes")
            scenes = []

            try:
                if scenes_dir.exists():
                    for fp in sorted(scenes_dir.glob("*.json")):
                        try:
                            data = json.loads(fp.read_text(encoding='utf-8'))
                            name = data.get('name') or fp.stem
                            if 'duration' in data:
                                duration = float(data.get('duration') or 0.0)
                            else:
                                duration = float(data.get('duration_ms', 0) or 0) / 1000.0
                            locked = data.get('locked_channels')
                            if isinstance(locked, list):
                                ch_count = len(locked)
                            elif isinstance(data.get('tracks'), dict):
                                ch_count = len(data.get('tracks').keys())
                            elif isinstance(data.get('steps'), list) and data.get('steps'):
                                s0 = data['steps'][0]
                                ch_count = len((s0.get('servos') or {}).keys())
                            else:
                                ch_count = 0
                            scenes.append({'name': str(name), 'duration': float(duration), 'channels': int(ch_count)})
                        except Exception as e:
                            logger.debug(f"Skipping scene file {fp.name}: {e}")

                # Fallback to registry if the folder doesn't exist or yields nothing
                if not scenes:
                    registry_path = Path("configs/scenes_registry.json")
                    if registry_path.exists():
                        try:
                            registry = json.loads(registry_path.read_text(encoding='utf-8'))
                            for scene_name, scene_data in (registry or {}).items():
                                try:
                                    duration = float(scene_data.get('duration', 0.0) or 0.0)
                                    locked = scene_data.get('locked_channels', [])
                                    ch_count = len(locked) if isinstance(locked, list) else 0
                                    scenes.append({'name': str(scene_name), 'duration': float(duration), 'channels': int(ch_count)})
                                except Exception:
                                    continue
                        except Exception as e:
                            logger.warning(f"Failed to read scenes_registry.json: {e}")

                # Deduplicate
                deduped = []
                seen = set()
                for s in scenes:
                    n = s.get('name')
                    if n in seen:
                        continue
                    seen.add(n)
                    deduped.append(s)

                logger.debug(f"Loaded {len(deduped)} Bottango scenes")
                return deduped
            except Exception as e:
                logger.error(f"Failed to enumerate Bottango scenes: {e}")
                return []
    async def _handle_emergency_stop(self, websocket, data: Dict[str, Any]):
        """Handle emergency stop command by engaging failsafe"""
        logger.critical("EMERGENCY STOP ACTIVATED via WebSocket")

        await self.backend.set_failsafe_mode(True)
        if not self.backend.failsafe_active:
            await self._send_error_response(websocket, "Emergency stop failed - cut the power")
            return

        await self.backend.broadcast_message({
            "type": "failsafe_state",
            "failsafe_active": True
        })
        
        # Broadcast emergency message
        await self.backend.broadcast_message({
            "type": "emergency_stop",
            "source": "websocket_command",
            "timestamp": time.time()
        })
    
    async def _handle_system_status_request(self, websocket, data: Dict[str, Any]):
        """Handle system status request"""
        try:
            status = await self.hardware_service.get_comprehensive_status()
            
            # Add additional system info
            status.update({
                "type": "system_status",
                "timestamp": time.time(),
                "websocket_handler": {
                    "message_types": len(self.handlers),
                    "available_handlers": list(self.handlers.keys())
                }
            })

            # Attach battery run-time estimate and voltage if telemetry is available
            if self.telemetry_system and hasattr(self.telemetry_system, "get_battery_estimate"):
                status["battery_estimate"] = self.telemetry_system.get_battery_estimate()
            if self.telemetry_system and self.telemetry_system.last_reading:
                status["battery_voltage"] = self.telemetry_system.last_reading.battery_voltage
            if self.telemetry_system and hasattr(self.telemetry_system, "battery_profile"):
                status["battery_profile"] = public_profile(self.telemetry_system.battery_profile)

            # Attach motion mixer performance stats
            try:
                mixer = None
                if self.scene_engine and hasattr(self.scene_engine, 'motion_mixer'):
                    mixer = self.scene_engine.motion_mixer
                if mixer:
                    s = mixer.stats
                    ds = mixer.dispatcher.stats

                    # Windowed live rate: ticks and commands since the previous
                    # status poll, divided by the wall-clock gap between polls.
                    # The previous code divided lifetime ticks by a 1.0s fallback
                    # (mixer has no _init_time), so it reported the cumulative
                    # tick count as if it were a frequency.
                    now = time.monotonic()
                    ticks_now = s['ticks']
                    cmds_now = ds['commands_sent']
                    prev_time = getattr(self, '_mixer_stat_time', None)
                    prev_ticks = getattr(self, '_mixer_stat_ticks', None)
                    prev_cmds = getattr(self, '_mixer_stat_cmds', None)

                    if prev_time is not None and now > prev_time:
                        window = now - prev_time
                        status['serial_fps'] = round((ticks_now - prev_ticks) / window, 1)
                        status['serial_cmds_sec'] = round((cmds_now - prev_cmds) / window, 1)
                    else:
                        # First poll - no window yet
                        status['serial_fps'] = 0.0
                        status['serial_cmds_sec'] = 0.0

                    self._mixer_stat_time = now
                    self._mixer_stat_ticks = ticks_now
                    self._mixer_stat_cmds = cmds_now

                    status['blend_ms'] = round(s.get('blend_time_ms', 0.0), 2)
                    status['active_channels'] = s['active_channels']
            except Exception:
                pass

            # Health screen: Maestro error registers, Pi supply flags and how
            # the requesting Deck looks from the hotspot
            try:
                if hasattr(self.hardware_service, "get_maestro_errors"):
                    status["maestro_errors"] = await self.hardware_service.get_maestro_errors()
            except Exception as e:
                logger.debug(f"Maestro error read failed: {e}")
            try:
                status["pi_power"] = await self.pi_status.get_power()
                remote = getattr(websocket, "remote_address", None)
                client_ip = remote[0] if remote else None
                status["hotspot_station"] = await self.pi_status.get_hotspot_station(client_ip)
            except Exception as e:
                logger.debug(f"Pi status read failed: {e}")

            await self._send_websocket_message(websocket, status)
            
        except Exception as e:
            logger.error(f"System status error: {e}")
            await self._send_error_response(websocket, f"Error getting system status: {str(e)}")
    
    
    # ==================== GESTURE & TRACKING HANDLERS ====================

    async def _handle_gesture(self, websocket, data: Dict[str, Any]):
        """Gesture from the frontend: look at whoever made it, then play its scene"""
        gesture_name = data.get("name")
        confidence = data.get("confidence", 1.0)
        person_id = data.get("person_id")

        logger.info(f" Gesture detected: {gesture_name} from person {person_id} (confidence: {confidence})")

        # Map gesture names to scene names
        gesture_scene_mapping = {
            "left_wave": "left hand wave",
            "right_wave": "right hand wave",
            "hands_up": "hands up",
        }

        scene_name = gesture_scene_mapping.get(gesture_name)
        if scene_name and self._gesture_scene_active:
            logger.info(f"Gesture '{gesture_name}' ignored - previous gesture scene still running")
            scene_name = None
        elif scene_name:
            try:
                look_wait = self.attention.look_at_gesture(
                    int(person_id) if person_id is not None else None)
            except (TypeError, ValueError):
                look_wait = None
            # Played as a task so a wait for the head to turn does not hold up
            # other messages from this client
            self._gesture_scene_active = True
            asyncio.create_task(self._play_gesture_scene(scene_name, gesture_name, look_wait or 0.0))
        elif gesture_name not in gesture_scene_mapping:
            logger.warning(f"No scene mapping found for gesture: {gesture_name}")

        # Broadcast gesture event (this should work since it's outside callback context)
        await self.backend.broadcast_message({
            "type": "gesture_detected",
            "name": gesture_name,
            "person_id": person_id,
            "confidence": confidence,
            "scene_triggered": scene_name,
            "timestamp": time.time()
        })

    async def _play_gesture_scene(self, scene_name: str, gesture_name: str, delay: float):
        """Play a gesture's reaction scene, after the head has had time to turn"""
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            await self._play_scene_without_callbacks(scene_name, gesture_name)
        finally:
            self._gesture_scene_active = False

    async def _play_scene_without_callbacks(self, scene_name: str, gesture_name: str):
        """Play a scene with the engine callbacks disabled, which avoids a deadlock"""
        original_started = self.scene_engine.scene_started_callback
        original_completed = self.scene_engine.scene_completed_callback
        original_error = self.scene_engine.scene_error_callback
        try:
            self.scene_engine.scene_started_callback = None
            self.scene_engine.scene_completed_callback = None
            self.scene_engine.scene_error_callback = None

            # Gestures are automatic, so they never interrupt a scene the operator started
            await self.scene_engine.play_scene(scene_name, auto_triggered=True)
            logger.info(f" Triggered scene '{scene_name}' for gesture '{gesture_name}' (no callbacks)")
        except Exception as e:
            logger.error(f"Failed to trigger scene '{scene_name}': {e}")
        finally:
            self.scene_engine.scene_started_callback = original_started
            self.scene_engine.scene_completed_callback = original_completed
            self.scene_engine.scene_error_callback = original_error

    async def _handle_get_gesture_stats(self, websocket, data: Dict[str, Any]):
        """Get gesture detection statistics"""
        try:
            # This would be called by the frontend to get gesture detection status
            stats = {
                "type": "gesture_stats",
                "supported_gestures": ["left_wave", "right_wave", "hands_up"],
                "scene_mappings": {
                    "left_wave": "left_wave_response",
                    "right_wave": "right_wave_response", 
                    "hands_up": "hands_up_response"
                },
                "detection_enabled": True,  # This would come from system state
                "timestamp": time.time()
            }
            
            await self._send_websocket_message(websocket, stats)
            
        except Exception as e:
            logger.error(f"Error getting gesture stats: {e}")
            await self._send_error_response(websocket, f"Error getting gesture stats: {str(e)}")


    async def _handle_tracking(self, websocket, data: Dict[str, Any]):
        """Handle tracking enable/disable"""
        state = data.get("state", False)
        logger.info(f"[SERVO] Tracking {'enabled' if state else 'disabled'}")

        self.attention.set_enabled(bool(state))

        # Broadcast tracking state to all clients
        await self.backend.broadcast_message({
            "type": "tracking_state_changed",
            "enabled": state,
            "timestamp": time.time()
        })

    def _broadcast_attention_status(self, status: Dict[str, Any]) -> None:
        """Send the attention state to all clients so the frontend can highlight the focus."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        spawn(self.backend.broadcast_message({
            "type": "attention_state",
            **status,
            "timestamp": time.time()
        }), loop=loop)

    async def _handle_people(self, websocket, data: Dict[str, Any]):
        """Feed the people list from the frontend into the attention controller.
        Sent at about 10Hz, so no response is returned."""
        self.attention.update_people(data)

    async def _handle_select_person(self, websocket, data: Dict[str, Any]):
        """Manually lock the attention controller onto one tracked person, or
        clear the lock (id omitted/None) to return to automatic selection.
        Sent when the frontend reports a tap on someone's box in the camera view."""
        person_id = data.get("id")
        self.attention.select_person(int(person_id) if person_id is not None else None)

    # ==================== UTILITY HANDLERS ====================
    
    async def _handle_heartbeat(self, websocket, data: Dict[str, Any]):
        """Handle heartbeat ping"""
        await self._send_websocket_message(websocket, {
            "type": "heartbeat_response",
            "timestamp": time.time()
        })
    
    async def _handle_failsafe(self, websocket, data: Dict[str, Any]):
        """Handle failsafe mode toggle"""
        state = data.get("state", False)
        logger.info(f"Failsafe mode {'activated' if state else 'deactivated'}")
        
        # Update backend state
        if hasattr(self.backend, 'set_failsafe_mode'):
            await self.backend.set_failsafe_mode(state)

        # Broadcast confirmed state to ALL clients so every frontend stays in sync
        await self.backend.broadcast_message({
            "type": "failsafe_state",
            "failsafe_active": state
        })

    async def _handle_get_failsafe_state(self, websocket, data: Dict[str, Any]):
        """Send current failsafe state to the requesting client (called on reconnect)"""
        state = getattr(self.backend, 'failsafe_active', True)  # default safe=True
        await self._send_websocket_message(websocket, {
            "type": "failsafe_state",
            "failsafe_active": state
        })

    async def _handle_clear_maestro_errors(self, websocket, data: Dict[str, Any]):
        """Clear both Maestro error registers and reply with the fresh state"""
        try:
            await self.hardware_service.clear_maestro_errors()
            await self._send_websocket_message(websocket, {
                "type": "maestro_errors_cleared",
                "maestro_errors": await self.hardware_service.get_maestro_errors(),
                "timestamp": time.time()
            })
        except Exception as e:
            logger.error(f"Clear Maestro errors failed: {e}")
            await self._send_error_response(websocket, f"Clear Maestro errors failed: {str(e)}")

    async def _handle_mode_control(self, websocket, data: Dict[str, Any]):
        """Handle system mode control (idle, demo, etc.)"""
        try:
            mode_name = data.get("name")
            state = data.get("state", True)
            
            logger.info(f"Mode '{mode_name}' {'activated' if state else 'deactivated'}")
            
            # Handle different modes
            if mode_name == "idle":
                # Toggle idle mode in scene engine
                if hasattr(self.scene_engine, 'set_idle_mode'):
                    self.scene_engine.set_idle_mode(state)
                    logger.info(f"Idle mode {'ENABLED' if state else 'DISABLED'} via frontend")
                    
                    # Send confirmation back to frontend
                    await self._send_websocket_message(websocket, {
                        "type": "mode_response",
                        "mode": "idle",
                        "state": state,
                        "success": True
                    })
                else:
                    logger.error("Scene engine does not support idle mode (missing set_idle_mode method)")
                    await self._send_error_response(websocket, "Idle mode not available")
            else:
                logger.warning(f"Unknown mode: {mode_name}")
                await self._send_error_response(websocket, f"Unknown mode: {mode_name}")
                
        except Exception as e:
            logger.error(f"Error handling mode control: {e}")
            await self._send_error_response(websocket, f"Mode error: {str(e)}")
    
    PI_POWER_COMMANDS = {
        "restart": ["sudo", "-n", "/bin/systemctl", "reboot"],
        "shutdown": ["sudo", "-n", "/bin/systemctl", "poweroff"],
    }

    async def _handle_pi_control(self, websocket, data: Dict[str, Any]):
        """Restart or shut down the Raspberry Pi. Failsafe engages first so nothing
        moves while the backend stops."""
        action = data.get("action")
        command = self.PI_POWER_COMMANDS.get(action)
        if command is None:
            await self._send_error_response(websocket, f"Unknown Pi action: {action}")
            return

        logger.warning(f"Pi {action} requested")
        try:
            if hasattr(self.backend, "set_failsafe_mode"):
                await self.backend.set_failsafe_mode(True)
        except Exception as e:
            logger.error(f"Could not engage failsafe before Pi {action}: {e}")

        await self.backend.broadcast_message({
            "type": "pi_control_response",
            "action": action,
            "success": True,
            "message": "The Pi is restarting" if action == "restart" else "The Pi is shutting down",
            "timestamp": time.time()
        })

        async def run_command():
            # Give the reply time to reach every client before the network drops
            await asyncio.sleep(1.5)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                _, stderr = await proc.communicate()
                if proc.returncode != 0:
                    reason = stderr.decode("utf-8", errors="replace").strip()
                    logger.error(f"Pi {action} failed ({proc.returncode}): {reason}")
                    await self.backend.broadcast_message({
                        "type": "pi_control_response",
                        "action": action,
                        "success": False,
                        "message": "The Pi refused the command. Re-run install.sh to add the restart and shutdown permission.",
                        "timestamp": time.time()
                    })
            except Exception as e:
                logger.error(f"Pi {action} failed: {e}")

        spawn(run_command())

    # ==================== UTILITY METHODS ====================
    
    async def _handle_lidar_stream(self, websocket, data: Dict[str, Any]):
        """Start or stop the binary lidar point stream for this client."""
        lidar = self.backend.lidar
        if data.get("enable", True):
            lidar.subscribe(websocket)
        else:
            lidar.unsubscribe(websocket)
        await self._send_websocket_message(websocket, {"type": "lidar_status", **self._lidar_status()})

    async def _handle_get_lidar_status(self, websocket, data: Dict[str, Any]):
        await self._send_websocket_message(websocket, {"type": "lidar_status", **self._lidar_status()})

    def _lidar_status(self) -> Dict[str, Any]:
        status = self.backend.lidar.status()
        if self.head_lag is not None:
            status["head_lag"] = self.head_lag.status()
        return status

    def _servo_inverted(self, channel: str) -> bool:
        """Servo direction from the invert switch on the Controller screen"""
        processor = self.controller_input_processor
        return bool(processor is not None and processor.is_servo_inverted(channel))

    def _head_pose(self):
        """Head pan in degrees (right positive) and tilt (-1..1, down positive) as the servos move,
        including the speed and acceleration they are set to."""
        mixer = self._motion_mixer
        if mixer is None or self.head_follower is None:
            return None
        values = []
        for channel in (HEAD_PAN_CHANNEL, HEAD_TILT_CHANNEL):
            c = mixer.constraints.get_constraints(channel)
            pulse = self.head_follower.position(channel)
            if pulse >= c.home_position:
                span = c.max_position - c.home_position
            else:
                span = c.home_position - c.min_position
            value = max(-1.0, min(1.0, (pulse - c.home_position) / span)) if span > 0 else 0.0
            values.append(-value if self._servo_inverted(channel) else value)
        return values[0] * HEAD_PAN_RANGE_DEG, values[1]

    def _tracks_driving(self) -> Optional[bool]:
        """Whether either track is being commanded away from stop, from the mixer output.
        None when the mixer or track channels aren't known."""
        if getattr(self.backend, "failsafe_active", True):
            return False
        mixer = self._motion_mixer
        channels = getattr(self.backend, "track_channels", None)
        if mixer is None or not channels:
            return None
        for channel in channels:
            state = mixer.constraints.states.get(channel)
            if state is None:
                continue
            c = mixer.constraints.get_constraints(channel)
            pulse = state.last_output
            span = (c.max_position - c.home_position) if pulse >= c.home_position else (c.home_position - c.min_position)
            if span > 0 and abs(pulse - c.home_position) / span > TRACK_STILL_FRACTION:
                return True
        return False

    def _on_lidar_tilt(self, level: str, tilt_deg: float):
        """Warn the frontends when the body tilts, and stop all motion past the failsafe angle."""
        spawn(self.backend.broadcast_message({"type": "lidar_alert", "kind": "tilt", "level": level,
                                              "tilt_deg": round(tilt_deg, 1), "timestamp": time.time()}))
        if level == "failsafe" and not getattr(self.backend, "failsafe_active", True):
            logger.warning(f"Body tilted {tilt_deg:.1f} deg - entering failsafe")
            spawn(self._tilt_failsafe())

    async def _tilt_failsafe(self):
        if hasattr(self.backend, "set_failsafe_mode"):
            await self.backend.set_failsafe_mode(True)
        await self.backend.broadcast_message({"type": "failsafe_state", "failsafe_active": True})

    def _on_lidar_bump(self, jolt_g: float):
        spawn(self.backend.broadcast_message({"type": "lidar_alert", "kind": "bump", "level": "info",
                                              "jolt_g": round(jolt_g, 2), "timestamp": time.time()}))

    def _on_lidar_brake(self, clearance_m: float, allowed: float):
        spawn(self.backend.broadcast_message({"type": "lidar_alert", "kind": "brake", "level": "warning",
                                              "clearance_m": round(clearance_m, 2),
                                              "allowed_percent": round(allowed * 100),
                                              "timestamp": time.time()}))

    async def _handle_lidar_set_active(self, websocket, data: Dict[str, Any]):
        """Lidar on/off switch from the Lidar screen: apply, save, and tell every frontend."""
        lidar = self.backend.lidar
        active = bool(data.get("active", True))
        lidar.set_active(active)
        if not self._save_lidar_setting("active", active):
            logger.warning("Lidar on/off applied but not saved to hardware_config.json")
        self.backend.config.setdefault("hardware", {}).setdefault("lidar", {})["active"] = active
        await self.backend.broadcast_message({"type": "lidar_status", **self._lidar_status()})

    @staticmethod
    def _save_lidar_setting(key: str, value) -> bool:
        """Write one lidar setting into hardware_config.json, keeping every other value."""
        from pathlib import Path
        path = Path("configs/hardware_config.json")
        try:
            file_config = load_json_safe(path, default=None)
            if not isinstance(file_config, dict) or not isinstance(file_config.get("hardware"), dict):
                logger.error("hardware_config.json could not be read - lidar setting not saved")
                return False
            lidar_cfg = file_config["hardware"].get("lidar")
            if not isinstance(lidar_cfg, dict):
                lidar_cfg = {}
            lidar_cfg[key] = value
            file_config["hardware"]["lidar"] = lidar_cfg
            return bool(save_json_atomic(path, file_config))
        except Exception as e:
            logger.error(f"Failed to save lidar setting {key}: {e}")
            return False

    async def _handle_lidar_level_floor(self, websocket, data: Dict[str, Any]):
        """Measure the mount tilt and height from the floor, then save and apply them."""
        lidar = self.backend.lidar
        result = lidar.level_floor()
        if result.get("ok"):
            saved = self._save_lidar_mount(result["position_m"], result["rotation_deg"])
            if saved:
                lidar.set_mount(result["position_m"], result["rotation_deg"])
                self.backend.config.setdefault("hardware", {}).setdefault("lidar", {})["mount"] = dict(lidar.config["mount"])
                logger.info(f"Lidar levelled: corrected {result['corrected_deg']} deg, "
                            f"height {result['height_m']} m, rotation {result['rotation_deg']}")
            else:
                result = {"ok": False, "error": "Couldn't save hardware_config.json"}
        else:
            logger.warning(f"Lidar levelling refused: {result.get('error')}")
        lidar.last_level = result
        await self._send_websocket_message(websocket, {"type": "lidar_level_result", **result})
        await self._send_websocket_message(websocket, {"type": "lidar_status", **self._lidar_status()})

    @staticmethod
    def _save_lidar_mount(position_m, rotation_deg) -> bool:
        """Write the lidar mount into hardware_config.json, keeping every other value."""
        from pathlib import Path
        path = Path("configs/hardware_config.json")
        try:
            file_config = load_json_safe(path, default=None)
            if not isinstance(file_config, dict) or not isinstance(file_config.get("hardware"), dict):
                logger.error("hardware_config.json could not be read - lidar mount not saved")
                return False
            lidar_cfg = file_config["hardware"].get("lidar")
            if not isinstance(lidar_cfg, dict):
                lidar_cfg = {}
            mount = lidar_cfg.get("mount") if isinstance(lidar_cfg.get("mount"), dict) else {}
            mount["position_m"] = list(position_m)
            mount["rotation_deg"] = list(rotation_deg)
            lidar_cfg["mount"] = mount
            file_config["hardware"]["lidar"] = lidar_cfg
            return bool(save_json_atomic(path, file_config))
        except Exception as e:
            logger.error(f"Failed to save lidar mount: {e}")
            return False

    async def _send_websocket_message(self, websocket, message: dict):
        """Send message to specific websocket client with error handling"""
        try:
            await websocket.send(json.dumps(message))
        except Exception as e:
            logger.error(f"Failed to send websocket message: {e}")

    async def _battery_config_message(self, saved: bool = False) -> dict:
        """Battery config, derived profile and chemistry table for the GUI"""
        if self.telemetry_system and hasattr(self.telemetry_system, "battery_config"):
            config = self.telemetry_system.battery_config
        else:
            hw_config = await self.config_store.aload("hardware_config", {})
            config = normalise_config(hw_config.get("hardware", {}).get("battery"))
        return {
            "type": "battery_config_data",
            "config": config,
            "profile": public_profile(build_profile(config)),
            "chemistries": chemistry_table(),
            "saved": saved,
            "timestamp": time.time(),
        }

    async def _handle_get_battery_config(self, websocket, data: Dict[str, Any]):
        """Send the battery config and derived thresholds to the requesting client"""
        try:
            await self._send_websocket_message(websocket, await self._battery_config_message())
        except Exception as e:
            logger.error(f"Get battery config error: {e}")
            await self._send_error_response(websocket, f"Failed to get battery config: {e}")

    async def _handle_save_battery_config(self, websocket, data: Dict[str, Any]):
        """Save the battery config to hardware_config.json and apply it live"""
        try:
            config = normalise_config(data.get("config"))

            hw_config = await self.config_store.aload("hardware_config", {})
            hardware = hw_config.setdefault("hardware", {})
            battery = hardware.get("battery")
            hardware["battery"] = {**(battery if isinstance(battery, dict) else {}), **config}

            if not await self.config_store.asave("hardware_config", hw_config):
                await self._send_error_response(websocket, "Failed to save battery config")
                return

            if self.telemetry_system and hasattr(self.telemetry_system, "apply_battery_config"):
                self.telemetry_system.apply_battery_config(config)

            logger.info(f"[OK] Battery config saved: {config}")
            await self._send_websocket_message(websocket, await self._battery_config_message(saved=True))
        except Exception as e:
            logger.error(f"Save battery config error: {e}")
            await self._send_error_response(websocket, f"Failed to save battery config: {e}")

    def _drive_mode_message(self) -> Optional[dict]:
        """Current crowd mode state, or None if the input processor is missing"""
        processor = self.controller_input_processor
        if not processor or not hasattr(processor, "drive_limit_state"):
            return None
        return {"type": "drive_mode", **processor.drive_limit_state(), "timestamp": time.time()}

    async def _handle_get_drive_mode(self, websocket, data: Dict[str, Any]):
        """Send the crowd mode state to the requesting client"""
        message = self._drive_mode_message()
        if message is None:
            await self._send_error_response(websocket, "Drive control not available")
            return
        await self._send_websocket_message(websocket, message)

    async def _handle_set_drive_mode(self, websocket, data: Dict[str, Any]):
        """Apply crowd mode and/or its speed limit live, saving the limit.

        Crowd mode itself is not saved: it is always on at start-up.
        """
        processor = self.controller_input_processor
        if not processor or not hasattr(processor, "set_drive_limit"):
            await self._send_error_response(websocket, "Drive control not available")
            return
        try:
            previous_percent = processor.crowd_speed_percent
            state = processor.set_drive_limit(
                crowd_mode=data.get("crowd_mode"),
                crowd_speed_percent=data.get("crowd_speed_percent"),
            )
            mode_text = f"ON at {state['crowd_speed_percent']}%" if state["crowd_mode"] else "OFF (full speed)"
            logger.info(f"Crowd mode {mode_text}")

            if state["crowd_speed_percent"] != previous_percent:
                hw_config = await self.config_store.aload("hardware_config", {})
                hardware = hw_config.setdefault("hardware", {})
                drive = hardware.get("drive")
                hardware["drive"] = {**(drive if isinstance(drive, dict) else {}),
                                     "crowd_speed_percent": state["crowd_speed_percent"]}
                if not await self.config_store.asave("hardware_config", hw_config):
                    logger.error("Crowd speed limit applied but not saved to hardware_config.json")

            message = self._drive_mode_message()
            if hasattr(self.backend, "broadcast_message"):
                await self.backend.broadcast_message(message)
            else:
                await self._send_websocket_message(websocket, message)
        except Exception as e:
            logger.error(f"Set drive mode error: {e}")
            await self._send_error_response(websocket, f"Failed to set drive mode: {e}")

    async def _handle_set_system_volume(self, websocket, data: Dict[str, Any]):
        """Handle system volume change request"""
        volume = data.get('volume', 70)
        volume_float = volume / 100.0  # Convert to 0.0-1.0
        
        logger.info(f"Setting system volume to {volume}%")
        
        try:
            # Set audio controller volume (for audio playback)
            if self.audio_controller:
                self.audio_controller.set_volume(volume_float)
                logger.info(f"[OK] Audio controller volume set to {volume_float:.2f}")
            
            # Save to hardware_config.json for persistence - existing values
            # are preserved because we load, merge, then save atomically
            try:
                hw_config = await self.config_store.aload("hardware_config", {})
                
                if "hardware" not in hw_config:
                    hw_config["hardware"] = {}
                if "audio" not in hw_config["hardware"]:
                    hw_config["hardware"]["audio"] = {}
                
                hw_config["hardware"]["audio"]["volume"] = volume_float
                
                await self.config_store.asave("hardware_config", hw_config)
                
                logger.info(f"[OK] Volume {volume_float:.2f} saved to hardware_config.json")
            except Exception as e:
                logger.warning(f"Could not save volume to hardware_config: {e}")
            
            # Also try to set system volume (for speakers)
            import subprocess
            
            # Try using amixer first (ALSA)
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ['amixer', 'sset', 'Master', f'{volume}%'],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True
                )
                logger.info(f"[OK] System volume set to {volume}% via amixer")
                success = True
                method = "amixer"
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                # Fall back to pactl (PulseAudio)
                logger.debug(f"amixer failed, trying pactl: {e}")
                try:
                    result = await asyncio.to_thread(
                        subprocess.run,
                        ['pactl', 'set-sink-volume', '@DEFAULT_SINK@', f'{volume}%'],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=True
                    )
                    logger.info(f"[OK] System volume set to {volume}% via pactl")
                    success = True
                    method = "pactl"
                except (subprocess.CalledProcessError, FileNotFoundError) as e2:
                    logger.warning(f"Could not set system volume: {e2}")
                    success = False
                    method = "audio_controller_only"
            
            # Send response
            await self._send_websocket_message(websocket, {
                "type": "set_system_volume_ack",
                "success": success,
                "volume": volume,
                "method": method,
                "timestamp": time.time()
            })
            
        except Exception as e:
            logger.error(f"Failed to set system volume: {e}")
            await self._send_error_response(websocket, f"Failed to set volume: {str(e)}")
    
    async def _send_error_response(self, websocket, error_message: str):
        """Send error response to websocket client"""
        error_response = {
            "type": "error",
            "message": error_message,
            "timestamp": time.time()
        }
        await self._send_websocket_message(websocket, error_response)
        logger.error(f" Sent error to client: {error_message}")
        
    async def _handle_camera_url_update(self, websocket, data: Dict[str, Any]):
        """Update ESP32 camera URL in config file and restart the proxy process"""
        try:
            esp32_url = data.get("esp32_url", "").strip()
            if not esp32_url:
                await self._send_error_response(websocket, "Missing esp32_url")
                return

            # Persist to camera_config.json
            try:
                cam_config = await self.config_store.aload("camera_config", {})
                cam_config["esp32_url"] = esp32_url
                cam_config["esp32_base_url"] = esp32_url.replace("/stream", "")
                await self.config_store.asave("camera_config", cam_config)
                logger.info(f"Camera URL saved to config: {esp32_url}")
            except Exception as e:
                logger.warning(f"Could not persist camera URL to config file: {e}")

            # Restart the proxy process so it picks up the new URL
            proxy_restarted = await self._restart_camera_proxy()

            await self._send_websocket_message(websocket, {
                "type": "camera_url_updated",
                "success": True,
                "esp32_url": esp32_url,
                "proxy_restarted": proxy_restarted,
                "timestamp": time.time()
            })

        except Exception as e:
            logger.error(f"Camera URL update error: {e}")
            await self._send_error_response(websocket, f"Camera URL update failed: {str(e)}")

    async def _restart_camera_proxy(self) -> bool:
        """Kill the running camera proxy process and start a fresh one"""
        import subprocess
        import signal as _signal

        pid_file = "camera_proxy.pid"
        proxy_script = "modules/camera_proxy.py"

        try:
            # Stop existing proxy if PID file exists
            if os.path.exists(pid_file):
                try:
                    with open(pid_file, "r") as f:
                        old_pid = int(f.read().strip())
                    os.kill(old_pid, _signal.SIGTERM)
                    await asyncio.sleep(1.5)
                    # Force kill if still running
                    try:
                        os.kill(old_pid, _signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # Already stopped cleanly
                    os.remove(pid_file)
                    logger.info(f"Stopped camera proxy (PID {old_pid})")
                except (ValueError, ProcessLookupError, OSError) as e:
                    logger.warning(f"Could not stop old proxy process: {e}")
                    try:
                        os.remove(pid_file)
                    except OSError:
                        pass

            if not os.path.exists(proxy_script):
                logger.warning(f"Proxy script not found at {proxy_script}, skipping restart")
                return False

            # Start fresh proxy process
            proc = subprocess.Popen(
                ["python", proxy_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True
            )
            await asyncio.sleep(0.5)
            with open(pid_file, "w") as f:
                f.write(str(proc.pid))
            logger.info(f"Camera proxy restarted (PID {proc.pid})")
            return True

        except Exception as e:
            logger.error(f"Failed to restart camera proxy: {e}")
            return False

    async def _handle_debug_levels_update(self, websocket, data: Dict[str, Any]):
        """Apply log levels from the Deck Settings screen and keep them for the next start"""
        try:
            debug_level = data.get("debug_level")
            module_debug = data.get("module_debug", {})
            applied = apply_log_levels(debug_level, module_debug)
            logger.info(f"Debug levels updated: {', '.join(applied) or 'nothing recognised'}")

            # Load, merge and save atomically so other hardware_config.json values are kept
            try:
                hw_config = await self.config_store.aload("hardware_config", {})
                logging_section = hw_config.setdefault("hardware", {}).setdefault("logging", {})
                if debug_level:
                    logging_section["debug_level"] = str(debug_level).upper()
                saved_modules = logging_section.setdefault("module_debug", {})
                saved_modules.update({
                    group: str(level).upper() for group, level in module_debug.items()
                    if group in LOG_GROUPS
                })
                await self.config_store.asave("hardware_config", hw_config)
            except Exception as e:
                logger.warning(f"Could not save debug levels to hardware_config: {e}")

            await self._send_websocket_message(websocket, {
                "type": "debug_levels_updated",
                "success": True,
                "applied": applied,
                "timestamp": time.time()
            })

        except Exception as e:
            logger.error(f"Debug levels update error: {e}")
            await self._send_error_response(websocket, f"Debug levels update failed: {str(e)}")

    async def _handle_camera_config_update(self, websocket, data: Dict[str, Any]):
        """Handle camera configuration update with proxy communication"""
        try:
            config = data.get("config")
            
            if not config:
                await self._send_error_response(websocket, "Missing config data")
                return
            
            # Get camera proxy URL from backend configuration
            camera_proxy_url = getattr(self.backend, 'camera_proxy_url', 'http://10.1.1.230:8081')
            
            # Send settings to camera proxy - blocking HTTP call runs in the
            # executor so the event loop never stalls on a slow/absent proxy
            try:
                import requests
                loop = asyncio.get_running_loop()
                response = await loop.run_in_executor(
                    None,
                    lambda: requests.post(
                        f"{camera_proxy_url}/camera/settings",
                        json=config,
                        timeout=5
                    )
                )
                
                if response.status_code == 200:
                    result = response.json()
                    
                    # Send success response back to client
                    await self._send_websocket_message(websocket, {
                        "type": "camera_config_updated",
                        "success": True,
                        "config": result.get("settings", config),
                        "message": result.get("message", "Settings updated successfully"),
                        "timestamp": time.time()
                    })
                    
                    # Broadcast config update to all clients
                    await self.backend.broadcast_message({
                        "type": "camera_config_broadcast",
                        "config": result.get("settings", config),
                        "timestamp": time.time()
                    })
                    
                    logger.info(f"Camera configuration updated successfully")
                    
                elif response.status_code == 206:  # Partial content
                    result = response.json()
                    
                    # Send partial success response
                    await self._send_websocket_message(websocket, {
                        "type": "camera_config_updated",
                        "success": False,
                        "config": result.get("settings", config),
                        "message": result.get("message", "Some settings failed to update"),
                        "partial": True,
                        "timestamp": time.time()
                    })
                    
                else:
                    await self._send_error_response(
                        websocket, 
                        f"Camera proxy returned HTTP {response.status_code}"
                    )
                    
            except requests.exceptions.RequestException as e:
                logger.error(f"Failed to connect to camera proxy: {e}")
                await self._send_error_response(
                    websocket, 
                    f"Camera proxy connection failed: {str(e)}"
                )
                
            except Exception as e:
                logger.error(f"Camera proxy request error: {e}")
                await self._send_error_response(
                    websocket, 
                    f"Camera proxy error: {str(e)}"
                )
                
        except Exception as e:
            logger.error(f"Camera config update error: {e}")
            await self._send_error_response(websocket, f"Camera config error: {str(e)}")

    # Repos the updater is allowed to install from. The repo value from the
    # message is checked against this list - an arbitrary client on the
    # hotspot cannot point the updater at their own repository.
    ALLOWED_UPDATE_REPOS = {
        "ShimmerNZ/Wall-e-Backend",
        "ShimmerNZ/DroidDeck-Backend",
    }

    async def _handle_server_update(self, websocket, data: Dict[str, Any]):
        """Download the latest backend release from GitHub and restart the service."""
        import re
        import subprocess
        import tempfile
        import zipfile
        import shutil
        import requests
        from pathlib import Path

        branch = data.get("branch", "main")
        repo   = data.get("repo", "ShimmerNZ/DroidDeck-Backend")

        # Validate repo against the whitelist and branch against a safe pattern
        if repo not in self.ALLOWED_UPDATE_REPOS:
            logger.warning(f"server_update rejected - repo not whitelisted: {repo}")
            await self._send_websocket_message(websocket, {
                "type": "server_update_complete",
                "success": False,
                "message": f"Repo '{repo}' is not in the update whitelist",
            })
            return

        if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch) or ".." in branch:
            logger.warning(f"server_update rejected - invalid branch: {branch!r}")
            await self._send_websocket_message(websocket, {
                "type": "server_update_complete",
                "success": False,
                "message": "Invalid branch name",
            })
            return

        zip_url = f"https://github.com/{repo}/archive/refs/heads/{branch}.zip"

        # Paths that must never be overwritten
        PROTECTED = {
            "configs/",
            "configs/hardware_config.json",
            "configs/camera_config.json",
            "configs/controller_config.json",
            "configs/controller_mappings.json",
            "configs/motion_config.json",
            "configs/servo_config.json",
            "configs/scenes_config.json",
            "configs/voltage_alert_config.json",
            "audio/",
            "scenes/",
            "bottango_imports/",
            "logs/",
            "app.bak/",
        }

        def is_protected(rel: Path) -> bool:
            s = str(rel).replace("\\", "/")
            return any(s == p or s.startswith(p) for p in PROTECTED)

        async def _send(msg: str):
            await self._send_websocket_message(websocket, {
                "type": "server_update_progress",
                "message": msg,
            })

        try:
            await _send(f"Starting update from branch '{branch}'...")

            app_root = Path(__file__).parent.parent

            # Download
            await _send("Downloading update from GitHub...")
            loop = asyncio.get_running_loop()

            def download():
                tmp = Path(tempfile.mkdtemp())
                zip_path = tmp / "update.zip"
                r = requests.get(zip_url, stream=True, timeout=60)
                r.raise_for_status()
                with open(zip_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                return tmp, zip_path

            tmp_dir, zip_path = await loop.run_in_executor(None, download)

            # Extract - members are validated before extraction so a
            # crafted archive cannot write outside the extract directory
            await _send("Extracting files...")

            def extract():
                extract_dir = tmp_dir / "extracted"
                with zipfile.ZipFile(zip_path, "r") as z:
                    for member in z.infolist():
                        name = member.filename
                        member_path = Path(name)
                        if member_path.is_absolute() or ".." in member_path.parts:
                            raise RuntimeError(f"Unsafe path in archive: {name}")
                    z.extractall(extract_dir)
                    # extractall() drops Unix permissions, so restore the
                    # modes stored in the archive (keeps DroidDeck.sh executable)
                    for member in z.infolist():
                        mode = (member.external_attr >> 16) & 0o777
                        if mode and not member.is_dir():
                            os.chmod(extract_dir / member.filename, mode)
                folders = list(extract_dir.iterdir())
                if not folders:
                    raise RuntimeError("Archive is empty")
                return folders[0]

            source_dir = await loop.run_in_executor(None, extract)

            # Install (skip protected paths). Every file about to be
            # replaced is first copied into app.bak/ so a bad deploy can
            # be reverted with a server_rollback message.
            await _send("Backing up current version and installing update...")

            def install():
                backup_dir = app_root / "app.bak"
                # Fresh backup per update - the previous backup is replaced
                if backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                backup_dir.mkdir(parents=True, exist_ok=True)

                backed_up = []
                for item in source_dir.rglob("*"):
                    if not item.is_file():
                        continue
                    rel = item.relative_to(source_dir)
                    if is_protected(rel):
                        continue
                    target = app_root / rel
                    if target.exists():
                        backup_target = backup_dir / rel
                        backup_target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(target, backup_target)
                        backed_up.append(str(rel))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)

                # Record what this backup contains so rollback knows its origin
                info = {
                    "timestamp": time.time(),
                    "updated_to_branch": branch,
                    "updated_to_repo": repo,
                    "files": backed_up,
                }
                save_json_atomic(backup_dir / "backup_info.json", info)
                shutil.rmtree(tmp_dir, ignore_errors=True)

            await loop.run_in_executor(None, install)

            await _send("Update installed - restarting service...")

            await self._send_websocket_message(websocket, {
                "type": "server_update_complete",
                "success": True,
                "message": f"Update from '{branch}' complete. Backend restarting. Previous version saved to app.bak.",
            })

            # Small delay so the response reaches the client before restart
            await asyncio.sleep(1.5)

            subprocess.Popen(
                ["sudo", "systemctl", "restart", "droiddeck-backend"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        except Exception as e:
            logger.error(f"Server update failed: {e}")
            await self._send_websocket_message(websocket, {
                "type": "server_update_complete",
                "success": False,
                "message": f"Update failed: {e}",
            })

    async def _handle_server_rollback(self, websocket, data: Dict[str, Any]):
        """Restore the previous version from app.bak and restart the service."""
        import subprocess
        import shutil
        from pathlib import Path

        app_root = Path(__file__).parent.parent
        backup_dir = app_root / "app.bak"
        info_path = backup_dir / "backup_info.json"

        try:
            if not backup_dir.exists() or not info_path.exists():
                await self._send_websocket_message(websocket, {
                    "type": "server_rollback_complete",
                    "success": False,
                    "message": "No backup available - app.bak not found",
                })
                return

            with open(info_path, "r") as f:
                info = json.load(f)

            from_branch = info.get("updated_to_branch", "unknown")
            backup_age_min = (time.time() - info.get("timestamp", 0)) / 60.0

            await self._send_websocket_message(websocket, {
                "type": "server_update_progress",
                "message": (
                    f"Rolling back update from branch '{from_branch}' "
                    f"(backup taken {backup_age_min:.0f} minutes ago)..."
                ),
            })

            loop = asyncio.get_running_loop()

            def restore():
                restored = 0
                for item in backup_dir.rglob("*"):
                    if not item.is_file() or item.name == "backup_info.json":
                        continue
                    rel = item.relative_to(backup_dir)
                    target = app_root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
                    restored += 1
                return restored

            restored_count = await loop.run_in_executor(None, restore)

            await self._send_websocket_message(websocket, {
                "type": "server_rollback_complete",
                "success": True,
                "message": f"Rollback complete - {restored_count} files restored. Backend restarting.",
            })

            logger.warning(f"Server rollback executed: {restored_count} files restored from app.bak")

            # Small delay so the response reaches the client before restart
            await asyncio.sleep(1.5)

            subprocess.Popen(
                ["sudo", "systemctl", "restart", "droiddeck-backend"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        except Exception as e:
            logger.error(f"Server rollback failed: {e}")
            await self._send_websocket_message(websocket, {
                "type": "server_rollback_complete",
                "success": False,
                "message": f"Rollback failed: {e}",
            })