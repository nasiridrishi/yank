"""
User Configuration Management

Manages user-editable settings stored in a JSON file.
Settings can be toggled without modifying code.
"""
import json
import shutil
import logging
from pathlib import Path
from typing import Any, Optional
from dataclasses import dataclass, asdict, field, fields

from yank.config import get_data_dir

logger = logging.getLogger(__name__)

# Config file in platform-specific data directory
CONFIG_FILE = get_data_dir() / "config.json"

# Legacy path (pre-v1.x: relative to source tree). Checked for migration.
_LEGACY_CONFIG_FILE = Path(__file__).parent.parent / "config.json"

# Migrate legacy config if new location doesn't exist yet
if not CONFIG_FILE.exists() and _LEGACY_CONFIG_FILE.exists():
    try:
        shutil.copy2(_LEGACY_CONFIG_FILE, CONFIG_FILE)
        logger.info(f"Migrated config from {_LEGACY_CONFIG_FILE} to {CONFIG_FILE}")
    except Exception as e:
        logger.debug(f"Could not migrate legacy config: {e}")

# Conversion constant
MB = 1024 * 1024


@dataclass
class SyncConfig:
    """User configuration for clipboard sync"""

    # Feature toggles
    sync_files: bool = True
    sync_text: bool = True
    sync_images: bool = True

    # Size limits (in MB for user-friendliness)
    max_text_size_mb: int = 1  # 1MB max text
    max_file_size_mb: int = 100  # 100MB per file
    max_total_size_mb: int = 500  # 500MB total transfer

    # Behavior
    auto_discovery: bool = True
    show_notifications: bool = True

    # Text sync options
    min_text_length: int = 1  # Minimum chars to sync (avoid accidental single char)
    text_sync_delay: float = 0.5  # Seconds to wait before syncing text (debounce)

    # Ignored patterns (in addition to .syncignore)
    ignored_extensions: list = field(default_factory=lambda: [
        ".tmp", ".temp", ".bak", ".swp", ".lock"
    ])

    # Properties to get sizes in bytes (for internal use)
    @property
    def max_text_size(self) -> int:
        return self.max_text_size_mb * MB

    @property
    def max_file_size(self) -> int:
        return self.max_file_size_mb * MB

    @property
    def max_total_size(self) -> int:
        return self.max_total_size_mb * MB

    def to_dict(self) -> dict:
        return asdict(self)

    def validate(self) -> list:
        """
        Validate configuration values.

        Returns:
            List of error messages (empty if valid)
        """
        errors = []

        # Type checks
        bool_fields = ['sync_files', 'sync_text', 'sync_images', 'auto_discovery', 'show_notifications']
        for field in bool_fields:
            if not isinstance(getattr(self, field), bool):
                errors.append(f"{field} must be a boolean")

        int_fields = ['max_text_size_mb', 'max_file_size_mb', 'max_total_size_mb', 'min_text_length']
        for field in int_fields:
            val = getattr(self, field)
            if not isinstance(val, (int, float)):
                errors.append(f"{field} must be a number")

        # Value range checks
        if self.max_file_size_mb <= 0:
            errors.append("max_file_size_mb must be greater than 0")

        if self.max_total_size_mb <= 0:
            errors.append("max_total_size_mb must be greater than 0")

        if self.max_text_size_mb <= 0:
            errors.append("max_text_size_mb must be greater than 0")

        if self.min_text_length < 0:
            errors.append("min_text_length cannot be negative")

        if not isinstance(self.text_sync_delay, (int, float)):
            errors.append("text_sync_delay must be a number")
        elif self.text_sync_delay < 0 or self.text_sync_delay > 10:
            errors.append("text_sync_delay must be between 0 and 10 seconds")

        if not isinstance(self.ignored_extensions, list):
            errors.append("ignored_extensions must be a list")

        # Logical consistency checks
        if self.max_file_size_mb > self.max_total_size_mb:
            errors.append("max_file_size_mb cannot exceed max_total_size_mb")

        return errors

    @classmethod
    def from_dict(cls, data: dict) -> 'SyncConfig':
        """Create config from dict, using defaults for missing keys"""
        defaults = cls()
        for key, value in data.items():
            if hasattr(defaults, key):
                setattr(defaults, key, value)
        return defaults


