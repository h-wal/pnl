import csv
import os
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from dune_client.client import DuneClient


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Your Dune query ID — this is the number from the URL when you view
# your query on dune.com (e.g., dune.com/queries/6801238)
# Replace this with your actual query ID.
QUERY_ID: int = 6801275

# Output filename for the CSV export
OUTPUT_CSV: str = "wallet_trades.csv"

# Columns we expect from the Dune query — used for validation.
# If Dune returns data missing any of these, something is wrong
# (query was modified, wrong query ID, etc.)
EXPECTED_COLUMNS: set[str] = {
    "block_time",
    "tx_id",
    "direction",
    "sol_amount",
    "usdc_amount",
    "effective_price_usd",
    "amount_usd",
    "project",
}


# ---------------------------------------------------------------------------
# Core Functions
# ---------------------------------------------------------------------------

def load_api_key() -> str:
    """
    Load the Dune API key from the .env file.

    WHY a separate function: Fail-fast pattern. If the key is missing,
    we want a clear error message immediately — not a cryptic 401
    from the Dune API three function calls deep.

    HOW: python-dotenv reads .env into os.environ. We then pull
    DUNE_API_KEY and validate it's not empty.
    """
    # load_dotenv() reads the .env file from the current working directory
    # (or any parent directory) and injects key=value pairs into os.environ.
    load_dotenv()

    api_key = os.getenv("DUNE_API_KEY")

    if not api_key:
        print("ERROR: DUNE_API_KEY not found.")
        print("Create a .env file in your project root with:")
        print("  DUNE_API_KEY=your_api_key_here")
        print("")
        print("Get your API key from: dune.com → Settings → API")
        sys.exit(1)

    return api_key


def fetch_from_dune(api_key: str, query_id: int) -> list[dict]:
    """
    Fetch the latest cached results for a Dune query.

    WHY get_latest_result() instead of run_query():
        - run_query() re-executes the SQL on Dune's engine, which costs
          more credits, takes 30-90 seconds, and might time out.
        - get_latest_result() pulls the already-computed results instantly.
        - You control when to refresh by re-running on the Dune website.

    RETURNS: List of dicts, where each dict is one trade row.
             Keys are the SQL column names (block_time, direction, etc.)
    """
    print(f"Connecting to Dune Analytics (query ID: {query_id})...")

    # Initialize the client — it handles auth headers and base URL internally.
    dune = DuneClient(api_key)

    # Fetch the cached results. This is an HTTP GET, not a query execution.
    # If the query has never been run, this will return empty/error.
    query_result = dune.get_latest_result(query_id)

    # The result object has nested structure:
    #   query_result.result.rows → list of dicts (the actual data)
    #   query_result.result.metadata → column info, row count, etc.
    rows = query_result.result.rows

    if not rows:
        print("WARNING: Query returned 0 rows.")
        print("Possible causes:")
        print("  - You haven't run the query on dune.com yet")
        print("  - The wallet address in the query has no SOL/USDC trades")
        print("  - The 30-day window has no matching trades")
        sys.exit(1)

    print(f"Fetched {len(rows)} trade records from Dune.")
    return rows


def validate_data(rows: list[dict]) -> None:
    """
    Validate that the fetched data has the columns we expect.

    WHY: If someone modifies the Dune SQL query and removes or renames
    a column, the PnL calculator will silently produce wrong results
    (KeyError or worse — zero values). Catching this at the fetch stage
    prevents downstream debugging nightmares.

    HOW: Check the first row's keys against our expected column set.
    """
    actual_columns = set(rows[0].keys())
    missing = EXPECTED_COLUMNS - actual_columns

    if missing:
        print(f"ERROR: Missing expected columns in Dune results: {missing}")
        print(f"Available columns: {sorted(actual_columns)}")
        print("Check your Dune SQL query — it may have been modified.")
        sys.exit(1)

    print(f"Data validation passed. Columns: {sorted(actual_columns)}")


