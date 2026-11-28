"""接入引擎：把课堂页面、触读板与教师端接在一起。

设计原则（对应课堂要求）：
1. 只有 apply / blank 这类物理回报是证据；received 与 /intents 凭据只登记不采信。
2. 每个证据都带 boot 与 rev：晚到的旧 boot 消息一律隔离；未登记的 rev 不承认。
3. 坏格与出厂空格不占内容槽位，缺失不会被字符空间顶替，也不会被报告成“已读到”。
4. 确认只进学生会话账本，账本记录 (设备, boot, rev, 物理格, seq)，可逐格回溯。
5. 换板只带“已确认的文本锚点”，未确认内容绝不随板转移；重用设备必须先证明旧触点已清。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .events import Observation, expand_blank, expand_zone, validate_event
from .material import cell_kind, layout_for, paginate, usable_slots
from .model import (
    AuditEntry,
    CellKind,
    CellState,
    DeviceSpec,
    DisplayVersion,
    Evidence,
    FootprintCell,
    QuarantineReason,
    RefreshConflict,
    RejectedRecord,
)


@dataclass
class _Board:
    spec: DeviceSpec
    boot: int | None = None
    bound_session: str | None = None
    ready: bool = False
    versions: dict[tuple[int, int], DisplayVersion] = field(default_factory=dict)
    latest_rev: int | None = None
    # 每个物理格最近一次物理事件（apply 或 blank）的 seq，用于判定被覆盖
    physical_latest: dict[tuple[int, int], int] = field(default_factory=dict)
    last_content_seq: dict[tuple[int, int], int] = field(default_factory=dict)
    last_clear_seq: dict[tuple[int, int], int] = field(default_factory=dict)
    # 板级已证实空白（独立 blank，不依赖某个显示版本）：physical -> Evidence
    proven_blanks: dict[tuple[int, int], Evidence] = field(default_factory=dict)


@dataclass
class _Session:
    session_id: str
    target_page: str | None = None
    target_anchor: str | None = None
    # 已确认账本：(page, anchor, index) -> AuditEntry
    ledger: dict[tuple[str, str, int], AuditEntry] = field(default_factory=dict)
    # 当前阅读光标（最后确认位置）
    cursor_anchor: str | None = None
    cursor_index: int = -1


@dataclass(frozen=True)
class CellView:
    physical: tuple[int, int]
    logical: tuple[int, int]
    state: CellState
    page: str | None
    anchor: str | None
    logical_index: int | None
    actual_mask: int | None
    intended_mask: int | None
    mismatch: bool


@dataclass(frozen=True)
class BoardView:
    device_id: str
    boot: int | None
    ready: bool
    bound_session: str | None
    latest_rev: int | None
    cells: tuple[CellView, ...]
    pending_zones: tuple[tuple[int, int], ...]
    readable_prefix: tuple[CellView, ...]
    complete: bool
    mismatches: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class TouchResult:
    accepted: bool
    reason: QuarantineReason | None
    detail: str
    readable: tuple[CellView, ...]
    pending_zones: tuple[tuple[int, int], ...]
    audit: AuditEntry | None


class SessionEngine:
    """按 seq 顺序摄入合成观测，维护全部板、会话与审计状态。"""

    def __init__(self, specs: dict[str, DeviceSpec], pages: dict):
        self.specs = specs
        self.pages = pages
        self.boards: dict[str, _Board] = {d: _Board(spec=s) for d, s in specs.items()}
        self.sessions: dict[str, _Session] = {}
        self.audit: list[AuditEntry] = []
        self.rejected: list[RejectedRecord] = []
        self.conflicts: list[RefreshConflict] = []
        # 文档顺序的锚点清单（翻页/下一段用）
        self.anchor_order: list[tuple[str, str]] = [
            (pid, anchor)
            for pid, page in pages.items()
            for anchor in page["anchors"]
        ]
        self._page_by_anchor: dict[str, str] = {
            anchor: pid for pid, anchor in self.anchor_order
        }

    # ------------------------------------------------------------------ #
    # 观测摄入
    # ------------------------------------------------------------------ #
    def ingest(self, event: Observation) -> None:
        if event.device == "teacher":
            self._ingest_teacher(event)
            return
        board = self.boards.get(event.device)
        if board is None:
            self._reject(event, QuarantineReason.MALFORMED, "未知设备")
            return
        failure = validate_event(event, self.specs)
        if failure is not None:
            self.rejected.append(
                RejectedRecord(event.seq, event.at, event.device, event.kind,
                               failure.reason, failure.detail)
            )
            return
        handler = {
            "ready": self._ingest_ready,
            "assign": self._ingest_assign,
            "received": self._ingest_received,
            "apply": self._ingest_apply,
            "blank": self._ingest_blank,
            "touch": self._ingest_touch,
        }.get(event.kind)
        if handler is None:
            self._reject(event, QuarantineReason.MALFORMED, "未知观测类型")
            return
        handler(board, event)

    def _ingest_teacher(self, event: Observation) -> None:
        r = event.raw
        session = self._session(r["session"])
        session.target_page = r["page"]
        session.target_anchor = r["anchor"]
        self.audit.append(AuditEntry(
            seq=event.seq, at=event.at, kind="teacher", device_id="teacher",
            boot=None, rev=None, session=session.session_id, physical=None,
            page=r["page"], anchor=r["anchor"], logical_index=None, mask=None,
            detail="教师宣布翻页（不改动学生确认位置）",
        ))

    def _ingest_assign(self, board: _Board, event: Observation) -> None:
        session = self._session(event.raw["session"])
        self.audit.append(AuditEntry(
            seq=event.seq, at=event.at, kind="held", device_id=board.spec.device_id,
            boot=board.boot, rev=None, session=session.session_id, physical=None,
            page=None, anchor=None, logical_index=None, mask=None,
            detail="分配意图，待 ready 且旧触点可证已清后才绑定",
        ))

    def _ingest_ready(self, board: _Board, event: Observation) -> None:
        r = event.raw
        session = self._session(r["session"])
        # 同一 boot 重复 ready：幂等
        if board.ready and board.boot == r["boot"] and board.bound_session == session.session_id:
            return
        # 重用前必须证明所有内容格的最近一次物理事件都是清除（晚于内容写入）
        uncleared = []
        for _, physical, _ in usable_slots(board.spec):
            content = board.last_content_seq.get(physical, -1)
            clear = board.last_clear_seq.get(physical, -1)
            if content >= 0 and clear <= content:
                uncleared.append(physical)
        if uncleared:
            self._reject(
                event, QuarantineReason.DEVICE_NOT_CLEARED,
                f"未证实已清的触区 {uncleared}",
            )
            return
        if board.boot != r["boot"]:
            # 新启动号：上一 boot 的显示版本全部失效，必须重新收到显示请求
            board.versions.clear()
            board.latest_rev = None
            board.physical_latest.clear()
            board.proven_blanks.clear()
        board.boot = r["boot"]
        board.bound_session = session.session_id
        board.ready = True
        self.audit.append(AuditEntry(
            seq=event.seq, at=event.at, kind="ready", device_id=board.spec.device_id,
            boot=board.boot, rev=None, session=session.session_id, physical=None,
            page=None, anchor=None, logical_index=None, mask=None,
            detail="设备就绪并绑定会话",
        ))

    def _ingest_received(self, board: _Board, event: Observation) -> None:
        r = event.raw
        if board.boot is None or r["boot"] != board.boot:
            self._reject(event, QuarantineReason.STALE_BOOT,
                         f"回报 boot={r['boot']} 当前 boot={board.boot}")
            return
        if not board.ready:
            self._reject(event, QuarantineReason.MALFORMED, "设备尚未 ready")
            return
        if board.latest_rev is not None and r["rev"] <= board.latest_rev:
            self._reject(event, QuarantineReason.STALE_REVISION,
                         f"rev={r['rev']} 不新于 {board.latest_rev}")
            return
        layout = layout_for(board.spec, self.pages, r["page"], r["anchor"], r["part"])
        if layout is None:
            self._reject(event, QuarantineReason.BAD_PART,
                         f"锚点 {r['anchor']} 不存在 part {r['part']}")
            return
        if (r["boot"], r["rev"]) in board.versions:
            return
        version = DisplayVersion(
            device_id=board.spec.device_id, boot=r["boot"], rev=r["rev"],
            session=board.bound_session or "", layout=layout,
            received_seq=event.seq, received_at=event.at,
        )
        board.versions[version.key] = version
        board.latest_rev = r["rev"]
        self.audit.append(AuditEntry(
            seq=event.seq, at=event.at, kind="held", device_id=board.spec.device_id,
            boot=board.boot, rev=r["rev"], session=version.session, physical=None,
            page=r["page"], anchor=r["anchor"], logical_index=None, mask=None,
            detail="显示请求仅为传输凭据，等待物理 apply 证实",
        ))

    def _ingest_apply(self, board: _Board, event: Observation) -> None:
        r = event.raw
        if board.boot is None or r["boot"] != board.boot:
            self._reject(event, QuarantineReason.STALE_BOOT,
                         f"回报 boot={r['boot']} 当前 boot={board.boot}")
            return
        version = board.versions.get((r["boot"], r["rev"]))
        if version is None:
            self._reject(event, QuarantineReason.UNKNOWN_REVISION,
                         f"boot={r['boot']} rev={r['rev']} 没有对应的显示请求")
            return
        if board.latest_rev is not None and r["rev"] < board.latest_rev:
            self._reject(event, QuarantineReason.STALE_REVISION, "旧修订版的迟到回报")
            return
        zone_by_physical = {fc.physical: fc for fc in version.layout.cells}
        declared_unusable = board.spec.bad | board.spec.factory_blank
        unconfirmed_zones: list[tuple[int, int]] = []
        for physical, mask in expand_zone(event, board.spec.ack, declared_unusable):
            if not (1 <= physical[0] <= board.spec.rows and 1 <= physical[1] <= board.spec.cols):
                self._reject(event, QuarantineReason.CELL_OUTSIDE_FOOTPRINT,
                             f"物理格 {physical} 越界")
                continue
            kind = cell_kind(board.spec, physical)
            if kind is not CellKind.USABLE or physical not in zone_by_physical:
                # 坏格/出厂空格/非本版触区：设备声明区域不承载内容，拒收而非补位
                self._reject(event, QuarantineReason.CELL_OUTSIDE_FOOTPRINT,
                             f"物理格 {physical}（{kind.value}）不属于本版触区")
                continue
            fc = zone_by_physical[physical]
            mismatch = mask != fc.cell.intended_mask
            ev = version.evidence.get(physical)
            evidence_seq = event.seq
            version.evidence[physical] = Evidence(
                seq=event.seq, at=event.at, device_id=board.spec.device_id,
                boot=board.boot, rev=r["rev"], physical=physical, mask=mask,
                is_clear=False, mismatch=mismatch,
            )
            board.proven_blanks.pop(physical, None)
            board.physical_latest[physical] = evidence_seq
            board.last_content_seq[physical] = event.seq
            # 该物理格若此前承载的是学生尚未确认的旧版内容，记录刷新冲突
            self._note_supersession(board, event, physical, unconfirmed_zones)
            self.audit.append(AuditEntry(
                seq=event.seq, at=event.at, kind="evidence",
                device_id=board.spec.device_id, boot=board.boot, rev=r["rev"],
                session=version.session, physical=physical,
                page=fc.cell.page, anchor=fc.cell.anchor,
                logical_index=fc.cell.index, mask=mask,
                detail=("点码与教材不符，仅采信物理回报" if mismatch else "物理刷新证实"),
            ))
        if unconfirmed_zones:
            self.conflicts.append(RefreshConflict(
                seq=event.seq, device_id=board.spec.device_id,
                session=version.session, old_rev=self._prior_rev(board, r["rev"]),
                new_rev=r["rev"], zones=tuple(unconfirmed_zones),
                anchor=version.anchor,
            ))

    def _ingest_blank(self, board: _Board, event: Observation) -> None:
        r = event.raw
        if board.boot is None or r["boot"] != board.boot:
            self._reject(event, QuarantineReason.STALE_BOOT,
                         f"回报 boot={r['boot']} 当前 boot={board.boot}")
            return
        unconfirmed_zones: list[tuple[int, int]] = []
        for physical in expand_blank(event):
            if not (1 <= physical[0] <= board.spec.rows and 1 <= physical[1] <= board.spec.cols):
                self._reject(event, QuarantineReason.CELL_OUTSIDE_FOOTPRINT,
                             f"物理格 {physical} 越界")
                continue
            board.last_clear_seq[physical] = event.seq
            board.physical_latest[physical] = event.seq
            board.proven_blanks[physical] = Evidence(
                seq=event.seq, at=event.at, device_id=board.spec.device_id,
                boot=board.boot, rev=r.get("rev"), physical=physical,
                mask=0, is_clear=True,
            )
            self._note_supersession(board, event, physical, unconfirmed_zones)
            self.audit.append(AuditEntry(
                seq=event.seq, at=event.at, kind="clear",
                device_id=board.spec.device_id, boot=board.boot, rev=r.get("rev"),
                session=board.bound_session, physical=physical,
                page=None, anchor=None, logical_index=None, mask=0,
                detail="独立清除证实（实际空白，区别于尚未刷新）",
            ))
        if unconfirmed_zones:
            self.conflicts.append(RefreshConflict(
                seq=event.seq, device_id=board.spec.device_id,
                session=board.bound_session or "", old_rev=-1, new_rev=r.get("rev", -1),
                zones=tuple(unconfirmed_zones), anchor="",
            ))

    def _ingest_touch(self, board: _Board, event: Observation) -> None:
        r = event.raw
        if board.boot is None or r["boot"] != board.boot:
            self._reject(event, QuarantineReason.STALE_BOOT, "触键来自旧 boot")
            return
        version = board.versions.get((r["boot"], r["rev"]))
        if version is None:
            self._reject(event, QuarantineReason.UNKNOWN_REVISION, "触键指向未登记修订版")
            return
        if board.latest_rev is not None and r["rev"] < board.latest_rev:
            self._reject(event, QuarantineReason.STALE_REVISION, "触键晚到，修订版已被取代")
            return
        physical = tuple(r["cell"])
        if physical in board.spec.bad:
            self._reject(event, QuarantineReason.TOUCH_BAD, f"触键落在不可靠格 {physical}")
            return
        fc = next((c for c in version.layout.cells if c.physical == physical), None)
        if fc is None:
            self._reject(event, QuarantineReason.CELL_OUTSIDE_FOOTPRINT,
                         f"物理格 {physical} 不属于 rev {r['rev']} 触区")
            return
        if version.session != r["session"]:
            self._reject(event, QuarantineReason.TOUCH_SUPERSEDED, "触键会话与板载内容不符")
            return
        session = self._session(r["session"])
        view = self.board_view(board.spec.device_id)
        state_map = {c.physical: c for c in view.cells}
        cell_state = state_map[physical]
        if cell_state.state is CellState.SUPERSEDED:
            self._reject(event, QuarantineReason.TOUCH_SUPERSEDED,
                         f"格 {physical} 的内容已被后续刷新/清除覆盖")
            return
        if cell_state.state is CellState.PENDING:
            self._reject(event, QuarantineReason.TOUCH_PENDING,
                         f"格 {physical} 已下发但无物理刷新证据")
            return
        anchor_cells = self._anchor_footprint(board, version, fc.cell.anchor)
        logical_size = len(self._logical_anchor(version.page, fc.cell.anchor))
        present = {c.cell.index for c in anchor_cells if c is not None}
        not_issued = [i for i in range(logical_size) if i not in present]
        home = self._home_versions(board)
        if r["key"] == "next":
            pending, lost = self._anchor_gaps(anchor_cells, session, home, state_map)
            pending = sorted(set(pending) | set(not_issued))
            if lost:
                self._reject(event, QuarantineReason.TOUCH_SUPERSEDED,
                             f"前段已被覆盖且未确认：{lost[:4]}")
                return
            if pending:
                self._reject(event, QuarantineReason.TOUCH_ANCHOR_INCOMPLETE,
                             f"锚点 {fc.cell.anchor} 尚有未证实格 {pending[:4]}")
                return
            # 整段已证实：逐格落账，每格都可回溯到实际承载它的版本
            for c in anchor_cells:
                self._ledger_cell(event, session, board, c, home, state_map, "next-段落确认")
            self._advance_cursor(session, fc.cell.page, fc.cell.anchor)
            return
        # confirm：要求锚点内序号 <= 当前格的所有格都已可见且未被覆盖
        required = [c for c in anchor_cells if c is not None and c.cell.index <= fc.cell.index]
        missing_prefix = [i for i in not_issued if i <= fc.cell.index]
        pending, lost = self._anchor_gaps(required, session, home, state_map)
        pending = sorted(set(pending) | set(missing_prefix))
        if lost:
            self._reject(event, QuarantineReason.TOUCH_OUT_OF_ORDER,
                         f"前段已被覆盖且未确认：{lost[:4]}")
            return
        if pending:
            self._reject(event, QuarantineReason.TOUCH_PENDING,
                         f"待确认触区 {pending[:4]}")
            return
        for c in required:
            self._ledger_cell(event, session, board, c, home, state_map, "confirm-触读确认")
        session.cursor_anchor = fc.cell.anchor
        session.cursor_index = max(session.cursor_index, fc.cell.index)

    # ------------------------------------------------------------------ #
    # 查询视图
    # ------------------------------------------------------------------ #
    def board_view(self, device_id: str) -> BoardView:
        board = self.boards[device_id]
        spec = board.spec
        latest = self._latest_version(board)
        zone = {fc.physical: fc for fc in latest.layout.cells} if latest else {}
        cells: list[CellView] = []
        for r in range(1, spec.rows + 1):
            for c in range(1, spec.cols + 1):
                physical = (r, c)
                kind = cell_kind(spec, physical)
                if kind is CellKind.BAD:
                    cells.append(self._bare_cell(physical, spec, CellState.BAD))
                    continue
                if kind is CellKind.FACTORY_BLANK:
                    cells.append(self._bare_cell(physical, spec, CellState.FACTORY_BLANK))
                    continue
                fc = zone.get(physical)
                if latest is None or fc is None:
                    # 没有承载教材的显示版本：独立 blank 证实过的格是实际空白，
                    # 否则只是尚未证实，不能凭空报告内容。
                    if physical in board.proven_blanks:
                        bare = self._bare_cell(physical, spec, CellState.EVIDENCED_BLANK)
                        cells.append(CellView(
                            physical=bare.physical, logical=bare.logical,
                            state=bare.state, page=None, anchor=None,
                            logical_index=None, actual_mask=0,
                            intended_mask=None, mismatch=False,
                        ))
                    else:
                        cells.append(self._bare_cell(physical, spec, CellState.PENDING))
                    continue
                ev = latest.evidence.get(physical)
                if ev is None:
                    # 最新版已下发但尚未物理刷新：一律待确认。
                    # 旧版是否曾证实过，只影响版本账本与冲突留痕，不改当前待确认语义。
                    state = CellState.PENDING
                    mask = None
                    mismatch = False
                elif board.physical_latest.get(physical) != ev.seq:
                    # 证据之后又发生了独立清除：当前是实际空白而非旧点码
                    if physical in board.proven_blanks:
                        state = CellState.EVIDENCED_BLANK
                        mask = 0
                        mismatch = False
                    else:
                        state = CellState.SUPERSEDED
                        mask = ev.mask
                        mismatch = ev.mismatch
                elif ev.mask == 0:
                    state = CellState.EVIDENCED_BLANK
                    mask = 0
                    mismatch = ev.mismatch
                else:
                    state = CellState.EVIDENCED_GLYPH
                    mask = ev.mask
                    mismatch = ev.mismatch
                cells.append(CellView(
                    physical=physical, logical=fc.logical, state=state,
                    page=fc.cell.page, anchor=fc.cell.anchor,
                    logical_index=fc.cell.index, actual_mask=mask,
                    intended_mask=fc.cell.intended_mask,
                    mismatch=mismatch,
                ))
        pending = tuple(c.physical for c in cells if c.state is CellState.PENDING and c.anchor)
        readable: list[CellView] = []
        if latest:
            for fc in latest.layout.cells:
                view = next(c for c in cells if c.physical == fc.physical)
                if view.state in (CellState.EVIDENCED_GLYPH, CellState.EVIDENCED_BLANK):
                    readable.append(view)
                else:
                    break
        mismatches = tuple(c.physical for c in cells if c.mismatch)
        complete = bool(latest) and not pending and all(
            cell_kind(spec, (rr, cc)) is not CellKind.USABLE
            or (rr, cc) not in zone
            or (rr, cc) in latest.evidence
            for rr in range(1, spec.rows + 1) for cc in range(1, spec.cols + 1)
        )
        return BoardView(
            device_id=device_id, boot=board.boot, ready=board.ready,
            bound_session=board.bound_session,
            latest_rev=latest.rev if latest else None,
            cells=tuple(cells), pending_zones=pending,
            readable_prefix=tuple(readable), complete=complete,
            mismatches=mismatches,
        )

    def anchor_trace(self, page: str, anchor: str) -> list[dict]:
        """某文本锚点每个逻辑格的可追溯证据：设备/boot/rev/物理格/确认序号。"""
        result = []
        for logical in self._logical_anchor(page, anchor):
            key = (page, anchor, logical.index)
            entry = None
            for session in self.sessions.values():
                if key in session.ledger:
                    entry = session.ledger[key]
                    break
            result.append({
                "page": page,
                "anchor": anchor,
                "index": logical.index,
                "intended_mask": logical.intended_mask,
                "confirmed": entry is not None,
                "by_device": entry.device_id if entry else None,
                "boot": entry.boot if entry else None,
                "rev": entry.rev if entry else None,
                "physical": entry.physical if entry else None,
                "seq": entry.seq if entry else None,
                "actual_mask": entry.mask if entry else None,
            })
        return result

    def session_view(self, session_id: str) -> dict:
        session = self.sessions[session_id]
        confirmed_anchors: dict[tuple[str, str], int] = {}
        for (page, anchor, index) in session.ledger:
            confirmed_anchors[(page, anchor)] = max(
                index, confirmed_anchors.get((page, anchor), -1))
        return {
            "session": session_id,
            "target": (session.target_page, session.target_anchor),
            "cursor": (session.cursor_anchor, session.cursor_index),
            "confirmed_cells": len(session.ledger),
            "confirmed_anchors": sorted(
                ({"page": p, "anchor": a, "through_index": idx}
                 for (p, a), idx in confirmed_anchors.items()),
                key=lambda item: (item["page"], item["anchor"]),
            ),
        }

    def resume_plan(self, session_id: str, device_id: str) -> dict:
        """借到新板后，从最后确认的文本锚点生成续读分页与下发意图。

        只携带会话账本里的已确认位置；未确认格不出现在计划的“已读”声明中。
        """
        session = self.sessions[session_id]
        spec = self.specs[device_id]
        if session.cursor_anchor is None:
            page, anchor = session.target_page, session.target_anchor
            start_index = 0
        else:
            anchor = session.cursor_anchor
            page = self._page_by_anchor[anchor]
            anchor_size = len(self._logical_anchor(page, anchor))
            if session.cursor_index + 1 >= anchor_size:
                nxt = self._next_anchor(page, anchor)
                if nxt is None:
                    return {"session": session_id, "device": device_id, "parts": [],
                            "note": "锚点已全部确认，无后续内容"}
                page, anchor = nxt
                start_index = 0
            else:
                start_index = session.cursor_index + 1
        layouts = paginate(spec, self.pages, page, anchor)
        parts, intents = [], []
        for layout in layouts:
            remaining = tuple(fc for fc in layout.cells if fc.cell.index >= start_index)
            if not remaining:
                continue
            parts.append({
                "page": page, "anchor": anchor, "part": layout.part,
                "footprint": [
                    {"slot": fc.slot, "physical": fc.physical, "logical": fc.logical,
                     "index": fc.cell.index, "intended_mask": fc.cell.intended_mask}
                    for fc in remaining
                ],
            })
            intents.append({
                "device": device_id, "id": f"resume-{session_id}-{anchor}-p{layout.part}",
                "action": "display", "session": session_id, "page": page,
                "anchor": anchor, "part": layout.part,
            })
        board = self.boards[device_id]
        clearable = all(
            board.last_clear_seq.get(p, -1) > board.last_content_seq.get(p, -1)
            for _, p, _ in usable_slots(spec)
        ) if board.boot is not None and board.last_content_seq else True
        return {
            "session": session_id, "device": device_id,
            "resume_at": {"page": page, "anchor": anchor, "index": start_index},
            "parts": parts, "intents": intents,
            "clearance_proven": clearable,
            "warning": None if clearable else "该板旧触点未证实清除，ready 会被拒绝",
        }

    def pending_touch_outcome(self, device_id: str) -> TouchResult:
        """供外部在拒收触键后取“待确认触区 + 可继续阅读部分”的快照。"""
        view = self.board_view(device_id)
        return TouchResult(
            accepted=False, reason=QuarantineReason.TOUCH_PENDING,
            detail="当前显示未完整证实",
            readable=view.readable_prefix, pending_zones=view.pending_zones, audit=None,
        )

    # ------------------------------------------------------------------ #
    # 内部辅助
    # ------------------------------------------------------------------ #
    def _session(self, session_id: str) -> _Session:
        if session_id not in self.sessions:
            self.sessions[session_id] = _Session(session_id=session_id)
        return self.sessions[session_id]

    def _reject(self, event: Observation, reason: QuarantineReason, detail: str) -> None:
        self.rejected.append(RejectedRecord(
            seq=event.seq, at=event.at, device_id=event.device,
            kind=event.kind, reason=reason, detail=detail,
        ))

    def _latest_version(self, board: _Board) -> DisplayVersion | None:
        if board.latest_rev is None or board.boot is None:
            return None
        return board.versions.get((board.boot, board.latest_rev))

    @staticmethod
    def _prior_rev(board: _Board, rev: int) -> int:
        revs = sorted(r for (b, r) in board.versions if b == board.boot and r < rev)
        return revs[-1] if revs else -1

    def _note_supersession(self, board: _Board, event: Observation,
                           physical: tuple[int, int], sink: list[tuple[int, int]]) -> None:
        for (boot, rev), version in board.versions.items():
            if boot != board.boot or rev == board.latest_rev:
                continue
            fc = next((c for c in version.layout.cells if c.physical == physical), None)
            if fc is None or physical not in version.evidence:
                continue
            session = self.sessions.get(version.session)
            if session is None:
                continue
            if (fc.cell.page, fc.cell.anchor, fc.cell.index) not in session.ledger:
                if physical not in sink:
                    sink.append(physical)

    @staticmethod
    def _bare_cell(physical: tuple[int, int], spec: DeviceSpec, state: CellState) -> CellView:
        logical = (spec.rows - physical[0] + 1, spec.cols - physical[1] + 1) \
            if spec.orientation.value == "reverse" else physical
        return CellView(physical, logical, state, None, None, None, None, None, False)

    def _anchor_footprint(self, board: _Board, version: DisplayVersion,
                          anchor: str) -> list[FootprintCell | None]:
        """锚点每个逻辑序号当前在板上的落点；尚未下发的分页为 None。"""
        on_board: dict[int, FootprintCell] = {}
        for ver in board.versions.values():
            if ver.boot != board.boot or ver.session != version.session:
                continue
            for fc in ver.layout.cells:
                if fc.cell.anchor == anchor and fc.cell.page == version.page:
                    on_board[fc.cell.index] = fc
        logical = self._logical_anchor(version.page, anchor)
        return [on_board.get(lc.index) for lc in logical]

    def _home_versions(self, board: _Board) -> dict[tuple[int, int], DisplayVersion]:
        """每个物理格当前“归属”的修订版（该 boot 下最新包含它的版本）。"""
        home: dict[tuple[int, int], DisplayVersion] = {}
        for (boot, _rev), ver in sorted(board.versions.items(), key=lambda kv: kv[0][1]):
            if boot != board.boot:
                continue
            for fc in ver.layout.cells:
                home[fc.physical] = ver
        return home

    def _anchor_gaps(self, anchor_cells: list[FootprintCell | None], session: _Session,
                     home: dict, state_map: dict
                     ) -> tuple[list[int], list[int]]:
        """返回 (未证实/未下发的逻辑序号, 已被覆盖且未确认的逻辑序号)。已确认格跳过。"""
        pending: list[int] = []
        lost: list[int] = []
        for fc in anchor_cells:
            if fc is None:
                continue  # 尚未下发的分页，下面用锚点逻辑长度统一补记
            key = (fc.cell.page, fc.cell.anchor, fc.cell.index)
            if key in session.ledger:
                continue
            ver = home.get(fc.physical)
            if ver is None or fc.physical not in ver.evidence:
                pending.append(fc.cell.index)
            elif state_map[fc.physical].state is CellState.SUPERSEDED:
                lost.append(fc.cell.index)
        return pending, lost

    def _ledger_cell(self, event: Observation, session: _Session, board: _Board,
                     fc: FootprintCell, home: dict, state_map: dict, detail: str) -> None:
        """把单个已证实格写入确认账本与审计流；已确认则不重复记账。"""
        key = (fc.cell.page, fc.cell.anchor, fc.cell.index)
        if key in session.ledger:
            return
        ver = home[fc.physical]
        ev = ver.evidence[fc.physical]
        entry = self._touch_audit(
            event, board, ver, fc, state_map[fc.physical].state,
            detail, mask=ev.mask, seq=event.seq,
        )
        session.ledger[key] = entry
        self.audit.append(entry)

    def _advance_cursor(self, session: _Session, page: str, anchor: str) -> None:
        nxt = self._next_anchor(page, anchor)
        if nxt is not None:
            session.target_page, session.target_anchor = nxt
            session.cursor_anchor = nxt[1]
            session.cursor_index = -1

    def _next_anchor(self, page: str, anchor: str) -> tuple[str, str] | None:
        current = (page, anchor)
        for i, item in enumerate(self.anchor_order):
            if item == current and i + 1 < len(self.anchor_order):
                return self.anchor_order[i + 1]
        return None

    def _logical_anchor(self, page: str, anchor: str):
        from .material import cells_of_anchor
        return cells_of_anchor(self.pages, page, anchor)

    def _touch_audit(self, event: Observation, board: _Board, version: DisplayVersion,
                     fc: FootprintCell, state: CellState, detail: str,
                     mask: int | None = None, seq: int | None = None) -> AuditEntry:
        ev = version.evidence.get(fc.physical)
        return AuditEntry(
            seq=seq if seq is not None else event.seq, at=event.at,
            kind="touch-confirm", device_id=board.spec.device_id,
            boot=board.boot, rev=version.rev, session=event.raw["session"],
            physical=fc.physical, page=fc.cell.page, anchor=fc.cell.anchor,
            logical_index=fc.cell.index,
            mask=mask if mask is not None else (ev.mask if ev else None),
            detail=f"{detail}；实际状态={state.value}",
        )
