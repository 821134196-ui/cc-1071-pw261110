"""事件驱动的多路径传输模拟核心。

事件类型（堆中元组：(时刻, 序号, 类型, 载荷)）：
- ("send", None)                尝试推进发送（新数据/重传），同时刻合并为一次检查
- ("arrive", packet_dict)       一个数据包到达接收端
- ("ack", ack_dict)             一个 ACK 到达发送端（携带 rwnd、SACK、dup 标记）
- ("pto", (seq, generation))    尾部丢失探测计时器到期
- ("rto", (seq, generation))    重传计时器到期（generation 用于作废旧事件）
- ("change", (path, params))    路径参数定时改变
"""

from __future__ import annotations

import heapq
from typing import Any

from .model import GapInfo, PathState, Scenario, Segment, SegmentRecord, SimResult
from .units import prop_delay_ms, ser_ms

SEND_TICK = 0.01  # ms，发送检查的时间粒度


class Simulator:
    def __init__(self, scenario: Scenario):
        self.scn = scenario
        self.now = 0.0
        self.ev_seq = 0
        self.heap: list[tuple[float, int, str, Any]] = []

        # ---- 发送端 ----
        self.segments: list[Segment] = []
        n_full, rem = divmod(scenario.file_size, scenario.mss)
        sizes = [scenario.mss] * n_full + ([rem] if rem else [])
        for seq, size in enumerate(sizes):
            # 确定性内容：每个字节都能在接收端逐字节核对
            data = bytes(((seq * 7 + b) * 31 + 17) & 0xFF for b in range(size))
            self.segments.append(Segment(seq=seq, data=data, size=size))
        self.next_new_seq = 0            # 下一个尚未首次发送的段
        self.snd_una = 0                 # 最早未确认段
        # 接收端重组缓冲上限（建连时通过窗口通告获知）；None 表示无限
        self.rcv_cap = (scenario.recv_buf_bytes
                        if scenario.recv_buf_bytes is not None else 1 << 30)

        # ---- 接收端 ----
        self.rcv_next = 0                # 下一个期望按序交付的段
        self.ooo: dict[int, bytes] = {}  # 失序段缓冲
        self.ooo_bytes = 0
        self.delivered = bytearray()

        # ---- 路径 ----
        self.paths: dict[str, PathState] = {
            name: PathState(name=name, params=p) for name, p in scenario.paths.items()
        }

        # ---- 统计 ----
        self.events: list[dict] = []
        self.release_log: list[dict] = []
        self.gaps: dict[int, GapInfo] = {}
        self.max_ooo_bytes = 0
        self.max_send_buf_bytes = 0
        self.rto_fires = 0
        self.fast_rtx = 0
        self.pto_probes = 0
        self.pump_scheduled = False

    # ------------------------------------------------------------------ #
    # 事件堆工具
    # ------------------------------------------------------------------ #
    def push(self, t: float, kind: str, payload: Any) -> None:
        heapq.heappush(self.heap, (t, self.ev_seq, kind, payload))
        self.ev_seq += 1

    def schedule_pump(self) -> None:
        """合并高频发送检查：同一时刻最多挂一个 send 事件。"""
        if not self.pump_scheduled:
            self.pump_scheduled = True
            self.push(self.now + SEND_TICK, "send", None)

    def log(self, kind: str, **kv: Any) -> None:
        rec = {"t": round(self.now, 3), "event": kind}
        rec.update(kv)
        self.events.append(rec)

    # ------------------------------------------------------------------ #
    # 接收端
    # ------------------------------------------------------------------ #
    @property
    def rwnd(self) -> int:
        """接收窗口：重组缓冲剩余字节；None 缓冲视为无限。"""
        buf = self.scn.recv_buf_bytes
        if buf is None:
            return 1 << 30
        return max(0, buf - self.ooo_bytes)

    def recv_segment(self, seq: int, data: bytes, via: str) -> None:
        if seq < self.rcv_next or seq in self.ooo:
            # 重复段：不占缓冲，仅回 ACK（生成 ACK 时天然携带当前 rcv_next）
            self.log("dup_recv", seq=seq, path=via)
            self.send_ack(via, dup=True)
            return

        if seq > self.rcv_next and len(data) > self.rwnd:
            # 只有失序段才受缓冲上限约束：放不下就丢弃并回 ACK，
            # 发送端靠 rwnd 反压/超时再试。
            # 按序段(seq==rcv_next)无条件接收——它不会进入失序队列，
            # 而是立刻级联交付并腾出缓冲，否则会出现"缓冲满→队头被丢→永死锁"。
            self.log("recv_drop_full", seq=seq, path=via, rwnd=self.rwnd)
            self.send_ack(via, dup=True)
            return

        if seq > self.rcv_next:
            # 失序段入缓冲；记录每一个空缺的形成时刻
            self.ooo[seq] = data
            self.ooo_bytes += len(data)
            self.max_ooo_bytes = max(self.max_ooo_bytes, self.ooo_bytes)
            for missing in range(self.rcv_next, seq):
                if missing not in self.ooo and missing not in self.gaps:
                    self.gaps[missing] = GapInfo(missing, self.now)
            self.log("ooo_recv", seq=seq, path=via, ooo_bytes=self.ooo_bytes,
                     rwnd=self.rwnd)
            # 只有"失序到达"触发的 ACK 才是真正的重复 ACK 信号
            self.send_ack(via, dup=True)
        else:
            # seq == rcv_next：按序到达，直接交付，并级联交付后续连续段
            chain = [data]
            self.rcv_next += 1
            nxt = self.rcv_next
            while nxt in self.ooo:
                chain.append(self.ooo.pop(nxt))
                self.rcv_next += 1
                nxt = self.rcv_next
            old_ooo = self.ooo_bytes
            delivered_here = b"".join(chain)
            self.delivered.extend(delivered_here)
            self.ooo_bytes = sum(len(v) for v in self.ooo.values())
            for s in self.segments:
                if s.delivered_ms is None and s.seq < self.rcv_next:
                    s.delivered_ms = self.now
            for missing, gap in list(self.gaps.items()):
                if gap.filled_ms is None and missing < self.rcv_next:
                    gap.filled_ms = self.now
                    gap.wait_ms = self.now - gap.detected_ms
            self.log("deliver", up_to=self.rcv_next - 1,
                     bytes=len(delivered_here), ooo_bytes=self.ooo_bytes,
                     ooo_freed=old_ooo - self.ooo_bytes)
            self.send_ack(via, dup=False)

    def send_ack(self, via: str, dup: bool) -> None:
        """ACK 反向传播时延取其经由路径 RTT 的一半，携带 rwnd、SACK 与 dup 标记。

        dup=True 仅在接收端因失序/重复/缓冲满而回 ACK 时置位；
        按序交付产生的 ACK 不参与发送端的重复 ACK 计数，
        从而把"跨路径 ACK 乱序"与"真丢包"区分开。
        接收端选当前回程最快的路径回 ACK：短快链路变慢后，
        重复 ACK 经长链路返回反而更快，快速重传能及时触发。
        """
        path = min(self.paths.values(), key=lambda p: p.params.rtt_ms)
        sack = sorted(self.ooo.keys())
        ack_t = self.now + prop_delay_ms(path.params.rtt_ms)
        self.push(ack_t, "ack", {
            "ack": self.rcv_next, "rwnd": self.rwnd,
            "sack": sack, "path": path.name, "dup": dup,
        })

    # ------------------------------------------------------------------ #
    # 发送端
    # ------------------------------------------------------------------ #
    def send_buf_bytes(self) -> int:
        return sum(s.size for s in self.segments
                   if not s.acked and s.times_sent > 0)

    def _eligible_paths(self, seg: Segment) -> list[PathState]:
        """重传选路（本方法只用于补传）：
        - 段本身已在某路径 inflight 中占着一个槽位，同路径重传复用该槽位，
          即使窗口已满也允许（_retransmit 会先摘后挂，净占用不变）；
        - 切到其它路径则要求该路径有空闲窗口；
        - 队头段(snd_una)的补传豁免接收窗口——接收端对按序段总是接收，
          其余段必须满足接收缓冲尚有余量。
        这保证队头重传在"双路径窗口全满 + rwnd=0"时也不会永久死锁。
        """
        out = []
        head = seg.seq == self.snd_una
        rwnd_space = self.rcv_cap - self._inflight_unacked_bytes()
        for p in self.paths.values():
            own_slot = seg.seq in p.inflight
            if p.window_left <= 0 and not own_slot:
                continue
            if not head and rwnd_space < seg.size:
                continue
            out.append(p)
        return out

    def _inflight_unacked_bytes(self) -> int:
        """已发送但尚未被累积确认占用的字节（= 接收端潜在缓冲占用上界）。"""
        return sum(s.size for s in self.segments[self.snd_una:]
                   if s.times_sent > 0 and not s.acked)

    def _pick_new_data_path(self) -> PathState | None:
        """新数据调度：优先窗口余量最大的路径，平手选 RTT 小的（短快优先）。"""
        cands = [p for p in self.paths.values() if p.window_left > 0]
        if not cands:
            return None
        return sorted(cands, key=lambda p: (-p.window_left, p.params.rtt_ms))[0]

    def _pick_rtx_path(self, seg: Segment) -> PathState | None:
        """补传调度：在有窗口的路径里选当前 RTT 最小的——
        这正是短快链路变慢后，长链路"恰好"承担补传的机制。"""
        cands = self._eligible_paths(seg)
        if not cands:
            return None
        return sorted(cands, key=lambda p: p.params.rtt_ms)[0]

    def _transmit(self, seg: Segment, path: PathState) -> None:
        p = path.params
        start = max(self.now, path.pacer_free_ms)
        finish = start + ser_ms(seg.size, p.bandwidth_bps)
        path.pacer_free_ms = finish
        arrive_t = finish + prop_delay_ms(p.rtt_ms)

        seg.times_sent += 1
        seg.last_send_ms = self.now
        seg.send_path = path.name
        if seg.first_send_ms is None:
            seg.first_send_ms = self.now
        path.inflight.add(seg.seq)
        path.tx_count += 1

        loss = self.scn.loss_fn
        dropped = bool(loss and loss(path.name, seg.seq, self.now, seg.times_sent))
        self.log("tx", seq=seg.seq, path=path.name, attempt=seg.times_sent,
                 rtx=seg.times_sent > 1, rtt=p.rtt_ms, cwnd=p.cwnd,
                 bw=p.bandwidth_bps, ser_ms=round(finish - start, 3),
                 arrive_ms=round(arrive_t, 3), lost=dropped)
        if dropped:
            self.log("loss", seq=seg.seq, path=path.name, attempt=seg.times_sent)
            # 丢失的包不占接收端，但仍占发送窗口，直到 RTO/快重传
            self._arm_rto(seg)
            return
        self.push(arrive_t, "arrive", {"seq": seg.seq, "path": path.name})
        self._arm_rto(seg)

    def _arm_rto(self, seg: Segment) -> None:
        """重传计时器：尾部丢失探测 PTO 在前，RTO 兜底在后。

        RTT 基准取路径配置 RTT 与该路径平滑 RTT 实测样本的较大值；
        路径变慢会触发 _rearm_path_timers 用新配置 RTT 重估，SRTT 上升也会
        重估，因此基准只会随实测变大，不会用过时的小 RTT 误判慢段。
        - PTO = 2×RTT（×退避）：先触发一次探测重传，吸收"队头阻塞的晚到"，
          对未丢包段不产生误判，也不抬升 RTO 退避指数；
        - RTO = 4×RTT（×退避）：真丢包且探测无果时的最终兜底。
        每次（重新）计时都递增代号，旧的堆事件因代号不符而作废。
        """
        path = self.paths[seg.send_path]
        eff_rtt = max(path.params.rtt_ms, path.srtt_ms)
        backoff = 2 ** seg.rto_backoff
        pto = max(self.scn.rto_min_ms, eff_rtt * 1.5) * backoff
        rto = max(self.scn.rto_min_ms * 2.0, eff_rtt * 4.0) * backoff
        seg.rto_generation += 1
        seg.pto_deadline = self.now + pto
        seg.rto_deadline = self.now + rto
        self.push(seg.pto_deadline, "pto",
                  (seg.seq, seg.rto_generation))
        self.push(seg.rto_deadline, "rto",
                  (seg.seq, seg.rto_generation))

    def _rearm_path_timers(self, path: PathState) -> None:
        """路径 RTT 估计变化后，重估该路径所有在途段的计时器，
        保留各自已有的退避指数。重估只可能放宽（取 max），不会缩短。"""
        for seq in list(path.inflight):
            seg = self.segments[seq]
            if seg.acked or seg.rto_deadline is None:
                continue
            self._arm_rto(seg)

    def pump(self) -> None:
        """发送推进循环：先补传，再发新数据，直到窗口/数据/rwnd 受限。"""
        self.pump_scheduled = False
        progressed = False

        # 1) 重传队列（RTO 到期或快速重传标记 rtx_queued 的段）
        for seg in self.segments[self.snd_una:]:
            if seg.acked or seg.times_sent == 0:
                continue
            timeout_due = (seg.rto_deadline is not None
                           and seg.rto_deadline <= self.now + 1e-9)
            if not timeout_due and not seg.rtx_queued:
                continue
            if seg.rtx_queued and not timeout_due:
                path = self._pick_fast_rtx_path(seg)   # 快重传必须切路径
            else:
                path = self._pick_rtx_path(seg)        # RTO/PTO 可复用本路径槽位
            if path is None:
                break  # 所有路径窗口/rwnd 受限，等 ACK 后再由 schedule_pump 重试
            self._retransmit(seg, path)
            progressed = True

        # 2) 新数据：受接收缓冲余量与路径 cwnd 双重约束
        rwnd_space = self.rcv_cap - self._inflight_unacked_bytes()
        while self.next_new_seq < len(self.segments):
            seg = self.segments[self.next_new_seq]
            if rwnd_space < seg.size:
                break  # 接收窗口关闭，等 ACK 释放失序/在途占用后再推进
            path = self._pick_new_data_path()
            if path is None:
                break
            self._transmit(seg, path)
            rwnd_space -= seg.size
            self.next_new_seq += 1
            progressed = True

        self.max_send_buf_bytes = max(self.max_send_buf_bytes, self.send_buf_bytes())
        if progressed:
            self.schedule_pump()

    def _retransmit(self, seg: Segment, path: PathState,
                    is_probe: bool = False) -> None:
        old_path = self.paths[seg.send_path] if seg.send_path else None
        if old_path is not None:
            old_path.inflight.discard(seg.seq)
        was_timeout = (not is_probe and seg.rto_deadline is not None
                       and seg.rto_deadline <= self.now + 1e-9)
        if is_probe:
            self.pto_probes += 1
            self.log("pto_fire", seq=seg.seq, new_path=path.name,
                     old_path=seg.send_path)
        elif was_timeout:
            seg.rto_backoff += 1
            self.rto_fires += 1
            self.log("rto_fire", seq=seg.seq, backoff=seg.rto_backoff,
                     new_path=path.name, old_path=seg.send_path)
        else:
            self.fast_rtx += 1
            self.log("fast_rtx", seq=seg.seq, new_path=path.name,
                     old_path=seg.send_path)
        seg.rto_deadline = None
        seg.pto_deadline = None
        seg.rtx_queued = False
        seg.dupack_count = 0
        if not is_probe:
            seg.fast_retransmitted = True
        self._transmit(seg, path)

    def _pick_fast_rtx_path(self, seg: Segment) -> PathState | None:
        """快速重传选路：必须切到"另一条"有空闲窗口的路径。

        若队头段仍在其原路径 inflight（很可能只是该路径慢、并非丢失），
        绝不在同路径重复发送，也不占用其槽位；没有合适的第二路径时
        返回 None，交给 PTO/RTO 处理，从机制上杜绝跨路径重排导致的伪重传。
        """
        cands = []
        rwnd_space = self.rcv_cap - self._inflight_unacked_bytes()
        for p in self.paths.values():
            if p.name == seg.send_path:
                continue
            if p.window_left <= 0:
                continue
            if seg.seq != self.snd_una and rwnd_space < seg.size:
                continue
            cands.append(p)
        if not cands:
            return None
        return sorted(cands, key=lambda p: p.params.rtt_ms)[0]

    def handle_ack(self, ack: int, rwnd: int, sack: list[int], via: str,
                   dup: bool) -> None:
        path = self.paths[via]
        # rwnd 仅用于日志/观测；发送端窗口控制统一按在途未确认字节计算
        # 用新被确认段的 RTT 样本更新该路径的平滑 RTT（alpha=1/8）
        old_srtt = path.srtt_ms
        if ack > self.snd_una and self.snd_una < len(self.segments):
            sample_seg = self.segments[self.snd_una]
            if sample_seg.last_send_ms is not None:
                sample = self.now - sample_seg.last_send_ms
                path.srtt_ms = sample if path.srtt_ms == 0.0 else \
                    0.875 * path.srtt_ms + 0.125 * sample
        # SRTT 上升（如路径变慢后的大样本）时按新估计重估在途计时器：
        # 重估只取更大值、不会缩短计时器，因此安全，避免用旧的小 RTT
        # 对"只是变慢"的段误判，也让真丢失的探测时刻随实测 RTT 修正
        if path.srtt_ms > old_srtt and path.inflight:
            self._rearm_path_timers(path)
        if ack <= self.snd_una:
            # 只有接收端因失序/重复/缓冲满而产生的 ACK 才计入重复 ACK；
            # 按序 ACK 因跨路径乱序迟到时忽略，避免伪快速重传
            if dup and self.snd_una < len(self.segments):
                head = self.segments[self.snd_una]
                if not head.acked and head.times_sent > 0:
                    head.dupack_count += 1
                    self.log("dup_ack", ack=ack, path=via,
                             count=head.dupack_count, rwnd=rwnd,
                             sack=len(sack), head_in_sack=head.seq in sack)
                    # 多路径快速重传判据（全部满足才触发）：
                    # 1) 3 个重复 ACK 且 SACK 非空、不含队头；
                    # 2) 队头段已不在原路径 inflight——排除"只是走在慢路径上
                    #    仍在途"的正常重排（这类交给 PTO 探测，不投机重发）；
                    # 3) 能切到另一条 RTT 严格更小的有窗口路径。
                    alt = self._pick_fast_rtx_path(head)
                    still_in_flight = (head.send_path is not None
                                       and head.seq in
                                       self.paths[head.send_path].inflight)
                    faster = (alt is not None and alt.name != head.send_path
                              and alt.params.rtt_ms <
                              self.paths[head.send_path].params.rtt_ms)
                    if (head.dupack_count >= 3
                            and not head.fast_retransmitted
                            and len(sack) > 0
                            and head.seq not in sack
                            and not still_in_flight
                            and faster):
                        head.rtx_queued = True
                        head.fast_retransmitted = True
                        self.schedule_pump()
                    elif head.dupack_count >= 3:
                        self.log("fast_rtx_blocked", seq=head.seq)
            return

        # 累积确认：释放 [snd_una, ack) 的发送缓冲
        released = 0
        for seg in self.segments[self.snd_una:ack]:
            if not seg.acked:
                seg.acked = True
                seg.ack_ms = self.now
                seg.released_ms = self.now
                seg.rto_deadline = None
                seg.pto_deadline = None
                seg.dupack_count = 0
                released += seg.size
                for p in self.paths.values():
                    p.inflight.discard(seg.seq)
                self.release_log.append({
                    "t": round(self.now, 3), "seq": seg.seq,
                    "path": via, "released_bytes": seg.size,
                    "send_buf_left": self.send_buf_bytes(),
                })
        self.log("ack", ack=ack, path=via, rwnd=rwnd, sack=len(sack),
                 released_bytes=released, snd_una_old=self.snd_una)
        self.snd_una = ack
        # 新队头的 dupack 计数从头开始，避免继承旧队头的重复 ACK
        if ack < len(self.segments):
            self.segments[ack].dupack_count = 0
        self.schedule_pump()

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #
    def run(self) -> SimResult:
        # 初始事件：参数变更 + 首次发送
        for t, path_name, params in self.scn.changes:
            self.push(t, "change", (path_name, params))
        self.schedule_pump()

        while self.heap:
            t, _, kind, payload = heapq.heappop(self.heap)
            self.now = t
            if kind == "send":
                if self.snd_una >= len(self.segments):
                    break
                self.pump()
            elif kind == "arrive":
                seg = self.segments[payload["seq"]]
                self.recv_segment(seg.seq, seg.data, payload["path"])
            elif kind == "ack":
                self.handle_ack(payload["ack"], payload["rwnd"],
                                payload["sack"], payload["path"],
                                payload["dup"])
            elif kind == "rto":
                seq, generation = payload
                seg = self.segments[seq]
                if seg.acked or seg.rto_deadline is None:
                    continue
                if generation != seg.rto_generation:
                    continue  # 已被重估/重传取代的旧计时事件
                self.log("rto_ready", seq=seg.seq)
                self.schedule_pump()
            elif kind == "pto":
                seq, generation = payload
                seg = self.segments[seq]
                if seg.acked or generation != seg.rto_generation:
                    continue
                if seg.seq != self.snd_una:
                    continue  # 只对当前队头段做探测
                # 队头仍未确认：发一次探测重传（不计 RTO 退避），并把 RTO 推后一轮
                self.log("pto_probe", seq=seg.seq)
                seg.pto_deadline = None
                rtx_path = self._pick_rtx_path(seg)
                if rtx_path is not None:
                    # 探测不增加退避指数，但重新计时会让正式 RTO 顺延
                    self._retransmit(seg, rtx_path, is_probe=True)
            elif kind == "change":
                path_name, params = payload
                old = self.paths[path_name].params
                self.paths[path_name].params = params
                self.log("path_change", path=path_name,
                         rtt_old=old.rtt_ms, rtt_new=params.rtt_ms,
                         cwnd_old=old.cwnd, cwnd_new=params.cwnd,
                         bw_old=old.bandwidth_bps, bw_new=params.bandwidth_bps)
                # RTT 变化后重估该路径在途段计时器，避免对变慢段伪超时
                if old.rtt_ms != params.rtt_ms:
                    self._rearm_path_timers(self.paths[path_name])
                self.schedule_pump()

            if self.snd_una >= len(self.segments):
                break

        expected = b"".join(s.data for s in self.segments)
        finish = max((s.ack_ms or 0.0) for s in self.segments)
        metrics = self._metrics(finish)
        records = [
            SegmentRecord(
                seq=s.seq, size=s.size,
                first_send_ms=s.first_send_ms, last_send_ms=s.last_send_ms,
                delivered_ms=s.delivered_ms, ack_ms=s.ack_ms,
                released_ms=s.released_ms, last_path=s.send_path,
                times_sent=s.times_sent,
            )
            for s in self.segments
        ]
        return SimResult(
            scenario=self.scn.name, description=self.scn.description,
            finish_ms=finish, delivered=bytes(self.delivered),
            expected=expected, content_ok=bytes(self.delivered) == expected,
            metrics=metrics, gaps=list(self.gaps.values()),
            segment_records=records,
            events=self.events, release_log=self.release_log,
        )

    def _metrics(self, finish: float) -> dict:
        waits = [g.wait_ms for g in self.gaps.values() if g.wait_ms is not None]
        delivered_ts = [s.delivered_ms for s in self.segments if s.delivered_ms]
        first_delivery = min(delivered_ts) if delivered_ts else 0.0
        stall = 0.0
        prev = first_delivery
        for s in self.segments:
            if s.delivered_ms is not None and s.delivered_ms > prev + 1e-9:
                stall += s.delivered_ms - prev
            if s.delivered_ms is not None:
                prev = s.delivered_ms
        path_switches = 0
        last_path = None
        for s in self.segments:
            if s.send_path is not None and s.send_path != last_path:
                if last_path is not None:
                    path_switches += 1
                last_path = s.send_path
        return {
            "total_time_ms": round(finish, 3),
            "segments": len(self.segments),
            "path_tx": {p.name: p.tx_count for p in self.paths.values()},
            "path_switches": path_switches,
            "gap_count": len(self.gaps),
            "reorder_wait_total_ms": round(sum(waits), 3),
            "reorder_wait_max_ms": round(max(waits), 3) if waits else 0.0,
            "reorder_wait_avg_ms": round(sum(waits) / len(waits), 3) if waits else 0.0,
            "app_stall_total_ms": round(stall, 3),
            "max_ooo_bytes": self.max_ooo_bytes,
            "max_send_buf_bytes": self.max_send_buf_bytes,
            "recv_buf_bytes": self.scn.recv_buf_bytes,
            "rto_fires": self.rto_fires,
            "pto_probes": self.pto_probes,
            "fast_retransmits": self.fast_rtx,
        }


def run_simulation(scenario: Scenario) -> SimResult:
    return Simulator(scenario).run()
