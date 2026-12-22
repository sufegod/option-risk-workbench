"""Windows 桌面入口。虚拟环境缺包时也能给出可见提示。"""

if __name__ == "__main__":
    try:
        from riskapp.runtime.launcher.manager import desktop
        desktop()
    except Exception as exc:  # noqa: BLE001  pythonw 没有控制台，最外层须提示启动失败。
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, f"无法打开启动器（{type(exc).__name__}）。请检查项目目录的写入权限、"
                  "Python 虚拟环境、Tk 和 pywin32 依赖，或按使用说明通过命令行启动。",
            "50ETF 期权风险分析系统", 0x10,
        )
        raise SystemExit(1) from None
