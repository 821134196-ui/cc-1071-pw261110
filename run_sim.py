#!/usr/bin/env python3
"""多路径本地传输模拟器入口。

在仓库根目录运行：
    python3 -I run_sim.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mptp_sim.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
