import pytest
from django.urls import reverse

from apps.learning.models import (
    ChapterTranslation,
    EbookSectionTranslation,
    EbookTranslation,
    HazardClipTranslation,
    LearningContentTranslation,
    QuestionOptionTranslation,
    QuestionTranslation,
    SignTranslation,
    SubchapterTranslation,
)
from apps.learning.tests.conftest import sign_in

pytestmark = pytest.mark.django_db

TOPICS_URL = reverse("learn-topics")
PRACTICE_URL = reverse("learn-practice")
ANSWER_URL = reverse("learn-answer")
EBOOK_URL = reverse("learn-ebook")
PUBLIC_EBOOK_URL = reverse("learn-ebook-public")
SIGNS_URL = reverse("learn-signs")
OFFLINE_URL = reverse("learn-offline-practice")
HAZARD_URL = reverse("learn-hazard-clips")

WELSH = "cy"


def lesson_url(slug: str) -> str:
    return reverse("learn-lesson", args=[slug])


def extra_lesson(chapter, publisher, *, slug: str, title: str, order: int):
    from apps.learning import services
    from apps.learning.models import LearningContent, Subchapter

    lesson = Subchapter.objects.create(chapter=chapter, slug=slug, title=title, order=order)
    block = LearningContent.objects.create(
        subchapter=lesson, slug=f"{slug}-text", title=f"{title} text", body_html="<p>Text.</p>", order=1
    )
    services.publish(actor=publisher, instance=block)
    services.publish(actor=publisher, instance=lesson)
    return lesson


def in_welsh(api, url, **params):
    return api.get(url, params or None, HTTP_ACCEPT_LANGUAGE=WELSH)


@pytest.fixture
def welsh_tree(published_tree):
    chapter, subchapter, content = published_tree
    ChapterTranslation.objects.create(
        chapter=chapter, language=WELSH, title="Arwyddion ffordd", description="Disgrifiad Cymraeg"
    )
    SubchapterTranslation.objects.create(
        subchapter=subchapter, language=WELSH, title="Arwyddion rhybudd", summary="Crynodeb Cymraeg"
    )
    LearningContentTranslation.objects.create(
        content=content, language=WELSH, title="Beth maent yn ei olygu", body_html="<p>Testun Cymraeg.</p>"
    )
    return chapter, subchapter, content


class TestLessons:
    def test_topics_are_english_without_a_header(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL)

        topic = response.data["topics"][0]
        assert topic["title"] == "Road signs"
        assert topic["lessons"][0]["title"] == "Warning signs"

    def test_topics_are_welsh_when_welsh_is_asked_for(self, api, welsh_tree, student):
        response = in_welsh(sign_in(api, student()), TOPICS_URL)

        topic = response.data["topics"][0]
        assert topic["title"] == "Arwyddion ffordd"
        assert topic["description"] == "Disgrifiad Cymraeg"
        assert topic["lessons"][0]["title"] == "Arwyddion rhybudd"
        assert topic["lessons"][0]["summary"] == "Crynodeb Cymraeg"

    def test_a_lesson_and_its_blocks_are_welsh(self, api, welsh_tree, student):
        _, subchapter, _ = welsh_tree

        response = in_welsh(sign_in(api, student()), lesson_url(subchapter.slug))

        lesson = response.data["lesson"]
        assert lesson["title"] == "Arwyddion rhybudd"
        assert lesson["blocks"][0]["title"] == "Beth maent yn ei olygu"
        assert lesson["blocks"][0]["html"] == "<p>Testun Cymraeg.</p>"

    def test_the_topic_a_lesson_names_is_welsh_too(self, api, welsh_tree, student):
        _, subchapter, _ = welsh_tree

        response = in_welsh(sign_in(api, student()), lesson_url(subchapter.slug))

        assert response.data["topic"]["title"] == "Arwyddion ffordd"

    def test_the_english_row_is_untouched_by_serving_a_translation(self, api, welsh_tree, student):
        chapter, _, _ = welsh_tree

        in_welsh(sign_in(api, student()), TOPICS_URL)

        chapter.refresh_from_db()
        assert chapter.title == "Road signs"


