"""定位本机程序、配置及归档。测试、隔离工作台可单独指定运行数据根目录。"""
import os
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
ROOT = PACKAGE.parent
CONFIG = ROOT / "config"
STATIC = PACKAGE / "static"
SKILLS = ROOT / "skills"
EXAMPLES = ROOT / "examples"


def data_dir() -> Path:
    """每次读取覆盖项，防止测试或独立进程意外写入正式运行目录。"""
    return Path(os.environ.get("RISKAPP_DATA_DIR", ROOT / "var"))
