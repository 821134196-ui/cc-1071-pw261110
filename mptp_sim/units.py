"""单位换算与少量通用工具。

时间统一用毫秒(ms)表示；带宽用比特每秒(bps)表示；数据量用字节(byte)。
"""

from __future__ import annotations


def ser_ms(size_bytes: int, bandwidth_bps: float) -> float:
    """给定大小的数据以给定带宽串行发送所需的毫秒数。"""
    if bandwidth_bps <= 0:
        raise ValueError("bandwidth must be positive")
    return (size_bytes * 8.0) / bandwidth_bps * 1000.0


def prop_delay_ms(rtt_ms: float) -> float:
    """模型中前向/反向传播时延都取 RTT 的一半。"""
    return rtt_ms / 2.0


def fmt_ms(value: float) -> str:
    """紧凑的毫秒格式化。"""
    return f"{value:8.2f}ms"
