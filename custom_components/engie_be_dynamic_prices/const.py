"""Constants for the Engie Dynamic Prices integration."""

from zoneinfo import ZoneInfo

DOMAIN = "engie_be_dynamic_prices"

# Buy price formula:  contract_buy = (BUY_MULTIPLIER * spot + BUY_ENERGY_FEE) + BUY_DISTRIBUTION_FEE
CONF_BUY_MULTIPLIER       = "buy_multiplier"
CONF_BUY_ENERGY_FEE       = "buy_energy_fee"
CONF_BUY_DISTRIBUTION_FEE = "buy_distribution_fee"

# Sell price formula: contract_sell = spot - SELL_FEE
CONF_SELL_FEE = "sell_fee"

FORMULA_KEYS = (
    CONF_BUY_MULTIPLIER,
    CONF_BUY_ENERGY_FEE,
    CONF_BUY_DISTRIBUTION_FEE,
    CONF_SELL_FEE,
)

# Defaults matching the original contract:
#   buy  = (1.019 * spot + 0.010617) + 0.20
#   sell = spot - 0.012965
FORMULA_DEFAULTS = {
    CONF_BUY_MULTIPLIER: 1.019,
    CONF_BUY_ENERGY_FEE: 0.010617,
    CONF_BUY_DISTRIBUTION_FEE: 0.20,
    CONF_SELL_FEE: 0.012965,
}

# Binary sensor threshold: sell price alert fires when sell price < this value (EUR/kWh)
SELL_ALERT_THRESHOLD = -0.02

# EPEX market days are Belgian calendar days.
BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

# ---------------------------------------------------------------- ENGIE login
# The ENGIE price endpoints require a bearer token since late 2026. The login
# flow below (Auth0 + PKCE + SMS/e-mail MFA, public Smart App client) is based
# on https://github.com/DaanVervacke/hass-engie-be (MIT licence).
AUTH_BASE_URL = "https://account.engie.be"
CLIENT_ID = "R0PQyUdjO5B2tBaRnltgitVnnUmjGyld"
REDIRECT_URI = "be.engie.smart://login-callback/nl"
OAUTH_SCOPES = "openid profile roles offline_access"
OAUTH_AUDIENCE = "customer"

USER_AGENT_BROWSER = (
    "Mozilla/5.0 (Linux; Android 10; K) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Mobile Safari/537.36"
)
USER_AGENT_NATIVE = "Dalvik/2.1.0 (Linux; U; Android 16; Pixel 6 Build/BP4A.251205.006)"

CONF_MFA_METHOD = "mfa_method"
CONF_ACCESS_TOKEN = "access_token"  # noqa: S105
CONF_REFRESH_TOKEN = "refresh_token"  # noqa: S105
MFA_METHOD_SMS = "sms"
MFA_METHOD_EMAIL = "email"

# Access tokens live ~2 minutes and the refresh token rotates on every use,
# so keep the chain alive the same way the ENGIE app does.
TOKEN_REFRESH_INTERVAL_SECONDS = 60

# EPEX day-ahead prices (JSON). Values are EUR/MWh.
EPEX_URL = "https://api.engie.be/engie/ms/pricing/v1/public/prices/epex"
