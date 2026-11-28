"""触读接入项目的领域模型。

本模块只定义结构与枚举，不做任何 I/O，也不包含业务判断。
所有物理坐标均为 1 起，与资料协议一致。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class AckMode(str, Enum):
    """设备回报方式：早一代按行，新一代分块。"""

    ROW = "row"
    BLOCK = "block"


class Orientation(str, Enum):
    """装订方向：reverse 表示整块布局旋转 180 度。"""

    NORMAL = "normal"
    REVERSE = "reverse"


class CellKind(str, Enum):
    """物理格的出厂性质。"""

    USABLE = "usable"            # 可承载教材内容的格
    FACTORY_BLANK = "factory"    # 出厂订好的空格，不属于任何教材内容
    BAD = "bad"                  # 设备声明的不可靠列/坏格，禁止承载内容


class CellState(str, Enum):
    """某一版显示中，一个触区当前可证实到的状态。"""

    PENDING = "pending"                # 已下发但尚未得到物理刷新证实
    EVIDENCED_GLYPH = "glyph"          # 物理回报的非零点码，可触读
    EVIDENCED_BLANK = "blank"          # 物理回报证实的空白（含点码 0 与独立清除）
    FACTORY_BLANK = "factory"          # 出厂空格，本就不需要刷新
    BAD = "bad"                        # 不可靠格，永不承载内容
    SUPERSEDED = "superseded"          # 该版内容已被后续刷新或清除覆盖


class QuarantineReason(str, Enum):
    """观测被隔离/拒收的原因，全部显式留痕，不做静默丢弃。"""

    STALE_BOOT = "stale_boot"                  # 启动号与设备当前 boot 不符（晚来的旧板消息）
    UNKNOWN_REVISION = "unknown_revision"      # 物理回报找不到对应的显示请求
    STALE_REVISION = "stale_revision"          # 修订号早于该 boot 已知最新版
    CELL_OUTSIDE_FOOTPRINT = "outside"         # 回报坐标不在该版触区范围内
    TOUCH_PENDING = "touch_pending"            # 触键落在尚未证实刷新的触区
    TOUCH_BAD = "touch_bad"                    # 触键落在设备声明的不可靠格
    TOUCH_SUPERSEDED = "touch_superseded"      # 触键对应的内容已被覆盖/清除
    TOUCH_OUT_OF_ORDER = "touch_out_of_order"  # 越过尚未确认的前段
    TOUCH_ANCHOR_INCOMPLETE = "anchor_open"    # 整段未证实完，不能跳到下一段
    DEVICE_NOT_CLEARED = "device_not_cleared"  # 重用设备前无法证明旧触点已清
    BAD_PART = "bad_part"                      # 请求的分块号在分页中不存在
    MALFORMED = "malformed"                    # 观测结构不符合协议


@dataclass(frozen=True)
class DeviceSpec:
    """一台触读板的出厂能力声明。"""

    device_id: str
    rows: int
    cols: int
    ack: AckMode
    orientation: Orientation
    bad: frozenset[tuple[int, int]]
    factory_blank: frozenset[tuple[int, int]]

    @property
    def capacity(self) -> int:
        """一次分页可承载的教材格点数（坏格与出厂空格都不占内容位）。"""
        return self.rows * self.cols - len(self.bad) - len(self.factory_blank)


@dataclass(frozen=True)
class LogicalCell:
    """逻辑教材中的一个格点：文本锚点 + 锚点内序号 + 预期点码掩码。"""

    page: str
    anchor: str
    index: int
    intended_mask: int


@dataclass(frozen=True)
class FootprintCell:
    """一次分页中，一个逻辑格点落到具体设备上的触区。"""

    slot: int                       # 阅读顺序中的槽位号
    physical: tuple[int, int]       # 物理坐标（行, 列）
    logical: tuple[int, int]        # 该板装订方向下的逻辑坐标
    cell: LogicalCell


@dataclass(frozen=True)
class PartLayout:
    """同一次确切页面的一个分页（某锚点的第 part 块）。"""

    device_id: str
    page: str
    anchor: str
    part: int
    cells: tuple[FootprintCell, ...]

    @property
    def physical_zone(self) -> tuple[tuple[int, int], ...]:
        return tuple(c.physical for c in self.cells)


@dataclass(frozen=True)
class Evidence:
    """一次物理证据：apply 的点码或 blank 的独立清除。"""

    seq: int
    at: int
    device_id: str
    boot: int
    rev: int
    physical: tuple[int, int]
    mask: int
    is_clear: bool
    mismatch: bool = False


@dataclass(frozen=True)
class AuditEntry:
    """审计留痕：任何一次确认都可回溯到设备、boot、rev 与物理格。"""

    seq: int
    at: int
    kind: str                       # evidence / clear / touch-confirm / teacher / held
    device_id: str
    boot: Optional[int]
    rev: Optional[int]
    session: Optional[str]
    physical: Optional[tuple[int, int]]
    page: Optional[str]
    anchor: Optional[str]
    logical_index: Optional[int]
    mask: Optional[int]
    detail: str = ""


@dataclass(frozen=True)
class RejectedRecord:
    """被隔离或拒收的观测及原因。"""

    seq: int
    at: int
    device_id: str
    kind: str
    reason: QuarantineReason
    detail: str


@dataclass(frozen=True)
class RefreshConflict:
    """新刷新覆盖了学生尚未确认的触区。"""

    seq: int
    device_id: str
    session: str
    old_rev: int
    new_rev: int
    zones: tuple[tuple[int, int], ...]
    anchor: str


@dataclass
class DisplayVersion:
    """设备上某一 boot 的某一修订版显示及其证据积累。"""

    device_id: str
    boot: int
    rev: int
    session: str
    layout: PartLayout
    received_seq: int
    received_at: int
    evidence: dict[tuple[int, int], Evidence] = field(default_factory=dict)

    @property
    def key(self) -> tuple[int, int]:
        return self.boot, self.rev

    @property
    def page(self) -> str:
        return self.layout.page

    @property
    def anchor(self) -> str:
        return self.layout.anchor