class TestQuestions:
    @pytest.fixture
    def welsh_question(self, make_question, publisher):
        from apps.learning import services

        question = make_question(prompt="Which of these could distract you?", explanation="Because it does.")
        services.publish(actor=publisher, instance=question)
        QuestionTranslation.objects.create(
            question=question, language=WELSH, prompt="Pa un o'r rhain?", explanation="Esboniad Cymraeg"
        )
        for option in question.options.all():
            QuestionOptionTranslation.objects.create(option=option, language=WELSH, text=f"Ateb {option.option_id}")
        return question

    def test_a_practice_set_is_welsh_including_its_answers(self, api, welsh_question, student):
        response = in_welsh(sign_in(api, student()), PRACTICE_URL)

        question = response.data["questions"][0]
        assert question["prompt"] == "Pa un o'r rhain?"
        assert sorted(option["text"] for option in question["options"]) == [
            "Ateb a",
            "Ateb b",
            "Ateb c",
            "Ateb d",
        ]

    def test_a_practice_set_is_english_without_a_header(self, api, welsh_question, student):
        response = sign_in(api, student()).get(PRACTICE_URL)

        question = response.data["questions"][0]
        assert question["prompt"] == "Which of these could distract you?"
        assert question["options"][0]["text"] == "Answer a"

    def test_the_explanation_after_answering_is_welsh(self, api, welsh_question, student):
        response = sign_in(api, student()).post(
            ANSWER_URL,
            {"questionId": welsh_question.pk, "selected": ["a"]},
            format="json",
            HTTP_ACCEPT_LANGUAGE=WELSH,
        )

        assert response.status_code == 200
        assert response.data["explanation"] == "Esboniad Cymraeg"

    def test_the_explanation_is_english_without_a_header(self, api, welsh_question, student):
        response = sign_in(api, student()).post(
            ANSWER_URL, {"questionId": welsh_question.pk, "selected": ["a"]}, format="json"
        )

        assert response.data["explanation"] == "Because it does."

    def test_a_question_asked_inside_a_lesson_is_welsh(self, api, welsh_question, published_tree, student):
        from apps.learning import services
        from apps.learning.models import ContentType, LearningContent

        _, subchapter, _ = published_tree
        check = LearningContent.objects.create(
            subchapter=subchapter,
            slug="check-yourself",
            title="Check yourself",
            content_type=ContentType.QUESTION,
            question=welsh_question,
            order=2,
        )
        services.publish(actor=self._publisher(), instance=check)

        response = in_welsh(sign_in(api, student()), lesson_url(subchapter.slug))

        served = response.data["questions"][welsh_question.key]
        assert served["prompt"] == "Pa un o'r rhain?"
        assert served["options"][0]["text"] == "Ateb a"

    def _publisher(self):
        from apps.accounts.models import User

        return User.objects.filter(email="publisher@example.com").first()

    def test_the_offline_pack_is_welsh(self, api, welsh_question, student):
        response = in_welsh(sign_in(api, student()), OFFLINE_URL)

        assert response.data["questions"][0]["prompt"] == "Pa un o'r rhain?"

    def test_the_offline_pack_is_a_different_version_in_each_language(self, api, welsh_question, student):
        signed_in = sign_in(api, student())

        english = signed_in.get(OFFLINE_URL).data["version"]
        welsh = in_welsh(signed_in, OFFLINE_URL).data["version"]

        assert english != welsh

    def test_editing_a_translation_moves_the_welsh_version_only(self, api, welsh_question, student):
        signed_in = sign_in(api, student())
        english = signed_in.get(OFFLINE_URL).data["version"]
        welsh = in_welsh(signed_in, OFFLINE_URL).data["version"]

        row = QuestionTranslation.objects.get(question=welsh_question, language=WELSH)
        row.prompt = "Cwestiwn newydd"
        row.save()

        assert signed_in.get(OFFLINE_URL).data["version"] == english
        assert in_welsh(signed_in, OFFLINE_URL).data["version"] != welsh


