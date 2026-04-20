import logging
import os
from decimal import Decimal
from typing import Dict, List

from pydantic import Field

from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import MarketDict, OrderType, PriceType, TradeType
from hummingbot.core.data_type.order_candidate import OrderCandidate
from hummingbot.core.event.events import OrderFilledEvent
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


class MyPMMConfig(StrategyV2ConfigBase):
    script_file_name: str = os.path.basename(__file__)
    controllers_config: List[str] = []
    exchange: str = Field("binance_paper_trade")
    trading_pair: str = Field("ETH-USDT")
    order_amount: Decimal = Field(Decimal("0.01"))
    bid_spread: Decimal = Field(Decimal("0.001"))
    ask_spread: Decimal = Field(Decimal("0.001"))
    order_refresh_time: int = Field(15)
    # Inventory skew: when the base-asset share of the portfolio drifts
    # above/below ``target_base_pct`` the spreads on the "wrong" side are
    # widened and the other side tightened, proportionally to how far
    # off-target we are. ``inventory_skew_multiplier=0`` disables skew.
    target_base_pct: Decimal = Field(Decimal("0.5"))
    inventory_skew_multiplier: Decimal = Field(Decimal("1.0"))

    def update_markets(self, markets: MarketDict) -> MarketDict:
        markets[self.exchange] = markets.get(self.exchange, set()) | {self.trading_pair}
        return markets