class ConfigManager:
    """Manages loading, saving, and accessing user configuration"""

    _instance: Optional['ConfigManager'] = None
    _config: Optional[SyncConfig] = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if self._config is None:
            self.load()

    def load(self, config_path: Path = None) -> SyncConfig:
        """Load configuration from file"""
        path = config_path or CONFIG_FILE

        if path.exists():
            try:
                with open(path, 'r') as f:
                    data = json.load(f)
                self._config = SyncConfig.from_dict(data)
                logger.info(f"Loaded config from {path}")

                # Validate and warn about errors
                errors = self._config.validate()
                if errors:
                    for error in errors:
                        logger.warning(f"Config validation: {error}")
                    logger.warning("Using default values for invalid settings")
                    # Reset invalid values to defaults
                    self._fix_invalid_values()
                    self.save(path)

            except Exception as e:
                logger.warning(f"Failed to load config: {e}, using defaults")
                self._config = SyncConfig()
        else:
            logger.info("No config file found, using defaults")
            self._config = SyncConfig()
            # Save defaults
            self.save(path)

        return self._config

    def _fix_invalid_values(self):
        """Reset invalid values to defaults"""
        defaults = SyncConfig()

        # Fix numeric ranges
        if self._config.max_file_size_mb <= 0:
            self._config.max_file_size_mb = defaults.max_file_size_mb

        if self._config.max_total_size_mb <= 0:
            self._config.max_total_size_mb = defaults.max_total_size_mb

        if self._config.max_text_size_mb <= 0:
            self._config.max_text_size_mb = defaults.max_text_size_mb

        if self._config.min_text_length < 0:
            self._config.min_text_length = defaults.min_text_length

        if not isinstance(self._config.text_sync_delay, (int, float)) or \
           self._config.text_sync_delay < 0 or self._config.text_sync_delay > 10:
            self._config.text_sync_delay = defaults.text_sync_delay

        if not isinstance(self._config.ignored_extensions, list):
            self._config.ignored_extensions = defaults.ignored_extensions

        # Fix logical consistency
        if self._config.max_file_size_mb > self._config.max_total_size_mb:
            self._config.max_file_size_mb = self._config.max_total_size_mb

    def save(self, config_path: Path = None) -> bool:
        """Save configuration to file"""
        path = config_path or CONFIG_FILE

        try:
            with open(path, 'w') as f:
                json.dump(self._config.to_dict(), f, indent=2)
            logger.info(f"Saved config to {path}")
            return True
        except Exception as e:
            logger.error(f"Failed to save config: {e}")
            return False

    def get(self) -> SyncConfig:
        """Get current configuration"""
        if self._config is None:
            self.load()
        return self._config

    def set(self, key: str, value: Any) -> bool:
        """Set a configuration value"""
        # Only dataclass fields are settings. hasattr() would also accept the
        # read-only byte-size properties (max_file_size), and setattr then
        # raises instead of reporting an unknown key.
        if key not in {f.name for f in fields(SyncConfig)}:
            logger.error(f"Unknown config key: {key}")
            return False

        # Store old value in case validation fails
        old_value = getattr(self._config, key)
        setattr(self._config, key, value)

        # Validate
        errors = self._config.validate()
        if errors:
            # Check if this key caused any errors
            key_errors = [e for e in errors if key in e.lower()]
            if key_errors:
                logger.error(f"Invalid value for {key}: {key_errors[0]}")
                setattr(self._config, key, old_value)  # Restore old value
                return False

        return self.save()

    def reset(self) -> SyncConfig:
        """Reset to default configuration"""
        self._config = SyncConfig()
        self.save()
        return self._config


def get_config() -> SyncConfig:
    """Get the current user configuration"""
    return ConfigManager().get()


def get_config_manager() -> ConfigManager:
    """Get the configuration manager instance"""
    return ConfigManager()


def format_size(size_bytes: int) -> str:
    """Format bytes as human-readable string"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"


def print_config():
    """Print current configuration in a readable format"""
    config = get_config()

    print("\n" + "=" * 50)
    print("  Clipboard Sync - Configuration")
    print("=" * 50)

    print("\n  Feature Toggles:")
    print(f"    File Sync:     {'ON' if config.sync_files else 'OFF'}")
    print(f"    Text Sync:     {'ON' if config.sync_text else 'OFF'}")
    print(f"    Image Sync:    {'ON' if config.sync_images else 'OFF'}")
    print(f"    Auto-Discovery: {'ON' if config.auto_discovery else 'OFF'}")

    print("\n  Size Limits:")
    print(f"    Max Text Size:  {config.max_text_size_mb} MB")
    print(f"    Max File Size:  {config.max_file_size_mb} MB")
    print(f"    Max Total Size: {config.max_total_size_mb} MB")

    print("\n  Text Sync Options:")
    print(f"    Min Text Length: {config.min_text_length} chars")
    print(f"    Sync Delay:      {config.text_sync_delay}s")

    print("\n  Ignored Extensions:")
    print(f"    {', '.join(config.ignored_extensions)}")

    print(f"\n  Config File: {CONFIG_FILE}")
    print("=" * 50 + "\n")
