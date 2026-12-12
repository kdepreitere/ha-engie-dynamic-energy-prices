# Engie BE Dynamic Prices — Home Assistant Integration

A Home Assistant custom component that fetches EPEX day-ahead spot prices published by Engie Belgium and exposes them as sensors with optional contract formula applied.

> **Version 2.0:** ENGIE now requires a login for its price API. The integration signs in with your ENGIE account (password + SMS or e-mail code) and keeps the session alive on its own. Existing installs show a **Reconfigure / Re-authenticate** prompt after updating; your sensors and formula are kept.

## Features

- **Hourly spot prices** (today & tomorrow) — current, next, min, max, average
- **15-minute spot prices** (today & tomorrow) — current, next, average, min, max
- **Contract buy price** — applies your personal tariff formula on top of spot
- **Contract sell price** — spot minus your injection fee
- **Binary sensors** — alerts when spot or sell price goes negative
- Sensors switch exactly on each quarter-hour; HTTP fetches only happen when new data is needed
- Tomorrow's prices are picked up shortly after ENGIE publishes them (~13:15), retried every 15 minutes until they arrive
- Correct on daylight-saving days (23 or 25 hours) and independent of the host's time zone

## Installation

### HACS (recommended)

1. Add this repository as a custom HACS repository (type: Integration).
2. Search for **Engie BE Dynamic Prices** and install.
3. Restart Home Assistant.

### Manual

1. Copy the `custom_components/engie_be_dynamic_prices` folder into your HA `config/custom_components/` directory.
2. Restart Home Assistant.

## Configuration

Go to **Settings → Devices & Services → Add Integration** and search for **Engie BE Dynamic Prices**.

1. **Sign in** with the e-mail address and password of your ENGIE account, and choose whether the verification code is sent by SMS or e-mail.
2. **Enter the code** you received.
3. **Enter your contract formula** (below).

Your password is not stored: only the OAuth tokens are kept, and refreshed every minute like the ENGIE app does. If ENGIE ever invalidates the session (e.g. after a password change or a long Home Assistant outage), Home Assistant shows a re-authentication prompt.

The four contract parameters determine your actual buy and sell prices:

| Parameter | Description | Default |
|---|---|---|
| `buy_multiplier` | Spot price multiplier in the buy formula | `1.019` |
| `buy_energy_fee` | Fixed energy component added per kWh (EUR/kWh) | `0.010617` |
| `buy_distribution_fee` | Distribution/transport tariff (EUR/kWh) | `0.20` |
| `sell_fee` | Fee subtracted from spot for injection (EUR/kWh) | `0.012965` |

**Buy price formula:**
```
contract_buy = (buy_multiplier × spot + buy_energy_fee) + buy_distribution_fee
```

**Sell price formula:**
```
contract_sell = spot − sell_fee
```

You can update these values at any time via **Settings → Devices & Services → Engie Dynamic Prices → Configure**.

## Sensors

### Today — spot (hourly)

| Entity | Description |
|---|---|
| `sensor.engie_current_price` | Current hour spot price (EUR/kWh). Attributes: all 24 hourly prices, negative hours. |
| `sensor.engie_next_price` | Next hour spot price |
| `sensor.engie_average_price` | Today's average spot price. Attributes: cheapest hours ranked. |
| `sensor.engie_min_price` | Today's minimum spot price (based on 15-min granularity) |
| `sensor.engie_max_price` | Today's maximum spot price |

### Today — contract buy (hourly)

| Entity | Description |
|---|---|
| `sensor.engie_current_contract_price` | Current hour buy price after formula. Attributes: formula string. |
| `sensor.engie_next_contract_price` | Next hour buy price |
| `sensor.engie_average_contract_price` | Today's average contract buy price |
| `sensor.engie_min_contract_price` | Today's minimum contract buy price |
| `sensor.engie_max_contract_price` | Today's maximum contract buy price |

### Today — sell price (hourly)

