## Solana Wallet PnL Pipeline

This project computes **30‑day FIFO PnL** for a Solana wallet trading the **SOL/USDC** pair using data from **Dune Analytics**.

The pipeline has three stages:

1. **Fetch trades** from Dune → `wallet_trades.csv`
2. **Deduplicate multi‑leg routes** → `wallet_trades_clean.csv`
3. **Run FIFO PnL** → console report + `pnl_report.csv`

---

### 1. Setup

- **Python version**: 3.11+ recommended  
- **Install dependencies**:

```bash
pip install -r requirements.txt
```

- **Configure Dune API key**:
  - Copy `.env.example` to `.env`
  - Fill in your key:

```bash
cp .env.example .env
echo "DUNE_API_KEY=your_api_key_here" >> .env  # or edit manually
```

You can find your key in your Dune account settings.

---

### 2. Fetch trade history from Dune

Script: `fetch_trades.py`

- Make sure the **query ID** in `fetch_trades.py` matches your Dune SQL query.
- Run the query once on dune.com so cached results exist.
- Then run:

```bash
python fetch_trades.py
```

Output:

- `wallet_trades.csv` – raw trade history from Dune
- Console summary of rows, volume, date range, and DEXes

---

### 3. Deduplicate multi‑leg Jupiter routes

Script: `deduplicate.py`

This script collapses multiple rows with the same `tx_id` (e.g. Jupiter split routes across several pools) into a single wallet‑level trade.

Run:

```bash
python deduplicate.py
```

Output:

- `wallet_trades_clean.csv` – deduplicated, chronologically sorted trades
- Console stats on how many rows were collapsed, arb detection, and volume

---

### 4. Compute FIFO PnL

Script: `pnl.py`

This script:

- Builds a **FIFO lot queue** from BUY trades
- Consumes lots on SELL trades to compute **realized PnL**
- Marks remaining lots to current price for **unrealized PnL**
- Writes a per‑event audit trail to CSV

Run:

```bash
python pnl.py
```

Outputs:

- `pnl_report.csv` – realized PnL audit log (each SELL vs. consumed BUY lot)
- Console report with:
  - Buy/sell counts and volumes
  - Realized PnL (FIFO)
  - Unrealized PnL on remaining SOL
  - Estimated fees
  - Net total PnL and methodology notes

---

### 5. Files overview

- `fetch_trades.py` – pulls SOL/USDC trades from Dune (`dex_solana.trades`)
- `deduplicate.py` – collapses multi‑leg Jupiter routes into single trades
- `pnl.py` – FIFO cost basis engine and PnL reporting
- `requirements.txt` – minimal dependencies (`dune-client`, `python-dotenv`)
- `.env` – your **local** secrets (not for version control)
- `.env.example` – example environment file (no secrets)

The code avoids pandas and uses the Python standard library plus `dune-client` and `python-dotenv` for a lightweight, assignment‑friendly stack.

