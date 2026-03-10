import csv
import sys
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Input: deduplicated trade history from deduplicate.py
INPUT_CSV: str = "wallet_trades_clean.csv"

# Output: per-trade PnL log for audit trail
OUTPUT_CSV: str = "pnl_report.csv"

# Current SOL price for marking unrealized PnL.
# Set to None to auto-detect from the last trade's effective_price_usd.
# Override with a specific value if you have a more accurate oracle price.
CURRENT_SOL_PRICE: Optional[Decimal] = None


# ---------------------------------------------------------------------------
# Data Structures
# ---------------------------------------------------------------------------

@dataclass
class CostBasisLot:
    """
    Represents a single cost basis lot created by a BUY trade.

    WHY a dataclass: Clean, typed container with no boilerplate.
    Each BUY creates one lot. SELLs consume lots from the front (FIFO).

    FIELDS:
        sol_amount:      How much SOL remains in this lot (decreases as sells consume it)
        cost_basis:      Price per SOL paid when this lot was acquired (USDC/SOL)
        acquired_at:     Timestamp of the BUY trade (for audit trail and holding period)
        tx_id:           Transaction signature that created this lot (for audit verification)
    """
    sol_amount: Decimal
    cost_basis: Decimal  # USDC per SOL at time of purchase
    acquired_at: str
    tx_id: str


@dataclass
class RealizedTrade:
    """
    Records the realized PnL from a single SELL trade (or portion of a sell).

    WHY: The audit trail. Every dollar of realized PnL must trace back to
    a specific sell event consuming a specific cost basis lot. Without this,
    the PnL number is unverifiable.
    """
    sell_time: str
    sell_tx_id: str
    sol_amount: Decimal
    cost_basis: Decimal       # What we paid per SOL (from the consumed lot)
    sale_price: Decimal       # What we received per SOL (from the sell trade)
    realized_pnl: Decimal     # (sale_price - cost_basis) × sol_amount
    lot_acquired_at: str      # When the consumed lot was originally bought
    lot_tx_id: str            # Which BUY transaction created the consumed lot


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------

def safe_decimal(value: str | None) -> Decimal:
    """
    Safely convert a string to Decimal, returning 0 for invalid values.

    WHY Decimal: float(0.1) + float(0.2) != 0.3 in IEEE 754.
    Across 185K trades, float rounding errors compound into thousands
    of dollars of PnL error. Decimal is exact.
    """
    if value is None or value == "" or value == "None":
        return Decimal("0")
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal("0")


def load_trades(filepath: str) -> list[dict]:
    """Load the deduplicated trade CSV into a list of dicts."""
    path = Path(filepath)
    if not path.exists():
        print(f"ERROR: '{filepath}' not found.")
        print("Run deduplicate.py first.")
        sys.exit(1)

    with path.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    print(f"Loaded {len(rows):,} trades from {filepath}")
    return rows


# ---------------------------------------------------------------------------
# Core FIFO Engine
# ---------------------------------------------------------------------------

