"""无黑框调用外部程序的统一封装。

Windows 上跑外部命令（curl / ffmpeg / powershell …）默认会弹一个黑色控制台框。
本模块提供 run() / popen()，在子进程层面彻底隐藏它。

用法：
    from nowin import run
    r = run(["curl", url], capture_output=True, timeout=30)
"""
import os
import subprocess

# CREATE_NO_WINDOW：不给子进程分配控制台窗口
_NO_WINDOW = 0x08000000


def _hidden_kwargs(kw):
    """给 subprocess 加上隐藏窗口所需的参数。"""
    if os.name != "nt":
        return kw
    kw.setdefault("creationflags", _NO_WINDOW)
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        kw.setdefault("startupinfo", si)
    except Exception:
        pass
    return kw


def run(cmd, **kw):
    """subprocess.run 的隐藏窗口版。"""
    return subprocess.run(cmd, **_hidden_kwargs(kw))


def popen(cmd, **kw):
    """subprocess.Popen 的隐藏窗口版。"""
    return subprocess.Popen(cmd, **_hidden_kwargs(kw))
