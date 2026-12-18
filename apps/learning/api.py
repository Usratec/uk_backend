"""The endpoints students use to read the learning material.

What a student is served is decided twice over, and never by the browser:

* only material that is **live** — published, and past its scheduled time;
* only material their **package** includes, checked against the item, its subchapter and its
  chapter, so a package that excludes a chapter excludes everything inside it.

Each endpoint also asks whether the student's package unlocks its part of the product — lessons,
practice, hazard clips, exams or an e-book edition — so a mock test package opens the exams and
the compact e-book and nothing else.

The frontend keeps its own words. A chapter is a "topic" and a subchapter is a "lesson" in these
responses, so renaming things inside the product did not reach the API. Keys are camelCase and a
lapsed plan answers 402, matching the contract the frontend already implements.
"""

from collections.abc import Iterable
from typing import cast

from django.db import transaction
from django.http import FileResponse, HttpResponseRedirect
from django.http.response import HttpResponseBase
from django.urls import reverse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.parsers import BaseParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.renderers import BaseRenderer
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts import guest_services
from apps.accounts.models import User
from apps.accounts.serializers import DetailSerializer
from apps.catalog.models import Feature
from apps.core.authentication import OptionalJWTAuthentication
from apps.core.uploads import delivery_headers
from apps.entitlements import services as entitlements
from apps.learning import offline, services, trial_content, trial_progress
from apps.learning.models import (
    EDITION_FEATURES,
    Chapter,
    EbookEdition,
    EbookSection,
    ExamKind,
    ExamSession,
    ExamSessionStatus,
    HazardClip,
    MockAttempt,
    PracticeExam,
    Question,
    SavedQuestion,
    Sign,
    Subchapter,
)
from apps.learning.permissions import IsLearner, learner_in
from apps.learning.serializers import (
    AllExamAttemptsResponseSerializer,
    AnswerRequestSerializer,
    AnswerResponseSerializer,
    DoneResponseSerializer,
    EbookDetailResponseSerializer,
    EbookListResponseSerializer,
    EbookSampleRequestResponseSerializer,
    EbookSampleRequestSerializer,
    ExamAttemptListResponseSerializer,
    ExamAttemptResultResponseSerializer,
    ExamDetailResponseSerializer,
    ExamListResponseSerializer,
    ExamResultResponseSerializer,
    ExamSessionConflictResponseSerializer,
    ExamSessionListResponseSerializer,
    ExamSessionProgressSerializer,
    ExamSessionResponseSerializer,
    ExamSubmissionSerializer,
    HazardAttemptRequestSerializer,
    HazardAttemptResponseSerializer,
    HazardClipListResponseSerializer,
    HazardClipSerializer,
    LessonDetailResponseSerializer,
    OfflineAnswerBatchResponseSerializer,
    OfflineAnswerRequestSerializer,
    OfflinePackResponseSerializer,
    PracticeSetResponseSerializer,
    ProgressSummaryResponseSerializer,
    PublicEbookListResponseSerializer,
    ReadResponseSerializer,
    SavedResponseSerializer,
    SignListResponseSerializer,
    TopicListResponseSerializer,
    VideoProgressRequestSerializer,
    VideoProgressSerializer,
)
from apps.learning.throttling import EbookSampleRequestThrottle

PLAN_NEEDED = "An active plan is needed for this"
NO_SITTINGS_LEFT = "No mock tests left. Buy more to sit another."
STALE_SESSION = "This sitting was saved from another device. Resume from the progress returned here."
SESSION_CLOSED = "This sitting is already finished. Nothing further can be saved against it."
# The modes the practice endpoint accepts. The ones that depend on past attempts are accepted
# but practise everything, because progress is not recorded yet.
MODES = ["random", "topic", "mistakes", "weak", "saved", "review"]
BATCH_NOT_A_LIST = "Send a JSON array of answers, or an object with an `answers` array."
BATCH_TOO_LARGE = f"Send at most {offline.MAX_BATCH_ITEMS} answers per request."


def visitor_in(request: Request):
    if request.user.is_authenticated:
        return request.user
    return guest_services.session_in(request) or request.user


def reachable(learner, queryset, narrow):
    unlocked = entitlements.access_now(learner)[1]
    if unlocked is None:
        return queryset
    return narrow(unlocked, queryset)


def beyond_the_trial(learner, item) -> bool:
    unlocked = entitlements.access_now(learner)[1]
    return unlocked is not None and not trial_content.allows(item, trial=unlocked)


def plan_needed() -> Response:
    """402 rather than 403: the student is signed in, they simply have nothing to read with."""
    return Response({"detail": PLAN_NEEDED}, status=status.HTTP_402_PAYMENT_REQUIRED)


def no_sittings_left() -> Response:
    """402 as well: the exams are theirs, but the sittings they bought are spent."""
    return Response({"detail": NO_SITTINGS_LEFT}, status=status.HTTP_402_PAYMENT_REQUIRED)


def sign_map(codes) -> dict:
    """The signs a payload mentions, by code, so the frontend can draw them without asking again."""
    return {
        sign.code: {
            "code": sign.code,
            "name": sign.name,
            "category": sign.category,
            "meaning": sign.meaning,
            "spec": sign.spec,
        }
        for sign in Sign.objects.filter(code__in=codes)
    }


