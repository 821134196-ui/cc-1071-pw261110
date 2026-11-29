"""模拟器正确性断言测试（纯标准库，无第三方依赖）。

运行：
    python3 -I tests/test_simulator.py
全部通过时退出码为 0，任一断言失败则非零并打印失败项。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mptp_sim.scenarios import build_scenarios
from mptp_sim.simulator import run_simulation


def check(name: str, cond: bool, detail: str = "") -> None:
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        check.failures += 1


check.failures = 0


def main() -> int:
    results = {s.name: run_simulation(s) for s in build_scenarios()}

    # ---- 1. 所有场景接收内容与发送文件逐字节一致 ---- #
    for name, r in results.items():
        check(f"{name}: 接收内容逐字节一致",
              r.content_ok and len(r.delivered) == len(r.expected),
              f"{len(r.delivered)}/{len(r.expected)} 字节")

    # ---- 2. 失序缓冲占用永不超过接收缓冲上限 ---- #
    for name, r in results.items():
        cap = r.metrics["recv_buf_bytes"]
        if cap is not None:
            check(f"{name}: 失序峰值 {r.metrics['max_ooo_bytes']}B <= 缓冲 {cap}B",
                  r.metrics["max_ooo_bytes"] <= cap)

    # ---- 3. 发送缓冲只在累积 ACK 后释放，且全部段恰好释放一次、时刻单调 ---- #
    for name, r in results.items():
        n = r.metrics["segments"]
        seqs = [rl["seq"] for rl in r.release_log]
        check(f"{name}: 全部 {n} 段恰好释放一次",
              sorted(seqs) == list(range(n)))
        mono = all(r.release_log[i]["t"] <= r.release_log[i + 1]["t"]
                   for i in range(len(r.release_log) - 1))
        check(f"{name}: 释放时刻随累积 ACK 单调", mono)
        check(f"{name}: 末次释放时刻 == 总传输完成时刻",
              abs(r.release_log[-1]["t"] - r.finish_ms) < 0.01,
              f"{r.release_log[-1]['t']} vs {r.finish_ms:.3f}")

    # ---- 4. 无丢失场景不得有任何重传/探测/超时 ---- #
    for name in ("S2_no_loss", "S5_static_baseline"):
        m = results[name].metrics
        check(f"{name}: 无丢失则零重传 (PTO={m['pto_probes']}, RTO={m['rto_fires']}, "
              f"快重传={m['fast_retransmits']})",
              m["pto_probes"] == 0 and m["rto_fires"] == 0
              and m["fast_retransmits"] == 0)

    # ---- 5. 主场景确实发生丢失，并由补传恢复，且不触发 RTO 退避 ---- #
    s1 = results["S1_main"]
    lost = [e for e in s1.events if e["event"] == "loss"]
    check("S1: 恰好一次丢失事件", len(lost) == 1, f"{[e['seq'] for e in lost]}")
    check("S1: 丢失被 PTO 探测恢复且无 RTO 退避",
          s1.metrics["pto_probes"] == 1 and s1.metrics["rto_fires"] == 0)
    probe = next((e for e in s1.events if e["event"] == "pto_fire"), None)
    check("S1: 补传切换到了不同路径",
          probe is not None and probe["old_path"] != probe["new_path"],
          f"{probe['old_path']} -> {probe['new_path']}" if probe else "无探测")

    # ---- 6. 链路变慢的三个参数确实独立变化并被记录 ---- #
    changes = [e for e in s1.events if e["event"] == "path_change"]
    check("S1: 记录一次链路变化，RTT/窗口/带宽三者同时独立改变",
          len(changes) == 1 and changes[0]["rtt_old"] != changes[0]["rtt_new"]
          and changes[0]["cwnd_old"] != changes[0]["cwnd_new"]
          and changes[0]["bw_old"] != changes[0]["bw_new"])

    # ---- 7. 每个失序空缺最终都被补齐，等待时间为正 ---- #
    for name, r in results.items():
        all_filled = all(g.filled_ms is not None and g.wait_ms is not None
                         and g.wait_ms >= 0 for g in r.gaps)
        check(f"{name}: 所有失序空缺都被补齐", all_filled,
              f"{len(r.gaps)} 个空缺")

    # ---- 8. 有限缓冲相对无限缓冲：失序峰值更小，体现反压 ---- #
    s3 = results["S3_tight_buffer"]
    s4 = results["S4_infinite_buffer"]
    check("S3(6KB) 失序峰值 < S4(无限) 失序峰值",
          s3.metrics["max_ooo_bytes"] < s4.metrics["max_ooo_bytes"],
          f"{s3.metrics['max_ooo_bytes']} vs {s4.metrics['max_ooo_bytes']}")

    # ---- 9. 确定性：相同场景重复运行结果完全一致 ---- #
    rerun = run_simulation(build_scenarios()[0])
    check("确定性: 重复运行总时间一致",
          abs(rerun.finish_ms - s1.finish_ms) < 1e-9)
    check("确定性: 重复运行接收内容一致",
          rerun.delivered == s1.delivered)

    print("-" * 60)
    if check.failures == 0:
        print("全部断言通过 ✓")
        return 0
    print(f"有 {check.failures} 项断言失败 ✗")
    return 1


if __name__ == "__main__":
    sys.exit(main())
