"""实验场景定义。

所有场景都是同一个"本地传输模型"，只改参数：
- path A：短快链路（低 RTT、大窗口、高带宽），运行中独立变慢；
- path B：长链路（高 RTT、小窗口、低带宽），在 A 变慢/丢包时承担补传。
"""

from __future__ import annotations

from .model import PathParams, Scenario

MSS = 1024
FILE_SIZE = 24 * MSS
RTO_MIN = 120.0

# ---- 路径初始参数（三者彼此独立） -------------------------------------- #
A_FAST = PathParams(rtt_ms=20.0, cwnd=8, bandwidth_bps=8_000_000)    # 8 Mbps
A_SLOW = PathParams(rtt_ms=160.0, cwnd=3, bandwidth_bps=1_000_000)   # 1 Mbps
B_LONG = PathParams(rtt_ms=90.0, cwnd=4, bandwidth_bps=2_000_000)    # 2 Mbps

CHANGE_AT = 60.0    # ms：短快链路在该时刻变慢
LOSS_SEQ = 19       # 该段首次发送发生在 60ms 之后、走变慢后的调度路径


def _main_loss(path: str, seq: int, t: float, attempt: int) -> bool:
    """主场景：链路变慢后，LOSS_SEQ 号段的首次发送丢失（不论落在 A 还是 B），
    由补传调度按当前 RTT 选最快路径重发。"""
    return seq == LOSS_SEQ and attempt == 1 and t >= CHANGE_AT


def build_scenarios() -> list[Scenario]:
    base = dict(
        file_size=FILE_SIZE, mss=MSS, rto_min_ms=RTO_MIN,
        paths={"A": A_FAST, "B": B_LONG},
    )
    slow_change = [(CHANGE_AT, "A", A_SLOW)]

    return [
        Scenario(
            name="S1_main",
            description="短快链路A中途变慢(RTT/窗口/带宽独立变化)+19号段在变慢后的A上丢失，由长链路B补传，接收缓冲8KB",
            recv_buf_bytes=8 * MSS,
            changes=list(slow_change),
            loss_fn=_main_loss,
            **base,
        ),
        Scenario(
            name="S2_no_loss",
            description="同样的链路变慢，但无丢失：观察纯重排等待与切路径调度（与S1同流量同缓冲）",
            recv_buf_bytes=8 * MSS,
            changes=list(slow_change),
            loss_fn=None,
            **base,
        ),
        Scenario(
            name="S3_tight_buffer",
            description="与S1相同流量，接收缓冲收紧到6KB：强制rwnd反压，验证不能靠无限堆放失序数据换吞吐",
            recv_buf_bytes=6 * MSS,
            changes=list(slow_change),
            loss_fn=_main_loss,
            **base,
        ),
        Scenario(
            name="S4_infinite_buffer",
            description="与S1相同流量，但接收缓冲无限：对照实验，量化有限缓冲的反压代价与失序峰值差异",
            recv_buf_bytes=None,
            changes=list(slow_change),
            loss_fn=_main_loss,
            **base,
        ),
        Scenario(
            name="S5_static_baseline",
            description="链路参数全程不变、无丢失：作为总传输时间的基线",
            recv_buf_bytes=8 * MSS,
            changes=[],
            loss_fn=None,
            **base,
        ),
    ]
