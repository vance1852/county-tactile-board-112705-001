"""合成观测的解析与结构校验。

解析器只保证“形状符合协议”，不把任何记录当成已生效——
received 只是传输凭据，物理生效必须由 apply / blank 证据决定。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Iterable

from .model import AckMode, QuarantineReason


@dataclass(frozen=True)
class Observation:
    seq: int
    at: int
    device: str
    kind: str
    raw: dict[str, Any]

    def get(self, key: str, default=None):
        return self.raw.get(key, default)


@dataclass(frozen=True)
class ParseFailure:
    seq: int | None
    reason: QuarantineReason
    detail: str


def load_observations(path: str | Path) -> list[Observation]:
    """读取 ndjson，校验 seq 连续、来源与类型非空。"""
    rows = [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    out: list[Observation] = []
    for i, row in enumerate(rows, 1):
        if row.get("seq") != i or not row.get("kind") or not row.get("device"):
            raise ValueError(f"第 {i} 行观测序号或来源无效")
        out.append(Observation(seq=i, at=int(row.get("at", 0)), device=row["device"],
                               kind=row["kind"], raw=row))
    return out


def _coord(value: Any) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("坐标必须是两个整数")
    r, c = value
    if not isinstance(r, int) or not isinstance(c, int) or r < 1 or c < 1:
        raise ValueError("坐标越界")
    return r, c


def validate_event(event: Observation, specs: dict) -> ParseFailure | None:
    """按 kind 做字段级校验；失败返回带原因的 ParseFailure，引擎据此隔离。"""
    r = event.raw
    try:
        if event.kind == "page":
            for key in ("session", "page", "anchor"):
                if not isinstance(r.get(key), str) or not r[key]:
                    raise ValueError(f"{key} 缺失")
        elif event.kind == "ready":
            if not isinstance(r.get("boot"), int) or not isinstance(r.get("session"), str):
                raise ValueError("boot/session 缺失")
        elif event.kind == "assign":
            if not isinstance(r.get("session"), str) or not r["session"]:
                raise ValueError("session 缺失")
        elif event.kind == "received":
            for key in ("boot", "rev", "page", "anchor", "part"):
                if key not in r:
                    raise ValueError(f"{key} 缺失")
            if not isinstance(r["boot"], int) or not isinstance(r["rev"], int):
                raise ValueError("boot/rev 必须为整数")
            if not isinstance(r["part"], int) or r["part"] < 1:
                raise ValueError("part 非法")
        elif event.kind == "apply":
            for key in ("boot", "rev", "masks"):
                if key not in r:
                    raise ValueError(f"{key} 缺失")
            if not isinstance(r["masks"], list) or not r["masks"]:
                raise ValueError("masks 非法")
            if not all(isinstance(m, int) and 0 <= m <= 63 for m in r["masks"]):
                raise ValueError("掩码必须在 0..63")
            if event.device in specs:
                if specs[event.device].ack is AckMode.ROW:
                    for key in ("row", "from_col", "to_col"):
                        if not isinstance(r.get(key), int):
                            raise ValueError(f"行回报缺少 {key}")
                    if r["to_col"] - r["from_col"] + 1 != len(r["masks"]):
                        raise ValueError("行范围与掩码数不一致")
                else:
                    block = r.get("block")
                    if not isinstance(block, list) or len(block) != 4:
                        raise ValueError("块回报缺少 block[from_r,from_c,to_r,to_c]")
                    fr, fc, tr, tc = block
                    spec = specs[event.device]
                    declared_unusable = spec.bad | spec.factory_blank
                    # 矩形可以扫过坏格/出厂空格：掩码只为可用格提供，坏格不得承载内容
                    usable = sum(
                        1 for rr in range(fr, tr + 1) for cc in range(fc, tc + 1)
                        if (rr, cc) not in declared_unusable
                    )
                    if usable != len(r["masks"]):
                        raise ValueError("块范围（按可用格）与掩码数不一致")
        elif event.kind == "blank":
            for key in ("boot", "rev", "block"):
                if key not in r:
                    raise ValueError(f"{key} 缺失")
            block = r["block"]
            if not isinstance(block, list) or len(block) != 4:
                raise ValueError("blank block 非法")
        elif event.kind == "touch":
            for key in ("boot", "rev", "session", "key"):
                if key not in r:
                    raise ValueError(f"{key} 缺失")
            _coord(r.get("cell"))
            if r["key"] not in ("confirm", "next"):
                raise ValueError("未知触键")
        else:
            raise ValueError("未知观测类型")
    except (ValueError, TypeError, KeyError) as exc:
        return ParseFailure(seq=event.seq, reason=QuarantineReason.MALFORMED, detail=str(exc))
    return None


def expand_zone(event: Observation, ack: AckMode,
                skip: frozenset[tuple[int, int]] = frozenset()) -> list[tuple[tuple[int, int], int]]:
    """把一条 apply 记录展开为 (物理坐标, 掩码) 列表。

    row：同一行 from_col..to_col；block：矩形按行展开。
    skip 中的物理格（坏格/出厂空格）不携带掩码，设备声明区域不参与内容对位。
    """
    r = event.raw
    if ack is AckMode.ROW:
        row = r["row"]
        cols = range(r["from_col"], r["to_col"] + 1)
        return [((row, c), m) for c, m in zip(cols, r["masks"]) if (row, c) not in skip]
    fr, fc, tr, tc = r["block"]
    out = []
    i = 0
    for row in range(fr, tr + 1):
        for col in range(fc, tc + 1):
            physical = (row, col)
            if physical in skip:
                continue
            out.append((physical, r["masks"][i]))
            i += 1
    return out


def expand_blank(event: Observation) -> list[tuple[int, int]]:
    """blank 记录的矩形物理范围。"""
    fr, fc, tr, tc = event.raw["block"]
    return [(r, c) for r in range(fr, tr + 1) for c in range(fc, tc + 1)]


def iter_observations(events: Iterable[Observation]):
    yield from events
