"""US grant discovery, public evidence, and conservative reviewed qualification."""
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

_VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"
if _VERSION_FILE.is_file():
    __version__ = _VERSION_FILE.read_text(encoding="utf-8").strip()
else:
    try:
        __version__ = version("legends-grant-evidence")
    except PackageNotFoundError:
        __version__ = "0.0.0"