def run_fifo(trades: list[dict]) -> tuple[
    list[RealizedTrade],   # All realized trades (audit log)
    deque[CostBasisLot],   # Remaining open lots (for unrealized PnL)
    dict                   # Summary statistics
]:
    """
    Execute FIFO cost basis tracking across all trades.

    WHY deque over list:
        list.pop(0) is O(n) — shifting all elements left.
        deque.popleft() is O(1) — constant time.
        With 158K BUY lots potentially in the queue, this matters.

    HOW THE ALGORITHM WORKS:

        For each trade in chronological order:

        If BUY:
            → Create a new CostBasisLot with the SOL amount and price
            → Append it to the RIGHT side of the deque (newest lot)

        If SELL:
            → Start consuming lots from the LEFT side of the deque (oldest lot = FIFO)
            → For each consumed lot:
                realized_pnl = (sell_price - lot.cost_basis) × consumed_amount
            → If the sell is larger than the front lot, consume it entirely
              and move to the next lot. Continue until the sell is fully matched.
            → If the sell partially consumes a lot, reduce the lot's remaining
              sol_amount and leave it in the deque.

    EDGE CASES:
        - Sell larger than all remaining lots: "uncovered sell" — the wallet
          sold SOL it didn't buy through tracked trades (maybe it received
          SOL from staking, transfers, or the position predates our 30-day window).
          We record this with cost_basis = 0 (conservative: assumes free SOL).
        - Zero-SOL arb trades (is_arb with sol_amount = 0): Skip lot consumption,
          but record the USDC profit as realized PnL.

    RETURNS:
        - realized_trades: Full audit log of every lot consumption event
        - remaining_lots: Unconsumed lots (for unrealized PnL calculation)
        - stats: Summary counters for the report
    """

    # FIFO queue: lots are appended right (newest) and consumed left (oldest)
    lot_queue: deque[CostBasisLot] = deque()

    # Audit log: every realized gain/loss event
    realized_trades: list[RealizedTrade] = []

    # Running counters for the summary
    total_realized_pnl = Decimal("0")
    total_sol_bought = Decimal("0")
    total_sol_sold = Decimal("0")
    total_usdc_spent = Decimal("0")    # On buys
    total_usdc_received = Decimal("0") # From sells
    total_fees_estimate = Decimal("0")
    buy_count = 0
    sell_count = 0
    uncovered_sells = 0
    winning_sells = 0
    losing_sells = 0

    for trade in trades:
        direction = trade.get("direction", "")
        sol_amount = safe_decimal(trade.get("sol_amount"))
        usdc_amount = safe_decimal(trade.get("usdc_amount"))
        effective_price = safe_decimal(trade.get("effective_price_usd"))
        block_time = trade.get("block_time", "")
        tx_id = trade.get("tx_id", "")

        # Estimate transaction fee: ~0.000005 SOL base + ~0.0001 SOL avg priority fee
        # Conservative estimate per trade. Multiply by SOL price for USD cost.
        fee_sol = Decimal("0.000105")
        fee_usd = fee_sol * effective_price if effective_price > 0 else Decimal("0")
        total_fees_estimate += fee_usd

        if direction == "BUY":
            buy_count += 1
            total_sol_bought += sol_amount
            total_usdc_spent += usdc_amount

            # Create a new cost basis lot and add to the FIFO queue
            lot = CostBasisLot(
                sol_amount=sol_amount,
                cost_basis=effective_price,
                acquired_at=block_time,
                tx_id=tx_id,
            )
            lot_queue.append(lot)

        elif direction == "SELL":
            sell_count += 1
            total_sol_sold += sol_amount
            total_usdc_received += usdc_amount

            # Special case: zero-SOL arb trade (pure USDC profit, no SOL position change)
            if sol_amount == Decimal("0"):
                # Record the USDC profit directly — no lots consumed
                rt = RealizedTrade(
                    sell_time=block_time,
                    sell_tx_id=tx_id,
                    sol_amount=Decimal("0"),
                    cost_basis=Decimal("0"),
                    sale_price=Decimal("0"),
                    realized_pnl=usdc_amount,  # Pure arb profit
                    lot_acquired_at="N/A (arb)",
                    lot_tx_id="N/A (arb)",
                )
                realized_trades.append(rt)
                total_realized_pnl += usdc_amount
                winning_sells += 1
                continue

            # Consume lots from the front of the queue (FIFO order)
            remaining_to_sell = sol_amount
            sell_price = effective_price

            while remaining_to_sell > Decimal("0.000001"):
                if not lot_queue:
                    # No lots left — uncovered sell.
                    # This means the wallet had SOL from sources outside our
                    # tracked 30-day buy history (transfers, staking rewards,
                    # or positions opened before the tracking window).
                    # Conservative treatment: assume cost basis = 0
                    uncovered_sells += 1
                    pnl = remaining_to_sell * sell_price
                    rt = RealizedTrade(
                        sell_time=block_time,
                        sell_tx_id=tx_id,
                        sol_amount=remaining_to_sell,
                        cost_basis=Decimal("0"),
                        sale_price=sell_price,
                        realized_pnl=pnl,
                        lot_acquired_at="N/A (uncovered)",
                        lot_tx_id="N/A (uncovered)",
                    )
                    realized_trades.append(rt)
                    total_realized_pnl += pnl
                    if pnl > 0:
                        winning_sells += 1
                    else:
                        losing_sells += 1
                    remaining_to_sell = Decimal("0")
                    break

                # Peek at the oldest lot
                front_lot = lot_queue[0]

                if front_lot.sol_amount <= remaining_to_sell:
                    # Consume the entire front lot
                    consumed = front_lot.sol_amount
                    remaining_to_sell -= consumed
                    lot_queue.popleft()  # Remove consumed lot — O(1) with deque
                else:
                    # Partially consume the front lot
                    consumed = remaining_to_sell
                    front_lot.sol_amount -= consumed
                    remaining_to_sell = Decimal("0")

                # Calculate realized PnL for this lot consumption
                pnl = (sell_price - front_lot.cost_basis) * consumed

                rt = RealizedTrade(
                    sell_time=block_time,
                    sell_tx_id=tx_id,
                    sol_amount=consumed,
                    cost_basis=front_lot.cost_basis,
                    sale_price=sell_price,
                    realized_pnl=pnl,
                    lot_acquired_at=front_lot.acquired_at,
                    lot_tx_id=front_lot.tx_id,
                )
                realized_trades.append(rt)
                total_realized_pnl += pnl

                if pnl > 0:
                    winning_sells += 1
                elif pnl < 0:
                    losing_sells += 1

    # Compile summary statistics
    stats = {
        "buy_count": buy_count,
        "sell_count": sell_count,
        "total_sol_bought": total_sol_bought,
        "total_sol_sold": total_sol_sold,
        "net_sol_position": total_sol_bought - total_sol_sold,
        "total_usdc_spent": total_usdc_spent,
        "total_usdc_received": total_usdc_received,
        "total_realized_pnl": total_realized_pnl,
        "total_fees_estimate": total_fees_estimate,
        "remaining_lots": len(lot_queue),
        "uncovered_sells": uncovered_sells,
        "winning_sells": winning_sells,
        "losing_sells": losing_sells,
    }

    return realized_trades, lot_queue, stats


