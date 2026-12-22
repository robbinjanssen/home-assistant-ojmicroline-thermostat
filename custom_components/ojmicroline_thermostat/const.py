"""Constants for the OJMicroline component."""

from homeassistant.const import CONF_HOST

DOMAIN = "ojmicroline_thermostat"
MANUFACTURER = "OJ Electronics"
INTEGRATION_NAME = "OJ Microline Thermostat"
CONFIG_FLOW_VERSION = 2

API_TIMEOUT = 30
UPDATE_INTERVAL = 60
# Polling interval while push updates are active (WD5 and WG4 series).
PUSH_UPDATE_INTERVAL = 300
# Rate limiting: energy usage changes slowly, so fetch it (one request per
# thermostat) at most this often, and space out extra refresh requests.
ENERGY_UPDATE_INTERVAL = 1800
# Retry a failed energy request sooner, without fetching it on every poll.
ENERGY_RETRY_INTERVAL = 300
REFRESH_COOLDOWN = 30
# "Action" value in pushed thermostat data for an update (1 = add, 3 = remove).
PUSH_ACTION_UPDATE = 2

CONF_MODEL = "model"
CONF_CUSTOMER_ID = "customer_id"
CONF_APPLICATION = "application"
# OAuth2 identity server for WG5. Standard OJ Microline uses the library
# default (identity.ojmicroline.com); private labels such as nJoy /
# WarmlyYours use identity.njoy.warmlyyours.com.
CONF_IDENTITY_HOST = "identity_host"
# The app a WD5-series account belongs to; only used to fill in the WD5 form.
CONF_APP = "app"
CONF_USE_COMFORT_MODE = "use_comfort_mode"
CONF_COMFORT_MODE_DURATION = "comfort_mode_duration"
CONF_COMFORT_TEMPERATURE = "comfort_temperature"

# How the thermostats of a WG4-series account are reached. In the two local
# modes the thermostats connect to a gateway in Home Assistant, which needs a
# DNS record on the local network (see docs/local-connection.md). With the
# relay, that gateway passes the connection on to OJ's own gateway, so the
# app keeps working; without it, the thermostats never reach the cloud.
CONF_CONNECTION_MODE = "connection_mode"
CONNECTION_CLOUD = "cloud"
CONNECTION_RELAY = "relay"
CONNECTION_LOCAL = "local"
CONNECTION_MODES = [CONNECTION_CLOUD, CONNECTION_RELAY, CONNECTION_LOCAL]

MODEL_WD5_SERIES = "WD5 series"
MODEL_WG4_SERIES = "WG4 series"
MODEL_WG5_SERIES = "WG5 series"

# The API key of the apps for WD5-series thermostats. It is the same in every
# known app and visible in their traffic, so it is public and not a secret;
# the account is protected by the username and password.
DEFAULT_WD5_API_KEY = "f219aab4-9ac0-4343-8422-b72203e2fac9"

# The app choice for entering the settings yourself.
APP_OTHER = "other"

# Settings of the apps for WD5-series thermostats, used as suggested values in
# the WD5 form. The customer ID belongs to the app the account was created
# with; apps without a host use the library default. Schlüter HEAT CONTROL
# (Europe) was reported by a user (#466) and Microtemp on the Home Assistant
# forum (2022); the maintainers have not tested them.
# The customer ID of an entry that has none stored: the SWATT app.
DEFAULT_WD5_CUSTOMER_ID = 99

WD5_APPS: dict[str, dict[str, str | int]] = {
    "ojmicroline": {CONF_CUSTOMER_ID: 1},
    "swatt": {CONF_CUSTOMER_ID: 99},
    "schluter_eu": {
        CONF_HOST: "owd5-sl003-app.ojelectronics.com",
        CONF_CUSTOMER_ID: 3,
    },
    "microtemp": {
        CONF_HOST: "owd5-mh015-app.ojelectronics.com",
        CONF_CUSTOMER_ID: 111,
    },
}

# The application code sent on WG4 login. Standard WG4 thermostats use 2
# (the library default); Danfoss LX (lxwifi.danfoss.us) requires 4.
DEFAULT_WG4_APPLICATION = 2

# Settings of the apps for WG4-series thermostats, used as suggested values in
# the WG4 form. With the wrong application code the login succeeds, but the
# account has no thermostats. Danfoss LX (#441) and Schlüter North America
# (#469) were reported by users; the maintainers have not tested them.
WG4_APPS: dict[str, dict[str, str | int]] = {
    "mythermostat": {CONF_APPLICATION: DEFAULT_WG4_APPLICATION},
    "danfoss_lx": {CONF_HOST: "lxwifi.danfoss.us", CONF_APPLICATION: 4},
    "schluter_na": {
        CONF_HOST: "ditra-heat-e-wifi.schluter.com",
        CONF_APPLICATION: 7,
    },
}

PRESET_SCHEDULE = "schedule"
PRESET_MANUAL = "manual"
PRESET_VACATION = "vacation"
PRESET_FROST_PROTECTION = "frost_protection"

MODE_FLOOR = "Floor"
MODE_ROOM = "Room"
MODE_ROOM_FLOOR = "Room/Floor"

SERVICE_SET_VACATION = "set_vacation"
SERVICE_CANCEL_VACATION = "cancel_vacation"
SERVICE_SET_SCHEDULE = "set_schedule"
SERVICE_FLASH_THERMOSTAT = "flash_thermostat"
SERVICE_SET_THERMOSTAT_MODE = "set_thermostat_mode"
ATTR_START_DATE = "start_date"
ATTR_SECONDS = "seconds"
ATTR_PRESET = "preset"
ATTR_END_DATE = "end_date"
ATTR_DAYS = "days"
ATTR_EVENTS = "events"
ATTR_TIME = "time"
