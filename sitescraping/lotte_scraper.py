"""Utilities for scraping a hotel site and producing SQL for the Lotte schema.

The script is intentionally defensive:
- It scrapes HTML sources (with optional JSON support when present) using
  simple data-* attributes.
- SQL output uses Postgres upserts so the same output can seed a new database or
  refresh an existing one.
- A small JSON cache is written after each run to detect removed rooms and mark
  them as sold out.

Example usage against an HTML listing page:

    python lotte_scraper.py \\
        --source https://example.com/hotel/lotte-nyc/rooms/ \\
        --hotel-code LOTTE-NYC \\
        --hotel-name "Lotte Hotel New York" \\
        --output-sql ./lotte_seed.sql

Run `python lotte_scraper.py --help` for all options.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import pathlib
import re
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from html.parser import HTMLParser
from typing import Iterable, List, Optional, Sequence
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


@dataclass
class RateVariantData:
    """Variant metadata shared by one or more dates for a room."""

    variant_code: str
    variant_name: str
    description: str = ""
    cancellation_policy: str = ""
    guarantee_policy: str = ""
    additional_info: str = ""
    is_active: bool = True


@dataclass
class DailyRateData:
    variant_code: str
    rate_date: dt.date
    base_price_before_tax: Decimal
    tax_amount: Decimal
    base_price_after_tax: Decimal
    currency: str = "USD"
    available_units: int = 0
    min_stay: int = 1
    max_stay: Optional[int] = None


@dataclass
class RoomImageData:
    image_url: str
    image_order: int = 0
    image_caption: Optional[str] = None
    is_primary: bool = False


@dataclass
class RoomFacilityData:
    feature_list: Optional[str] = None
    detailed_description: Optional[str] = None
    floor_plan_url: Optional[str] = None


@dataclass
class RatePlan:
    variant: RateVariantData
    daily_rates: List[DailyRateData] = field(default_factory=list)


@dataclass
class RoomData:
    room_code: str
    room_name: str
    description: str
    max_occupants: int
    number_of_beds: int
    bed_types: str
    views: Optional[str] = None
    building: Optional[str] = None
    has_virtual_tour: bool = False
    virtual_tour_url: Optional[str] = None
    sold_out: bool = False
    number_of_units: Optional[int] = None
    is_active: bool = True
    amenities: List[str] = field(default_factory=list)
    images: List[RoomImageData] = field(default_factory=list)
    facilities: Optional[RoomFacilityData] = None
    rate_plans: List[RatePlan] = field(default_factory=list)


@dataclass
class HotelData:
    hotel_code: str
    hotel_name: str
    base_url: str
    rooms: List[RoomData]


def sql_quote(value: Optional[str]) -> str:
    """Safely quote a value for inclusion in SQL text."""

    if value is None:
        return "NULL"
    escaped = value.replace("'", "''")
    return f"'{escaped}'"


def sql_bool(value: bool) -> str:
    return "TRUE" if value else "FALSE"


def sql_number(value: Optional[Decimal | int | float]) -> str:
    if value is None:
        return "NULL"
    return str(value)


def sql_date(value: dt.date) -> str:
    return sql_quote(value.isoformat())


def _decimal_from(value: str | int | float | Decimal | None) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    cleaned = re.sub(r"[^0-9.]+", "", str(value))
    return Decimal(cleaned or "0")


def load_cache(cache_path: pathlib.Path) -> Optional[dict]:
    if cache_path.exists():
        with cache_path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    return None


def save_cache(cache_path: pathlib.Path, hotel: HotelData) -> None:
    cache_path.write_text(json.dumps(asdict(hotel), indent=2), encoding="utf-8")


def fetch_text(source: str) -> str:
    path = pathlib.Path(source)
    if path.exists():
        return path.read_text(encoding="utf-8")

    logger.info("Fetching %s", source)
    request = Request(source, headers={"User-Agent": "Mozilla/5.0 (compatible; LotteScraper/1.0)"})
    try:
        with urlopen(request) as response:  # noqa: S310 - URL is provided by operator input
            encoding = response.headers.get_content_charset() or "utf-8"
            return response.read().decode(encoding, errors="replace")
    except HTTPError as exc:  # pragma: no cover - network dependent
        if exc.code == 403:
            raise RuntimeError(
                "Access forbidden (HTTP 403). Try running again with a URL that allows anonymous access or supply cookies."
            ) from exc
        raise


def parse_date(value: str) -> dt.date:
    return dt.date.fromisoformat(value[:10])


def _coerce_int(value: str | int | float | None, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _coerce_bool(value: str | bool | None) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).lower() in {"1", "true", "yes"}


def parse_json_payload(data: dict | list, base_url: str, hotel_code: str, hotel_name: str) -> HotelData:
    if isinstance(data, list):
        rooms_payload = data
    else:
        rooms_payload = data.get("rooms") or data.get("roomTypes") or []
        hotel_code = data.get("hotelCode", hotel_code)
        hotel_name = data.get("hotelName", hotel_name)
        base_url = data.get("baseUrl", base_url)

    rooms: List[RoomData] = []
    for idx, room_raw in enumerate(rooms_payload):
        room_code = room_raw.get("code") or room_raw.get("roomCode") or f"ROOM-{idx+1}"
        room_name = room_raw.get("name") or room_raw.get("roomName") or room_code
        description = room_raw.get("description") or ""
        max_occupants = _coerce_int(room_raw.get("maxOccupants") or room_raw.get("max_occupants"), 2)
        bed_count = _coerce_int(room_raw.get("beds") or room_raw.get("number_of_beds") or room_raw.get("numberOfBeds"), 1)
        bed_types = room_raw.get("bedTypes") or room_raw.get("bed_types") or ""
        views = room_raw.get("views") or room_raw.get("view")
        building = room_raw.get("building")
        sold_out = _coerce_bool(room_raw.get("soldOut") or room_raw.get("sold_out"))
        number_of_units = room_raw.get("numberOfUnits") or room_raw.get("number_of_units")
        has_virtual_tour = _coerce_bool(room_raw.get("hasVirtualTour") or room_raw.get("virtualTour"))
        virtual_tour_url = room_raw.get("virtualTourUrl")

        amenities = list(room_raw.get("amenities") or [])
        facilities_data = room_raw.get("facilities") or {}
        facilities = RoomFacilityData(
            feature_list=facilities_data.get("features"),
            detailed_description=facilities_data.get("description"),
            floor_plan_url=facilities_data.get("floor_plan_link") or facilities_data.get("floorPlan"),
        ) if facilities_data else None

        images_payload = room_raw.get("images") or []
        images = [
            RoomImageData(
                image_url=urljoin(base_url, img) if not str(img).lower().startswith("http") else img,
                image_order=pos,
                image_caption=None,
                is_primary=pos == 0,
            )
            for pos, img in enumerate(images_payload)
        ]

        rate_plans_payload = room_raw.get("variants") or room_raw.get("rates") or []
        rate_plans: List[RatePlan] = []
        for rate_raw in rate_plans_payload:
            variant_code = rate_raw.get("variant_code") or rate_raw.get("variantCode") or rate_raw.get("code") or "BASE"
            variant_name = rate_raw.get("variant_name") or rate_raw.get("variantName") or rate_raw.get("name") or variant_code
            variant = RateVariantData(
                variant_code=variant_code,
                variant_name=variant_name,
                description=rate_raw.get("description") or "",
                cancellation_policy=rate_raw.get("cancellationText") or rate_raw.get("cancellation_policy") or "",
                guarantee_policy=rate_raw.get("guaranteePolicy") or "",
                additional_info=rate_raw.get("text") or rate_raw.get("additionalInfo") or "",
                is_active=not _coerce_bool(rate_raw.get("inactive")),
            )

            dates_payload: Iterable[dict] = rate_raw.get("daily_rates") or rate_raw.get("dates") or [rate_raw]
            daily_rates: List[DailyRateData] = []
            for date_payload in dates_payload:
                date_str = date_payload.get("date") or date_payload.get("rate_date") or dt.date.today().isoformat()
                base_price_after_tax = _decimal_from(date_payload.get("base_price_after_tax") or date_payload.get("basePriceAfterTax") or date_payload.get("price"))
                tax_amount = _decimal_from(date_payload.get("tax") or date_payload.get("tax_amount") or Decimal("0"))
                before_tax = _decimal_from(date_payload.get("base_price_before_tax") or date_payload.get("basePriceBeforeTax") or (base_price_after_tax - tax_amount))
                daily_rates.append(
                    DailyRateData(
                        variant_code=variant_code,
                        rate_date=parse_date(str(date_str)),
                        base_price_before_tax=before_tax,
                        tax_amount=tax_amount,
                        base_price_after_tax=base_price_after_tax,
                        currency=date_payload.get("currency") or "USD",
                        available_units=_coerce_int(date_payload.get("available_units") or date_payload.get("availableUnits") or date_payload.get("numberOfUnits"), 0),
                        min_stay=_coerce_int(date_payload.get("minStay"), 1),
                        max_stay=_coerce_int(date_payload.get("maxStay")) if date_payload.get("maxStay") is not None else None,
                    )
                )

            rate_plans.append(RatePlan(variant=variant, daily_rates=daily_rates))

        rooms.append(
            RoomData(
                room_code=room_code,
                room_name=room_name,
                description=description,
                max_occupants=max_occupants,
                number_of_beds=bed_count,
                bed_types=bed_types,
                views=views,
                building=building,
                has_virtual_tour=has_virtual_tour,
                virtual_tour_url=virtual_tour_url,
                sold_out=sold_out,
                number_of_units=_coerce_int(number_of_units, default=0) if number_of_units is not None else None,
                is_active=not _coerce_bool(room_raw.get("inactive")),
                amenities=amenities,
                images=images,
                facilities=facilities,
                rate_plans=rate_plans,
            )
        )

    return HotelData(hotel_code=hotel_code, hotel_name=hotel_name, base_url=base_url, rooms=rooms)


def parse_html_payload(html: str, base_url: str, hotel_code: str, hotel_name: str) -> HotelData:
    class RoomHTMLParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.rooms: List[dict] = []
            self.current: Optional[dict] = None
            self.room_tag: Optional[str] = None
            self.capture: Optional[str] = None

        def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
            attr_map = {key: value for key, value in attrs}
            if self.current is None and "data-room-code" in attr_map:
                self.current = {
                    "room_code": attr_map.get("data-room-code"),
                    "room_name": attr_map.get("data-room-name"),
                    "description": "",
                    "max_occupants": attr_map.get("data-max-occupants"),
                    "bed_types": attr_map.get("data-bed-types"),
                    "bed_count": attr_map.get("data-bed-count"),
                    "views": attr_map.get("data-views"),
                    "building": attr_map.get("data-building"),
                    "amenities": [],
                    "images": [],
                }
                self.room_tag = tag

            if self.current is None:
                return

            if "data-room-name" in attr_map:
                self.capture = "name"
            elif "data-room-description" in attr_map:
                self.capture = "description"
            elif "data-room-amenity" in attr_map:
                self.capture = "amenity"

            if tag == "img" and ("data-room-image" in attr_map or "room-image" in (attr_map.get("class") or "")):
                src = attr_map.get("src")
                if src:
                    self.current.setdefault("images", []).append(src)

        def handle_data(self, data: str) -> None:
            if self.current is None or self.capture is None:
                return
            text = data.strip()
            if not text:
                return
            if self.capture == "name":
                self.current["room_name"] = text
            elif self.capture == "description":
                existing = self.current.get("description") or ""
                self.current["description"] = f"{existing} {text}".strip()
            elif self.capture == "amenity":
                self.current.setdefault("amenities", []).append(text)

        def handle_endtag(self, tag: str) -> None:
            if self.capture and tag in {"div", "span", "p", "h1", "h2", "h3", "li"}:
                self.capture = None
            if self.current is not None and tag == self.room_tag:
                self.rooms.append(self.current)
                self.current = None
                self.room_tag = None
                self.capture = None

    parser = RoomHTMLParser()
    parser.feed(html)

    rooms: List[RoomData] = []
    for idx, raw in enumerate(parser.rooms):
        room_code = raw.get("room_code") or f"ROOM-{idx+1}"
        room_name = raw.get("room_name") or room_code
        description = (raw.get("description") or "").strip()
        max_occupants = _coerce_int(raw.get("max_occupants"), 2)
        bed_types = raw.get("bed_types") or ""
        bed_count = _coerce_int(raw.get("bed_count"), 1)
        views = raw.get("views")
        building = raw.get("building")
        amenities = raw.get("amenities") or []
        images = [
            RoomImageData(
                image_url=urljoin(base_url, img),
                image_order=pos,
                image_caption=None,
                is_primary=pos == 0,
            )
            for pos, img in enumerate(raw.get("images") or [])
        ]

        rooms.append(
            RoomData(
                room_code=room_code,
                room_name=room_name,
                description=description,
                max_occupants=max_occupants,
                number_of_beds=bed_count,
                bed_types=bed_types,
                views=views,
                building=building,
                amenities=amenities,
                images=images,
                is_active=True,
                rate_plans=[],
                facilities=None,
            )
        )

    return HotelData(hotel_code=hotel_code, hotel_name=hotel_name, base_url=base_url, rooms=rooms)


def parse_source(source: str, base_url: str, hotel_code: str, hotel_name: str) -> HotelData:
    text = fetch_text(source)
    trimmed = text.lstrip()

    if trimmed.startswith("{") or trimmed.startswith("["):
        try:
            payload = json.loads(text)
            logger.info("Parsed JSON payload")
            return parse_json_payload(payload, base_url=base_url, hotel_code=hotel_code, hotel_name=hotel_name)
        except json.JSONDecodeError:
            logger.info("Source looked like JSON but was invalid; falling back to HTML parsing")

    logger.info("Parsing source as HTML")
    return parse_html_payload(text, base_url=base_url, hotel_code=hotel_code, hotel_name=hotel_name)


def build_hotel_upsert(hotel: HotelData) -> str:
    return (
        "INSERT INTO hotels (hotel_code, hotel_name, base_url)\n"
        f"VALUES ({sql_quote(hotel.hotel_code)}, {sql_quote(hotel.hotel_name)}, {sql_quote(hotel.base_url)})\n"
        "ON CONFLICT (hotel_code) DO UPDATE SET\n"
        "    hotel_name = EXCLUDED.hotel_name,\n"
        "    base_url = EXCLUDED.base_url,\n"
        "    updated_at = CURRENT_TIMESTAMP;\n"
    )


def build_room_upsert(hotel: HotelData, room: RoomData) -> str:
    columns = (
        "hotel_id, room_code, room_name, max_occupants, description, number_of_beds, "
        "bed_types, views, building, has_virtual_tour, virtual_tour_url, sold_out, number_of_units, is_active"
    )
    values = (
        "(SELECT hotel_id FROM hotels WHERE hotel_code = {hotel_code}), {room_code}, {room_name}, {max_occ}, {desc}, {beds}, "
        "{bed_types}, {views}, {building}, {virtual}, {tour_url}, {sold_out}, {units}, {is_active}"
    ).format(
        hotel_code=sql_quote(hotel.hotel_code),
        room_code=sql_quote(room.room_code),
        room_name=sql_quote(room.room_name),
        max_occ=sql_number(room.max_occupants),
        desc=sql_quote(room.description),
        beds=sql_number(room.number_of_beds),
        bed_types=sql_quote(room.bed_types),
        views=sql_quote(room.views) if room.views else "NULL",
        building=sql_quote(room.building) if room.building else "NULL",
        virtual=sql_bool(room.has_virtual_tour),
        tour_url=sql_quote(room.virtual_tour_url) if room.virtual_tour_url else "NULL",
        sold_out=sql_bool(room.sold_out),
        units=sql_number(room.number_of_units) if room.number_of_units is not None else "NULL",
        is_active=sql_bool(room.is_active),
    )
    return (
        f"INSERT INTO room_types ({columns})\n"
        f"VALUES ({values})\n"
        "ON CONFLICT (hotel_id, room_code) DO UPDATE SET\n"
        "    room_name = EXCLUDED.room_name,\n"
        "    max_occupants = EXCLUDED.max_occupants,\n"
        "    description = EXCLUDED.description,\n"
        "    number_of_beds = EXCLUDED.number_of_beds,\n"
        "    bed_types = EXCLUDED.bed_types,\n"
        "    views = EXCLUDED.views,\n"
        "    building = EXCLUDED.building,\n"
        "    has_virtual_tour = EXCLUDED.has_virtual_tour,\n"
        "    virtual_tour_url = EXCLUDED.virtual_tour_url,\n"
        "    sold_out = EXCLUDED.sold_out,\n"
        "    number_of_units = EXCLUDED.number_of_units,\n"
        "    is_active = EXCLUDED.is_active,\n"
        "    updated_at = CURRENT_TIMESTAMP;\n"
    )


def build_facility_sql(hotel: HotelData, room: RoomData) -> str:
    if room.facilities is None:
        return ""
    return (
        "DELETE FROM room_facilities\n"
        "WHERE room_type_id IN (\n"
        "    SELECT rt.room_type_id FROM room_types rt\n"
        "    JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
        f"    WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)}\n"
        ");\n"
        "INSERT INTO room_facilities (room_type_id, feature_list, detailed_description, floor_plan_url)\n"
        "SELECT rt.room_type_id, {features}, {description}, {plan}\n"
        "FROM room_types rt\n"
        "JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
        f"WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)};\n"
    ).format(
        features=sql_quote(room.facilities.feature_list),
        description=sql_quote(room.facilities.detailed_description),
        plan=sql_quote(room.facilities.floor_plan_url),
    )


def build_amenity_sql(hotel: HotelData, room: RoomData) -> str:
    statements: List[str] = []
    for amenity in room.amenities:
        statements.append(
            "INSERT INTO amenities (amenity_name)\n"
            f"VALUES ({sql_quote(amenity)})\n"
            "ON CONFLICT (amenity_name) DO NOTHING;\n"
        )
        statements.append(
            "INSERT INTO room_amenities (room_type_id, amenity_id)\n"
            "SELECT rt.room_type_id, a.amenity_id\n"
            "FROM room_types rt\n"
            "JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
            "JOIN amenities a ON a.amenity_name = {amenity}\n"
            f"WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)}\n"
            "ON CONFLICT (room_type_id, amenity_id) DO NOTHING;\n".format(
                amenity=sql_quote(amenity)
            )
        )
    return "".join(statements)


def build_images_sql(hotel: HotelData, room: RoomData) -> str:
    if not room.images:
        return ""

    delete_stmt = (
        "DELETE FROM room_images\n"
        "WHERE room_type_id IN (\n"
        "    SELECT rt.room_type_id FROM room_types rt\n"
        "    JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
        f"    WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)}\n"
        ");\n"
    )

    inserts = []
    for image in room.images:
        inserts.append(
            "INSERT INTO room_images (room_type_id, image_url, image_order, image_caption, is_primary)\n"
            "SELECT rt.room_type_id, {url}, {order}, {caption}, {primary}\n"
            "FROM room_types rt\n"
            "JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
            f"WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)};\n".format(
                url=sql_quote(image.image_url),
                order=sql_number(image.image_order),
                caption=sql_quote(image.image_caption),
                primary=sql_bool(image.is_primary),
            )
        )
    return delete_stmt + "".join(inserts)


def build_rate_plan_sql(hotel: HotelData, room: RoomData, plan: RatePlan) -> str:
    variant = plan.variant
    statements = [
        "INSERT INTO rate_variants (variant_code, variant_name, description, cancellation_policy, guarantee_policy, additional_info, is_active)\n"
        f"VALUES ({sql_quote(variant.variant_code)}, {sql_quote(variant.variant_name)}, {sql_quote(variant.description)},\n"
        f"        {sql_quote(variant.cancellation_policy)}, {sql_quote(variant.guarantee_policy)}, {sql_quote(variant.additional_info)}, {sql_bool(variant.is_active)})\n"
        "ON CONFLICT (variant_code) DO UPDATE SET\n"
        "    variant_name = EXCLUDED.variant_name,\n"
        "    description = EXCLUDED.description,\n"
        "    cancellation_policy = EXCLUDED.cancellation_policy,\n"
        "    guarantee_policy = EXCLUDED.guarantee_policy,\n"
        "    additional_info = EXCLUDED.additional_info,\n"
        "    is_active = EXCLUDED.is_active,\n"
        "    updated_at = CURRENT_TIMESTAMP;\n"
    ]

    for rate in plan.daily_rates:
        statements.append(
            "INSERT INTO daily_rates (room_type_id, variant_id, rate_date, base_price_before_tax, tax_amount, base_price_after_tax, currency, available_units, min_stay, max_stay)\n"
            "SELECT rt.room_type_id, rv.variant_id, {date}, {before_tax}, {tax}, {after_tax}, {currency}, {available}, {min_stay}, {max_stay}\n"
            "FROM room_types rt\n"
            "JOIN hotels h ON h.hotel_id = rt.hotel_id\n"
            "JOIN rate_variants rv ON rv.variant_code = {variant_code}\n"
            f"WHERE h.hotel_code = {sql_quote(hotel.hotel_code)} AND rt.room_code = {sql_quote(room.room_code)}\n"
            "ON CONFLICT (room_type_id, variant_id, rate_date) DO UPDATE SET\n"
            "    base_price_before_tax = EXCLUDED.base_price_before_tax,\n"
            "    tax_amount = EXCLUDED.tax_amount,\n"
            "    base_price_after_tax = EXCLUDED.base_price_after_tax,\n"
            "    currency = EXCLUDED.currency,\n"
            "    available_units = EXCLUDED.available_units,\n"
            "    min_stay = EXCLUDED.min_stay,\n"
            "    max_stay = EXCLUDED.max_stay,\n"
            "    updated_at = CURRENT_TIMESTAMP;\n".format(
                date=sql_date(rate.rate_date),
                before_tax=sql_number(rate.base_price_before_tax),
                tax=sql_number(rate.tax_amount),
                after_tax=sql_number(rate.base_price_after_tax),
                currency=sql_quote(rate.currency),
                available=sql_number(rate.available_units),
                min_stay=sql_number(rate.min_stay),
                max_stay=sql_number(rate.max_stay) if rate.max_stay is not None else "NULL",
                variant_code=sql_quote(rate.variant_code),
            )
        )
    return "".join(statements)


def build_sold_out_sql(hotel: HotelData, previous: Optional[dict]) -> str:
    if not previous:
        return ""

    prev_rooms = {room.get("room_code") for room in previous.get("rooms", [])}
    current_codes = {room.room_code for room in hotel.rooms}
    removed = prev_rooms - current_codes
    statements = []
    for code in removed:
        statements.append(
            "UPDATE room_types\n"
            "SET sold_out = TRUE, is_active = FALSE, updated_at = CURRENT_TIMESTAMP\n"
            "WHERE room_code = {room_code} AND hotel_id IN (SELECT hotel_id FROM hotels WHERE hotel_code = {hotel_code});\n".format(
                room_code=sql_quote(code), hotel_code=sql_quote(hotel.hotel_code)
            )
        )
    return "".join(statements)


def build_sql(hotel: HotelData, previous: Optional[dict]) -> str:
    statements = ["BEGIN;\n", build_hotel_upsert(hotel)]
    for room in hotel.rooms:
        statements.append(build_room_upsert(hotel, room))
        statements.append(build_facility_sql(hotel, room))
        statements.append(build_amenity_sql(hotel, room))
        statements.append(build_images_sql(hotel, room))
        for plan in room.rate_plans:
            statements.append(build_rate_plan_sql(hotel, room, plan))
    statements.append(build_sold_out_sql(hotel, previous))
    statements.append("COMMIT;\n")
    return "\n".join(stmt for stmt in statements if stmt)


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="[%(levelname)s] %(message)s")


def derive_defaults(source: str) -> tuple[str, str, str]:
    """Infer hotel code, name, and base URL from the source when not provided."""

    path = pathlib.Path(source)
    if path.exists():
        slug = path.stem or "hotel"
        base_url = path.parent.as_posix()
    else:
        parsed = urlparse(source)
        slug = pathlib.Path(parsed.path.rstrip("/")).name or (parsed.hostname or "hotel")
        base_url = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else source

    slug_clean = re.sub(r"[^A-Za-z0-9]+", "-", slug).strip("-") or "hotel"
    hotel_code = slug_clean.upper()
    hotel_name = slug_clean.replace("-", " ").title()
    return hotel_code, hotel_name, base_url


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Scrape hotel data and emit SQL upserts for the Lotte schema.")
    parser.add_argument("--source", required=True, help="URL or local path containing room data (HTML or JSON).")
    parser.add_argument("--hotel-code", help="Stable hotel code used as a natural key in the database.")
    parser.add_argument("--hotel-name", help="Human friendly hotel name.")
    parser.add_argument("--base-url", help="Base URL used to resolve relative image links.")
    parser.add_argument("--output-sql", default="lotte_seed.sql", help="Where to write the generated SQL file.")
    parser.add_argument("--cache-file", default=".lotte_scrape_cache.json", help="Path for the scrape cache used to detect removed rooms.")
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging.")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    configure_logging(args.verbose)

    inferred_code, inferred_name, inferred_base = derive_defaults(args.source)
    hotel_code = args.hotel_code or inferred_code
    hotel_name = args.hotel_name or inferred_name
    base_url = args.base_url or inferred_base

    cache_path = pathlib.Path(args.cache_file)
    previous = load_cache(cache_path)
    hotel = parse_source(args.source, base_url=base_url, hotel_code=hotel_code, hotel_name=hotel_name)

    logger.info("Found %s rooms", len(hotel.rooms))
    sql = build_sql(hotel, previous)

    output_path = pathlib.Path(args.output_sql)
    output_path.write_text(sql, encoding="utf-8")
    logger.info("Wrote SQL to %s", output_path)

    save_cache(cache_path, hotel)
    logger.info("Cache updated at %s", cache_path)


if __name__ == "__main__":
    main()
