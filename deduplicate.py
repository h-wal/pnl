import csv
import sys
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Input: raw Dune export from fetch_trades.py
INPUT_CSV: str = "wallet_trades.csv"

# Output: cleaned, deduplicated trade history
OUTPUT_CSV: str = "wallet_trades_clean.csv"


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------

def safe_decimal(value: str | None) -> Decimal:
    """
    Safely convert a string to Decimal, returning 0 for None/empty/invalid.

    WHY Decimal instead of float:
        float(0.1) + float(0.2) = 0.30000000000000004
        Decimal('0.1') + Decimal('0.2') = Decimal('0.3')

    For financial calculations, even tiny rounding errors compound across
    185K+ trades and produce meaningfully wrong PnL. Decimal avoids this
    entirely by representing numbers exactly as written.
    """
    if value is None or value == "" or value == "None":
        return Decimal("0")
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal("0")


def load_trades(filepath: str) -> list[dict]:
    """
    Load the raw trade CSV into a list of dicts.

    WHY csv.DictReader over pandas:
        - Zero external dependencies (assignment prefers minimal tooling)
        - Explicit control over type conversion (we want Decimal, not float)
        - Memory efficient for sequential processing
        - DictReader gives us column-name access (row["sol_amount"])
          without hardcoding column indices
    """
    path = Path(filepath)
    if not path.exists():
        print(f"ERROR: Input file '{filepath}' not found.")
        print(f"Run fetch_trades.py first to download data from Dune.")
        sys.exit(1)

    with path.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    print(f"Loaded {len(rows)} rows from {filepath}")
    return rows


def group_by_tx_id(rows: list[dict]) -> dict[str, list[dict]]:
    """
    Group all rows by their tx_id (transaction signature).

    WHY defaultdict(list):
        Cleaner than checking if key exists. For each row, we just append —
        single-leg trades get a list of length 1, multi-leg trades get 2-3+.
        This naturally handles both cases without branching logic.

    RETURNS:
        Dict mapping tx_id → list of rows sharing that tx_id.
        Most entries will have exactly 1 row (single-leg trades).
        ~5,189 entries will have 2+ rows (Jupiter split routes).
    """
    groups: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        tx_id = row.get("tx_id", "")
        if tx_id:
            groups[tx_id].append(row)

    return dict(groups)


