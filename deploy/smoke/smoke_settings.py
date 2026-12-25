from config.settings.test import *  # noqa: F403

# Exercise production manifest enforcement, including the scraper image
# where no web assets are collected.
DEBUG = False
DATABASES["default"].update(NAME="bounced_smoke", HOST="127.0.0.1", PORT="5432")
