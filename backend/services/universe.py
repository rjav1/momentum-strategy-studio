import os

_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
_UNIVERSE_CSV = os.path.join(_DATA_DIR, "universe.csv")


def get_comprehensive_stock_list() -> list[str]:
    """
    Load the trading universe (NASDAQ/NYSE tickers) from data/universe.csv.
    One symbol per line under a 'symbol' header. Returns [] if the file is missing.
    """
    try:
        with open(_UNIVERSE_CSV, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f.readlines()]
        # Skip header row ("symbol")
        return [line for line in lines[1:] if line]
    except FileNotFoundError:
        return []
