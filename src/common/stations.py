import csv
from functools import lru_cache
from pathlib import Path

STATIONS_CSV = Path(__file__).resolve().parent / "reference" / "stations.csv"


@lru_cache(maxsize=1)
def load_stations() -> dict[str, str]:
    """Load station_code -> station_name mapping from reference CSV."""
    with STATIONS_CSV.open(newline="", encoding="utf-8") as handle:
        return {row["station_code"]: row["station_name"] for row in csv.DictReader(handle)}


def is_valid_station(station_code: str) -> bool:
    """Case-sensitive check against known CRS station codes."""
    return station_code in load_stations()
