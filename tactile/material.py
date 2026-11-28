"""教材与设备能力解析：把逻辑锚点资料切成各设备的物理分页。

关键约定（见 protocol.md / policy.json）：
- 每个教材锚点下是成对的点码掩码，一对两个格点，零为实际空白；
- 设备坐标从 1 起，reverse 表示整块布局旋转 180 度；
- 坏格（bad）与出厂空格（factory blank）不承载教材内容，也不会用字符空间顶替；
- 按仓库的逻辑资料，可生成不同尺寸的物理分页。
"""
from __future__ import annotations

import json
from pathlib import Path

from .model import AckMode, CellKind, DeviceSpec, FootprintCell, LogicalCell, Orientation, PartLayout


def load_policy(path: str | Path) -> tuple[dict[str, DeviceSpec], dict]:
    """读取 policy.json，构建设备能力表，保留原始教材字典。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return policy_from_dict(raw)


def policy_from_dict(raw: dict) -> tuple[dict[str, DeviceSpec], dict]:
    """从已解析的 policy 字典构建设备能力表与教材（远程通道直接复用）。"""
    devices: dict[str, DeviceSpec] = {}
    for dev_id, d in raw["devices"].items():
        bad = frozenset(tuple(x) for x in d.get("bad", []))
        factory = frozenset(tuple(x) for x in d.get("factory_blank", []))
        if bad & factory:
            raise ValueError(f"设备 {dev_id} 的坏格与出厂空格重叠")
        devices[dev_id] = DeviceSpec(
            device_id=dev_id,
            rows=int(d["rows"]),
            cols=int(d["cols"]),
            ack=AckMode(d["ack"]),
            orientation=Orientation(d.get("orientation", "normal")),
            bad=bad,
            factory_blank=factory,
        )
    return devices, raw["pages"]


def flatten_anchors(pages: dict) -> list[LogicalCell]:
    """把 pages -> anchors -> 掩码对 展平为有序逻辑格点。

    掩码对的顺序就是需触读的内容与注解顺序；mask=0 表示逻辑上的实际空白，
    它仍然是一个必须由物理证据证实的内容格，而不是“没刷出来”。
    """
    cells: list[LogicalCell] = []
    for page_id, page in pages.items():
        for anchor, pairs in page["anchors"].items():
            index = 0
            for pair in pairs:
                for mask in pair:
                    cells.append(
                        LogicalCell(
                            page=page_id,
                            anchor=anchor,
                            index=index,
                            intended_mask=int(mask),
                        )
                    )
                    index += 1
    return cells


def cells_of_anchor(pages: dict, page_id: str, anchor: str) -> list[LogicalCell]:
    """取某锚点的全部逻辑格点（保持阅读顺序）。"""
    pairs = pages[page_id]["anchors"][anchor]
    out: list[LogicalCell] = []
    for i, mask in enumerate(m for pair in pairs for m in pair):
        out.append(LogicalCell(page_id, anchor, i, int(mask)))
    return out


def cell_kind(spec: DeviceSpec, physical: tuple[int, int]) -> CellKind:
    """按设备声明判定物理格性质。"""
    if physical in spec.bad:
        return CellKind.BAD
    if physical in spec.factory_blank:
        return CellKind.FACTORY_BLANK
    return CellKind.USABLE


def usable_slots(spec: DeviceSpec) -> list[tuple[int, tuple[int, int], tuple[int, int]]]:
    """按阅读顺序枚举内容槽位：槽位号、物理坐标、逻辑坐标。

    normal：逻辑坐标即物理坐标。
    reverse：整块旋转 180 度，物理 (r,c) 对应逻辑 (rows-r+1, cols-c+1)。
    坏格与出厂空格在两种坐标系下都会被剔除，绝不分配教材内容。
    """
    slots = []
    slot = 0
    for r in range(1, spec.rows + 1):
        for c in range(1, spec.cols + 1):
            physical = (r, c)
            if cell_kind(spec, physical) is not CellKind.USABLE:
                continue
            if spec.orientation is Orientation.REVERSE:
                logical = (spec.rows - r + 1, spec.cols - c + 1)
            else:
                logical = physical
            slots.append((slot, physical, logical))
            slot += 1
    return slots


def paginate(spec: DeviceSpec, pages: dict, page_id: str, anchor: str) -> list[PartLayout]:
    """把一个文本锚点切到该设备的物理分页，part 从 1 起、按顺序编号。

    分块边界只发生在内容槽位之间；mask=0 的实际空白与点码格一样占槽位，
    坏格/出厂空格不占槽位，因此不会出现“把缺失格换成空格”的情况。
    """
    cells = cells_of_anchor(pages, page_id, anchor)
    slots = usable_slots(spec)
    if spec.capacity != len(slots):
        raise AssertionError("容量与槽位枚举不一致")
    layouts: list[PartLayout] = []
    part = 1
    for start in range(0, len(cells), spec.capacity):
        chunk = cells[start:start + spec.capacity]
        footprint = []
        for logical_cell, (slot, physical, logical) in zip(chunk, slots):
            footprint.append(
                FootprintCell(
                    slot=slot,
                    physical=physical,
                    logical=logical,
                    cell=logical_cell,
                )
            )
        layouts.append(
            PartLayout(
                device_id=spec.device_id,
                page=page_id,
                anchor=anchor,
                part=part,
                cells=tuple(footprint),
            )
        )
        part += 1
    return layouts


def layout_for(spec: DeviceSpec, pages: dict, page_id: str, anchor: str, part: int) -> PartLayout | None:
    """按 (锚点, part) 取回分页；part 越界返回 None，由调用方显式隔离。"""
    layouts = paginate(spec, pages, page_id, anchor)
    if part < 1 or part > len(layouts):
        return None
    return layouts[part - 1]
