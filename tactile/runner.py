"""接入编排：装载资料、驱动引擎、汇总课堂状态报告。"""
from __future__ import annotations

from pathlib import Path

from .client import ReplayClient
from .engine import CellState, SessionEngine
from .events import load_observations
from .material import load_policy, policy_from_dict
from .model import DeviceSpec


def build_engine(policy_path: str | Path) -> SessionEngine:
    specs, pages = load_policy(policy_path)
    return SessionEngine(specs, pages)


def build_engine_from_policy(raw_policy: dict) -> SessionEngine:
    specs, pages = policy_from_dict(raw_policy)
    return SessionEngine(specs, pages)


def replay_local(engine: SessionEngine, observations_path: str | Path) -> SessionEngine:
    for event in load_observations(observations_path):
        engine.ingest(event)
    return engine


def replay_remote(engine: SessionEngine, base_url: str) -> SessionEngine:
    client = ReplayClient(base_url)
    for event in client.stream():
        engine.ingest(event)
    return engine


def _state_glyph(state: CellState) -> str:
    return {
        CellState.EVIDENCED_GLYPH: "█",
        CellState.EVIDENCED_BLANK: "·",
        CellState.PENDING: "?",
        CellState.SUPERSEDED: "↯",
        CellState.FACTORY_BLANK: "○",
        CellState.BAD: "✕",
    }[state]


def render_board(engine: SessionEngine, device_id: str) -> list[str]:
    view = engine.board_view(device_id)
    spec: DeviceSpec = engine.specs[device_id]
    lines = [
        f"板 {device_id}：{spec.rows}x{spec.cols} 回报={spec.ack.value} "
        f"装订={spec.orientation.value} boot={view.boot} ready={view.ready} "
        f"会话={view.bound_session} 最新rev={view.latest_rev} "
        f"完整={view.complete}",
    ]
    for r in range(1, spec.rows + 1):
        row = [c for c in view.cells if c.physical[0] == r]
        lines.append("  " + " ".join(_state_glyph(c.state) for c in row))
    lines.append("  待确认触区: " + (", ".join(map(str, view.pending_zones)) or "无"))
    readable = ", ".join(
        f"{c.anchor}[{c.logical_index}]={c.actual_mask}@{c.physical}"
        for c in view.readable_prefix
    ) or "无"
    lines.append("  可继续阅读: " + readable)
    if view.mismatches:
        lines.append("  点码不符（仅采信物理回报，不补字符）: " + ", ".join(map(str, view.mismatches)))
    return lines


def render_report(engine: SessionEngine) -> str:
    out: list[str] = ["=" * 64, "课堂触读接入状态", "=" * 64]
    out.append("【设备清单】")
    for dev_id, spec in engine.specs.items():
        out.append(
            f"- {dev_id}: {spec.rows}x{spec.cols} 容量={spec.capacity} "
            f"坏格={sorted(spec.bad) or '无'} 出厂空格={sorted(spec.factory_blank) or '无'} "
            f"回报={spec.ack.value} 装订={spec.orientation.value}"
        )
    out.append("\n【板载实际显示】")
    for dev_id in engine.specs:
        out.extend(render_board(engine, dev_id))
    out.append("\n【学生会话】")
    for session_id in sorted(engine.sessions):
        sv = engine.session_view(session_id)
        out.append(f"- {sv['session']} 教师目标={sv['target']} "
                   f"确认光标={sv['cursor']} 已确认格数={sv['confirmed_cells']}")
        for item in sv["confirmed_anchors"]:
            out.append(f"    · {item['page']}/{item['anchor']} 已确认到序号 {item['through_index']}")
    out.append("\n【隔离与拒收（全部留痕，不静默）】")
    if not engine.rejected:
        out.append("- 无")
    for rec in engine.rejected:
        out.append(f"- seq{rec.seq} {rec.device_id}/{rec.kind} -> {rec.reason.value}: {rec.detail}")
    out.append("\n【刷新冲突：新显示覆盖未确认触区】")
    if not engine.conflicts:
        out.append("- 无")
    for conflict in engine.conflicts:
        out.append(
            f"- seq{conflict.seq} {conflict.device_id} 会话={conflict.session} "
            f"rev{conflict.old_rev}->{conflict.new_rev} 触区={list(conflict.zones)}"
        )
    out.append("\n【审计：确认来自哪台设备的哪版显示】")
    for entry in engine.audit:
        if entry.kind in ("touch-confirm",):
            out.append(
                f"- seq{entry.seq} {entry.session} {entry.page}/{entry.anchor}[{entry.logical_index}] "
                f"由 {entry.device_id} boot={entry.boot} rev={entry.rev} "
                f"物理格={entry.physical} 实际掩码={entry.mask} 确认"
            )
    return "\n".join(out)
