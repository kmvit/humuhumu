"""Employee screens in cafe mode. Cash hardware has its own binding in tablet.py."""

from .models import SiteSettings
from .plans import features

PURPOSES = ("orders", "kitchen", "bar")
ROLE_SCREEN = {"waiter": "orders", "cook": "kitchen", "bar": "bar"}


def enabled(site, screen):
    if site.service_mode == SiteSettings.ServiceMode.COUNTER:
        return screen == "orders"
    if screen not in site.workplaces:
        return False
    return screen == "orders" or "stations" in features()
