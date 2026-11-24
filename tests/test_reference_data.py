import csv
from pathlib import Path

REFERENCE_DIR = Path(__file__).resolve().parents[1] / "src" / "common" / "reference"
EXPECTED_STATIONS = {
    "LDS": "Leeds",
    "HGT": "Harrogate",
    "SHF": "Sheffield",
    "DON": "Doncaster",
    "BNY": "Barnsley",
    "NOT": "Nottingham",
    "DBY": "Derby",
    "LEI": "Leicester",
}


def test_stations_csv_has_expected_eight_stations() -> None:
    with (REFERENCE_DIR / "stations.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == 8
    actual = {row["station_code"]: row["station_name"] for row in rows}
    assert actual == EXPECTED_STATIONS


def test_fares_csv_has_comment_and_all_symmetric_pairs() -> None:
    raw_lines = (REFERENCE_DIR / "fares.csv").read_text(encoding="utf-8").splitlines()
    assert raw_lines[0].startswith("#")
    assert "not real" in raw_lines[0].lower()

    data_lines = [line for line in raw_lines if line and not line.startswith("#")]
    rows = list(csv.DictReader(data_lines))

    expected_pairs = {
        (origin, dest)
        for origin in EXPECTED_STATIONS
        for dest in EXPECTED_STATIONS
        if origin != dest
    }
    assert len(rows) == len(expected_pairs) == 56

    fares: dict[tuple[str, str], tuple[int, int]] = {}
    for row in rows:
        origin = row["origin"]
        dest = row["destination"]
        single = int(row["single_pence"])
        day_return = int(row["day_return_pence"])

        assert row["single_pence"].isdigit()
        assert row["day_return_pence"].isdigit()
        assert 0 < single < day_return < 2 * single
        fares[(origin, dest)] = (single, day_return)

    assert set(fares) == expected_pairs
    for (origin, dest), price in fares.items():
        assert fares[(dest, origin)] == price
