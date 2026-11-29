"""Dependency-free bootstrap, even when Explorer selects another Python."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

if __name__ == "__main__":
    try:
        from amadeus.launcher import main

        main(ROOT)
    except Exception as error:
        message = f"Amadeus 启动入口发生 {type(error).__name__}。\n项目目录：{ROOT}"
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "Amadeus 启动失败", 0x10)
        elif sys.stderr:
            print(message, file=sys.stderr)