class TestSigns:
    def test_the_sign_library_is_welsh(self, api, sign, student):
        SignTranslation.objects.create(sign=sign, language=WELSH, name="Ildiwch", meaning="Ystyr Cymraeg")

        response = in_welsh(sign_in(api, student()), SIGNS_URL)

        served = response.data["signs"][0]
        assert served["name"] == "Ildiwch"
        assert served["meaning"] == "Ystyr Cymraeg"
        assert served["code"] == "give-way"


class TestEbooks:
    @pytest.fixture
    def welsh_book(self, read_online):
        section = read_online.sections.first()
        EbookTranslation.objects.create(
            ebook=read_online, language=WELSH, title="Canllaw astudio", description="Disgrifiad"
        )
        EbookSectionTranslation.objects.create(
            section=section, language=WELSH, title="Yr hierarchaeth", summary="Crynodeb", body_html="<p>Rheol H1.</p>"
        )
        return read_online, section

    def test_the_shelf_is_welsh(self, api, welsh_book, student):
        response = in_welsh(sign_in(api, student()), EBOOK_URL)

        book = response.data["ebooks"][0]
        assert book["title"] == "Canllaw astudio"
        assert book["sections"][0]["title"] == "Yr hierarchaeth"

    def test_a_book_being_read_is_welsh(self, api, welsh_book, student):
        book, _ = welsh_book

        response = in_welsh(sign_in(api, student()), reverse("learn-ebook-detail", args=[book.slug]))

        assert response.data["ebook"]["title"] == "Canllaw astudio"
        assert response.data["sections"][0]["title"] == "Yr hierarchaeth"
        assert response.data["sections"][0]["blocks"][0]["html"] == "<p>Rheol H1.</p>"

    def test_the_public_outline_is_welsh(self, api, welsh_book):
        response = in_welsh(api, PUBLIC_EBOOK_URL)

        book = response.data["ebooks"][0]
        assert book["title"] == "Canllaw astudio"
        assert book["sections"][0]["title"] == "Yr hierarchaeth"

    def test_the_public_outline_is_english_without_a_header(self, api, welsh_book):
        response = api.get(PUBLIC_EBOOK_URL)

        assert response.data["ebooks"][0]["title"] == "Study guide"


class TestHazardClips:
    def test_a_clip_is_welsh(self, api, make_clip, publisher, student):
        from apps.learning import services

        clip = make_clip(title="Country lane")
        clip.description = "A lane."
        clip.save(update_fields=["description"])
        services.publish(actor=publisher, instance=clip)
        HazardClipTranslation.objects.create(
            clip=clip, language=WELSH, title="Lôn wledig", description="Disgrifiad Cymraeg"
        )

        response = in_welsh(sign_in(api, student()), HAZARD_URL)

        assert response.data["clips"][0]["title"] == "Lôn wledig"
        assert response.data["clips"][0]["description"] == "Disgrifiad Cymraeg"