class MyPMMBot(StrategyV2Base):
    """
    Minimal Pure Market Maker.

    Places a bid and an ask around the mid-price on a single exchange, and
    refreshes them every ``order_refresh_time`` seconds. Ships with
    paper-trade defaults so it can be started without any setup:

        start --script my_pmm_bot.py
    """

    create_timestamp = 0
    price_source = PriceType.MidPrice

    def __init__(self, connectors: Dict[str, ConnectorBase], config: MyPMMConfig):
        super().__init__(connectors, config)
        self.config = config

    def on_tick(self):
        if self.create_timestamp <= self.current_timestamp:
            self.cancel_all_orders()
            proposal: List[OrderCandidate] = self.create_proposal()
            proposal_adjusted: List[OrderCandidate] = self.adjust_proposal_to_budget(proposal)
            self.place_orders(proposal_adjusted)
            self.create_timestamp = self.config.order_refresh_time + self.current_timestamp

    def _inventory_skew(self, ref_price: Decimal) -> Decimal:
        """Return a skew factor in [-1, 1].

        +1 means portfolio is fully in base (want to sell, so tighten ask /
        widen bid). -1 means fully in quote (want to buy). Scaled by
        ``inventory_skew_multiplier``.
        """
        base, quote = self.config.trading_pair.split("-")
        connector = self.connectors[self.config.exchange]
        base_bal = connector.get_balance(base)
        quote_bal = connector.get_balance(quote)
        total_value = base_bal * ref_price + quote_bal
        if total_value <= 0:
            return Decimal("0")
        current_base_pct = (base_bal * ref_price) / total_value
        deviation = current_base_pct - self.config.target_base_pct
        # Normalize deviation to [-1, 1] using the max reachable distance
        # on each side of the target so a fully one-sided book maps to +/-1.
        if deviation >= 0:
            room = Decimal("1") - self.config.target_base_pct
        else:
            room = self.config.target_base_pct
        if room <= 0:
            return Decimal("0")
        normalized = deviation / room
        skew = normalized * self.config.inventory_skew_multiplier
        # Clamp so a multiplier > 1 can't invert the spread.
        if skew > 1:
            return Decimal("1")
        if skew < -1:
            return Decimal("-1")
        return skew

    def create_proposal(self) -> List[OrderCandidate]:
        ref_price = self.connectors[self.config.exchange].get_price_by_type(
            self.config.trading_pair, self.price_source
        )
        skew = self._inventory_skew(ref_price)
        bid_spread = self.config.bid_spread * (Decimal("1") + skew)
        ask_spread = self.config.ask_spread * (Decimal("1") - skew)
        buy_price = ref_price * (Decimal("1") - bid_spread)
        sell_price = ref_price * (Decimal("1") + ask_spread)

        buy_order = OrderCandidate(
            trading_pair=self.config.trading_pair,
            is_maker=True,
            order_type=OrderType.LIMIT,
            order_side=TradeType.BUY,
            amount=self.config.order_amount,
            price=buy_price,
        )
        sell_order = OrderCandidate(
            trading_pair=self.config.trading_pair,
            is_maker=True,
            order_type=OrderType.LIMIT,
            order_side=TradeType.SELL,
            amount=self.config.order_amount,
            price=sell_price,
        )
        return [buy_order, sell_order]

    def adjust_proposal_to_budget(self, proposal: List[OrderCandidate]) -> List[OrderCandidate]:
        return self.connectors[self.config.exchange].budget_checker.adjust_candidates(
            proposal, all_or_none=True
        )

    def place_orders(self, proposal: List[OrderCandidate]) -> None:
        for order in proposal:
            self.place_order(connector_name=self.config.exchange, order=order)

    def place_order(self, connector_name: str, order: OrderCandidate):
        if order.order_side == TradeType.SELL:
            self.sell(
                connector_name=connector_name,
                trading_pair=order.trading_pair,
                amount=order.amount,
                order_type=order.order_type,
                price=order.price,
            )
        else:
            self.buy(
                connector_name=connector_name,
                trading_pair=order.trading_pair,
                amount=order.amount,
                order_type=order.order_type,
                price=order.price,
            )

    def cancel_all_orders(self):
        for order in self.get_active_orders(connector_name=self.config.exchange):
            self.cancel(self.config.exchange, order.trading_pair, order.client_order_id)

    def did_fill_order(self, event: OrderFilledEvent):
        msg = (
            f"{event.trade_type.name} {round(event.amount, 4)} {event.trading_pair} "
            f"{self.config.exchange} at {round(event.price, 2)}"
        )
        self.log_with_clock(logging.INFO, msg)
        self.notify_hb_app_with_timestamp(msg)

    def format_status(self) -> str:
        if not self.ready_to_trade:
            return "Market connectors are not ready."

        lines: List[str] = []
        connector = self.connectors[self.config.exchange]
        mid_price = connector.get_price_by_type(self.config.trading_pair, PriceType.MidPrice)
        skew = self._inventory_skew(mid_price)
        bid_spread = self.config.bid_spread * (Decimal("1") + skew)
        ask_spread = self.config.ask_spread * (Decimal("1") - skew)
        buy_quote = mid_price * (Decimal("1") - bid_spread)
        sell_quote = mid_price * (Decimal("1") + ask_spread)
        seconds_to_refresh = max(0, int(self.create_timestamp - self.current_timestamp))
        active_orders = self.get_active_orders(connector_name=self.config.exchange)

        base, quote = self.config.trading_pair.split("-")
        base_bal = connector.get_balance(base)
        quote_bal = connector.get_balance(quote)
        total_value = base_bal * mid_price + quote_bal
        base_pct = (base_bal * mid_price) / total_value if total_value > 0 else Decimal("0")

        lines.append(f"  Exchange: {self.config.exchange}  Pair: {self.config.trading_pair}")
        lines.append(f"  Mid price: {mid_price:.2f}")
        lines.append(
            f"  Inventory  base: {base_bal:.4f} {base} ({base_pct * 100:.1f}%)  "
            f"quote: {quote_bal:.2f} {quote}  target: {self.config.target_base_pct * 100:.1f}%  "
            f"skew: {skew:+.3f}"
        )
        lines.append(
            f"  Quoting  bid: {buy_quote:.2f} ({bid_spread * 100:.3f}%)  "
            f"ask: {sell_quote:.2f} ({ask_spread * 100:.3f}%)"
        )
        lines.append(f"  Active orders: {len(active_orders)}  Next refresh in: {seconds_to_refresh}s")
        return "\n".join(lines)
