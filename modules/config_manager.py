#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Configuration Manager for WALL-E Robot Control System
Centralized configuration loading, validation, and hot-reload support
"""

import json
import time
import logging
import threading
from pathlib import Path
from typing import Dict, Any, List, Callable
from dataclasses import dataclass
from modules.file_utils import BACKUPS_KEPT, prune_backups
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

logger = logging.getLogger(__name__)

FILE_SETTLE_TRIES = 10
FILE_SETTLE_DELAY_S = 0.2

@dataclass
class ConfigValidationResult:
    """Result of configuration validation"""
    valid: bool
    errors: List[str]
    warnings: List[str]
    config_name: str

class ConfigFileWatcher(FileSystemEventHandler):
    """File system watcher for configuration file changes"""
    
    def __init__(self, config_manager):
        self.config_manager = config_manager
        self.last_modified = {}
    
    def on_modified(self, event):
        """Handle file modification events"""
        if event.is_directory:
            return
        
        file_path = Path(event.src_path)
        
        # Only watch JSON files in configs directory
        if file_path.suffix.lower() == '.json' and 'configs' in str(file_path):
            # Debounce rapid file changes
            current_time = time.time()
            last_mod = self.last_modified.get(str(file_path), 0)
            
            if current_time - last_mod > 1.0:  # 1 second debounce
                self.last_modified[str(file_path)] = current_time
                self._start_reload(file_path)
    
    def on_moved(self, event):
        """Handle atomic saves, which write a .tmp file and rename it over the config"""
        if event.is_directory:
            return
        
        file_path = Path(event.dest_path)
        
        # Each save is a single rename of a complete file, so no debounce is needed
        if file_path.suffix.lower() == '.json' and 'configs' in str(file_path):
            self._start_reload(file_path)
    
    def _start_reload(self, file_path: Path):
        """Back up and reload a changed config in a background thread"""
        logger.info(f"📁 Config file changed: {file_path.name}")
        threading.Thread(
            target=self.config_manager.handle_file_change,
            args=(str(file_path),),
            daemon=True
        ).start()

class ConfigurationManager:
    """
    Centralized configuration manager with validation, hot-reload, and backup support.
    """
    
    def __init__(self, config_directory: str = "configs", enable_hot_reload: bool = True):
        self.config_directory = Path(config_directory)
        self.enable_hot_reload = enable_hot_reload
        
        # Configuration storage
        self.configs: Dict[str, Dict[str, Any]] = {}
        self.config_files: Dict[str, str] = {}  # config_name -> file_path
        self.config_schemas: Dict[str, Dict[str, Any]] = {}
        self.config_defaults: Dict[str, Dict[str, Any]] = {}
        
        # Hot-reload system
        self.file_watcher = None
        self.observer = None
        self.reload_callbacks: Dict[str, List[Callable]] = {}
        
        # Backup system
        self.backup_directory = self.config_directory / "backups"
        self.backup_directory.mkdir(parents=True, exist_ok=True)
        self._prune_all_backups()
        
        # Statistics
        self.stats = {
            "configs_loaded": 0,
            "hot_reloads": 0,
            "validation_errors": 0,
            "backups_created": 0,
            "last_reload": 0
        }
        
        # Initialize system
        self.setup_config_schemas()
        self.load_all_configs()
        
        if self.enable_hot_reload:
            self.setup_hot_reload()
        
        logger.info(f"⚙️ Configuration manager initialized - Configs: {len(self.configs)}, Hot-reload: {enable_hot_reload}")
    
    def setup_config_schemas(self):
        """Setup validation schemas for configuration files"""
        
        # Hardware configuration schema
        self.config_schemas["hardware"] = {
            "type": "object",
            "required": ["hardware"],
            "properties": {
                "hardware": {
                    "type": "object",
                    "properties": {
                        "maestro1": {
                            "type": "object",
                            "required": ["port", "baud_rate", "device_number"],
                            "properties": {
                                "port": {"type": "string"},
                                "baud_rate": {"type": "integer", "minimum": 1200, "maximum": 115200},
                                "device_number": {"type": "integer", "minimum": 1, "maximum": 127}
                            }
                        },
                        "maestro2": {
                            "type": "object", 
                            "required": ["port", "baud_rate", "device_number"],
                            "properties": {
                                "port": {"type": "string"},
                                "baud_rate": {"type": "integer", "minimum": 1200, "maximum": 115200},
                                "device_number": {"type": "integer", "minimum": 1, "maximum": 127}
                            }
                        },
                        "gpio": {
                            "type": "object",
                            "properties": {
                                "motor_step_pin": {"type": "integer", "minimum": 0, "maximum": 40},
                                "motor_dir_pin": {"type": "integer", "minimum": 0, "maximum": 40},
                                "motor_enable_pin": {"type": "integer", "minimum": 0, "maximum": 40},
                                "limit_switch_pin": {"type": "integer", "minimum": 0, "maximum": 40},
                                "emergency_stop_pin": {"type": "integer", "minimum": 0, "maximum": 40}
                            }
                        }
                    }
                }
            }
        }
        
        # Camera configuration schema
        self.config_schemas["camera"] = {
            "type": "object",
            "properties": {
                "esp32_ip": {"type": "string"},
                "esp32_http_port": {"type": "integer", "minimum": 1, "maximum": 65535},
                "rebroadcast_port": {"type": "integer", "minimum": 1, "maximum": 65535},
                "enable_stats": {"type": "boolean"},
                "connection_timeout": {"type": "integer", "minimum": 1, "maximum": 60}
            }
        }
        
        # Scenes configuration schema  
        self.config_schemas["scenes"] = {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["label"],
                "properties": {
                    "label": {"type": "string"},
                    "emoji": {"type": "string"},
                    "categories": {
                        "type": "array",
                        "items": {"type": "string"}
                    },
                    "duration": {"type": "number", "minimum": 0.1, "maximum": 60.0},
                    "audio_enabled": {"type": "boolean"},
                    "audio_file": {"type": "string"},
                    "script_enabled": {"type": "boolean"},
                    "script_name": {"type": "integer"}
                }
            }
        }
    
    def load_all_configs(self):
        """Load all configuration files"""
        try:
            # Ensure config directory exists
            self.config_directory.mkdir(parents=True, exist_ok=True)
            
            # Load known config files
            config_files = {
                "hardware": "hardware_config.json",
                "camera": "camera_config.json",
                "scenes": "scenes_config.json",
                "servo_config": "servo_config.json",
                "controller_config": "controller_config.json",
            }
            
            for config_name, filename in config_files.items():
                file_path = self.config_directory / filename
                self.config_files[config_name] = str(file_path)
                
                if file_path.exists():
                    self.load_config_file(config_name, str(file_path))
                else:
                    logger.warning(f"⚠️ Config file not found: {filename}")
                    # Create default config if available
                    if config_name in self.config_defaults:
                        self.configs[config_name] = self.config_defaults[config_name].copy()
                        self.save_config(config_name)
            
            self.stats["configs_loaded"] = len(self.configs)
            logger.info(f"📁 Loaded {len(self.configs)} configuration files")
            
        except Exception as e:
            logger.error(f"❌ Failed to load configurations: {e}")
    
    def load_config_file(self, config_name: str, file_path: str) -> bool:
        """Load a single configuration file"""
        try:
            with open(file_path, 'r') as f:
                config_data = json.load(f)
            
            # Validate configuration
            validation_result = self.validate_config(config_name, config_data)
            
            if validation_result.valid:
                self.configs[config_name] = config_data
                logger.info(f"✅ Loaded config: {config_name}")
                return True
            else:
                logger.error(f"❌ Config validation failed for {config_name}: {validation_result.errors}")
                self.stats["validation_errors"] += 1
                return False
                
        except Exception as e:
            logger.error(f"❌ Failed to load config file {file_path}: {e}")
            return False
    
    def validate_config(self, config_name: str, config_data: Dict[str, Any]) -> ConfigValidationResult:
        """Validate configuration data against schema"""
        result = ConfigValidationResult(
            valid=True,
            errors=[],
            warnings=[],
            config_name=config_name
        )
        
        try:
            # Basic validation - check if it's valid JSON structure
            if not isinstance(config_data, (dict, list)):
                result.valid = False
                result.errors.append("Configuration must be a JSON object or array")
                return result
            
            return result
            
        except Exception as e:
            result.valid = False
            result.errors.append(f"Validation error: {str(e)}")
            return result
    
    def setup_hot_reload(self):
        """Setup file system watching for hot reload"""
        try:
            self.file_watcher = ConfigFileWatcher(self)
            self.observer = Observer()
            self.observer.schedule(
                self.file_watcher,
                str(self.config_directory),
                recursive=True
            )
            self.observer.start()
            
            logger.info("Hot-reload file watching enabled")
            
        except Exception as e:
            logger.error(f"❌ Failed to setup hot-reload: {e}")
            self.enable_hot_reload = False
    
    def handle_file_change(self, file_path: str):
        """Handle configuration file changes (sync method for thread safety)"""
        try:
            config_path = Path(file_path)
            
            # Find which config this file belongs to
            config_name = None
            for name, path in self.config_files.items():
                if Path(path).samefile(config_path):
                    config_name = name
                    break
            
            if config_name:
                logger.info(f"Reloading config: {config_name}")

                # Editors often truncate the file before writing it, so wait until it parses
                for _ in range(FILE_SETTLE_TRIES):
                    try:
                        json.loads(config_path.read_text())
                        break
                    except (ValueError, OSError):
                        time.sleep(FILE_SETTLE_DELAY_S)
                
                # Create backup before reloading
                self.create_config_backup(config_name)
                
                # Reload the configuration
                if self.load_config_file(config_name, file_path):
                    self.stats["hot_reloads"] += 1
                    self.stats["last_reload"] = time.time()
                    
                    # Notify callbacks (sync calls only)
                    self.notify_config_changed_sync(config_name)
                    
                    logger.info(f"✅ Hot-reloaded config: {config_name}")
                else:
                    logger.error(f"❌ Failed to hot-reload config: {config_name}")
            
        except Exception as e:
            logger.error(f"❌ Error handling file change {file_path}: {e}")
    
    def notify_config_changed_sync(self, config_name: str):
        """Notify config change callbacks synchronously"""
        callbacks = self.reload_callbacks.get(config_name, [])
        for callback in callbacks:
            try:
                # Call callback synchronously
                callback(config_name, self.configs.get(config_name))
            except Exception as e:
                logger.error(f"❌ Config callback error for {config_name}: {e}")
    
    def _prune_all_backups(self):
        """Trim every config's backups to the newest BACKUPS_KEPT at startup."""
        stems = {p.stem.rsplit("_", 2)[0] for p in self.backup_directory.glob("*_*_*.json")}
        removed = sum(prune_backups(self.backup_directory, stem) for stem in stems)
        if removed:
            logger.info(f"Removed {removed} old config backups (keeping {BACKUPS_KEPT} of each)")

    def create_config_backup(self, config_name: str) -> bool:
        """Create backup of configuration"""
        try:
            if config_name not in self.configs:
                return False

            # Use just the filename stem so paths like "resources/configs/scenes_config.json"
            # produce a clean backup name like "scenes_config_20260314_165428.json"
            stem = Path(self.config_files.get(config_name, config_name)).stem
            content = json.dumps(self.configs[config_name], indent=2)

            # Skip a backup identical to the newest one (a scene save backs up before the reload does)
            newest = sorted(self.backup_directory.glob(f"{stem}_*.json"))
            if newest:
                try:
                    if json.loads(newest[-1].read_text()) == self.configs[config_name]:
                        return True
                except (OSError, ValueError):
                    pass

            timestamp = time.strftime("%Y%m%d_%H%M%S")
            backup_filename = f"{stem}_{timestamp}.json"
            backup_path = self.backup_directory / backup_filename

            # For several saves in the same second, keep the earliest version
            if backup_path.exists():
                return True

            with open(backup_path, 'w') as f:
                f.write(content)

            self.stats["backups_created"] += 1
            logger.debug(f"Created config backup: {backup_filename}")
            prune_backups(self.backup_directory, stem)
            return True

        except Exception as e:
            logger.error(f"Failed to create backup for {config_name}: {e}")
            return False
    
    def save_config(self, config_name: str) -> bool:
        """Save configuration to file"""
        try:
            if config_name not in self.configs:
                logger.error(f"❌ Config {config_name} not found")
                return False
            
            # Get file path
            if config_name not in self.config_files:
                # Create new file path
                filename = f"{config_name}_config.json"
                self.config_files[config_name] = str(self.config_directory / filename)
            
            file_path = self.config_files[config_name]
            
            # Save configuration
            with open(file_path, 'w') as f:
                json.dump(self.configs[config_name], f, indent=2)
            
            logger.info(f"💾 Saved config: {config_name}")
            return True
            
        except Exception as e:
            logger.error(f"❌ Failed to save config {config_name}: {e}")
            return False
    
    def register_reload_callback(self, config_name: str, callback: Callable):
        """Register callback for configuration changes"""
        if config_name not in self.reload_callbacks:
            self.reload_callbacks[config_name] = []
        
        self.reload_callbacks[config_name].append(callback)
        logger.debug(f"📞 Registered reload callback for {config_name}")
    
    def cleanup(self):
        """Clean up resources"""
        logger.info("🧹 Cleaning up configuration manager...")
        
        try:
            if self.observer and self.observer.is_alive():
                self.observer.stop()
                self.observer.join()
            
            logger.info("✅ Configuration manager cleanup complete")
            
        except Exception as e:
            logger.error(f"❌ Cleanup error: {e}")