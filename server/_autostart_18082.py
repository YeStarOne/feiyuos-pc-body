# -*- coding: utf-8 -*-
"""18082 无窗自启包装器（团队铁律：禁止一闪而过的控制台弹窗）。

用 pythonw.exe 直接起（GUI 子系统，自身无控制台）。启动时：
  1) 杀掉占用 18082 的旧监听者（AtLogOn 时通常没有）
  2) DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP|CREATE_NO_WINDOW 起 feiyu_image_mcp.py
  3) 写一行日志（pythonw 没有 stdout，只能落文件）

为什么不用 powershell.exe -WindowStyle Hidden：
  Win11 下控制台先由系统创建再被隐藏，仍闪 ~0.4s 并抢焦点（团队铁律实证）。

日志：server/_mcp_autostart.log
"""
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE / '_mcp_autostart.log'
PYW = r'C:\Users\Administrator\AppData\Local\Programs\Python\Python310\pythonw.exe'
MOD = str(HERE / 'feiyu_image_mcp.py')
PORT = 18082
CREATE_NO_WINDOW = 0x08000000
DETACHED = 0x00000008 | 0x00000200 | CREATE_NO_WINDOW


def log(s):
    with LOG.open('a', encoding='utf-8') as f:
        f.write('%s %s\n' % (time.strftime('%m-%d %H:%M:%S'), s))


def listeners():
    """按端口找 LISTEN 的 PID。
    用 netstat，但 subprocess 带 CREATE_NO_WINDOW（无窗，不制造闪烁噪声）。"""
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True,
                             text=True, encoding='gbk', errors='replace',
                             timeout=15, creationflags=CREATE_NO_WINDOW).stdout
    except Exception as e:
        log('netstat 失败: %s' % e)
        return []
    pids = set()
    for line in out.splitlines():
        if (':%d ' % PORT) in line and 'LISTENING' in line.upper():
            parts = line.split()
            if parts and parts[-1].isdigit():
                pids.add(int(parts[-1]))
    return list(pids)


def main():
    old = listeners()
    for pid in old:
        log('kill old listener pid=%d' % pid)
        subprocess.run(['taskkill', '/PID', str(pid), '/F'], capture_output=True,
                       text=True, encoding='gbk', errors='replace',
                       timeout=15, creationflags=CREATE_NO_WINDOW)
    if old:
        time.sleep(0.8)
    left = listeners()
    if left:
        log('ABORT: 旧实例没杀干净 %s' % left)
        return 1
    if not os.path.isfile(PYW):
        log('ABORT: pythonw 不存在 %s' % PYW)
        return 1
    p = subprocess.Popen([PYW, '-B', MOD], cwd=str(HERE), creationflags=DETACHED,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    log('started pythonw pid=%d (module=%s)' % (p.pid, MOD))
    return 0


if __name__ == '__main__':
    sys.exit(main())