# ---------------------------------------------------------------------------
# Unrealized PnL Calculation
# ---------------------------------------------------------------------------

def compute_unrealized_pnl(
    lot_queue: deque[CostBasisLot],
    current_price: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """
    Mark all remaining lots to current market price.

    WHY: Realized PnL only captures closed positions. The wallet still holds
    SOL from open lots. Unrealized PnL shows the paper gain/loss on those holdings
    at the current market price. Total PnL = Realized + Unrealized.

    RETURNS: (unrealized_pnl, total_remaining_sol, total_cost_basis_usd)
    """
    total_unrealized = Decimal("0")
    total_remaining_sol = Decimal("0")
    total_cost_basis_usd = Decimal("0")

    for lot in lot_queue:
        mark_pnl = (current_price - lot.cost_basis) * lot.sol_amount
        total_unrealized += mark_pnl
        total_remaining_sol += lot.sol_amount
        total_cost_basis_usd += lot.cost_basis * lot.sol_amount

    return total_unrealized, total_remaining_sol, total_cost_basis_usd


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def save_realized_log(realized_trades: list[RealizedTrade], filepath: str) -> None:
    """
    Save the full realized PnL log to CSV for audit trail.

    WHY: This is what makes the PnL "audit-grade." Every dollar of realized
    profit traces back to a specific sell consuming a specific buy lot.
    An auditor can pick any row, look up both tx_ids on Solscan, and verify
    the amounts match.
    """
    if not realized_trades:
        print("No realized trades to save.")
        return

    fieldnames = [
        "sell_time", "sell_tx_id", "sol_amount", "cost_basis",
        "sale_price", "realized_pnl", "lot_acquired_at", "lot_tx_id",
    ]

    output = Path(filepath)
    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for rt in realized_trades:
            writer.writerow({
                "sell_time": rt.sell_time,
                "sell_tx_id": rt.sell_tx_id,
                "sol_amount": str(rt.sol_amount),
                "cost_basis": str(rt.cost_basis),
                "sale_price": str(rt.sale_price),
                "realized_pnl": str(rt.realized_pnl),
                "lot_acquired_at": rt.lot_acquired_at,
                "lot_tx_id": rt.lot_tx_id,
            })

    file_size_kb = output.stat().st_size / 1024
    print(f"Saved {len(realized_trades):,} realized trade entries to {filepath} ({file_size_kb:.1f} KB)")


def print_report(
    stats: dict,
    unrealized_pnl: Decimal,
    remaining_sol: Decimal,
    cost_basis_usd: Decimal,
    current_price: Decimal,
    total_fees: Decimal,
) -> None:
    """
    Print the full PnL report to console.

    WHY this format: Directly maps to what the assignment asks for:
    "Calculate the wallet's PnL over the last 30 days."
    Every number is traceable and the methodology is transparent.
    """
    realized = stats["total_realized_pnl"]
    net_pnl = realized + unrealized_pnl - total_fees

    # Win rate: what percentage of sell events were profitable
    total_sell_events = stats["winning_sells"] + stats["losing_sells"]
    win_rate = (
        (stats["winning_sells"] / total_sell_events * 100)
        if total_sell_events > 0 else 0
    )

    # Average cost basis of remaining position
    avg_cost_basis = (
        cost_basis_usd / remaining_sol
        if remaining_sol > 0 else Decimal("0")
    )

    print("\n" + "=" * 70)
    print("SOLANA SOL/USDC WALLET PnL REPORT — FIFO METHOD")
    print("=" * 70)

    print("\n--- TRADING ACTIVITY ---")
    print(f"  Total BUY trades:          {stats['buy_count']:,}")
    print(f"  Total SELL trades:         {stats['sell_count']:,}")
    print(f"  SOL bought:                {stats['total_sol_bought']:,.4f}")
    print(f"  SOL sold:                  {stats['total_sol_sold']:,.4f}")
    print(f"  USDC spent (on buys):      ${stats['total_usdc_spent']:,.2f}")
    print(f"  USDC received (from sells):${stats['total_usdc_received']:,.2f}")

    print("\n--- REALIZED PnL ---")
    print(f"  Realized PnL (FIFO):       ${realized:,.2f}")
    print(f"  Winning sell events:        {stats['winning_sells']:,}")
    print(f"  Losing sell events:         {stats['losing_sells']:,}")
    print(f"  Win rate:                   {win_rate:.1f}%")
    print(f"  Uncovered sells:            {stats['uncovered_sells']:,}")

    print("\n--- UNREALIZED PnL ---")
    print(f"  Remaining SOL (open lots):  {remaining_sol:,.4f}")
    print(f"  Remaining lots count:       {stats['remaining_lots']:,}")
    print(f"  Total cost basis:           ${cost_basis_usd:,.2f}")
    print(f"  Avg cost basis per SOL:     ${avg_cost_basis:,.2f}")
    print(f"  Current SOL price:          ${current_price:,.2f}")
    print(f"  Unrealized PnL:             ${unrealized_pnl:,.2f}")

    print("\n--- FEES ---")
    print(f"  Estimated tx fees (USD):    ${total_fees:,.2f}")

    print("\n--- NET PnL ---")
    print(f"  Realized PnL:               ${realized:,.2f}")
    print(f"  + Unrealized PnL:           ${unrealized_pnl:,.2f}")
    print(f"  - Estimated Fees:           ${total_fees:,.2f}")
    print(f"  ─────────────────────────────────────")
    print(f"  NET TOTAL PnL:              ${net_pnl:,.2f}")

    print("\n--- METHODOLOGY ---")
    print(f"  Cost basis method:          FIFO (First In, First Out)")
    print(f"  Data source:                Dune Analytics (dex_solana.trades)")
    print(f"  Scope:                      SOL/USDC direct swaps, all DEXes")
    print(f"  Mark-to-market price:       ${current_price:,.2f} (last trade effective price)")
    print(f"  Fee estimation:             ~0.000105 SOL per tx × SOL price at tx time")
    print("=" * 70)


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    Full PnL pipeline:
        Load trades → Run FIFO → Compute unrealized → Save audit log → Print report
    """
    print("SOL/USDC FIFO PnL Calculator")
    print("-" * 40)

    # Step 1: Load cleaned trades
    trades = load_trades(INPUT_CSV)

    # Step 2: Run FIFO cost basis engine
    print("Running FIFO cost basis calculation...")
    realized_trades, remaining_lots, stats = run_fifo(trades)
    print(f"Processed {stats['buy_count']:,} buys and {stats['sell_count']:,} sells")
    print(f"Generated {len(realized_trades):,} realized trade entries")
    print(f"Remaining open lots: {stats['remaining_lots']:,}")

    # Step 3: Determine current SOL price for unrealized PnL
    # Use the last trade's effective price as a proxy for current market price.
    # For higher accuracy, you could query a price oracle API instead.
    if CURRENT_SOL_PRICE is not None:
        current_price = CURRENT_SOL_PRICE
        print(f"Using configured SOL price: ${current_price}")
    else:
        # Auto-detect from last trade
        last_trade_price = safe_decimal(trades[-1].get("effective_price_usd"))
        if last_trade_price > 0:
            current_price = last_trade_price
            print(f"Auto-detected SOL price from last trade: ${current_price:,.2f}")
        else:
            print("WARNING: Could not determine current SOL price. Using $0.")
            print("Set CURRENT_SOL_PRICE in the script for accurate unrealized PnL.")
            current_price = Decimal("0")

    # Step 4: Compute unrealized PnL on remaining lots
    unrealized_pnl, remaining_sol, cost_basis_usd = compute_unrealized_pnl(
        remaining_lots, current_price
    )

    # Step 5: Save audit trail
    save_realized_log(realized_trades, OUTPUT_CSV)

    # Step 6: Print full report
    print_report(
        stats=stats,
        unrealized_pnl=unrealized_pnl,
        remaining_sol=remaining_sol,
        cost_basis_usd=cost_basis_usd,
        current_price=current_price,
        total_fees=stats["total_fees_estimate"],
    )

    print(f"\nAudit trail saved to '{OUTPUT_CSV}'")
    print("Done.")


if __name__ == "__main__":
    main()
