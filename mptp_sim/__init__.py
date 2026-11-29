"""本地多路径传输模拟器（事件驱动，纯标准库）。

模型要点：
- 两条独立路径 path A / path B，各自维护 RTT、发送窗口(cwnd)、带宽(bps)；
- 一个发送端、一个接收端，文件可在发送时按段在两条路径之间"切路径"；
- 接收端只有有限的重组缓冲区，通过 rwnd 对发送端反压，失序数据不能无限堆放；
- 发送端缓冲区仅在累积 ACK 覆盖到对应段后才释放（逐段记录释放时刻）。
"""

from .simulator import run_simulation
from .scenarios import build_scenarios

__all__ = ["run_simulation", "build_scenarios"]