class TopicListView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = [OptionalJWTAuthentication]

    @extend_schema(
        operation_id="listTopics",
        summary="List the topics and their lessons",
        responses={200: TopicListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = visitor_in(request)

        # Asked once. Neither answer can change while this request is being served, and asking
        # per chapter is what made the whole course take seconds to list.
        has_access = entitlements.has_feature(student, Feature.LESSONS)
        package_ids = entitlements.packages_of(student, Feature.LESSONS) if has_access else []

        chapters = services.live(Chapter.objects.all()).order_by("order", "title")
        if has_access:
            chapters = entitlements.visible_chapters(student, chapters, feature=Feature.LESSONS)
        chapters = list(chapters)

        lessons = self._lessons_by_chapter(student, chapters, has_access, package_ids)
        chapters = [chapter for chapter in chapters if lessons.get(chapter.pk)]

        done = trial_progress.completed_lesson_ids(student)
        mastery = trial_progress.mastery_by_chapter(student, chapters)
        resumable = trial_progress.resumable_videos_by_lesson(
            student, [subchapter for group in lessons.values() for subchapter in group]
        )

        return Response(
            {
                "topics": [
                    {
                        "slug": chapter.slug,
                        "title": chapter.title,
                        "description": chapter.description,
                        "icon": chapter.icon,
                        **mastery[chapter.pk],
                        "lessons": [
                            {
                                "slug": subchapter.slug,
                                "title": subchapter.title,
                                "summary": subchapter.summary,
                                "minutes": subchapter.minutes,
                                "done": subchapter.pk in done,
                                "videoProgress": resumable.get(subchapter.pk),
                            }
                            for subchapter in lessons.get(chapter.pk, [])
                        ],
                    }
                    for chapter in chapters
                ]
            }
        )

    def _lessons_by_chapter(self, student, chapters, has_access, package_ids) -> dict[int, list]:
        """Every listed chapter's live subchapters, in one query, grouped by chapter.

        Fetching them a chapter at a time is correct but costs a round trip each, and the
        database is not local to the web server.
        """
        if not chapters:
            return {}

        subchapters = services.live(Subchapter.objects.filter(chapter__in=chapters)).order_by(
            "chapter_id", "order", "title"
        )
        if has_access:
            subchapters = entitlements.visible_subchapters(student, subchapters, package_ids=package_ids)

        grouped: dict[int, list] = {}
        for subchapter in subchapters:
            grouped.setdefault(subchapter.chapter_id, []).append(subchapter)
        return grouped


class LessonDetailView(APIView):
    """One subchapter with its material, which is what a student actually reads."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="getLesson",
        summary="Read a lesson",
        responses={200: LessonDetailResponseSerializer},
    )
    def get(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        subchapter = services.live_lesson(slug)
        if subchapter is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        if not entitlements.can_view(student, subchapter, feature=Feature.LESSONS):
            # The same answer whether the plan lapsed or the package never included this, so the
            # endpoint cannot be used to map out what other packages contain.
            return plan_needed()

        content = (
            entitlements.visible_content(student, services.live_content_of(subchapter), feature=Feature.LESSONS)
            .select_related("media", "hazard_clip__media")
            .prefetch_related("media__subtitles", "hazard_clip__media__subtitles", "hazard_clip__windows")
            .order_by("order", "title")
        )

        neighbours = list(services.live_subchapters_of(subchapter.chapter).order_by("order", "title"))
        position = next((i for i, item in enumerate(neighbours) if item.pk == subchapter.pk), None)
        content = list(content)
        positions = trial_progress.video_positions_for(student, content)

        return Response(
            {
                "lesson": {
                    "slug": subchapter.slug,
                    "title": subchapter.title,
                    "summary": subchapter.summary,
                    "minutes": subchapter.minutes,
                    "blocks": [services.block_for(item, positions.get(item.pk)) for item in content],
                },
                "topic": {
                    "slug": subchapter.chapter.slug,
                    "title": subchapter.chapter.title,
                    "icon": subchapter.chapter.icon,
                },
                "done": subchapter.pk in trial_progress.completed_lesson_ids(student),
                "prev": _link(neighbours, position, -1),
                "next": _link(neighbours, position, 1),
                "signs": {},
                "questions": _questions_in(content),
                "clips": _clips_in(content),
            }
        )


def _clips_in(content) -> dict:
    """The hazard clips a lesson's hazard blocks name, by slug.

    Sent with the lesson so the frontend has the video URL in one response, and without the
    hazard timings, which only come back with a score.
    """
    clips = [item.hazard_clip for item in content if item.hazard_clip_id and item.hazard_clip.is_published]
    return {clip.slug: services.student_view_of_clip(clip) for clip in clips}


def _questions_in(content) -> dict:
    """The questions a lesson's check blocks name, by key.

    Sent alongside the blocks so the frontend has everything in one response, and without the
    answers: those only arrive once the student has committed to one.
    """
    questions = [item.question for item in content if item.question_id and item.question.is_published]
    return {question.key: services.student_view_of_question(question) for question in questions}


def _link(neighbours: list, position: int | None, step: int) -> dict | None:
    """The previous or next lesson in the same chapter, or None at either end."""
    if position is None:
        return None
    wanted = position + step
    if wanted < 0 or wanted >= len(neighbours):
        return None
    return {"slug": neighbours[wanted].slug, "title": neighbours[wanted].title}


class EbookView(APIView):
    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="listEbooks",
        summary="List the e-books and their sections",
        responses={200: EbookListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = learner_in(request)

        books = list(services.live_ebooks().filter(edition__in=_editions_on_the_shelf(student)))
        read = trial_progress.sections_read_by(student)
        sections = self._sections_by_book(books)

        shelf = []
        for book in books:
            contents = services.contents_of(sections.get(book.pk, []), read)
            shelf.append(
                {
                    **services.ebook_on_the_shelf(book),
                    "sections": contents,
                    "current": _continue_from(contents),
                }
            )

        return Response({"ebooks": shelf})

    def _sections_by_book(self, books) -> dict[int, list]:
        if not books:
            return {}

        grouped: dict[int, list] = {}
        for section in services.live(EbookSection.objects.filter(ebook__in=books)).order_by(
            "ebook_id", "order", "title"
        ):
            grouped.setdefault(section.ebook_id, []).append(section)
        return grouped


def _editions_on_the_shelf(student) -> list[str]:
    """The editions this student has bought; the full one, to look at, when they have neither.

    Somebody with the compact e-book is not shown the full one they cannot open, but somebody
    deciding what to buy still sees what the course comes with, as before editions existed.
    """
    unlocked = entitlements.access_now(student)[0]
    owned = [edition for edition, feature in EDITION_FEATURES.items() if feature in unlocked]
    return owned or [EbookEdition.FULL]


def _continue_from(contents: list[dict]) -> str | None:
    return next(
        (item["slug"] for item in contents if not item["read"]),
        contents[-1]["slug"] if contents else None,
    )


class EbookDetailView(APIView):
    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="getEbook",
        summary="Read an e-book",
        responses={200: EbookDetailResponseSerializer},
    )
    def get(self, request: Request, slug: str) -> Response:
        student = learner_in(request)

        ebook = services.live_ebooks().filter(slug=slug).first()
        if ebook is None:
            return _not_found()
        if not entitlements.grants_feature(student, ebook.feature):
            return plan_needed()
        if beyond_the_trial(student, ebook):
            return plan_needed()

        read = trial_progress.sections_read_by(student)
        sections = list(reachable(student, services.ebook_sections(ebook), trial_content.TrialContent.sections))

        pages = [
            {**services.section_in_the_contents(section, number, read), "blocks": services.blocks_of_section(section)}
            for number, section in enumerate(sections, start=1)
        ]

        return Response(
            {
                "ebook": services.student_view_of_ebook(ebook),
                "sections": pages,
                "current": _continue_from(pages),
            }
        )


class EbookSectionReadView(APIView):
    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="readEbookSection",
        summary="Mark an e-book section as read",
        request=None,
        responses={200: ReadResponseSerializer},
    )
    def post(self, request: Request, slug: str) -> Response:
        student = learner_in(request)

        section = services.ebook_section(slug)
        if section is None:
            return _not_found()
        if not entitlements.grants_feature(student, section.ebook.feature):
            return plan_needed()
        if beyond_the_trial(student, section):
            return plan_needed()

        trial_progress.mark_section_read(student, section)
        trial_content.reconcile(student)
        return Response({"read": True})


def _not_found() -> Response:
    return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)


def _sample_url_builder(request: Request):
    def build(section: EbookSection) -> str:
        return request.build_absolute_uri(reverse("learn-ebook-sample", args=[section.slug]))

    return build


class PublicEbookOutlineView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(
        operation_id="listPublicEbooks",
        summary="List the e-books and their chapter outline (public)",
        responses={200: PublicEbookListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        shelf = services.public_ebook_shelf(sample_url=_sample_url_builder(request))
        return Response({"ebooks": shelf})


class ServeWhateverIsAsked(BaseContentNegotiation):
    def select_parser(self, request: Request, parsers: Iterable[BaseParser]) -> BaseParser | None:
        return next(iter(parsers), None)

    def select_renderer(
        self, request: Request, renderers: Iterable[BaseRenderer], format_suffix: str | None = None
    ) -> tuple[BaseRenderer, str]:
        chosen = next(iter(renderers))
        return chosen, chosen.media_type


class PublicEbookSampleView(APIView):
    permission_classes = [AllowAny]
    content_negotiation_class = ServeWhateverIsAsked

    @extend_schema(
        operation_id="downloadPublicEbookSample",
        summary="Download a free sample chapter (public)",
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            302: OpenApiResponse(description="Redirect to the sample's own short-lived bucket URL."),
            404: DetailSerializer,
        },
    )
    def get(self, request: Request, slug: str) -> HttpResponseBase:
        section = services.free_sample_section(slug)
        if section is None:
            return _not_found()
        return _pdf_response(section)


def _pdf_response(section: EbookSection) -> HttpResponseBase:
    sample = section.sample_pdf
    try:
        url = sample.url
        if url.startswith(("http://", "https://")):
            return HttpResponseRedirect(url)
        stream = sample.open("rb")
    except (OSError, ValueError):
        return _not_found()

    headers = delivery_headers("application/pdf", f"{section.slug}.pdf")
    response = FileResponse(stream, content_type=headers["Content-Type"])
    response["Content-Disposition"] = headers["Content-Disposition"]
    response["X-Content-Type-Options"] = headers["X-Content-Type-Options"]
    return response


SAMPLE_SENT = "The free chapter is on its way to your inbox."
NO_SAMPLE = "That book has no free chapter to send."


class PublicEbookSampleRequestView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [EbookSampleRequestThrottle]

    @extend_schema(
        operation_id="requestPublicEbookSample",
        summary="Email the free sample chapter's link (public)",
        request=EbookSampleRequestSerializer,
        responses={
            201: EbookSampleRequestResponseSerializer,
            404: DetailSerializer,
            409: DetailSerializer,
        },
    )
    def post(self, request: Request) -> Response:
        form = EbookSampleRequestSerializer(data=request.data)
        form.is_valid(raise_exception=True)

        sample_url = _sample_url_builder(request)
        try:
            asked = services.record_sample_request(
                ebook_slug=form.validated_data["ebookSlug"],
                email_address=form.validated_data["email"],
                study_tips_consent=form.validated_data["studyTipsConsent"],
                sample_url=sample_url,
            )
        except services.UnknownEbookError:
            return _not_found()
        except services.NoFreeSampleError:
            return Response({"detail": NO_SAMPLE}, status=status.HTTP_409_CONFLICT)

        return Response(
            {"message": SAMPLE_SENT, "samplePdfUrl": sample_url(asked.section)},
            status=status.HTTP_201_CREATED,
        )


class SignListView(APIView):
    """The road sign library, drawn by the frontend from each sign's specification."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="listSigns",
        summary="List the road signs",
        responses={200: SignListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.PRACTICE):
            return plan_needed()

        signs = Sign.objects.all().order_by("category", "order", "name")
        return Response({"signs": list(sign_map(signs.values_list("code", flat=True)).values())})


class PracticeSetView(APIView):
    """A set of questions to practise with, without their answers."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="getPracticeSet",
        summary="Get a set of practice questions",
        parameters=[
            OpenApiParameter("mode", str, OpenApiParameter.QUERY, enum=MODES, default="random"),
            OpenApiParameter(
                "topic", str, OpenApiParameter.QUERY, description="A chapter slug. Required when mode=topic."
            ),
            OpenApiParameter("count", int, OpenApiParameter.QUERY, default=10, description="Clamped to 1-50."),
        ],
        responses={200: PracticeSetResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.PRACTICE):
            return plan_needed()

        mode = request.query_params.get("mode", "random")
        count = _count_from(request.query_params.get("count"))

        questions = services.practisable(
            Question.objects.select_related("chapter", "media_sign", "media_image").prefetch_related(
                "options__sign", "options__image"
            )
        )
        questions = entitlements.visible_questions(student, questions, feature=Feature.PRACTICE)

        if mode == "topic":
            topic = request.query_params.get("topic")
            if not Chapter.objects.filter(slug=topic).exists():
                return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            questions = questions.filter(chapter__slug=topic)

        if mode == "mistakes":
            questions = questions.filter(pk__in=services.question_ids_answered_wrong(student))
        elif mode == "saved":
            questions = questions.filter(saved_by__student=student)
        elif mode == "weak":
            questions = questions.exclude(pk__in=services.question_ids_already_learnt(student))
        elif mode == "review":
            # Everything already attempted, right or wrong. A subquery rather than a join: a
            # join returns one row per attempt, and the random ordering defeats .distinct().
            questions = questions.filter(pk__in=services.question_ids_attempted(student))

        chosen = list(questions.order_by("?")[:count])

        return Response(
            {
                "questions": [services.student_view_of_question(question) for question in chosen],
                "signs": sign_map(_sign_codes_in(chosen)),
                "saved": services.saved_question_keys(student),
            }
        )


class OfflinePracticePackView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="getOfflinePracticePack",
        summary="Download the offline practice pack",
        description=(
            "Requires a bearer token and an active plan (402 if missing). Returns all available "
            "questions, answers and explanations for offline practice.\n\n"
            "**Versioning:** Compare `version` to detect pack changes.\n\n"
            "**Paging:** Returns the full pack by default. Use `limit` and `nextAfter` to paginate."
        ),
        parameters=[
            OpenApiParameter(
                "limit",
                int,
                OpenApiParameter.QUERY,
                required=False,
                description=f"Questions per page, 1–{offline.MAX_PAGE_SIZE}. Omit for the whole pack at once.",
            ),
            OpenApiParameter(
                "after",
                int,
                OpenApiParameter.QUERY,
                required=False,
                description="A question id to continue after — the previous page's `nextAfter`.",
            ),
        ],
        responses={200: OfflinePackResponseSerializer, 402: DetailSerializer},
    )
    def get(self, request: Request) -> Response:
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.PRACTICE):
            return plan_needed()

        questions = offline.practice_questions(student)
        page, next_after = offline.pack_page(
            questions,
            after=_positive_int(request.query_params.get("after")),
            limit=_page_size_from(request.query_params.get("limit")),
        )

        return Response(
            {
                **offline.pack_stamp(student, questions),
                "total": questions.count(),
                "questions": [offline.question_with_its_answer(question) for question in page],
                "signs": sign_map(offline.sign_codes_in(page)),
                "nextAfter": next_after,
            }
        )


def _page_size_from(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        limit = int(raw)
    except ValueError:
        return None
    return max(1, min(limit, offline.MAX_PAGE_SIZE))


def _positive_int(raw: str | None) -> int | None:
    try:
        value = int(raw) if raw else None
    except ValueError:
        return None
    return value if value is not None and value > 0 else None


class OfflineAnswerBatchView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="syncOfflineAnswers",
        summary="Synchronise answers given offline",
        description=(
            "Requires authentication and an active plan (402 if missing). Accepts up to "
            f"{offline.MAX_BATCH_ITEMS} answers per request.\n\n"
            "Each answer is validated independently. `answeredAt` determines the study date "
            "and requires a timezone offset. `clientId` prevents duplicate submissions."
        ),
        request=OfflineAnswerRequestSerializer(many=True),
        responses={200: OfflineAnswerBatchResponseSerializer, 400: DetailSerializer, 402: DetailSerializer},
    )
    def post(self, request: Request) -> Response:
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.PRACTICE):
            return plan_needed()

        sent = request.data.get("answers") if isinstance(request.data, dict) else request.data
        if not isinstance(sent, list):
            return Response({"detail": BATCH_NOT_A_LIST}, status=status.HTTP_400_BAD_REQUEST)
        if len(sent) > offline.MAX_BATCH_ITEMS:
            return Response({"detail": BATCH_TOO_LARGE}, status=status.HTTP_400_BAD_REQUEST)

        return Response({"results": offline.sync(student, [_submitted(item) for item in sent])})


def _submitted(item) -> offline.Answer | dict:
    if not isinstance(item, dict):
        return offline.rejected("", offline.Error.MALFORMED)

    submitted = OfflineAnswerRequestSerializer(data=item)
    if not submitted.is_valid():
        sent = item.get("clientId")
        client_id = sent if isinstance(sent, str) else ""
        code = (
            offline.Error.ANSWERED_AT_NOT_AWARE
            if offline.Error.ANSWERED_AT_NOT_AWARE in str(submitted.errors.get("answeredAt", ""))
            else offline.Error.MALFORMED
        )
        return offline.rejected(client_id[:64], code, detail=submitted.errors)

    valid = submitted.validated_data
    return offline.Answer(
        client_id=valid["clientId"],
        question_id=valid["questionId"],
        selected=valid["selected"],
        answered_at=valid["answeredAt"],
    )


def _count_from(raw: str | None) -> int:
    """How many questions to send back, kept inside sensible bounds whatever was asked for."""
    try:
        count = int(raw) if raw else 10
    except ValueError:
        count = 10
    return max(1, min(count, 50))


def _sign_codes_in(questions: list) -> set[str]:
    """Every sign a set of questions mentions, so the frontend can draw them all."""
    codes = set()
    for question in questions:
        if question.media_sign_id:
            codes.add(question.media_sign.code)
        codes.update(option.sign.code for option in question.options.all() if option.sign_id)
    return codes


class AnswerView(APIView):
    """Mark an answer and reveal what the right one was."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="checkAnswer",
        summary="Check an answer",
        request=AnswerRequestSerializer,
        responses={200: AnswerResponseSerializer},
    )
    def post(self, request: Request) -> Response:
        student = learner_in(request)
        feature = _answering_feature(student)
        if feature is None:
            return plan_needed()

        submitted = AnswerRequestSerializer(data=request.data)
        submitted.is_valid(raise_exception=True)

        question = (
            services.practisable(Question.objects.prefetch_related("options__sign", "options__image"))
            .filter(pk=submitted.validated_data["questionId"])
            .first()
        )
        if question is None or not entitlements.can_view(student, question, feature=feature):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        # Marked on the server: the answer was never in the page for the student to read.
        marked = services.mark_answer(question, submitted.validated_data["selected"])
        trial_progress.record_answer(student, question, marked["correct"])
        return Response(marked)


def _answering_feature(student) -> str | None:
    """What lets this student check an answer: practice, or the question checks inside lessons."""
    for feature in (Feature.PRACTICE, Feature.LESSONS):
        if entitlements.grants_feature(student, feature):
            return feature
    return None


def _exam_summary(
    exam: PracticeExam, question_count: int, hazards: dict | None = None, history: dict | None = None
) -> dict:
    hazards = hazards or {}
    # An exam this student has never sat, which is every exam until they sit one.
    history = history or {"attempts": 0, "bestPercent": 0, "lastAttemptId": None}
    return {
        "slug": exam.slug,
        "title": exam.title,
        "description": exam.description,
        "kind": exam.kind,
        "questionCount": question_count,
        "passMark": exam.pass_mark,
        "hazardPassMark": exam.hazard_pass_mark,
        "timeLimitSeconds": exam.time_limit_seconds,
        "clipCount": hazards.get("clipCount", 0),
        "hazardMaxScore": hazards.get("hazardMaxScore", 0) if history.get("attempts") else None,
        **history,
    }


def _wholly_included(student, exam: PracticeExam) -> tuple[bool, list]:
    """Whether the student's package covers every question in the exam, and those questions.

    An exam is all-or-nothing. Serving a shortened version would make its pass mark unreachable,
    and leaving the shortened version out of the response would leak which chapters a dearer
    package contains, so an exam a student is not entitled to in full is simply not offered.

    Mock-test packages ignore chapter package gates: the papers are the product, and those gates
    exist for course tiers. Practice exams stay closed to mock-only buyers elsewhere.
    """
    asked = list(services.questions_in_exam(exam))
    if entitlements.exams_from_mock_tests_only(student):
        return True, asked
    included = entitlements.visible_questions(student, services.questions_in_exam(exam), feature=Feature.EXAMS).count()
    return len(asked) == included, asked


def exam_for(slug: str) -> PracticeExam | None:
    return services.live(PracticeExam.objects.all()).filter(slug=slug).first()


def _may_use_exam(student, exam: PracticeExam) -> tuple[bool, list]:
    """Whether this student may see or sit ``exam``, and the questions it asks when they may.

    Mock-test packages open real mock papers only. Practice exams are a separate product.
    """
    if beyond_the_trial(student, exam):
        return False, []
    if entitlements.exams_from_mock_tests_only(student) and exam.kind != ExamKind.MOCK:
        return False, []
    return _wholly_included(student, exam)


class ExamListView(APIView):
    """The practice exams and mock tests on offer."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="listExams",
        summary="List the practice exams and mock tests",
        parameters=[
            OpenApiParameter(
                "kind", str, OpenApiParameter.QUERY, enum=[kind for kind, _ in ExamKind.choices], required=False
            )
        ],
        responses={200: ExamListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        exams = services.live(PracticeExam.objects.all()).order_by("order", "title")
        exams = reachable(student, exams, trial_content.TrialContent.exams)
        kind = request.query_params.get("kind")
        if entitlements.exams_from_mock_tests_only(student):
            # Practice exams can be sold separately; a mock package must not open them.
            exams = exams.filter(kind=ExamKind.MOCK) if not kind or kind == ExamKind.MOCK else exams.none()
        elif kind:
            exams = exams.filter(kind=kind)

        exams = list(exams)
        hazards = services.hazard_totals_for(exams)
        history = trial_progress.history_for(student, exams)

        listed = []
        for exam in exams:
            included, asked = _wholly_included(student, exam)
            if included:
                listed.append(_exam_summary(exam, len(asked), hazards.get(exam.pk), history.get(exam.pk)))

        return Response({"exams": listed, "sittingsRemaining": entitlements.exam_sittings_left(student)})


class ExamDetailView(APIView):
    """One exam to sit: its questions in order, without their answers."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="getExam",
        summary="Start an exam",
        description=(
            "This starts or resumes a learner's sitting on the server. "
            "The sitting is returned as `session`. If the learner already has an "
            "active sitting, it is resumed with previously saved answers. "
            "If the sitting has been open for more than 24 hours, a new one is started "
            "to ensure the questions are up to date."
        ),
        responses={200: ExamDetailResponseSerializer},
    )
    def get(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        exam = exam_for(slug)
        if exam is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        included, asked = _may_use_exam(student, exam)
        if not included:
            return plan_needed()

        # Refused before the exam starts rather than only at the end, so nobody sits a whole
        # paper to be told it cannot be marked.
        if entitlements.exam_sittings_left(student) == 0:
            return no_sittings_left()

        clips = list(services.clips_in_exam(exam))
        session = trial_progress.open_exam_session(student, exam)

        return Response(
            {
                "exam": _exam_summary(
                    exam,
                    len(asked),
                    {"clipCount": len(clips), "hazardMaxScore": sum(clip.top_score for clip in clips)},
                    trial_progress.history_for(student, [exam]).get(exam.pk),
                ),
                "questions": [services.student_view_of_question(question) for question in asked],
                "signs": sign_map(_sign_codes_in(asked)),
                "clips": [services.student_view_of_clip(clip) for clip in clips],
                "session": services.exam_session_view(session) if session is not None else None,
            }
        )


class ExamSubmitView(APIView):
    """Mark a finished sitting."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="submitExam",
        summary="Submit an exam to be marked",
        request=ExamSubmissionSerializer,
        responses={200: ExamResultResponseSerializer},
    )
    def post(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        exam = exam_for(slug)
        if exam is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        included, _ = _may_use_exam(student, exam)
        if not included:
            return plan_needed()

        submission = ExamSubmissionSerializer(data=request.data)
        submission.is_valid(raise_exception=True)

        # Marked on the server against every question the exam asks and every clip it shows, so a
        # sitting cannot be passed by sending back fewer answers than there were questions, nor a
        # hazard score claimed for a clip that was never clicked in.
        result = services.mark_exam(
            exam,
            submission.validated_data["answers"],
            submission.validated_data.get("hazardClicks"),
        )

        # Claimed and recorded in one transaction: the claim locks the purchases — or the trial —
        # that it counts, so two sittings sent at once cannot both spend the last one.
        with transaction.atomic():
            claimed = entitlements.claim_sitting(student)
            if claimed is None:
                return no_sittings_left()
            attempt_id, time_taken = trial_progress.record_sitting(
                student,
                exam,
                result,
                submission.validated_data.get("timeTakenSeconds"),
                subscription=claimed.subscription,
            )

        trial_content.reconcile(student)

        return Response(services.with_clip_videos({**result, "attemptId": attempt_id, "timeTakenSeconds": time_taken}))


class ExamSessionListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="listExamSessions",
        summary="Your unfinished exam sittings",
        responses={200: ExamSessionListResponseSerializer, 402: DetailSerializer},
    )
    def get(self, request: Request) -> Response:
        student = cast(User, request.user)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        sessions = services.unfinished_exam_sessions(student)
        return Response({"sessions": [services.exam_session_view(session) for session in sessions]})


def _open_session_of(student, session_id: int):
    return (
        ExamSession.objects.select_related("exam")
        .filter(pk=session_id, student=student, status=ExamSessionStatus.IN_PROGRESS)
        .first()
    )


def _paper_of(session: ExamSession) -> dict:
    question_ids, clip_slugs = services.exam_paper_keys(session.exam)
    return {
        "question_ids": set(question_ids),
        "clip_slugs": set(clip_slugs),
        "step_count": len(question_ids) + len(clip_slugs),
    }


class ExamSessionProgressView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="saveExamSessionProgress",
        summary="Save progress in an unfinished exam sitting",
        description=(
            "Updates the progress of an open sitting. The `revision` must match the "
            "latest version stored on the server. If the sitting has already been "
            "submitted or given up, the server returns a 409 response with its final "
            "state instead of saving the changes."
        ),
        request=ExamSessionProgressSerializer,
        responses={
            200: ExamSessionResponseSerializer,
            402: DetailSerializer,
            404: DetailSerializer,
            409: ExamSessionConflictResponseSerializer,
        },
    )
    def post(self, request: Request, session_id: int) -> Response:
        student = cast(User, request.user)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        session = _open_session_of(student, session_id)
        if session is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        sent = ExamSessionProgressSerializer(data=request.data, context=_paper_of(session))
        sent.is_valid(raise_exception=True)
        progress = sent.validated_data

        try:
            saved = services.save_exam_session_progress(
                session=session,
                answers=progress.get("answers"),
                hazard_clicks=progress.get("hazardClicks"),
                current_index=progress.get("currentIndex"),
                elapsed_seconds=progress.get("elapsedSeconds"),
                revision=progress["revision"],
            )
        except (services.StaleSessionError, services.SessionClosedError) as conflict:
            session.refresh_from_db()
            detail = SESSION_CLOSED if isinstance(conflict, services.SessionClosedError) else STALE_SESSION
            return Response(
                {"detail": detail, "session": services.exam_session_view(session)},
                status=status.HTTP_409_CONFLICT,
            )

        saved.exam = session.exam
        return Response({"session": services.exam_session_view(saved)})


class ExamSessionAbandonView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="abandonExamSession",
        summary="Give up an unfinished exam sitting",
        description=(
            "Ends the current sitting and frees up the slot, allowing a new one to "
            "start next time. If the sitting was already submitted from another "
            "device, it remains unchanged. The response includes `status` and "
            "`attemptId` to indicate what happened."
        ),
        request=None,
        responses={200: ExamSessionResponseSerializer, 402: DetailSerializer, 404: DetailSerializer},
    )
    def post(self, request: Request, session_id: int) -> Response:
        student = cast(User, request.user)
        if not entitlements.grants_feature(student, Feature.EXAMS):
            return plan_needed()

        session = _open_session_of(student, session_id)
        if session is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        return Response({"session": services.exam_session_view(services.abandon_exam_session(session))})


class ExamAttemptListView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="listExamAttempts",
        summary="Your attempts at an exam",
        responses={200: ExamAttemptListResponseSerializer},
    )
    def get(self, request: Request, slug: str) -> Response:
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.EXAMS):
            return plan_needed()

        exam = exam_for(slug)
        if exam is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        included, _ = _may_use_exam(student, exam)
        if not included:
            return plan_needed()

        attempts = [services.attempt_in_the_history(attempt) for attempt in services.attempts_of(student, exam)]

        return Response(
            {
                "attempts": attempts,
                "bestPercent": max((attempt["percent"] for attempt in attempts), default=0),
                "lastAttemptId": attempts[0]["id"] if attempts else None,
            }
        )


class AllExamAttemptsView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="listAllExamAttempts",
        summary="Your attempts across every exam",
        responses={200: AllExamAttemptsResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = cast(User, request.user)
        attempts = [services.attempt_across_exams(attempt) for attempt in services.all_attempts_of(student)]
        return Response({"attempts": attempts, "count": len(attempts)})


class ExamAttemptView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="getExamAttempt",
        summary="Read the results of a past attempt",
        responses={200: ExamAttemptResultResponseSerializer},
    )
    def get(self, request: Request, attempt_id: int) -> Response:
        student = cast(User, request.user)

        attempt = MockAttempt.objects.select_related("exam").filter(pk=attempt_id, student=student).first()
        if attempt is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        return Response(services.saved_result_of(attempt))


class LessonCompleteView(APIView):
    """Mark a lesson as finished.

    An explicit call rather than guessed from the lesson being fetched, because opening a page is
    not reading it — and the student pressing the button is the only thing that actually says so.
    """

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="completeLesson",
        summary="Mark a lesson as finished",
        request=None,
        responses={200: DoneResponseSerializer},
    )
    def post(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        subchapter = services.live_lesson(slug)
        if subchapter is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        if not entitlements.can_view(student, subchapter, feature=Feature.LESSONS):
            return plan_needed()

        trial_progress.mark_lesson_done(student, subchapter)
        trial_content.reconcile(student)
        return Response({"done": True})


class VideoProgressView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="saveVideoProgress",
        summary="Save where a learner is up to in a lesson video",
        request=VideoProgressRequestSerializer,
        responses={200: VideoProgressSerializer},
    )
    def post(self, request: Request, slug: str) -> Response:
        student = cast(User, request.user)
        video = services.live_video(slug)
        if video is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        if not entitlements.can_view(student, video, feature=Feature.LESSONS):
            return plan_needed()

        sent = VideoProgressRequestSerializer(data=request.data)
        sent.is_valid(raise_exception=True)

        progress = services.save_video_position(
            student=student,
            content=video,
            position_seconds=sent.validated_data["positionSeconds"],
            duration_seconds=sent.validated_data.get("durationSeconds"),
        )
        return Response({"slug": video.slug, **services.video_position_of(progress)})


class SavedQuestionView(APIView):
    """Put a question aside to come back to, or take it off the list."""

    permission_classes = [IsAuthenticated]

    @extend_schema(
        operation_id="saveQuestion", summary="Save a question", request=None, responses={200: SavedResponseSerializer}
    )
    def post(self, request: Request, key: str) -> Response:
        student, question = self._find(request, key)
        if question is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        SavedQuestion.objects.get_or_create(student=student, question=question)
        return Response({"saved": True})

    @extend_schema(
        operation_id="unsaveQuestion", summary="Unsave a question", responses={200: SavedResponseSerializer}
    )
    def delete(self, request: Request, key: str) -> Response:
        student, question = self._find(request, key)
        if question is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)

        SavedQuestion.objects.filter(student=student, question=question).delete()
        return Response({"saved": False})

    def _find(self, request: Request, key: str) -> tuple:
        """The question, if this student is allowed it. Addressed by key, as content refers to it."""
        student = cast(User, request.user)
        if not entitlements.has_feature(student, Feature.PRACTICE):
            return student, None

        question = services.live(Question.objects.all()).filter(key=key).first()
        if question is None or not entitlements.can_view(student, question, feature=Feature.PRACTICE):
            return student, None
        return student, question


class ProgressView(APIView):
    """How the student is getting on, for the Today screen."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="getProgress",
        summary="Your progress so far",
        responses={200: ProgressSummaryResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        return Response(trial_progress.progress_summary(learner_in(request)))


class HazardClipListView(APIView):
    """The hazard clips a student can practise with."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="listHazardClips",
        summary="List the hazard perception clips",
        responses={200: HazardClipListResponseSerializer},
    )
    def get(self, request: Request) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.HAZARD):
            return plan_needed()

        listing = services.for_practice(
            services.live(HazardClip.objects.select_related("media").prefetch_related("windows", "media__subtitles"))
        )
        listing = reachable(student, listing, trial_content.TrialContent.clips)
        clips = list(listing.order_by("order", "title"))
        stats = trial_progress.hazard_stats_for(student, clips)
        return Response({"clips": [services.student_view_of_clip(clip, stats[clip.pk]) for clip in clips]})


class HazardClipView(APIView):
    """One clip to watch."""

    permission_classes = [IsLearner]

    @extend_schema(operation_id="getHazardClip", summary="Watch a hazard clip", responses={200: HazardClipSerializer})
    def get(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.HAZARD):
            return plan_needed()

        clip = self._find(slug)
        if clip is None:
            return _not_found()
        if beyond_the_trial(student, clip):
            return plan_needed()

        stats = trial_progress.hazard_stats_for(student, [clip])
        return Response(services.student_view_of_clip(clip, stats[clip.pk]))

    def _find(self, slug: str):
        clips = HazardClip.objects.select_related("media").prefetch_related("windows", "media__subtitles")
        return services.watchable(services.live(clips)).filter(slug=slug).first()


class HazardAttemptView(APIView):
    """Score an attempt at a clip."""

    permission_classes = [IsLearner]

    @extend_schema(
        operation_id="submitHazardAttempt",
        summary="Submit an attempt at a hazard clip",
        request=HazardAttemptRequestSerializer,
        responses={200: HazardAttemptResponseSerializer},
    )
    def post(self, request: Request, slug: str) -> Response:
        student = learner_in(request)
        if not entitlements.grants_feature(student, Feature.HAZARD):
            return plan_needed()

        clips = services.watchable(services.live(HazardClip.objects.prefetch_related("windows")))
        clip = clips.filter(slug=slug).first()
        if clip is None:
            return _not_found()
        if beyond_the_trial(student, clip):
            return plan_needed()

        attempt = HazardAttemptRequestSerializer(data=request.data)
        attempt.is_valid(raise_exception=True)

        # Scored on the server: the client was never told when the hazards were.
        result = services.score_clip(clip, attempt.validated_data["clicks"])
        trial_progress.record_hazard_attempt(student, clip, result)
        trial_content.reconcile(student)
        return Response(result)
