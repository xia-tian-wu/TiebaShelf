import os
import sys
from pathlib import Path


def get_data_path() -> Path:
    """
    获取数据文件的绝对路径 (用于保存 json, logs, db 等)
    优先级：环境变量 TIEBASHELF_HOME > 打包后的 exe 所在目录 > 开发模式项目根目录
    """
    home = os.environ.get("TIEBASHELF_HOME", "").strip()
    if home:
        return Path(home).expanduser().resolve()

    if hasattr(sys, "_MEIPASS"):
        # sys.executable 指向打包后的 exe 文件
        base_dir = Path(sys.executable).resolve().parent
        # 最终目录布局：TiebaShelf/TiebaShelf.exe 与 TiebaShelf/cli/TiebaShelfCLI.exe
        # 直接运行 cli 下的 exe（不经过 tiebashelf.cmd）时也共享根目录 data/
        if base_dir.name.lower() == "cli" and (
            (base_dir.parent / "TiebaShelf.exe").exists()
            or base_dir.parent.name.lower() == "tiebashelf"
        ):
            base_dir = base_dir.parent
    else:
        # 开发模式下，指向项目根目录
        base_dir = Path(__file__).resolve().parent.parent.parent

    return base_dir


# 全局定义数据路径
BASE_PATH = get_data_path()
DATA_DIR = BASE_PATH / 'data'
POSTS_DIR = DATA_DIR / "posts"
IMAGES_DIR = DATA_DIR / "images"
MARKDOWN_DIR = DATA_DIR / "markdowns"
PATCHES_DIR = DATA_DIR / "patches"

PACKAGE_DIR = Path(__file__).parent
SETTINGS_PATH = DATA_DIR / "settings.json"

APP_VERSION = "2.8"

# 创建目录，在 exe 同目录下
for directory in [DATA_DIR, POSTS_DIR, IMAGES_DIR, MARKDOWN_DIR, PATCHES_DIR]:
    directory.mkdir(parents=True, exist_ok=True)

MAX_RETRIES = 5
TIMEOUT = 10  
REQUEST_INTERVAL = 2  