def save_to_csv(rows: list[dict], output_path: str) -> None:
    """
    Save the trade data to a local CSV file.

    WHY save locally:
        - Avoids hitting the Dune API every time we tweak PnL logic.
        - Creates an auditable snapshot of the exact data used for analysis.
        - The PnL calculator reads from this CSV, decoupling data fetch
          from computation (separation of concerns).

    HOW: Python's built-in csv.DictWriter handles the serialization.
         We use the first row's keys as the header, preserving Dune's
         column ordering.
    """
    if not rows:
        print("No data to save.")
        return

    # Use the first row's keys as CSV headers — preserves column order
    # from the Dune query's SELECT clause.
    fieldnames = list(rows[0].keys())

    output = Path(output_path)
    with output.open("w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    # Report file size for sanity check — a few KB is normal for
    # hundreds of trades, MB would suggest something is off.
    file_size_kb = output.stat().st_size / 1024
    print(f"Saved {len(rows)} rows to {output_path} ({file_size_kb:.1f} KB)")


def print_summary(rows: list[dict]) -> None:
    """
    Print a quick summary of the fetched data for sanity-checking.

    WHY: Before running a full PnL calculation, you want to eyeball the
    data — are the dates reasonable? Are there both buys and sells?
    Is the volume in the right ballpark? Catching data issues here
    saves hours of debugging in the PnL calculator.
    """
    buy_count = sum(1 for r in rows if r.get("direction") == "BUY")
    sell_count = sum(1 for r in rows if r.get("direction") == "SELL")

    # Sum USD volume — amount_usd comes as float from Dune
    total_volume = sum(float(r.get("amount_usd", 0) or 0) for r in rows)

    # Extract unique DEXes used
    dexes = set(r.get("project", "unknown") for r in rows)

    # Date range
    timestamps = [r.get("block_time", "") for r in rows if r.get("block_time")]
    first_trade = min(timestamps) if timestamps else "N/A"
    last_trade = max(timestamps) if timestamps else "N/A"

    print("\n" + "=" * 60)
    print("TRADE DATA SUMMARY")
    print("=" * 60)
    print(f"  Total trades:    {len(rows)}")
    print(f"  Buy trades:      {buy_count}")
    print(f"  Sell trades:     {sell_count}")
    print(f"  Total volume:    ${total_volume:,.2f}")
    print(f"  DEXes used:      {', '.join(sorted(dexes))}")
    print(f"  First trade:     {first_trade}")
    print(f"  Last trade:      {last_trade}")
    print("=" * 60)

    # Quick sanity warnings
    if buy_count == 0:
        print("  ⚠ WARNING: No BUY trades found — PnL will have no cost basis!")
    if sell_count == 0:
        print("  ⚠ WARNING: No SELL trades found — all PnL will be unrealized.")
    if total_volume < 1000:
        print("  ⚠ WARNING: Very low volume — check if the correct wallet was queried.")


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

def main() -> None:
    """
    Orchestrates the full data fetch pipeline:
        Load API key → Fetch from Dune → Validate → Save CSV → Print summary

    WHY this structure: Each step is a separate function with a single
    responsibility. If any step fails, the error message tells you exactly
    which stage broke and why. This is the "fail-fast, fail-loud" principle
    that makes production code debuggable.
    """
    print("Solana SOL/USDC Trade Fetcher")
    print("-" * 40)

    # Step 1: Secure API key loading
    api_key = load_api_key()

    # Step 2: Fetch cached query results from Dune
    rows = fetch_from_dune(api_key, QUERY_ID)

    # Step 3: Validate column structure
    validate_data(rows)

    # Step 4: Persist to local CSV
    save_to_csv(rows, OUTPUT_CSV)

    # Step 5: Quick sanity check
    print_summary(rows)

    print(f"\nDone. Next step: run the PnL calculator on '{OUTPUT_CSV}'")


# Standard Python entry point guard.
# WHY: Allows this module to be imported without auto-executing main().
# Other scripts (like the PnL calculator) could import fetch_from_dune()
# directly if needed.
if __name__ == "__main__":
    main()