def collapse_group(tx_id: str, legs: list[dict]) -> dict | None:
    """
    Collapse multiple swap legs (sharing the same tx_id) into one trade.

    WHY this logic:
        A Jupiter split-route sends portions of the same swap to different
        pools atomically. From the wallet's perspective, it's one trade.
        We sum the token amounts to reconstruct the wallet-level view.

        For mixed-direction transactions (arb trades), we NET the amounts:
        - Sum all SOL bought, sum all SOL sold → net_sol = bought - sold
        - Sum all USDC bought, sum all USDC sold → net_usdc = bought - sold
        - If net_sol > 0: wallet net-acquired SOL → direction = BUY
        - If net_sol < 0: wallet net-disposed SOL → direction = SELL
        - If net_sol ≈ 0: the trade was a pure arb with negligible net
          position change → we still record it with the USDC profit

    PARAMS:
        tx_id: The transaction signature (used for audit trail)
        legs:  List of 1+ rows from Dune, all sharing this tx_id

    RETURNS:
        A single dict representing the collapsed trade, or None if
        the net amounts are effectively zero (dust-level arb).
    """
    directions = set(leg.get("direction", "") for leg in legs)
    directions.discard("")
    directions.discard("None")
    directions.discard(None)

    is_mixed = len(directions) > 1

    if is_mixed:
        # --- NETTING LOGIC for mixed-direction (arb) transactions ---
        #
        # HOW arb shows up in Dune data:
        #   Leg 1: BUY  — wallet buys  10 SOL, spends 1400 USDC (pool A, cheaper)
        #   Leg 2: SELL — wallet sells 10 SOL, receives 1405 USDC (pool B, pricier)
        #   Net effect: 0 SOL change, +5 USDC profit
        #
        # We compute the net SOL and USDC flow across all legs.
        # "Bought" means the wallet received it, "Sold" means the wallet sent it.

        # SOL flow: sum SOL received from BUY legs, subtract SOL sent in SELL legs
        sol_bought = sum(
            safe_decimal(leg.get("sol_amount"))
            for leg in legs if leg.get("direction") == "BUY"
        )
        sol_sold = sum(
            safe_decimal(leg.get("sol_amount"))
            for leg in legs if leg.get("direction") == "SELL"
        )
        net_sol = sol_bought - sol_sold

        # USDC flow: BUY legs spend USDC (outflow), SELL legs receive USDC (inflow)
        usdc_spent = sum(
            safe_decimal(leg.get("usdc_amount"))
            for leg in legs if leg.get("direction") == "BUY"
        )
        usdc_received = sum(
            safe_decimal(leg.get("usdc_amount"))
            for leg in legs if leg.get("direction") == "SELL"
        )
        net_usdc = usdc_received - usdc_spent

        # Determine net direction from the wallet's perspective
        # Use absolute value to get the actual amounts for the collapsed trade
        if net_sol > Decimal("0.000001"):
            # Wallet net-acquired SOL → this is effectively a BUY
            direction = "BUY"
            total_sol = net_sol
            total_usdc = abs(net_usdc)  # How much USDC it cost net
        elif net_sol < Decimal("-0.000001"):
            # Wallet net-disposed SOL → this is effectively a SELL
            direction = "SELL"
            total_sol = abs(net_sol)
            total_usdc = abs(net_usdc)  # How much USDC received net
        else:
            # Net SOL is ~0 → pure arb, wallet gained USDC without SOL exposure change.
            # We record this as a SELL of 0 SOL with USDC profit, so the PnL
            # calculator captures the USDC inflow. If net_usdc is also ~0, skip.
            if abs(net_usdc) < Decimal("0.01"):
                # Dust-level arb — not worth recording
                return None
            # Record as a zero-SOL "SELL" that captured USDC profit.
            # The FIFO calculator won't consume any lots (sol_amount = 0)
            # but the USDC inflow gets counted in total realized PnL.
            direction = "SELL"
            total_sol = Decimal("0")
            total_usdc = abs(net_usdc)

        # USD volume: sum all legs' amount_usd for the total notional
        total_usd = sum(safe_decimal(leg.get("amount_usd")) for leg in legs)

        # Effective price for arb: use net amounts
        if total_sol > 0:
            effective_price = total_usdc / total_sol
        else:
            effective_price = Decimal("0")

    else:
        # --- STANDARD LOGIC for same-direction legs (split routing) ---
        direction = directions.pop()

        # Sum amounts across all legs
        total_sol = sum(safe_decimal(leg.get("sol_amount")) for leg in legs)
        total_usdc = sum(safe_decimal(leg.get("usdc_amount")) for leg in legs)
        total_usd = sum(safe_decimal(leg.get("amount_usd")) for leg in legs)

        # Recalculate effective price from summed amounts
        if total_sol > 0:
            effective_price = total_usdc / total_sol
        else:
            effective_price = Decimal("0")

    # --- Merge DEX names ---
    # Collect all unique DEXes this trade routed through.
    # Single-leg: just "raydium"
    # Multi-leg:  "raydium, meteora" (shows Jupiter split routing)
    projects = sorted(set(leg.get("project", "unknown") for leg in legs))
    merged_project = ", ".join(projects)

    # --- Take metadata from the first leg ---
    # block_time, block_date are identical across legs of the same tx.
    # token symbols are also the same (all legs are SOL <-> USDC).
    first_leg = legs[0]

    return {
        "block_time": first_leg.get("block_time", ""),
        "block_date": first_leg.get("block_date", ""),
        "tx_id": tx_id,
        "project": merged_project,
        "direction": direction,
        "sol_amount": str(total_sol),
        "usdc_amount": str(total_usdc),
        "effective_price_usd": str(effective_price),
        "amount_usd": str(total_usd),
        "num_legs": str(len(legs)),
        "is_arb": str(is_mixed),  # Flag arb trades for analysis
    }


