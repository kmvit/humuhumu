"""Compatibility settings for the legacy Evotor process during transition."""
from .settings import *  # noqa: F403

ROOT_URLCONF = "config.evotor_cloud_legacy_urls"
ALLOWED_HOSTS = [".padacha.ru"]
