from rest_framework.throttling import AnonRateThrottle


class AppVersionThrottle(AnonRateThrottle):
    scope = "app_version"
