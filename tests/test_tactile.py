"""接入项目的核心行为测试。

覆盖课堂要求中的关键不变量：
- received 不是证据，apply/blank 才是；
- boot fencing：旧启动号消息一律隔离；
- 坏格/出厂空格不承载内容，缺失不补字符空间；
- reverse 装订与跨尺寸分页；
- 触键只能确认已证实内容，未证实/被覆盖/越序均拒收；
- 刷新冲突显式留痕，确认账本可逐格回溯到设备/boot/rev/物理格；
- 清除后才能重用设备；借板只带已确认锚点续读。
"""
from __future__ import annotations

import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from bench import read_rows, serve

from tactile.client import ReplayClient
from tactile.engine import CellState, SessionEngine
from tactile.events import load_observations
from tactile.material import cell_kind, load_policy, paginate, usable_slots
from tactile.model import CellKind, QuarantineReason
from tactile.runner import build_engine, replay_local, replay_remote

ROOT = Path(__file__).resolve().parent.parent
POLICY_A = ROOT / "policy.json"
SCENE_A = ROOT / "observations.ndjson"
POLICY_B = ROOT / "scenes" / "class_b" / "policy.json"
SCENE_B = ROOT / "scenes" / "class_b" / "observations.ndjson"


def engine_for(policy: str, scene: str) -> SessionEngine:
    return replay_local(build_engine(policy), scene)


class TestMaterial(unittest.TestCase):
    def setUp(self):
        self.specs, self.pages = load_policy(POLICY_A)

    def test_bad_cell_never_gets_content(self):
        old = self.specs["old"]
        for layout in paginate(old, self.pages, "P1", "start"):
            self.assertNotIn((1, 6), [fc.physical for fc in layout.cells])
        self.assertIs(cell_kind(old, (1, 6)), CellKind.BAD)

    def test_capacity_excludes_bad_and_factory(self):
        specs, _ = load_policy(POLICY_B)
        # d1: 12 格 - 坏格1 - 出厂空格1 = 10
        self.assertEqual(specs["d1"].capacity, 10)
        # d2: 12 格 - 坏格1 = 11
        self.assertEqual(specs["d2"].capacity, 11)

    def test_reverse_orientation_maps_180(self):
        specs, _ = load_policy(POLICY_B)
        d2 = specs["d2"]
        slot0 = usable_slots(d2)[0]
        # 物理 (1,1) 在 reverse 下对应逻辑 (3,4)，且坏格 (3,1) 被剔除
        self.assertEqual(slot0[1], (1, 1))
        self.assertEqual(slot0[2], (3, 4))
        self.assertNotIn((3, 1), [s[1] for s in usable_slots(d2)])

    def test_zero_mask_is_a_real_content_cell(self):
        # P3/start 第 4 格掩码为 0：它仍占一个内容槽位，不能被当成“没刷出来”
        specs_b, pages_b = load_policy(POLICY_B)
        layouts = paginate(specs_b["d1"], pages_b, "P3", "start")
        zero_cells = [
            fc for layout in layouts for fc in layout.cells
            if fc.cell.intended_mask == 0
        ]
        self.assertEqual(len(zero_cells), 1)
        self.assertEqual(zero_cells[0].cell.index, 3)

    def test_pagination_splits_by_capacity(self):
        # old 容量 15，P1/start 有 9 格 -> 单页；构造跨页：d1 容量10、start 16 格 -> 2 页
        specs_b, pages_b = load_policy(POLICY_B)
        parts = paginate(specs_b["d1"], pages_b, "P3", "start")
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(parts[0].cells), 10)
        self.assertEqual(len(parts[1].cells), 6)


