"""CLI 独立启动入口，不导入 GUI / PySide6。"""
from tiebashelf.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
