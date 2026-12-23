"""績效統計：回測與實盤績效頁共用。"""
from __future__ import annotations

from typing import Dict, List


def summarize(trades: List[Dict]) -> Dict:
    nets = [float(t["net"]) for t in trades]
    if not nets:
        return {"trades": 0, "net": 0, "win_rate": 0, "profit_factor": None, "avg_net": 0, "max_drawdown": 0,
                "costs": 0, "cost_ratio": None, "days": 0}
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    peak = cum = dd = 0.0
    for n in nets:
        cum += n
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    costs = sum(float(t["costs"]) for t in trades)
    gross_abs = sum(abs(float(t["gross"])) for t in trades)
    return {
        "trades": len(nets),
        "net": round(sum(nets)),
        "win_rate": round(len(wins) / len(nets), 3),
        "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
        "avg_net": round(sum(nets) / len(nets)),
        "max_drawdown": round(dd),
        "costs": round(costs),
        "cost_ratio": round(costs / gross_abs, 3) if gross_abs else None,
        "days": len({t["trade_date"] for t in trades}),
    }
