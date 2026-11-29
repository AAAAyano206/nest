"""路径与运行参数。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8780
MAX_BODY = 64 * 1024 * 1024  # 单次上传上限 64 MB


class ConfigError(RuntimeError):
    """配置不对的时候抛这个。"""


def default_home() -> Path:
    raw = os.environ.get("NEST_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".nest"


@dataclass
class Config:
    home: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT

    @property
    def db_path(self) -> Path:
        return self.home / "nest.db"

    @property
    def blobs_dir(self) -> Path:
        return self.home / "blobs"

    @property
    def tmp_dir(self) -> Path:
        return self.home / "tmp"

    @property
    def token_path(self) -> Path:
        return self.home / "token"

    def ensure(self) -> "Config":
        for directory in (self.home, self.blobs_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)
        return self


def load_config(home: str = "") -> Config:
    path = Path(home).expanduser() if home else default_home()
    return Config(home=path)