def save_clean_csv(trades: list[dict], filepath: str) -> None:
    """
    Write the deduplicated trades to a new CSV.

    WHY a new file instead of overwriting:
        - Preserves the original Dune export for auditing
        - If the deduplication logic has a bug, you don't lose raw data
        - You can diff the two files to verify correctness
    """
    if not trades:
        print("ERROR: No trades to save after deduplication.")
        sys.exit(1)

    fieldnames = list(trades[0].keys())
    output = Path(filepath)

    with output.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(trades)

    file_size_kb = output.stat().st_size / 1024
    print(f"Saved {len(trades)} trades to {filepath} ({file_size_kb:.1f} KB)")


def print_stats(raw_count: int, clean_trades: list[dict]) -> None:
    """
    Print before/after comparison for sanity checking.

    WHY: You want to confirm that deduplication did what you expected.
    If too many rows were dropped (>10%), something might be wrong.
    If zero rows were dropped, the raw data might already be clean
    (or the grouping logic isn't working).
    """
    clean_count = len(clean_trades)
    removed = raw_count - clean_count
    pct_removed = (removed / raw_count * 100) if raw_count > 0 else 0

    # Count multi-leg trades and arb trades
    multi_leg = sum(1 for t in clean_trades if int(t.get("num_legs", 1)) > 1)
    arb_count = sum(1 for t in clean_trades if t.get("is_arb") == "True")

    # Direction breakdown
    buy_count = sum(1 for t in clean_trades if t["direction"] == "BUY")
    sell_count = sum(1 for t in clean_trades if t["direction"] == "SELL")

    # Volume
    total_vol = sum(safe_decimal(t["amount_usd"]) for t in clean_trades)

    print("\n" + "=" * 60)
    print("DEDUPLICATION RESULTS")
    print("=" * 60)
    print(f"  Raw rows (input):        {raw_count:,}")
    print(f"  Unique trades (output):  {clean_count:,}")
    print(f"  Rows collapsed:          {removed:,} ({pct_removed:.2f}%)")
    print(f"  Multi-leg trades:        {multi_leg:,}")
    print(f"  Arb trades (netted):     {arb_count:,}")
    print(f"  Buy trades:              {buy_count:,}")
    print(f"  Sell trades:             {sell_count:,}")
    print(f"  Total volume (USD):      ${total_vol:,.2f}")
    print("=" * 60)

    # Sanity warnings
    if pct_removed > 10:
        print("  WARNING: >10% of rows removed — verify grouping logic.")
    if pct_removed == 0:
        print("  NOTE: No duplicates found — data may already be clean.")


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    Full deduplication pipeline:
        Load CSV → Group by tx_id → Collapse groups → Save → Report stats

    Each step is a separate function following single-responsibility principle.
    If any step fails, the error tells you exactly which stage broke.
    """
    print("Trade Deduplicator — Collapsing Jupiter Split Routes")
    print("-" * 50)

    # Step 1: Load raw data
    raw_rows = load_trades(INPUT_CSV)
    raw_count = len(raw_rows)

    # Step 2: Group by transaction ID
    groups = group_by_tx_id(raw_rows)
    print(f"Found {len(groups):,} unique transaction IDs")

    # Step 3: Collapse each group into a single trade
    clean_trades: list[dict] = []
    dust_skipped = 0

    for tx_id, legs in groups.items():
        collapsed = collapse_group(tx_id, legs)
        if collapsed is not None:
            clean_trades.append(collapsed)
        else:
            dust_skipped += 1

    if dust_skipped > 0:
        print(f"Skipped {dust_skipped} dust-level arb transactions (net ≈ $0)")

    # Step 4: Sort by block_time ascending (critical for FIFO)
    clean_trades.sort(key=lambda t: t["block_time"])

    # Step 5: Save to new CSV
    save_clean_csv(clean_trades, OUTPUT_CSV)

    # Step 6: Print comparison stats
    print_stats(raw_count, clean_trades)

    print(f"\nDone. Next step: run FIFO PnL calculator on '{OUTPUT_CSV}'")


if __name__ == "__main__":
    main()
