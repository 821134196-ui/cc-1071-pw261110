"""模拟器的数据结构定义：段、路径参数、场景与结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

# 丢失判定函数：(路径名, 段序号, 发送时刻ms, 第几次发送) -> 是否丢弃
LossFn = Callable[[str, int, float, int], bool]


@dataclass
class PathParams:
    """一条路径的独立参数。三条都可以在运行中独立改变。"""

    rtt_ms: float          # 往返时延
    cwnd: int              # 发送窗口（以 MSS 段数计）
    bandwidth_bps: float   # 瓶颈带宽，比特每秒


@dataclass
class PathState:
    """路径的运行时状态。"""

    name: str
    params: PathParams
    inflight: set[int] = field(default_factory=set)   # 尚未被确认的段序号
    pacer_free_ms: float = 0.0                        # 带宽串行器下次空闲时刻
    tx_count: int = 0                                 # 该路径累计发送次数（含重传）
    srtt_ms: float = 0.0                              # 平滑 RTT 估计（0 表示尚无样本）

    @property
    def window_left(self) -> int:
        return self.params.cwnd - len(self.inflight)


@dataclass
class Segment:
    """发送端缓冲中的一个文件段（大小为 1 MSS，最后一段可能更短）。"""

    seq: int
    data: bytes
    size: int
    first_send_ms: Optional[float] = None
    last_send_ms: Optional[float] = None
    send_path: Optional[str] = None       # 最近一次发送使用的路径
    times_sent: int = 0
    acked: bool = False
    delivered_ms: Optional[float] = None  # 接收端交给上层的时刻
    ack_ms: Optional[float] = None        # 发送端收到累积确认的时刻
    released_ms: Optional[float] = None   # 发送端缓冲释放时刻
    rto_deadline: Optional[float] = None
    rto_generation: int = 0             # 计时器代号：重估/重传后旧事件据此失效
    pto_deadline: Optional[float] = None  # 尾部丢失探测(PTO)时刻
    rto_backoff: int = 0
    dupack_count: int = 0                 # 收到的重复 ACK 计数（用于快速重传）
    fast_retransmitted: bool = False
    rtx_queued: bool = False              # 已排队等待下一次 pump 补传


@dataclass
class Scenario:
    name: str
    description: str
    file_size: int
    mss: int
    recv_buf_bytes: Optional[int]          # None 表示无限接收缓冲（对照实验）
    paths: dict[str, PathParams]
    changes: list[tuple[float, str, PathParams]] = field(default_factory=list)
    # (触发时刻ms, 路径名, 新参数)
    loss_fn: Optional[LossFn] = None
    rto_min_ms: float = 200.0


@dataclass
class GapInfo:
    """一次失序空缺（等待某个段补齐）的记录。"""

    missing_seq: int
    detected_ms: float          # 首个更大序号到达接收端、空缺形成的时刻
    filled_ms: Optional[float] = None
    wait_ms: Optional[float] = None


@dataclass
class SegmentRecord:
    """段级轨迹摘要，供报告与时间线使用。"""

    seq: int
    size: int
    first_send_ms: Optional[float]
    last_send_ms: Optional[float]
    delivered_ms: Optional[float]
    ack_ms: Optional[float]
    released_ms: Optional[float]
    last_path: Optional[str]
    times_sent: int


@dataclass
class SimResult:
    scenario: str
    description: str
    finish_ms: float
    delivered: bytes
    expected: bytes
    content_ok: bool
    metrics: dict
    gaps: list[GapInfo]
    segment_records: list[SegmentRecord] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    release_log: list[dict] = field(default_factory=list)
