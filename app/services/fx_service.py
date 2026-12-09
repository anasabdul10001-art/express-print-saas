"""US dollar purchases in euros.

Two ways, chosen by the seller:
- "invoice": the euro amount really paid, as the supplier's invoice shows it.
- "ecb": the European Central Bank's reference rate of a chosen day (the day the
  goods were bought, not the day they arrive). On days without a rate (weekend,
  holiday, today before publication) the last published one counts.

The result is booked once in euros and never revalued.
"""

import csv
import io
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx

ECB_URL = "https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A"
CENT = Decimal("0.01")
# Dollars per euro outside this range mean a typing mistake (swapped or wrong amount).
PLAUSIBLE = (Decimal("0.7"), Decimal("1.8"))


class RateError(Exception):
    pass


def ecb_rate(day: date) -> tuple[Decimal, date]:
    """(dollars per euro, the day that rate was published), the latest one up to `day`."""
    if day > date.today():
        raise RateError("Für ein Datum in der Zukunft gibt es keinen Kurs.")
    try:
        response = httpx.get(ECB_URL, timeout=15, params={
            "startPeriod": (day - timedelta(days=14)).isoformat(), "endPeriod": day.isoformat(),
            "format": "csvdata", "detail": "dataonly"})
        response.raise_for_status()
        rows = [(date.fromisoformat(r["TIME_PERIOD"]), Decimal(r["OBS_VALUE"]))
                for r in csv.DictReader(io.StringIO(response.text)) if r.get("OBS_VALUE")]
    except (httpx.HTTPError, KeyError, ValueError, InvalidOperation):
        rows = []
    rows = [(d, rate) for d, rate in rows if d <= day and rate > 0]
    if not rows:
        raise RateError("Der EZB-Kurs ist gerade nicht abrufbar. Bitte später erneut versuchen "
                        "oder den Euro-Betrag aus der Rechnung eingeben.")
    published, rate = max(rows)
    return rate, published


def split(amounts: list[Decimal], target: Decimal) -> list[Decimal]:
    """Brings the amounts to the new total, in proportion and exact to the cent."""
    total = sum(amounts)
    before = given = Decimal("0")
    parts = []
    for amount in amounts:
        before += amount
        up_to = (before * target / total).quantize(CENT, rounding=ROUND_HALF_UP)
        parts.append(up_to - given)
        given = up_to
    return parts
