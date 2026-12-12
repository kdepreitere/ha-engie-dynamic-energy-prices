"""Data coordinator for Engie Dynamic Prices."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    EngieApiClient,
    EngieApiError,
    EngieAuthError,
    EpexNotPublishedError,
)
from .const import (
    BRUSSELS_TZ,
    CONF_ACCESS_TOKEN,
    CONF_BUY_DISTRIBUTION_FEE,
    CONF_BUY_ENERGY_FEE,
    CONF_BUY_MULTIPLIER,
    CONF_REFRESH_TOKEN,
    CONF_SELL_FEE,
    DOMAIN,
    FORMULA_DEFAULTS,
    SELL_ALERT_THRESHOLD,
)

_LOGGER = logging.getLogger(__name__)

# Day-ahead prices are published around 13:00-13:15 Brussels time.
PUBLICATION_HOUR = 13
# While waiting for tomorrow's prices, retry at most this often.
RETRY_INTERVAL = timedelta(minutes=15)
# Once both days are known, re-check every few hours to pick up corrections.
RECHECK_INTERVAL = timedelta(hours=6)

QUARTER = timedelta(minutes=15)
HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Slot:
    """One price interval. ``start`` is in UTC; ``price`` in EUR/kWh."""

    start: datetime
    duration: timedelta
    price: float

    @property
    def end(self) -> datetime:
        return self.start + self.duration

    def contains(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    @property
    def label(self) -> str:
        start = self.start.astimezone(BRUSSELS_TZ)
        end = self.end.astimezone(BRUSSELS_TZ)
        return f"{start:%H:%M} - {end:%H:%M}"


def _to_hourly(quarters: list[Slot]) -> list[Slot]:
    """Average the quarter-hour slots of each clock hour (DST-safe: grouped in UTC)."""
    groups: dict[datetime, list[float]] = {}
    for slot in quarters:
        groups.setdefault(slot.start.replace(minute=0), []).append(slot.price)
    return [
        Slot(start, HOUR, round(sum(values) / len(values), 6))
        for start, values in sorted(groups.items())
    ]


def _brussels_date(moment: datetime) -> date:
    return moment.astimezone(BRUSSELS_TZ).date()


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=BRUSSELS_TZ)


def _parse_epex(raw: Any) -> dict[datetime, float]:
    """Return {utc_start: EUR/kWh} from an EPEX JSON payload, skipping bad rows."""
    if not isinstance(raw, dict) or not isinstance(raw.get("timeSeries"), list):
        raise ValueError(f"Unexpected EPEX payload: {str(raw)[:200]}")
    prices: dict[datetime, float] = {}
    for row in raw["timeSeries"]:
        try:
            start = datetime.fromisoformat(row["period"]).astimezone(UTC)
            prices[start] = round(float(row["value"]) / 1000, 6)
        except (KeyError, TypeError, ValueError):
            _LOGGER.debug("Skipping malformed EPEX row: %r", row)
    return prices


@dataclass
class EngieData:
    """Price data for today and tomorrow, plus the contract formula."""

    price_date: date
    now: datetime  # UTC moment this snapshot refers to

    slots_15min: list[Slot] = field(default_factory=list)
    slots_15min_tomorrow: list[Slot] = field(default_factory=list)
    slots_hourly: list[Slot] = field(default_factory=list)
    slots_hourly_tomorrow: list[Slot] = field(default_factory=list)

    # Contract formula:
    #   buy  = (buy_multiplier * spot + buy_energy_fee) + buy_distribution_fee
    #   sell = spot - sell_fee
    buy_multiplier: float = 1.0
    buy_energy_fee: float = 0.0
    buy_distribution_fee: float = 0.0
    sell_fee: float = 0.0

    publication_time: str | None = None
    last_fetch: datetime | None = None

    # ------------------------------------------------------------------ helpers
    def _buy(self, spot: float) -> float:
        return round(
            (self.buy_multiplier * spot + self.buy_energy_fee) + self.buy_distribution_fee,
            6,
        )

    def _sell(self, spot: float) -> float:
        return round(spot - self.sell_fee, 6)

    def _at(self, slots: list[Slot], moment: datetime) -> float | None:
        return next((s.price for s in slots if s.contains(moment)), None)

    @staticmethod
    def _avg(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 6) if values else None

    # Plain value lists (kept for backwards compatibility).
    @property
    def prices(self) -> list[float]:
        return [s.price for s in self.slots_hourly]

    @property
    def prices_tomorrow(self) -> list[float]:
        return [s.price for s in self.slots_hourly_tomorrow]

    @property
    def prices_15min(self) -> list[float]:
        return [s.price for s in self.slots_15min]

    @property
    def prices_15min_tomorrow(self) -> list[float]:
        return [s.price for s in self.slots_15min_tomorrow]

    @property
    def _today_range(self) -> list[float]:
        return self.prices_15min or self.prices

    @property
    def _tomorrow_range(self) -> list[float]:
        return self.prices_15min_tomorrow or self.prices_tomorrow

    @staticmethod
    def _hour_rows(slots: list[Slot]) -> list[dict]:
        return [{"hour": s.label, "price_eur_kwh": s.price} for s in slots]

    @staticmethod
    def _quarter_rows(slots: list[Slot]) -> list[dict]:
        return [{"slot": s.label, "price_eur_kwh": s.price} for s in slots]

    @property
    def has_tomorrow(self) -> bool:
        return bool(self.slots_15min_tomorrow)

    # ------------------------------------------------------- today -- spot hourly
    @property
    def current_price(self) -> float | None:
        return self._at(self.slots_hourly, self.now)

    @property
    def next_price(self) -> float | None:
        # The next hour may already belong to tomorrow (23:xx).
        return self._at(self.slots_hourly + self.slots_hourly_tomorrow, self.now + HOUR)

    @property
    def average_price(self) -> float | None:
        return self._avg(self.prices)

    @property
    def min_price(self) -> float | None:
        return min(self._today_range, default=None)

    @property
    def max_price(self) -> float | None:
        return max(self._today_range, default=None)

    @property
    def cheapest_hours(self) -> list[dict]:
        return self._hour_rows(sorted(self.slots_hourly, key=lambda s: s.price))

    @property
    def all_prices_today(self) -> list[dict]:
        return self._hour_rows(self.slots_hourly)

    @property
    def negative_price_hours_today(self) -> list[str]:
        return [s.label for s in self.slots_hourly if s.price < 0]

    # ------------------------------------------------------- today -- buy (contract)
    @property
    def current_contract_price(self) -> float | None:
        p = self.current_price
        return self._buy(p) if p is not None else None

    @property
    def next_contract_price(self) -> float | None:
        p = self.next_price
        return self._buy(p) if p is not None else None

    @property
    def average_contract_price(self) -> float | None:
        return self._avg([self._buy(p) for p in self.prices])

    @property
    def min_contract_price(self) -> float | None:
        p = self.min_price
        return self._buy(p) if p is not None else None

    @property
    def max_contract_price(self) -> float | None:
        p = self.max_price
        return self._buy(p) if p is not None else None

    # ------------------------------------------------------- today -- sell
    @property
    def current_sell_price(self) -> float | None:
        p = self.current_price
        return self._sell(p) if p is not None else None

    @property
    def next_sell_price(self) -> float | None:
        p = self.next_price
        return self._sell(p) if p is not None else None

    @property
    def average_sell_price(self) -> float | None:
        return self._avg([self._sell(p) for p in self.prices])

    @property
    def min_sell_price(self) -> float | None:
        p = self.min_price
        return self._sell(p) if p is not None else None

    @property
    def max_sell_price(self) -> float | None:
        p = self.max_price
        return self._sell(p) if p is not None else None

    @property
    def negative_sell_hours_today(self) -> list[str]:
        return [
            s.label for s in self.slots_hourly
            if self._sell(s.price) < SELL_ALERT_THRESHOLD
        ]

    # ------------------------------------------------------- today -- 15-min spot
    @property
    def current_price_15min(self) -> float | None:
        return self._at(self.slots_15min, self.now)

    @property
    def next_price_15min(self) -> float | None:
        return self._at(self.slots_15min + self.slots_15min_tomorrow, self.now + QUARTER)

    @property
    def average_price_15min(self) -> float | None:
        return self._avg(self.prices_15min)

    @property
    def all_prices_15min_today(self) -> list[dict]:
        return self._quarter_rows(self.slots_15min)

    @property
    def negative_price_slots_today(self) -> list[str]:
        return [s.label for s in self.slots_15min if s.price < 0]

    # ------------------------------------------------------- today -- 15-min buy/sell
    @property
    def current_contract_price_15min(self) -> float | None:
        p = self.current_price_15min
        return self._buy(p) if p is not None else None

    @property
    def current_sell_price_15min(self) -> float | None:
        p = self.current_price_15min
        return self._sell(p) if p is not None else None

    # ------------------------------------------------------- tomorrow -- spot hourly
    @property
    def tomorrow_average_price(self) -> float | None:
        return self._avg(self.prices_tomorrow)

    @property
    def tomorrow_min_price(self) -> float | None:
        return min(self._tomorrow_range, default=None)

    @property
    def tomorrow_max_price(self) -> float | None:
        return max(self._tomorrow_range, default=None)

    @property
    def tomorrow_cheapest_hours(self) -> list[dict]:
        return self._hour_rows(sorted(self.slots_hourly_tomorrow, key=lambda s: s.price))

    @property
    def all_prices_tomorrow(self) -> list[dict]:
        return self._hour_rows(self.slots_hourly_tomorrow)

    @property
    def negative_price_hours_tomorrow(self) -> list[str]:
        return [s.label for s in self.slots_hourly_tomorrow if s.price < 0]

    # ------------------------------------------------------- tomorrow -- buy/sell
    @property
    def tomorrow_average_contract_price(self) -> float | None:
        return self._avg([self._buy(p) for p in self.prices_tomorrow])

    @property
    def tomorrow_min_contract_price(self) -> float | None:
        p = self.tomorrow_min_price
        return self._buy(p) if p is not None else None

    @property
    def tomorrow_max_contract_price(self) -> float | None:
        p = self.tomorrow_max_price
        return self._buy(p) if p is not None else None

    @property
    def tomorrow_average_sell_price(self) -> float | None:
        return self._avg([self._sell(p) for p in self.prices_tomorrow])

    @property
    def tomorrow_min_sell_price(self) -> float | None:
        p = self.tomorrow_min_price
        return self._sell(p) if p is not None else None

    @property
    def tomorrow_max_sell_price(self) -> float | None:
        p = self.tomorrow_max_price
        return self._sell(p) if p is not None else None

    # ------------------------------------------------------- tomorrow -- 15-min
    @property
    def tomorrow_average_price_15min(self) -> float | None:
        return self._avg(self.prices_15min_tomorrow)

    @property
    def tomorrow_min_price_15min(self) -> float | None:
        return min(self.prices_15min_tomorrow, default=None)

    @property
    def tomorrow_max_price_15min(self) -> float | None:
        return max(self.prices_15min_tomorrow, default=None)

    @property
    def all_prices_15min_tomorrow(self) -> list[dict]:
        return self._quarter_rows(self.slots_15min_tomorrow)

    @property
    def negative_price_slots_tomorrow(self) -> list[str]:
        return [s.label for s in self.slots_15min_tomorrow if s.price < 0]

    # ------------------------------------------------------- binary sensor helpers
    @property
    def is_current_price_negative(self) -> bool:
        p = self.current_price
        return p is not None and p < 0

    @property
    def is_current_sell_price_negative(self) -> bool:
        """True when sell price is below SELL_ALERT_THRESHOLD (-0.02 EUR/kWh)."""
        p = self.current_sell_price
        return p is not None and p < SELL_ALERT_THRESHOLD

    @property
    def is_current_price_15min_negative(self) -> bool:
        p = self.current_price_15min
        return p is not None and p < 0

    @property
    def tomorrow_has_negative_prices(self) -> bool:
        return any(p < 0 for p in self.prices_tomorrow)

    @property
    def tomorrow_has_negative_sell_prices(self) -> bool:
        return any(self._sell(p) < SELL_ALERT_THRESHOLD for p in self.prices_tomorrow)


class EngieCoordinator(DataUpdateCoordinator[EngieData]):
    """Fetches EPEX prices from ENGIE and keeps the login token chain alive."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: EngieApiClient
    ) -> None:
        # No update_interval: __init__.py refreshes on every quarter-hour boundary,
        # so "current" sensors flip exactly when a new slot starts.
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.client = client
        self._prices: dict[datetime, float] = {}  # utc quarter start -> EUR/kWh
        self._publication_time: str | None = None
        self._last_fetch: datetime | None = None
        self._last_attempt: datetime | None = None
        self.formula: dict[str, float] = {}
        self.load_formula()

    def load_formula(self) -> bool:
        """Read the formula from the entry. Returns True when it changed."""
        new = {k: float(self.config_entry.data.get(k, v)) for k, v in FORMULA_DEFAULTS.items()}
        changed = new != self.formula
        self.formula = new
        return changed

    # ------------------------------------------------------------ tokens
    async def async_refresh_tokens(self) -> None:
        """Rotate the token pair and persist it (raises EngieAuthError when dead)."""
        access, refresh = await self.client.async_refresh_token()
        entry = self.config_entry
        if (entry.data.get(CONF_ACCESS_TOKEN), entry.data.get(CONF_REFRESH_TOKEN)) != (access, refresh):
            self.hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_ACCESS_TOKEN: access, CONF_REFRESH_TOKEN: refresh},
            )

    # ------------------------------------------------------------ fetching
    def _days(self, now: datetime) -> tuple[date, date]:
        today = _brussels_date(now)
        return today, today + timedelta(days=1)

    def _slots_for(self, day: date) -> list[Slot]:
        return [
            Slot(start, QUARTER, price)
            for start, price in sorted(self._prices.items())
            if _brussels_date(start) == day
        ]

    def _should_fetch(self, now: datetime) -> bool:
        today, tomorrow = self._days(now)
        have_today = any(_brussels_date(s) == today for s in self._prices)
        have_tomorrow = any(_brussels_date(s) == tomorrow for s in self._prices)
        if not have_today:
            return True
        since_attempt = now - self._last_attempt if self._last_attempt else None
        if (
            not have_tomorrow
            and now.astimezone(BRUSSELS_TZ).hour >= PUBLICATION_HOUR
            and (since_attempt is None or since_attempt >= RETRY_INTERVAL)
        ):
            return True
        return self._last_fetch is None or now - self._last_fetch >= RECHECK_INTERVAL

    async def _fetch(self, now: datetime) -> None:
        today, _ = self._days(now)
        start = _day_start(today)
        end = _day_start(today + timedelta(days=2))
        try:
            raw = await self.client.async_get_epex_prices(start, end)
        except EngieAuthError:
            # Access token may have expired between scheduled refreshes.
            await self.async_refresh_tokens()
            raw = await self.client.async_get_epex_prices(start, end)
        prices = _parse_epex(raw)
        if not prices:
            raise EpexNotPublishedError("EPEX payload contained no prices")
        self._prices.update(prices)
        self._publication_time = raw.get("publicationTime")
        self._last_fetch = now
        _LOGGER.debug(
            "Fetched %d EPEX slots (market date %s, published %s)",
            len(prices), raw.get("marketDate"), self._publication_time,
        )

    async def _async_update_data(self) -> EngieData:
        now = dt_util.utcnow()
        today, tomorrow = self._days(now)

        # Drop anything older than today.
        cutoff = _day_start(today)
        self._prices = {s: p for s, p in self._prices.items() if s >= cutoff}

        if self._should_fetch(now):
            self._last_attempt = now
            try:
                await self._fetch(now)
            except EpexNotPublishedError as err:
                _LOGGER.debug("No new EPEX prices yet: %s", err)
            except EngieAuthError as err:
                raise ConfigEntryAuthFailed(
                    "ENGIE login expired, please re-authenticate"
                ) from err
            except EngieApiError as err:
                if not any(_brussels_date(s) == today for s in self._prices):
                    raise UpdateFailed(f"Error fetching Engie prices: {err}") from err
                _LOGGER.warning("Fetch failed, using cached prices: %s", err)
            except ValueError as err:
                if not self._prices:
                    raise UpdateFailed(f"Error parsing Engie prices: {err}") from err
                _LOGGER.warning("Could not parse Engie prices, using cache: %s", err)

        quarters_today = self._slots_for(today)
        quarters_tomorrow = self._slots_for(tomorrow)
        if not quarters_today:
            raise UpdateFailed(f"No Engie prices available for {today}")

        return EngieData(
            price_date=today,
            now=now,
            slots_15min=quarters_today,
            slots_15min_tomorrow=quarters_tomorrow,
            slots_hourly=_to_hourly(quarters_today),
            slots_hourly_tomorrow=_to_hourly(quarters_tomorrow),
            buy_multiplier=self.formula[CONF_BUY_MULTIPLIER],
            buy_energy_fee=self.formula[CONF_BUY_ENERGY_FEE],
            buy_distribution_fee=self.formula[CONF_BUY_DISTRIBUTION_FEE],
            sell_fee=self.formula[CONF_SELL_FEE],
            publication_time=self._publication_time,
            last_fetch=self._last_fetch,
        )
