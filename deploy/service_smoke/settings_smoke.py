from config.settings.test import *  # noqa: F403

DEBUG = False
DATABASES["default"].update(NAME="bounced_smoke", HOST="127.0.0.1", PORT="5432")