class TestChoosingTheLanguage:
    def test_a_regional_variant_counts_as_its_language(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="cy-GB")

        assert response.data["topics"][0]["title"] == "Arwyddion ffordd"

    def test_an_unsupported_language_falls_back_to_english(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="de-DE")

        assert response.data["topics"][0]["title"] == "Road signs"

    def test_english_variants_are_served_the_material_itself(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="en-US,en;q=0.9")

        assert response.data["topics"][0]["title"] == "Road signs"

    def test_the_first_supported_language_in_the_list_wins(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="de;q=0.9,cy;q=0.8")

        assert response.data["topics"][0]["title"] == "Arwyddion ffordd"

    def test_a_language_refused_outright_is_not_chosen(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="cy;q=0, en")

        assert response.data["topics"][0]["title"] == "Road signs"

    def test_nonsense_in_the_header_is_ignored(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="!!!")

        assert response.status_code == 200
        assert response.data["topics"][0]["title"] == "Road signs"

    def test_a_welsh_request_does_not_colour_the_next_one(self, api, welsh_tree, student):
        learner = student()

        welsh = in_welsh(sign_in(api, learner), TOPICS_URL)
        english = sign_in(api, learner).get(TOPICS_URL)

        assert welsh.data["topics"][0]["title"] == "Arwyddion ffordd"
        assert english.data["topics"][0]["title"] == "Road signs"

    def test_the_response_says_it_varies_by_language(self, api, welsh_tree, student):
        response = in_welsh(sign_in(api, student()), TOPICS_URL)

        assert "Accept-Language" in response["Vary"]

    def test_a_language_with_no_row_yet_shows_the_english(self, api, welsh_tree, student):
        response = sign_in(api, student()).get(TOPICS_URL, HTTP_ACCEPT_LANGUAGE="pl")

        assert response.data["topics"][0]["title"] == "Road signs"


class TestPartialTranslations:
    def test_an_untranslated_field_keeps_its_english(self, api, published_tree, student):
        chapter, _, _ = published_tree
        ChapterTranslation.objects.create(chapter=chapter, language=WELSH, title="Arwyddion ffordd", description="")

        response = in_welsh(sign_in(api, student()), TOPICS_URL)

        topic = response.data["topics"][0]
        assert topic["title"] == "Arwyddion ffordd"
        assert topic["description"] == chapter.description

    def test_an_item_with_no_row_at_all_keeps_its_english(self, api, welsh_tree, student, publisher):
        chapter, _, _ = welsh_tree
        extra_lesson(chapter, publisher, slug="order-signs", title="Order signs", order=2)

        response = in_welsh(sign_in(api, student()), TOPICS_URL)

        titles = [lesson["title"] for lesson in response.data["topics"][0]["lessons"]]
        assert "Order signs" in titles
        assert "Arwyddion rhybudd" in titles


class TestItCostsWhatItShould:
    def test_an_english_request_makes_the_queries_it_always_did(
        self, api, welsh_tree, student, django_assert_num_queries
    ):
        learner = student()
        sign_in(api, learner).get(TOPICS_URL)

        with django_assert_num_queries(_queries_for(api, TOPICS_URL)):
            api.get(TOPICS_URL)

    def test_a_welsh_topic_list_costs_two_more_queries_whatever_its_size(
        self, api, welsh_tree, student, publisher, django_assert_num_queries
    ):
        chapter, _, _ = welsh_tree
        for number in range(2, 6):
            extra = extra_lesson(chapter, publisher, slug=f"lesson-{number}", title=f"Lesson {number}", order=number)
            SubchapterTranslation.objects.create(subchapter=extra, language=WELSH, title=f"Gwers {number}")

        learner = student()
        sign_in(api, learner)
        english = _queries_for(api, TOPICS_URL)

        with django_assert_num_queries(english + 2):
            in_welsh(api, TOPICS_URL)

    def test_serving_a_translation_writes_nothing(self, api, welsh_tree, student):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        sign_in(api, student())

        with CaptureQueriesContext(connection) as queries:
            in_welsh(api, TOPICS_URL)

        written = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        assert written == []


def _queries_for(api, url) -> int:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        api.get(url)
    return len(queries.captured_queries)


class TestTheResolver:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (None, ""),
            ("", ""),
            ("en", ""),
            ("en-GB", ""),
            ("cy", "cy"),
            ("CY", "cy"),
            ("cy-GB", "cy"),
            ("pl-PL", "pl"),
            ("ro", "ro"),
            ("ur", ""),
            ("*", ""),
            ("de,cy;q=0.5", "cy"),
            ("cy;q=0, pl", "pl"),
        ],
    )
    def test_it_resolves_a_header_to_a_language_we_have_material_in(self, header, expected):
        from apps.learning import translations

        assert translations.resolve(header) == expected

    def test_nothing_is_active_outside_a_request(self):
        from apps.learning import translations

        assert translations.active() == ""
