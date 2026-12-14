from django.db.models import QuerySet
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.serializers import DetailSerializer
from apps.content import services
from apps.content.models import FAQ, Testimonial
from apps.content.serializers import (
    ContactMessageResponseSerializer,
    ContactMessageSerializer,
    FAQSerializer,
    TestimonialSerializer,
)
from apps.content.throttling import ContactAnonThrottle, ContactUserThrottle
from apps.core.authentication import OptionalJWTAuthentication

CONTACT_RECEIVED = "Your message has been sent successfully."
PAGE_NOT_FOUND = "No such page."


@extend_schema(
    summary="List every published FAQ, each saying which page it belongs to",
    description=(
        "Every page's questions in one list, each carrying its page's slug. Reading this is how a "
        "client discovers the slugs it can ask for: pages are records staff keep in the back office, "
        "not a list in the code."
    ),
)
class FAQListView(ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = FAQSerializer
    pagination_class = None
    queryset = FAQ.objects.published().select_related("page")


class FAQPageListView(ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = FAQSerializer
    pagination_class = None

    @extend_schema(
        operation_id="content_faqs_for_page",
        summary="List the published FAQs for one page of the site",
        responses={200: FAQSerializer(many=True), 404: DetailSerializer},
    )
    def get(self, request: Request, *args: object, **kwargs: object) -> Response:
        return super().get(request, *args, **kwargs)

    def get_queryset(self) -> QuerySet[FAQ]:
        page = services.site_page(self.kwargs["slug"].strip().lower())
        if page is None:
            raise NotFound(PAGE_NOT_FOUND)
        return services.published_faqs(page=page).select_related("page")


@extend_schema(summary="List the published testimonials")
class TestimonialListView(ListAPIView):
    permission_classes = [AllowAny]
    serializer_class = TestimonialSerializer
    pagination_class = None
    queryset = Testimonial.objects.published()


class ContactView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]
    throttle_classes = [ContactAnonThrottle, ContactUserThrottle]

    @extend_schema(
        request=ContactMessageSerializer,
        responses={201: ContactMessageResponseSerializer},
        summary="Send a message to the support team",
    )
    def post(self, request: Request) -> Response:
        data = ContactMessageSerializer(data=request.data)
        data.is_valid(raise_exception=True)

        services.submit_contact_message(
            user=request.user if request.user.is_authenticated else None,
            name=data.validated_data["name"],
            email_address=data.validated_data["email"],
            topic=data.validated_data["topic"],
            message=data.validated_data["message"],
        )
        return Response({"message": CONTACT_RECEIVED}, status=status.HTTP_201_CREATED)
