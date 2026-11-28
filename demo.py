#!/usr/bin/env python3
"""课堂接入演示：不依赖真实触读板，用合成观测驱动完整流程。

演示内容（对应课堂要求）：
1. 设备声明装订方向、行列、启动号与不可靠列；
2. 只有 apply/blank 物理回报才算证实，received 只是传输凭据；
3. 部分刷新时明确“待确认触区”和“可继续阅读部分”，未证实内容不能确认；
4. 教师宣布翻页不会静默移动学生位置；
5. 清除证实后设备才能重用，旧 boot 晚到消息被隔离；
6. 借板后从最后确认的文本锚点续读，未确认内容不转移。

运行：python3 demo.py
"""
from __future__ import annotations

from pathlib import Path

from tactile.events import Observation
from tactile.runner import build_engine, render_report
from tactile.model import QuarantineReason

ROOT = Path(__file__).resolve().parent


def ev(seq: int, device: str, kind: str, **fields) -> Observation:
    return Observation(seq=seq, at=seq, device=device, kind=kind, raw={"seq": seq, **fields})


def main() -> None:
    engine = build_engine(ROOT / "policy.json")
    old = engine.specs["old"]
    loan = engine.specs["loan"]

    print(f"old 板：{old.rows}x{old.cols} 回报={old.ack.value} "
          f"装订={old.orientation.value} 不可靠格={sorted(old.bad)}")
    print(f"loan 板：{loan.rows}x{loan.cols} 回报={loan.ack.value} "
          f"装订={loan.orientation.value}")

    stream = [
        ev(1, "teacher", "page", session="K1", page="P1", anchor="start"),
        ev(2, "old", "ready", boot=7, session="K1"),
        # rev11：显示请求先到，但它不是证据
        ev(3, "old", "received", boot=7, rev=11, page="P1", anchor="start", part=1),
        # 早一代按行回报；先只刷第一行 -> 部分可读、其余待确认
        ev(4, "old", "apply", boot=7, rev=11, row=1, from_col=1, to_col=5,
           masks=[1, 1, 3, 2, 9]),
        # 学生此时想确认第二行（还没刷新）-> 必须被拒
        ev(5, "old", "touch", boot=7, rev=11, session="K1", cell=[2, 2], key="confirm"),
        # 第二行回报到达，整页证实
        ev(6, "old", "apply", boot=7, rev=11, row=2, from_col=1, to_col=8,
           masks=[2, 3, 5, 2, 7, 6, 3, 1]),
        # 学生确认前两格
        ev(7, "old", "touch", boot=7, rev=11, session="K1", cell=[1, 2], key="confirm"),
        # 教师同时宣布翻到 P2/next，但学生光标不动
        ev(8, "teacher", "page", session="K1", page="P2", anchor="next"),
        # P2 显示请求到达却没有任何 apply
        ev(9, "old", "received", boot=7, rev=12, page="P2", anchor="next", part=1),
        # 旧 boot 的晚到 blank -> 隔离
        ev(10, "old", "blank", boot=6, rev=13, block=[1, 1, 2, 8]),
        # 当前 boot 证实全板清除
        ev(11, "old", "blank", boot=7, rev=14, block=[1, 1, 2, 8]),
        # 清除后才能把板分配给下一位使用者
        ev(12, "old", "assign", session="K2"),
        ev(13, "old", "ready", boot=7, session="K2"),
        # 学生 K1 借到 loan 板（reverse、分块回报）
        ev(14, "loan", "ready", boot=1, session="K1"),
    ]
    for event in stream:
        engine.ingest(event)

    view = engine.board_view("old")
    print("\n部分刷新时（seq4 后、seq6 前若查询）的状态分类已在引擎内保留；")
    print("当前 old 板待确认触区:", list(view.pending_zones) or "无")

    print("\n被隔离/拒收的观测：")
    for rec in engine.rejected:
        print(f"  seq{rec.seq} {rec.device_id}/{rec.kind} -> {rec.reason.value}: {rec.detail}")
    assert any(r.seq == 5 and r.reason is QuarantineReason.TOUCH_PENDING for r in engine.rejected)
    assert any(r.seq == 10 and r.reason is QuarantineReason.STALE_BOOT for r in engine.rejected)

    plan = engine.resume_plan("K1", "loan")
    print("\n借板续读从", plan["resume_at"], "开始（已确认的 start[0..1] 不重复下发）")
    assert plan["resume_at"]["index"] == 2

    trace = engine.anchor_trace("P1", "start")
    confirmed = [r for r in trace if r["confirmed"]]
    print("可追溯确认：")
    for row in confirmed:
        print(f"  {row['anchor']}[{row['index']}] 设备={row['by_device']} "
              f"boot={row['boot']} rev={row['rev']} 物理格={row['physical']}")
    assert len(confirmed) == 2

    print("\n" + render_report(engine))
    print("\n演示不变量全部成立。")


if __name__ == "__main__":
    main()
