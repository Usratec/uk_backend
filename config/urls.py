from django.conf import settings
from django.contrib import admin
from django.contrib.sitemaps.views import sitemap
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularRedocView, SpectacularSwaggerView

from apps.core.sitemaps import declared_sitemaps
from apps.core.views import healthcheck

admin.site.site_header = "CRM Administration"
admin.site.site_title = "CRM Administration"
admin.site.index_title = "CRM"

urlpatterns = [
    path("api/healthcheck/", healthcheck, name="healthcheck"),
    path(settings.ADMIN_URL, admin.site.urls),
    # API documentation. /api/schema/ serves the OpenAPI file the two UIs read.
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/swagger/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    path("api/", include("apps.core.urls")),
    path("api/", include("apps.accounts.urls")),
    path("api/", include("apps.catalog.urls")),
    path("api/", include("apps.billing.urls")),
    path("api/", include("apps.learning.urls")),
    path("api/", include("apps.content.urls")),
    path("api/", include("apps.legal.urls")),
    path("api/", include("apps.landing.urls")),
    path("api/", include("apps.blog.urls")),
    path("api/", include("apps.notifications.urls")),
    # Addresses on the storefront, not on this backend; see apps/core/sitemaps.py.
    path("api/sitemap.xml", sitemap, {"sitemaps": declared_sitemaps()}, name="sitemap"),
]

if settings.DEBUG and not settings.S3_BUCKET_NAME:
    # Only for the filesystem fallback. With a bucket configured, files are served from it by
    # signed URL and Django never sees the request. The view still refuses to let the browser
    # sniff a type we did not choose.
    from django.views.static import serve

    from apps.core.uploads import delivery_headers

    def guarded_media(request, path):
        response = serve(request, path, document_root=str(settings.MEDIA_ROOT))
        headers = delivery_headers(response.get("Content-Type", "").split(";")[0], path)
        for key, value in headers.items():
            response[key] = value
        return response

    urlpatterns += [
        path(f"{settings.MEDIA_URL.lstrip('/')}<path:path>", guarded_media),
    ]
