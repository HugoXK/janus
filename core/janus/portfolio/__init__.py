"""Paper portfolio: sizing, append-only ledger, rebalancing, and limits (#65).

Nothing in this package talks to a broker or executes an order. The portfolio
is a record of decisions and a replay of events, and every read path is bounded
by an explicit ``as_of``.
"""

from .ledger import (
    PortfolioError,
    PortfolioIntegrityError,
    PortfolioLedger,
    PortfolioNotFound,
    PortfolioState,
    Position,
)
from .limits import LimitError, LimitReport, PortfolioLimits, check_limits
from .rebalance import RebalanceError, RebalancePlan, plan_rebalance
from .sizing import PositionSize, SizingError, size_position

__all__ = [
    "LimitError",
    "LimitReport",
    "PortfolioError",
    "PortfolioIntegrityError",
    "PortfolioLedger",
    "PortfolioLimits",
    "PortfolioNotFound",
    "PortfolioState",
    "PositionSize",
    "Position",
    "RebalanceError",
    "RebalancePlan",
    "SizingError",
    "check_limits",
    "plan_rebalance",
    "size_position",
]
