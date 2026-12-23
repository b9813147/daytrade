import sys
from datetime import date, datetime, time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import ROOT, WatchItem, load_settings  # noqa: E402
from app.core.models import Bar, ContractSpec  # noqa: E402
from app.db.store import Store  # noqa: E402

DAY = date(2027, 1, 5)          # 週二


@pytest.fixture
def settings(tmp_path):
    s = load_settings(ROOT / "config" / "settings.example.yaml")
    s.data_dir = str(tmp_path / "data")
    s.watchlist = [WatchItem("AAAR1", "", 100), WatchItem("BBBR1", "", 100)]
    s.risk.min_volume_5m = 1
    s.risk.min_best_level_qty = 1
    s.market.record_ticks = False
    return s


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "t.db")
    yield st
    st.close()


def at(h, m, s=0, day=DAY):
    return datetime.combine(day, time(h, m, s))


def bar(code, h, m, o, hi, lo, c, v, day=DAY):
    return Bar(code, at(h, m, day=day), o, hi, lo, c, v)


def spec(code="AAAR1", mult=100, ref=500.0):
    from app.core.prices import limit_prices
    up, down = limit_prices(ref)
    return ContractSpec(code, code, mult, ref, up, down)
