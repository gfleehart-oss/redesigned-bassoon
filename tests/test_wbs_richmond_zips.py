from pathlib import Path

from web.wbs import load_wbs

RATES = Path(__file__).resolve().parent.parent / "config" / "wbs_rates.json"


def test_close_in_richmond_zips_take_the_local_rate():
    fleet = load_wbs(str(RATES)).fleet
    for zip_code in ("23227", "23228", "23230", "23231"):
        assert fleet[zip_code] == ("Richmond City Local", 75)
    for zip_code in ("23229", "23233", "23238"):
        assert fleet[zip_code] == ("Central Virginia", 150)