| Entity | Description |
|---|---|
| `sensor.engie_current_sell_price` | Current hour sell price. Attributes: formula string, negative sell hours. |
| `sensor.engie_next_sell_price` | Next hour sell price |
| `sensor.engie_average_sell_price` | Today's average sell price |
| `sensor.engie_min_sell_price` | Today's minimum sell price |
| `sensor.engie_max_sell_price` | Today's maximum sell price |

### Today — 15-minute granularity

| Entity | Description |
|---|---|
| `sensor.engie_current_price_15min` | Current 15-min slot spot price. Attributes: all 96 slots, negative slots. |
| `sensor.engie_next_price_15min` | Next 15-min slot spot price |
| `sensor.engie_current_contract_price_15min` | Current 15-min buy price after formula. Attributes: all 96 buy slots today (`all_contract_prices_15min_today`) and tomorrow (`all_contract_prices_15min_tomorrow`, empty until published). |
| `sensor.engie_current_sell_price_15min` | Current 15-min sell price. Attributes: all 96 sell slots today (`all_sell_prices_15min_today`) and tomorrow (`all_sell_prices_15min_tomorrow`, empty until published). |

### Tomorrow — spot (hourly, available after ~14:00)

| Entity | Description |
|---|---|
| `sensor.engie_tomorrow_average_price` | Tomorrow's average spot price. Attributes: cheapest hours, all 24 prices, negative hours. |
| `sensor.engie_tomorrow_min_price` | Tomorrow's minimum spot price |
| `sensor.engie_tomorrow_max_price` | Tomorrow's maximum spot price |

### Tomorrow — contract buy / sell (hourly)

| Entity | Description |
|---|---|
| `sensor.engie_tomorrow_average_contract_price` | Tomorrow's average contract buy price |
| `sensor.engie_tomorrow_min_contract_price` | Tomorrow's minimum contract buy price |
| `sensor.engie_tomorrow_max_contract_price` | Tomorrow's maximum contract buy price |
| `sensor.engie_tomorrow_average_sell_price` | Tomorrow's average sell price |
| `sensor.engie_tomorrow_min_sell_price` | Tomorrow's minimum sell price |
| `sensor.engie_tomorrow_max_sell_price` | Tomorrow's maximum sell price |

### Tomorrow — 15-minute granularity

| Entity | Description |
|---|---|
| `sensor.engie_tomorrow_average_price_15min` | Tomorrow's average 15-min spot price. Attributes: all 96 slots, negative slots. |
| `sensor.engie_tomorrow_min_price_15min` | Tomorrow's minimum 15-min spot price |
| `sensor.engie_tomorrow_max_price_15min` | Tomorrow's maximum 15-min spot price |

## Binary Sensors

| Entity | On when… |
|---|---|
| `binary_sensor.engie_buy_price_negative` | Current hourly spot price < 0 EUR/kWh |
| `binary_sensor.engie_sell_price_negative` | Current sell price < −0.02 EUR/kWh (you pay to inject) |
| `binary_sensor.engie_buy_price_15min_negative` | Current 15-min spot price < 0 EUR/kWh |
| `binary_sensor.engie_tomorrow_has_negative_prices` | Tomorrow has at least one negative hourly spot price |

All binary sensors use device class `problem` so they appear as warnings in the HA UI.

## Requirements

- Home Assistant 2024.11.0 or newer
- An ENGIE Belgium customer account (with SMS or e-mail verification)

## Data Source

Prices come from ENGIE Belgium's EPEX endpoint (`api.engie.be/engie/ms/pricing/v1/public/prices/epex`), which returns quarter-hour prices for today and tomorrow in one JSON call. Hourly values are the average of the four quarters of each hour.

The ENGIE login flow (Auth0 with PKCE and SMS/e-mail MFA) is adapted from [DaanVervacke/hass-engie-be](https://github.com/DaanVervacke/hass-engie-be) (MIT licence). Use that integration if you want ENGIE account data beyond dynamic prices.