class TestSceneA(unittest.TestCase):
    def setUp(self):
        self.engine = engine_for(POLICY_A, SCENE_A)

    def test_received_is_not_evidence(self):
        view = self.engine.board_view("old")
        # rev12 只有 received、没有任何 apply：触区保持待确认/被取代，不能被读作内容
        self.assertEqual(view.latest_rev, 12)
        self.assertEqual(view.readable_prefix, ())
        pending = {c.physical for c in view.cells if c.state is CellState.PENDING}
        # rev12 触区里从未被任何版本证实过的格
        self.assertIn((1, 7), pending)

    def test_apply_establishes_evidence_and_audit(self):
        # rev11 的两行 apply 是物理证据；rev12 下发后这些格变为“已被取代”，
        # 但证据仍保留在版本账本里，可逐格回溯
        board = self.engine.boards["old"]
        rev11 = board.versions[(7, 11)]
        self.assertEqual(rev11.evidence[(1, 1)].mask, 1)
        self.assertEqual(rev11.evidence[(2, 8)].mask, 1)
        view = self.engine.board_view("old")
        bad = next(c for c in view.cells if c.physical == (1, 6))
        self.assertIs(bad.state, CellState.BAD)
        # 旧版证实过、新版未刷新的格仍按待确认处理，旧证据保留在 rev11 账本可回溯
        rev11 = board.versions[(7, 11)]
        pending = {c.physical for c in view.cells if c.state is CellState.PENDING}
        self.assertIn((1, 1), pending)
        self.assertEqual(rev11.evidence[(1, 1)].mask, 1)

    def test_touch_requires_physical_evidence(self):
        # seq10 的 next 落在只有 received 的 rev12，必须被拒
        reasons = {(r.seq, r.reason) for r in self.engine.rejected}
        self.assertIn((10, QuarantineReason.TOUCH_PENDING), reasons)

    def test_boot_fencing_quarantines_old_board(self):
        # seq13 的 blank 来自 boot6，当前是 boot7
        self.assertTrue(
            any(r.seq == 13 and r.reason is QuarantineReason.STALE_BOOT
                for r in self.engine.rejected)
        )

    def test_unknown_revision_rejected(self):
        # loan 没有任何 received 就回报 rev20 apply
        self.assertTrue(
            all(r.reason is QuarantineReason.UNKNOWN_REVISION
                for r in self.engine.rejected if r.device_id == "loan")
        )

    def test_confirmation_ledger_is_traceable(self):
        trace = self.engine.anchor_trace("P1", "start")
        confirmed = [row for row in trace if row["confirmed"]]
        self.assertEqual(len(confirmed), 2)  # seq6 确认了前两格
        for row in confirmed:
            self.assertEqual(row["by_device"], "old")
            self.assertEqual(row["boot"], 7)
            self.assertEqual(row["rev"], 11)
            self.assertIsNotNone(row["physical"])
            self.assertEqual(row["actual_mask"], row["intended_mask"])

    def test_clearance_then_reuse_allowed(self):
        # seq15 blank 证实清除后，seq16 ready 绑定 J4 成功
        view = self.engine.board_view("old")
        self.assertTrue(view.ready)
        self.assertEqual(view.bound_session, "J2")
        self.assertFalse(
            any(r.seq == 16 for r in self.engine.rejected)
        )

    def test_teacher_page_does_not_move_student_cursor(self):
        sv = self.engine.session_view("J1")
        # 教师已宣布 P2/next，但学生只确认到 P1/start
        self.assertEqual(sv["target"], ("P2", "next"))
        self.assertEqual(sv["cursor"], ("start", 1))


