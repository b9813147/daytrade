"""持倉簿：由成交回報累加而來，定期跟券商對帳，不一致時以券商為準。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

from ..core.models import Action, BrokerPosition, ContractSpec, Side
from ..core.prices import round_to_tick
from ..config import CostConfig


@dataclass
class Position:
    code: str
    side: Side
    qty: int
    avg_price: float
    opened_at: datetime
    stop: Optional[float] = None
    target: Optional[float] = None
    strategy: str = ""
    signal_id: Optional[str] = None
    source: str = "system"            # system = 本系統建立；adopted = 接管的外部部位
    entry_costs: float = 0.0
    last_price: Optional[float] = None

    def unrealized(self, price: Optional[float], multiplier: int) -> float:
        if price is None:
            return 0.0
        return (price - self.avg_price) * self.qty * self.side.sign * multiplier

    def to_dict(self, multiplier: int = 1) -> Dict:
        return {
            "code": self.code, "side": self.side.value, "qty": self.qty, "avg_price": round(self.avg_price, 4),
            "opened_at": self.opened_at.isoformat(timespec="seconds"), "stop": self.stop, "target": self.target,
            "strategy": self.strategy, "signal_id": self.signal_id, "source": self.source,
            "last_price": self.last_price, "unrealized": round(self.unrealized(self.last_price, multiplier), 0),
        }


@dataclass
class ClosedTrade:
    code: str
    side: Side
    qty: int
    entry_price: float
    exit_price: float
    entry_ts: datetime
    exit_ts: datetime
    gross: float
    costs: float
    strategy: str = ""
    signal_id: Optional[str] = None
    exit_reason: str = ""

    @property
    def net(self) -> float:
        return self.gross - self.costs

    def to_dict(self, trade_date) -> Dict:
        return {
            "trade_date": trade_date.isoformat(), "code": self.code, "side": self.side.value, "qty": self.qty,
            "entry_price": self.entry_price, "exit_price": self.exit_price,
            "entry_ts": self.entry_ts.isoformat(timespec="seconds"),
            "exit_ts": self.exit_ts.isoformat(timespec="seconds"), "gross": round(self.gross, 2),
            "costs": round(self.costs, 2), "net": round(self.net, 2), "strategy": self.strategy,
            "signal_id": self.signal_id, "exit_reason": self.exit_reason,
        }


def leg_fee_tax(price: float, qty: int, multiplier: int, costs: CostConfig, action: Action):
    """單邊成本（股票）：手續費買賣都收（有最低金額），證交稅只有賣出收。回傳 (手續費, 稅)。"""
    value = price * multiplier * qty
    fee = max(costs.fee_min, value * costs.fee_rate * costs.fee_discount) if qty > 0 else 0.0
    tax = value * costs.tax_rate if action is Action.SELL else 0.0
    return fee, tax


def leg_costs(price: float, qty: int, multiplier: int, costs: CostConfig, action: Action) -> float:
    fee, tax = leg_fee_tax(price, qty, multiplier, costs, action)
    return fee + tax


@dataclass
class Mismatch:
    code: str
    local: int                       # 正數多、負數空
    broker: int


class PositionBook:
    def __init__(self, costs: CostConfig):
        self.costs = costs
        self.positions: Dict[str, Position] = {}
        self.specs: Dict[str, ContractSpec] = {}
        self.realized_net = 0.0
        self.total_costs = 0.0
        self.closed: List[ClosedTrade] = []

    def reset_day(self) -> None:
        self.realized_net = 0.0
        self.total_costs = 0.0
        self.closed.clear()

    def multiplier(self, code: str) -> int:
        spec = self.specs.get(code)
        return spec.multiplier if spec else 1000

    def get(self, code: str) -> Optional[Position]:
        return self.positions.get(code)

    def open_positions(self) -> List[Position]:
        return [p for p in self.positions.values() if p.qty > 0]

    def net_qty(self, code: str) -> int:
        p = self.positions.get(code)
        return p.qty * p.side.sign if p else 0

    def apply_fill(self, code: str, action: Action, qty: int, price: float, ts: datetime,
                   strategy: str = "", signal_id: Optional[str] = None, stop: Optional[float] = None,
                   target: Optional[float] = None, exit_reason: str = "") -> List[ClosedTrade]:
        mult = self.multiplier(code)
        cost = leg_costs(price, qty, mult, self.costs, action)
        self.total_costs += cost
        pos = self.positions.get(code)
        closed: List[ClosedTrade] = []
        if pos is None or pos.qty == 0:
            side = Side.LONG if action is Action.BUY else Side.SHORT
            self.positions[code] = Position(code, side, qty, price, ts, stop, target, strategy, signal_id,
                                            entry_costs=cost, last_price=price)
            self.realized_net -= cost
            return closed
        if Action.to_open(pos.side) is action:     # 加碼（正常不會發生，風控限制每檔一筆）
            total = pos.qty + qty
            pos.avg_price = (pos.avg_price * pos.qty + price * qty) / total
            pos.qty = total
            pos.entry_costs += cost
            self.realized_net -= cost
            return closed
        closing = min(pos.qty, qty)
        entry_cost_part = pos.entry_costs * closing / pos.qty
        exit_cost_part = cost * closing / qty
        gross = (price - pos.avg_price) * closing * pos.side.sign * mult
        trade = ClosedTrade(code, pos.side, closing, pos.avg_price, price, pos.opened_at, ts, gross,
                            entry_cost_part + exit_cost_part, pos.strategy, pos.signal_id, exit_reason)
        closed.append(trade)
        self.closed.append(trade)
        self.realized_net += gross - exit_cost_part
        pos.entry_costs -= entry_cost_part
        pos.qty -= closing
        rest = qty - closing
        if pos.qty == 0:
            del self.positions[code]
        if rest > 0:                              # 反手（正常不會發生）
            side = Side.LONG if action is Action.BUY else Side.SHORT
            rest_cost = cost - exit_cost_part
            self.positions[code] = Position(code, side, rest, price, ts, entry_costs=rest_cost, last_price=price)
            self.realized_net -= rest_cost
        return closed

    def mark(self, code: str, price: float) -> None:
        p = self.positions.get(code)
        if p:
            p.last_price = price

    def unrealized_total(self) -> float:
        return sum(p.unrealized(p.last_price, self.multiplier(p.code)) for p in self.positions.values())

    def reconcile(self, broker_positions: List[BrokerPosition]) -> List[Mismatch]:
        broker = {bp.code: bp.qty * bp.side.sign for bp in broker_positions}
        codes = set(broker) | {c for c, p in self.positions.items() if p.qty}
        return [Mismatch(c, self.net_qty(c), broker.get(c, 0)) for c in sorted(codes)
                if self.net_qty(c) != broker.get(c, 0)]

    def adopt_broker(self, broker_positions: List[BrokerPosition], now: datetime, stop_pct: float) -> List[str]:
        """以券商資料為準覆蓋本地持倉。本地沒有的部位視為接管，套用預設停損。回傳被接管的代號。"""
        adopted = []
        broker = {bp.code: bp for bp in broker_positions}
        for code in list(self.positions):
            if code not in broker:
                del self.positions[code]
        for code, bp in broker.items():
            local = self.positions.get(code)
            if local is not None and local.side is bp.side:
                local.qty = bp.qty
                continue
            stop = round_to_tick(bp.avg_price * (1 - stop_pct / 100 * bp.side.sign))
            self.positions[code] = Position(code, bp.side, bp.qty, bp.avg_price, now, stop=stop,
                                            source="adopted", last_price=bp.last_price or bp.avg_price)
            adopted.append(code)
        return adopted
