import logging

from django.http import HttpRequest, JsonResponse
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.serializers import DetailSerializer
from apps.core.models import AppVersion, AppVersionNotConfiguredError
from apps.core.serializers import AppVersionSerializer
from apps.core.throttling import AppVersionThrottle

logger = logging.getLogger(__name__)

VERSIONS_UNAVAILABLE = "The supported app versions are not configured."


def healthcheck(request: HttpRequest) -> JsonResponse:
    """Confirm the web process is up, for the load balancer.

    Deliberately touches no database or cache: it answers "can this container serve traffic",
    not "is every dependency healthy", so a database blip cannot take every container out of
    the load balancer at once.
    """
    return JsonResponse({})


class AppVersionView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AppVersionThrottle]

    @extend_schema(
        responses={200: AppVersionSerializer, 503: DetailSerializer},
        summary="Read the supported mobile app versions",
    )
    def get(self, request: Request) -> Response:
        try:
            return Response(AppVersion.current())
        except AppVersionNotConfiguredError as error:
            logger.error("No mobile app version configuration for %s", error.args[0] if error.args else "a platform")
            return Response({"detail": VERSIONS_UNAVAILABLE}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
