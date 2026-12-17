from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from apps.learning import translations

LOCALISED_PATHS = ("/api/learn/",)


class ContentLanguageMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        language = translations.resolve(request.META.get("HTTP_ACCEPT_LANGUAGE"))
        token = translations.activate(language)
        request.content_language = language  # type: ignore[attr-defined]
        try:
            response = self.get_response(request)
        finally:
            translations.deactivate(token)

        if request.path.startswith(LOCALISED_PATHS):
            existing = response.get("Vary", "")
            if "accept-language" not in existing.lower():
                response["Vary"] = f"{existing}, Accept-Language" if existing else "Accept-Language"
        return response
