"""Separate application assets from writable standalone data."""
from pathlib import Path
import os
import sys

def base_dir() -> Path:
    return Path(sys.executable).resolve().parent if getattr(sys,"frozen",False) else Path(__file__).resolve().parent.parent

def data_dir() -> Path:
    root = (Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) if os.name == "nt"
            else Path(os.environ.get("XDG_DATA_HOME") or Path.home()/".local/share"))
    path = root / "KiosmicoStandalone"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path

def db_path(filename: str = "libreria.db") -> str:
    return str(data_dir() / Path(filename).name)