class TestSceneB(unittest.TestCase):
    def setUp(self):
        self.engine = engine_for(POLICY_B, SCENE_B)

    def test_full_anchor_confirmation_across_revisions(self):
        sv = self.engine.session_view("J3")
        # start 共 16 格，跨 rev30/rev31 两个分页全部确认
        self.assertEqual(sv["confirmed_cells"], 17)  # 16 start + 1 note
        anchor = {item["anchor"]: item for item in sv["confirmed_anchors"]}
        self.assertEqual(anchor["start"]["through_index"], 15)

    def test_each_ledged_cell_points_at_its_real_revision(self):
        trace = {row["index"]: row for row in self.engine.anchor_trace("P3", "start")}
        # 0..9 由 rev30 承载，10..15 由 rev31 承载
        self.assertTrue(all(trace[i]["rev"] == 30 for i in range(10)))
        self.assertTrue(all(trace[i]["rev"] == 31 for i in range(10, 16)))
        # 实际掩码与教材一致
        self.assertTrue(all(r["actual_mask"] == r["intended_mask"] for r in trace.values()))

    def test_bad_cell_touch_rejected(self):
        self.assertTrue(
            any(r.seq == 7 and r.reason is QuarantineReason.TOUCH_BAD
                for r in self.engine.rejected)
        )

    def test_cannot_skip_unevidenced_part(self):
        # seq11：part2 已收到但还没有 apply，next 指向的格仍是待确认，必须被拒
        self.assertTrue(
            any(r.seq == 11 and r.reason is QuarantineReason.TOUCH_PENDING
                for r in self.engine.rejected)
        )

    def test_supersession_conflicts_are_recorded(self):
        # rev33 覆盖了 rev32 上尚未确认的 (1,2)/(1,3)
        conflict = next(c for c in self.engine.conflicts if c.new_rev == 33)
        self.assertEqual(set(conflict.zones), {(1, 2), (1, 3)})

    def test_stale_revision_and_boot_touches_quarantined(self):
        reasons = {(r.seq, r.reason) for r in self.engine.rejected}
        self.assertIn((24, QuarantineReason.STALE_REVISION), reasons)
        self.assertIn((25, QuarantineReason.STALE_REVISION), reasons)
        self.assertIn((26, QuarantineReason.STALE_BOOT), reasons)

    def test_mismatched_masks_are_physical_truth(self):
        # 在末尾 blank 之前单独构建引擎：rev33 上报 9/9/9，与教材不符，
        # 必须采信物理回报并标记 mismatch，而不是用教材点码顶替
        engine = build_engine(POLICY_B)
        for event in load_observations(SCENE_B):
            engine.ingest(event)
            if event.seq == 23:  # rev33 的 apply 已摄入、blank 尚未到来
                break
        view = engine.board_view("d1")
        self.assertIn((1, 1), view.mismatches)
        cell = next(c for c in view.cells if c.physical == (1, 1))
        self.assertEqual(cell.actual_mask, 9)
        # 不符点码同样进入版本证据账本，可审计
        rev33 = engine.boards["d1"].versions[(3, 33)]
        self.assertEqual(rev33.evidence[(1, 1)].mismatch, True)

    def test_resume_plan_starts_after_last_confirmed_anchor(self):
        plan = self.engine.resume_plan("J3", "d2")
        self.assertEqual(plan["resume_at"], {"page": "P3", "anchor": "note", "index": 1})
        # 续读内容只含未确认格，已确认的 note[0] 不重复下发
        indexes = [fc["index"] for part in plan["parts"] for fc in part["footprint"]]
        self.assertNotIn(0, indexes)
        self.assertEqual(indexes, [1, 2, 3, 4, 5, 6, 7])
        # 每个下发意图都只声明文本锚点，不携带任何未确认旧格内容
        self.assertTrue(all(intent["action"] == "display" for intent in plan["intents"]))

    def test_resume_layout_respects_new_board_bad_cell_and_reverse(self):
        plan = self.engine.resume_plan("J3", "d2")
        physicals = [tuple(fc["physical"]) for part in plan["parts"] for fc in part["footprint"]]
        self.assertNotIn((3, 1), physicals)  # d2 的坏格
        # reverse：物理 (1,2) 是续读首格，对应逻辑 (3,3)
        first = plan["parts"][0]["footprint"][0]
        self.assertEqual(tuple(first["logical"]), (3, 3))

    def test_unconfirmed_content_does_not_transfer_to_next_user(self):
        # J4 是新使用者：账本为空，看不到 J3 未确认的任何格
        self.assertEqual(self.engine.session_view("J4")["confirmed_cells"], 0)

    def test_factory_blank_never_carries_content(self):
        specs_b, pages_b = load_policy(POLICY_B)
        parts = paginate(specs_b["d1"], pages_b, "P3", "note")
        physicals = [fc.physical for part in parts for fc in part.cells]
        self.assertNotIn((2, 6), physicals)
        view = self.engine.board_view("d1")
        factory = next(c for c in view.cells if c.physical == (2, 6))
        self.assertIs(factory.state, CellState.FACTORY_BLANK)


