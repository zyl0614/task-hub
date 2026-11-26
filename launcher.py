"""无控制台启动器：由 pythonw.exe 运行，再以隐藏控制台方式启动真正的任务台。

这样既不会弹出黑框，又保留 python.exe 下的托盘功能
（pythonw.exe 直接跑 hub.py 时，pystray 的消息循环会和 pywebview 冲突，窗口出不来）。
"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))

# 优先用与当前 pythonw.exe 同目录的 python.exe
py_exe = os.path.join(os.path.dirname(sys.executable), "python.exe")
if not os.path.exists(py_exe):
    py_exe = "python"

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008

proc = subprocess.Popen(
    [py_exe, os.path.join(ROOT, "hub.py")],
    cwd=ROOT,
    creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
)
proc.wait()
