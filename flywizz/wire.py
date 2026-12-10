"""
Translation between Flywizz's public models and Wizz Air's wire format.

The Wizz Air field names (``departureStation``, ``flightList``, ``dayInterval``)
and quirks (uppercase ISO2 country codes, bare dates on timetable but datetimes
on availability, currency fixed to the departure station) live here and nowhere
else. ``flywizz.misc`` describes what callers care about; this module describes
what the API expects.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional, Sequence

from .misc import (
    MAX_ARRIVAL_STATIONS,
    AvailabilitySearch,
    Connection,
    Country,
    Culture,
    Departure,
    FareChartEntry,
    FareChartSearch,
    FlightDate,
    FlightStatus,
    Network,
    Price,
    Station,
    TimetableEntry,
    TimetableSearch,
)


def _date(value: datetime) -> str:
    return value.date().isoformat()


def _datetime_at_midnight(value: datetime) -> str:
    return f"{value.date().isoformat()}T00:00:00"


def _parse_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def serialize_timetable(params: TimetableSearch) -> Dict[str, Any]:
    """Render a timetable search into the ``search/timetableV2`` body."""
    flight_list = [
        {
            "departureStation": params.origin,
            "arrivalStation": params.destination,
            "from": _date(params.date_from),
            "to": _date(params.date_to),
        }
    ]
    if params.return_date_from and params.return_date_to:
        flight_list.append(
            {
                "departureStation": params.destination,
                "arrivalStation": params.origin,
                "from": _date(params.return_date_from),
                "to": _date(params.return_date_to),
            }
        )
    return {
        "flightList": flight_list,
        "priceType": params.price_type,
        "adultCount": params.adults,
        "childCount": params.children,
        "infantCount": params.infants,
    }


def serialize_fare_chart(params: FareChartSearch) -> Dict[str, Any]:
    """Render a fare-chart search into the ``asset/farechart`` body."""
    return {
        "flightList": [
            {
                "departureStation": params.origin,
                "arrivalStation": params.destination,
                "date": _date(params.date),
            }
        ],
        "priceType": params.price_type,
        "adultCount": params.adults,
        "childCount": params.children,
        "infantCount": params.infants,
        "dayInterval": params.day_interval,
    }


def serialize_availability(params: AvailabilitySearch) -> Dict[str, Any]:
    """Render an availability search into the ``search/search`` body.

    Availability wants full ISO datetimes at midnight; timetable and fare chart
    want bare dates. The API is not consistent, so the difference lives here.
    """
    flight_list = [
        {
            "departureStation": params.origin,
            "arrivalStation": params.destination,
            "departureDate": _datetime_at_midnight(params.departure_date),
        }
    ]
    if params.return_date:
        flight_list.append(
            {
                "departureStation": params.destination,
                "arrivalStation": params.origin,
                "departureDate": _datetime_at_midnight(params.return_date),
            }
        )
    return {
        "isFlightChange": params.is_flight_change,
        "flightList": flight_list,
        "adultCount": params.adults,
        "childCount": params.children,
        "infantCount": params.infants,
        "wdc": params.wdc,
    }


def serialize_flight_dates(
    origin: str, destination: str, date_from: datetime, date_to: datetime
) -> Dict[str, Any]:
    return {
        "departureStation": origin.upper(),
        "arrivalStation": destination.upper(),
        "from": _date(date_from),
        "to": _date(date_to),
    }


def serialize_multi_arrival(
    origin: str,
    destinations: Sequence[str],
    date_from: datetime,
    date_to: datetime,
) -> Dict[str, Any]:
    """Render a multi-arrival schedule lookup into its request body."""
    return {
        "departureStation": origin.upper(),
        "arrivalStations": [d.upper() for d in destinations],
        "from": _date(date_from),
        "to": _date(date_to),
    }


def parse_price(raw: Optional[Dict[str, Any]]) -> Optional[Price]:
    if not raw or raw.get("amount") is None:
        return None
    return Price(
        amount=raw["amount"],
        currency=raw["currencyCode"],
        exchanged_amount=raw.get("exchangedAmount"),
        exchanged_currency=raw.get("exchangedCurrencyCode"),
    )


#: ``priceType`` values that mean "no live fare in this response". Wizz Air
#: still ships a ``price`` object for those days, with ``amount`` pinned to
#: ``0``, so taking it at face value makes an unpriced day look free -- and the
#: cheapest -- to every ``min(..., key=price.amount)`` caller.
NO_FARE_PRICE_TYPES = frozenset({"checkPrice", "noData"})


def parse_live_price(
    raw: Optional[Dict[str, Any]], price_type: Optional[str]
) -> Optional[Price]:
    """Parse a fare, dropping the ``amount: 0`` placeholder days."""
    price = parse_price(raw)
    if price is not None and price_type in NO_FARE_PRICE_TYPES and price.amount == 0:
        return None
    return price


def parse_connecting_flight_dates(
    raw: Dict[str, Any], destination: str
) -> list[FlightDate]:
    """Parse the connecting-flight schedule into ordered :class:`FlightDate`s.

    The response is keyed by route pair like the multi-arrival endpoint, with
    the same camel-casing mangle (``BUD-LIS`` arrives as ``buD-LIS``), so the
    key is matched back to the destination that was asked for. Unlike the other
    schedule surfaces the dates are plain ``YYYY-MM-DD``, without a time part.

    Upstream emits one row per departure rather than per day, so a route with
    two daily rotations sends the same ``(date, stops)`` pair twice, byte for
    byte. Those collapse here: the duplicate carries nothing that distinguishes
    it, not even a flight number. A day genuinely reachable both direct and via
    a connection still yields two entries, because their ``stops`` differ.
    """
    wanted = destination.upper()
    seen: set[tuple[datetime, int]] = set()
    for key, values in (raw.get("arrivalStationResults") or {}).items():
        _, _, arrival = key.upper().partition("-")
        if arrival != wanted:
            continue
        for entry in values or []:
            parsed = _parse_dt(entry.get("departureDate"))
            if parsed is not None:
                seen.add((parsed, entry.get("numberOfStops", 0)))
    return [FlightDate(date=d, stops=n) for d, n in sorted(seen)]


def parse_multi_arrival(
    raw: Dict[str, Any], destinations: Sequence[str]
) -> Dict[str, list[datetime]]:
    """Turn a multi-arrival response into ``{destination: [dates]}``.

    Three upstream quirks are absorbed here.

    The results arrive under ``outboundFlights`` (the legacy
    ``arrivalStationResults`` key is still mirrored). Result keys are route
    pairs run through ASP.NET's camel-casing, which
    mangles the leading run of capitals: ``BUD-EIN`` arrives as ``buD-EIN``.
    Rather than trust that transformation, keys are matched back to the
    stations that were asked for.

    A destination the airline does not serve in the window is *omitted* from
    the response, and an unknown station code is dropped just as quietly. Both
    come back as an empty list, so every requested destination is present in
    the result and callers can iterate without a membership check.

    :raises ValueError: if the endpoint reports that the arrival limit was
        exceeded, which it answers with an empty -- not an errored -- body.
        The client turns this into a ``WizzairException``.
    """
    if raw.get("isArrivalLimitExceeded"):
        raise ValueError(
            f"the endpoint refused {len(destinations)} arrival stations at once "
            f"and returned nothing; ask for at most {MAX_ARRIVAL_STATIONS}"
        )

    # The live API wraps results in ``outboundFlights`` and mirrors the
    # legacy ``arrivalStationResults`` key alongside it. Prefer the new
    # envelope, fall back to the old one so cached/older responses keep
    # working. ``returnFlights`` is ignored: this call is one-way.
    results = raw.get("outboundFlights")
    if results is None:
        results = raw.get("arrivalStationResults")
    by_destination: Dict[str, list[datetime]] = {}
    for key, values in (results or {}).items():
        _, _, arrival = key.upper().partition("-")
        if not arrival:
            continue
        by_destination[arrival] = [
            parsed for parsed in (_parse_dt(v) for v in values or []) if parsed
        ]
    return {d.upper(): by_destination.get(d.upper(), []) for d in destinations}


def parse_connection(raw: Dict[str, Any]) -> Connection:
    return Connection(
        iata=raw["iata"],
        is_direct=bool(raw.get("isDirectFlight", False)),
        is_domestic=bool(raw.get("isDomestic", False)),
        is_connected=bool(raw.get("isConnected", False)),
        is_new=bool(raw.get("isNew", False)),
        operation_start_date=_parse_dt(raw.get("operationStartDate")),
    )


def parse_station(raw: Dict[str, Any]) -> Station:
    return Station(
        iata=raw["iata"],
        name=raw["shortName"],
        country_code=raw["countryCode"],
        country_name=raw["countryName"],
        currency_code=raw["currencyCode"],
        latitude=raw["latitude"],
        longitude=raw["longitude"],
        mac=raw.get("mac"),
        aliases=raw.get("aliases") or [],
        categories=raw.get("categories") or [],
        rank=raw.get("rank"),
        is_fake_station=bool(raw.get("isFakeStation", False)),
        connections=[parse_connection(c) for c in raw.get("connections", [])],
    )


def parse_network(raw: Dict[str, Any]) -> Network:
    return Network(stations=[parse_station(s) for s in raw.get("cities", [])])


def parse_timetable_entry(raw: Dict[str, Any]) -> TimetableEntry:
    return TimetableEntry(
        departure_station=raw["departureStation"],
        arrival_station=raw["arrivalStation"],
        departure_date=datetime.fromisoformat(raw["departureDate"]),
        price=parse_live_price(raw.get("price"), raw.get("priceType")),
        original_price=parse_price(raw.get("originalPrice")),
        price_type=raw.get("priceType"),
        departures=[
            Departure(
                departure=datetime.fromisoformat(d["date"]),
                is_cheapest_of_the_day=bool(d.get("isCheapestOfTheDay", False)),
            )
            for d in raw.get("departureDates", [])
        ],
        has_mac_flight=bool(raw.get("hasMacFlight", False)),
        applied_coupon_code=raw.get("appliedCouponCode"),
    )


def parse_fare_chart_entry(raw: Dict[str, Any]) -> FareChartEntry:
    return FareChartEntry(
        departure_station=raw["departureStation"],
        arrival_station=raw["arrivalStation"],
        day=datetime.fromisoformat(raw["date"]),
        price=parse_live_price(raw.get("price"), raw.get("priceType")),
        price_type=raw.get("priceType"),
        class_of_service=raw.get("classOfService"),
        has_mac_flight=bool(raw.get("hasMacFlight", False)),
    )


def parse_flight_status(raw: Dict[str, Any]) -> FlightStatus:
    return FlightStatus(
        flight_id=raw["flightId"],
        carrier_code=raw["carrierCode"],
        flight_number=raw["flightNumber"],
        departure_airport=raw["departureAirport"],
        arrival_airport=raw["arrivalAirport"],
        original_departure_airport=raw.get("originalDepartureAirport"),
        original_arrival_airport=raw.get("originalArrivalAirport"),
        operation_day=_parse_dt(raw.get("operationDay")),
        scheduled_departure=_parse_dt(raw.get("scheduledDepartureTime")),
        scheduled_arrival=_parse_dt(raw.get("scheduledArrivalTime")),
        op_suffix=raw.get("opSuffix"),
    )


def parse_country(raw: Dict[str, Any]) -> Country:
    return Country(
        code=raw["code"],
        name=raw["name"],
        is_eu=bool(raw.get("isEu", False)),
        is_schengen=bool(raw.get("isSchengen", False)),
        phone_prefix=raw.get("phonePrefix"),
    )


def parse_culture(raw: Dict[str, Any]) -> Culture:
    return Culture(
        code=raw["code"],
        name=raw["name"],
        currencies=raw.get("currencyCode") or [],
    )


def parse_flight_dates(raw: Dict[str, Any]) -> list[datetime]:
    out: list[datetime] = []
    for value in raw.get("flightDates", []):
        parsed = _parse_dt(value)
        if parsed is not None:
            out.append(parsed)
    return out