class TestReuseClearance(unittest.TestCase):
    def _engine(self):
        return build_engine(POLICY_A)

    @staticmethod
    def _ev(seq, device, kind, **fields):
        from tactile.events import Observation
        return Observation(seq=seq, at=seq, device=device, kind=kind,
                           raw={"seq": seq, **fields})

    def test_ready_rejected_until_old_cells_proven_clear(self):
        engine = self._engine()
        for event in [
            self._ev(1, "teacher", "page", session="X", page="P1", anchor="start"),
            self._ev(2, "old", "ready", boot=1, session="X"),
            self._ev(3, "old", "received", boot=1, rev=1,
                     page="P1", anchor="start", part=1),
            self._ev(4, "old", "apply", boot=1, rev=1, row=1,
                     from_col=1, to_col=5, masks=[1, 1, 3, 2, 9]),
            self._ev(5, "old", "assign", session="Y"),
            self._ev(6, "old", "ready", boot=1, session="Y"),
        ]:
            engine.ingest(event)
        self.assertTrue(
            any(r.seq == 6 and r.reason is QuarantineReason.DEVICE_NOT_CLEARED
                for r in engine.rejected)
        )
        # 绑定保持旧会话，未清除的板不能交给下一位使用者
        self.assertEqual(engine.boards["old"].bound_session, "X")

        # blank 证实全板清除后，再次 ready 才被接受
        engine.ingest(self._ev(7, "old", "blank", boot=1, rev=2, block=[1, 1, 2, 8]))
        engine.ingest(self._ev(8, "old", "ready", boot=1, session="Y"))
        self.assertFalse(any(r.seq == 8 for r in engine.rejected))
        self.assertEqual(engine.boards["old"].bound_session, "Y")

    def test_blank_is_evidenced_blank_not_pending(self):
        engine = self._engine()
        for event in [
            self._ev(1, "teacher", "page", session="X", page="P1", anchor="start"),
            self._ev(2, "old", "ready", boot=1, session="X"),
            self._ev(3, "old", "blank", boot=1, rev=2, block=[1, 1, 1, 3]),
        ]:
            engine.ingest(event)
        view = engine.board_view("old")
        cleared = {c.physical: c for c in view.cells}
        for physical in [(1, 1), (1, 2), (1, 3)]:
            self.assertIs(cleared[physical].state, CellState.EVIDENCED_BLANK)
            self.assertEqual(cleared[physical].actual_mask, 0)


class TestRemoteReplay(unittest.TestCase):
    def test_replay_through_http_matches_local(self):
        rows = read_rows()
        with serve(rows, 0) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            port = server.server_port
            try:
                client = ReplayClient(f"http://127.0.0.1:{port}")
                # 传输凭据不等于显示证据
                receipt = client.post_intent("old", "t1", "display", page="P1", anchor="start", part=1)
                self.assertEqual(receipt["receipt"], "transport")
                engine = build_engine(POLICY_A)
                replay_remote(engine, f"http://127.0.0.1:{port}")
            finally:
                server.shutdown()
                worker.join()
        local = engine_for(POLICY_A, SCENE_A)
        self.assertEqual(
            [r.seq for r in engine.rejected], [r.seq for r in local.rejected]
        )
        self.assertEqual(
            engine.session_view("J1")["confirmed_cells"],
            local.session_view("J1")["confirmed_cells"],
        )

    def test_http_cursor_pagination(self):
        rows = read_rows()
        with serve(rows, 0) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            port = server.server_port
            try:
                with urlopen(f"http://127.0.0.1:{port}/observations?after=0&limit=4",
                             timeout=4) as response:
                    import json
                    payload = json.load(response)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(len(payload["events"]), 4)
        self.assertEqual(payload["cursor"], 4)


if __name__ == "__main__":
    unittest.main()
