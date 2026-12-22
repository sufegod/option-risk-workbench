"""在本地验证网页时按真实静态目录解析 URL。"""
from pathlib import Path
from urllib.parse import unquote


def static_file(root: Path, url_path: str) -> Path:
    if not url_path.startswith("/static/"):
        raise ValueError("缺少静态资源路径")
    target = (root / unquote(url_path[len("/static/"):])).resolve()
    target.relative_to(root.resolve())
    if not target.is_file():
        raise FileNotFoundError(target)
    return target
