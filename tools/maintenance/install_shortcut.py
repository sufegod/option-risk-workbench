"""在当前用户的 Windows 桌面安装工作台入口。重复运行不覆盖已有快捷方式。"""
import argparse
import os
import tempfile
from pathlib import Path

import pythoncom
import win32api
from win32com.shell import shell, shellcon

ROOT = Path(__file__).resolve().parents[2]
NAME = "50ETF 期权风险分析系统"


def _link():
    return pythoncom.CoCreateInstance(
        shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
    )


def _matches(path, target, arguments, root, icon):
    if path.is_symlink() or not path.is_file():
        return False
    link = _link()
    try:
        link.QueryInterface(pythoncom.IID_IPersistFile).Load(str(path))
        icon_path, index = link.GetIconLocation()
        return (Path(link.GetPath(shell.SLGP_RAWPATH)[0]) == target
                and link.GetArguments() == arguments
                and Path(link.GetWorkingDirectory()) == root
                and Path(icon_path) == icon and index == 0)
    except pythoncom.com_error:
        return False


def install(directory=None, *, root=ROOT):
    root = Path(root).resolve()
    desktop = Path(directory) if directory else Path(
        shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, 0, 0)
    )
    target = Path(win32api.GetSystemDirectory()) / "wscript.exe"
    script, icon = root / "启动工作台.vbs", root / "launcher.ico"
    for file in (target, script, icon, root / "launcher.pyw", root / ".venv/Scripts/pythonw.exe"):
        if not file.is_file():
            raise FileNotFoundError(f"缺少 {file.name}，请先检查项目和运行环境。")
    arguments = f'//NoLogo "{script}"'
    path = desktop.resolve() / (NAME + ".lnk")
    if os.path.lexists(path):
        if _matches(path, target, arguments, root, icon):
            return path
        raise FileExistsError(f"已有其他同名入口，已保留原文件。请先处理 {path}")
    link = _link()
    link.SetPath(str(target))
    link.SetArguments(arguments)
    link.SetWorkingDirectory(str(root))
    link.SetIconLocation(str(icon), 0)
    link.SetDescription("启动或打开本机 50ETF 期权风险分析工作台")
    # 同目录暂存，回读确认后再发布。Windows 的 rename 不替换并发创建的目标。
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(staged), 1)
        if not _matches(staged, target, arguments, root, icon):
            raise OSError("快捷方式回读校验失败。")
        staged.rename(path)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, help="已存在的目标文件夹，默认使用当前用户桌面")
    try:
        print(install(parser.parse_args().directory))
    except (OSError, pythoncom.com_error) as exc:
        parser.exit(1, f"快捷方式安装失败。{exc}\n")
