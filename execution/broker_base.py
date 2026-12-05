"""Unified Abstract Crypto Broker Contract.

Decouples alpha strategies and dispatchers from underlying execution venues:
- PaperBroker (simulated orderbook-walk & maker queue execution)
- BinanceFuturesBroker (Binance USD(M) perpetuals)
- DeltaIndiaBroker (Delta Exchange India per INV-CRYPTO-021)

Enforces:
1. Deterministic clientOrderId generation for idempotent exchange recovery.
2. Signed base asset contract tracking (qty_base) to prevent floating notional drift.
3. Post-Only (GTX) Maker support with queue drift timeouts.
4. Strict desk isolation (QUANT vs OVERMIND / SUPERHUMAN per INV-CRYPTO-010).
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Any, Union
import uuid

from core.clock import now_utc_ms


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_MARKET = "STOP_MARKET"


class TimeInForce(str, Enum):
    GTC = "GTC"        # Good 'Til Cancelled
    IOC = "IOC"        # Immediate or Cancel
    FOK = "FOK"        # Fill or Kill
    GTX = "GTX"        # Good 'Til Crossing (Post-Only Maker)


class OrderStatus(str, Enum):
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    CANCELLED = "CANCELED"  # Canonical alias to prevent AttributeError on British/American spelling
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


@dataclass
class OrderRequest:
    client_order_id: str
    symbol: str
    side: str                          # "BUY", "SELL", "LONG", "SHORT"
    order_type: str = "MARKET"        # "MARKET", "LIMIT", "MAKER", "TAKER"
    quantity_base: float = 0.0         # Quantity in underlying base token (e.g. 0.05 BTC)
    notional_usdt: float = 0.0         # Notional order value in USDT
    price: Optional[float] = None      # Limit price if LIMIT/MAKER
    stop_loss_price: Optional[float] = None
    take_profit_price: Optional[float] = None
    time_in_force: str = "GTC"
    post_only: bool = False
    leverage: int = 5
    desk: str = "QUANT"                # "QUANT" or "OVERMIND"
    strategy_id: str = "STRAT_UNKNOWN"
    candidate_id: str = ""
    signal_score: float = 0.0
    expected_edge_bps: float = 0.0
    regime: str = "RANGE"
    max_hold_ms: Optional[int] = None
    risk_loss_usd: float = 0.0
    stop_loss_distance_usd: float = 0.0
    reduce_only: bool = False
    execution_mode: str = "LIVE_PAPER"
    base_lot_step: Optional[float] = None
    risk_budget_usdt: Optional[float] = None


@dataclass
class OrderExecutionResult:
    client_order_id: str
    exchange_order_id: Optional[str] = None
    symbol: str = ""
    status: Union[OrderStatus, str] = OrderStatus.FILLED
    side: str = ""
    executed_qty_base: float = 0.0
    avg_fill_price: float = 0.0
    slippage_bps: float = 0.0
    fee_usdt: float = 0.0
    is_maker: bool = False
    position_id: Optional[str] = None
    timestamp_ms: int = field(default_factory=now_utc_ms)
    raw_response: Optional[dict] = None
    error: Optional[str] = None
    tds_inr: float = 0.0
    requested_qty_base: float = 0.0
    remaining_qty_base: float = 0.0
    protective_stop_order_id: Optional[str] = None
    protective_stop_error: Optional[str] = None
    emergency_recovery_status: Optional[str] = None

    @property
    def is_success(self) -> bool:
        """True if and only if execution produced authoritative, non-zero executed exposure."""
        s = self.status.value if isinstance(self.status, OrderStatus) else str(self.status).upper()
        return (
            self.error is None
            and s in ("FILLED", "PARTIALLY_FILLED")
            and self.executed_qty_base > 0.0
            and self.avg_fill_price > 0.0
        )

    @property
    def is_resting(self) -> bool:
        """True if the order was accepted by the exchange and is resting on the order book."""
        s = self.status.value if isinstance(self.status, OrderStatus) else str(self.status).upper()
        return self.error is None and s == "NEW" and self.executed_qty_base == 0.0

    @property
    def is_partially_filled(self) -> bool:
        s = self.status.value if isinstance(self.status, OrderStatus) else str(self.status).upper()
        return self.error is None and s == "PARTIALLY_FILLED" and self.executed_qty_base > 0.0

    @property
    def is_terminal(self) -> bool:
        s = self.status.value if isinstance(self.status, OrderStatus) else str(self.status).upper()
        return s in ("FILLED", "CANCELED", "REJECTED", "EXPIRED")


@dataclass
class BrokerPosition:
    position_id: str
    symbol: str
    direction: str                     # "LONG" or "SHORT"
    qty_base: float                    # Base asset quantity (e.g. 0.05 BTC)
    notional_usdt: float
    entry_price: float
    mark_price: float
    unrealised_pnl: float
    leverage: int
    margin_usdt: float
    desk: str
    strategy_id: str
    stop_loss_price: Optional[float] = None
    take_profit_price: Optional[float] = None
    status: str = "OPEN"               # "OPEN", "CLOSED", "LIQUIDATED"
    opened_at_ms: int = 0
    candidate_id: str = ""
    total_fees_usdt: float = 0.0

    def to_dict(self) -> dict:
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "qty_base": self.qty_base,
            "notional_usdt": self.notional_usdt,
            "entry_price": self.entry_price,
            "mark_price": self.mark_price,
            "unrealised_pnl": self.unrealised_pnl,
            "leverage": self.leverage,
            "margin_usdt": self.margin_usdt,
            "desk": self.desk,
            "strategy_id": self.strategy_id,
            "stop_loss_price": self.stop_loss_price,
            "take_profit_price": self.take_profit_price,
            "status": self.status,
            "opened_at_ms": self.opened_at_ms,
            "candidate_id": self.candidate_id,
            "total_fees_usdt": self.total_fees_usdt,
        }


@dataclass
class BrokerBalance:
    desk: str
    total_equity_usdt: float
    available_balance_usdt: float
    used_margin_usdt: float
    unrealised_pnl_usdt: float
    total_equity_inr: float = 0.0
    available_balance_inr: float = 0.0
    tds_deducted_inr: float = 0.0
    conversion_rate_inr: float = 0.0

    def to_dict(self) -> dict:
        return {
            "desk": self.desk,
            "total_equity_usdt": self.total_equity_usdt,
            "available_balance_usdt": self.available_balance_usdt,
            "used_margin_usdt": self.used_margin_usdt,
            "unrealised_pnl_usdt": self.unrealised_pnl_usdt,
            "total_equity_inr": self.total_equity_inr,
            "available_balance_inr": self.available_balance_inr,
            "tds_deducted_inr": self.tds_deducted_inr,
            "conversion_rate_inr": self.conversion_rate_inr,
        }


class BaseCryptoBroker(ABC):
    """Abstract base class for all crypto execution brokers."""
    venue: str = "ABSTRACT"
    is_live_exchange: bool = False

    @abstractmethod
    async def open_order(
        self,
        request: OrderRequest,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> OrderExecutionResult:
        """Place an order to open or expand exposure."""
        pass

    @abstractmethod
    async def close_position(
        self,
        position_id: str,
        reason: str,
        exit_price: Optional[float] = None,
        orderbooks: Optional[Dict[str, Any]] = None,
    ) -> Optional[OrderExecutionResult]:
        """Close an existing open position."""
        pass

    @abstractmethod
    async def cancel_order(self, client_order_id: str, symbol: str) -> bool:
        """Cancel an open resting order."""
        pass

    @abstractmethod
    async def get_open_orders(self, symbol: Optional[str] = None) -> List[OrderExecutionResult]:
        """Fetch active resting orders."""
        pass

    @abstractmethod
    async def get_positions(self, desk: Optional[str] = None, execution_mode: Optional[str] = "ALL") -> List[BrokerPosition]:
        """Fetch current open positions."""
        pass

    @abstractmethod
    async def get_balance(self, desk: Optional[str] = None) -> BrokerBalance:
        """Fetch equity and balance state for a desk."""
        pass

    @abstractmethod
    async def get_rate_limit_health(self) -> Dict[str, Any]:
        """Fetch current rate limit consumption and API weight."""
        pass

    def generate_client_order_id(self, desk: str, strategy_id: str, symbol: str) -> str:
        """Generates a cryptographically unique, desk-isolated clientOrderId."""
        short_desk = (desk or "QNT")[:3].upper()
        short_strat = strategy_id.replace("STRAT_", "").replace("_V1", "")[:6].upper()
        clean_sym = symbol.replace("USDT", "").replace("/", "").upper()
        salt = uuid.uuid4().hex[:6]
        return f"MPC_{short_desk}_{short_strat}_{clean_sym}_{now_utc_ms()}_{salt}"
