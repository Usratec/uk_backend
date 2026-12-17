import pytest
from django.urls import reverse

from apps.core.models import PublishStatus
from apps.learning import services
from apps.learning.models import Chapter, EbookSection
from apps.learning.tests.conftest import sign_in

pytestmark = pytest.mark.django_db

EBOOK_URL = reverse("learn-ebook")
PRACTICE_URL = reverse("learn-practice")


def detail_url(slug: str) -> str:
    return reverse("learn-ebook-detail", args=[slug])


def quick_check(client, section_slug: str):
    return client.get(PRACTICE_URL, {"mode": "quick-check", "section": section_slug, "count": 50})


@pytest.fixture
def chapters(chapter):
    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])
    motorways = Chapter.objects.create(slug="motorways", title="Motorways", order=2, status=PublishStatus.PUBLISHED)
    return {"road-signs": chapter, "motorways": motorways}


@pytest.fixture
def book_with_two_chapters(make_ebook, make_section, make_question, publisher, chapters):
    book = make_ebook(slug="study-guide", title="Study guide", file=None)
    services.publish(actor=publisher, instance=book)

    sections = {}
    for order, (section_slug, chapter_slug) in enumerate(
        (("signs-chapter", "road-signs"), ("motorway-chapter", "motorways")), start=1
    ):
        section = make_section(
            book, slug=section_slug, title=section_slug, order=order, chapter=chapters[chapter_slug]
        )
        services.publish(actor=publisher, instance=section)
        section.refresh_from_db()
        sections[section_slug] = section

        question = make_question(key=f"{chapter_slug}-q", chapter=chapters[chapter_slug])
        services.publish(actor=publisher, instance=question)

    book.refresh_from_db()
    return book, sections


class TestTheLinkItself:
    def test_a_section_can_be_linked_to_a_course_chapter(self, make_ebook, make_section, chapter):
        book = make_ebook(file=None)
        section = make_section(book, chapter=chapter)

        assert EbookSection.objects.get(pk=section.pk).chapter == chapter
        assert list(chapter.ebook_sections.all()) == [section]

    def test_a_section_without_one_is_perfectly_valid(self, make_ebook, make_section):
        section = make_section(make_ebook(file=None))

        assert section.chapter is None

    def test_deleting_the_course_chapter_leaves_the_book_chapter_alone(self, make_ebook, make_section, chapter):
        section = make_section(make_ebook(file=None), chapter=chapter)

        chapter.delete()
        section.refresh_from_db()

        assert section.chapter is None
        assert EbookSection.objects.filter(pk=section.pk).exists()


class TestWhatTheApiSays:
    def test_the_shelf_names_each_chapter_s_topic(self, api, student, book_with_two_chapters):
        _, sections = book_with_two_chapters

        response = sign_in(api, student()).get(EBOOK_URL)

        contents = response.data["ebooks"][0]["sections"]
        assert [item["topic"]["slug"] for item in contents] == ["road-signs", "motorways"]
        assert contents[0]["topic"]["title"] == "Road signs"

    def test_the_book_itself_names_them_too(self, api, student, book_with_two_chapters):
        book, _ = book_with_two_chapters

        response = sign_in(api, student()).get(detail_url(book.slug))

        assert response.data["sections"][0]["topic"]["slug"] == "road-signs"

    def test_an_unlinked_chapter_reports_null_rather_than_failing(self, api, student, read_online):
        response = sign_in(api, student()).get(detail_url(read_online.slug))

        assert response.status_code == 200
        assert response.data["sections"][0]["topic"] is None

    def test_the_fields_a_chapter_already_had_are_all_still_there(self, api, student, read_online):
        response = sign_in(api, student()).get(detail_url(read_online.slug))

        section = response.data["sections"][0]
        assert {"slug", "title", "summary", "number", "read", "blocks"} <= set(section)
        assert section["blocks"][0]["html"] == "<p>Rule H1.</p>"

    def test_the_public_outline_is_left_as_it_was(self, api, book_with_two_chapters):
        response = api.get(reverse("learn-ebook-public"))

        assert response.status_code == 200
        assert "topic" not in response.data["ebooks"][0]["sections"][0]

    def test_the_shelf_does_not_ask_once_per_chapter(
        self, api, student, book_with_two_chapters, django_assert_num_queries
    ):
        client = sign_in(api, student())
        client.get(EBOOK_URL)

        with django_assert_num_queries(4):
            client.get(EBOOK_URL)


class TestTheQuickCheckQuestions:
    def test_a_chapter_s_check_asks_its_own_chapter_s_questions(self, api, student, book_with_two_chapters):
        response = quick_check(sign_in(api, student()), "signs-chapter")

        assert response.status_code == 200
        assert [question["key"] for question in response.data["questions"]] == ["road-signs-q"]

    def test_another_chapter_s_check_asks_different_ones(self, api, student, book_with_two_chapters):
        response = quick_check(sign_in(api, student()), "motorway-chapter")

        assert [question["key"] for question in response.data["questions"]] == ["motorways-q"]

    def test_a_chapter_with_no_link_has_no_check_rather_than_somebody_else_s(
        self, api, student, book_with_two_chapters, chapters
    ):
        book, sections = book_with_two_chapters
        sections["signs-chapter"].chapter = None
        sections["signs-chapter"].save(update_fields=["chapter"])

        response = quick_check(sign_in(api, student()), "signs-chapter")

        assert response.status_code == 404

    def test_asking_about_a_chapter_that_does_not_exist_is_not_found(self, api, student, book_with_two_chapters):
        assert quick_check(sign_in(api, student()), "no-such-chapter").status_code == 404

    def test_asking_without_naming_a_chapter_is_not_found(self, api, student, book_with_two_chapters):
        response = sign_in(api, student()).get(PRACTICE_URL, {"mode": "quick-check"})

        assert response.status_code == 404

    def test_a_draft_chapter_of_the_book_has_no_check(self, api, student, book_with_two_chapters, make_section):
        book, _ = book_with_two_chapters
        make_section(book, slug="unfinished", title="Unfinished", order=3)

        assert quick_check(sign_in(api, student()), "unfinished").status_code == 404

    def test_a_draft_question_is_still_kept_out_of_a_check(
        self, api, student, book_with_two_chapters, make_question, chapters
    ):
        make_question(key="unfinished-q", chapter=chapters["road-signs"])

        response = quick_check(sign_in(api, student()), "signs-chapter")

        assert [question["key"] for question in response.data["questions"]] == ["road-signs-q"]

    def test_a_question_outside_the_package_is_still_kept_out(
        self, api, student, book_with_two_chapters, chapters, packages
    ):
        chapters["road-signs"].only_for_packages.add(packages["premium"])

        response = quick_check(sign_in(api, student("starter")), "signs-chapter")

        assert response.data["questions"] == []

    def test_the_answers_are_still_not_in_the_response(self, api, student, book_with_two_chapters):
        response = quick_check(sign_in(api, student()), "signs-chapter")

        assert "is_correct" not in str(response.data)

    def test_a_lapsed_student_may_quick_check_on_the_free_allowance(self, api, book_with_two_chapters, db):
        from apps.accounts.models import User

        lapsed = User.objects.create_user(email="lapsed@example.com", first_name="Lee")

        response = quick_check(sign_in(api, lapsed), "signs-chapter")

        assert response.status_code == 200
        assert [question["key"] for question in response.data["questions"]] == ["road-signs-q"]
        assert response.data["remainingFreeQuestions"] == 5


class TestTheOtherWaysToPractise:
    def test_practising_a_topic_by_slug_is_unchanged(self, api, student, book_with_two_chapters):
        response = sign_in(api, student()).get(PRACTICE_URL, {"mode": "topic", "topic": "motorways", "count": 50})

        assert [question["key"] for question in response.data["questions"]] == ["motorways-q"]

    def test_random_practice_still_draws_on_the_whole_bank(self, api, student, book_with_two_chapters):
        response = sign_in(api, student()).get(PRACTICE_URL, {"count": 50})

        assert sorted(question["key"] for question in response.data["questions"]) == [
            "motorways-q",
            "road-signs-q",
        ]


class TestLinkingItInTheAdmin:
    def test_the_chapter_can_be_chosen_on_the_section_screen(self, editor_client, read_online):
        section = read_online.sections.first()

        page = editor_client.get(reverse("admin:learning_ebooksection_change", args=[section.pk])).content.decode()

        assert "The quick check" in page
        assert "id_chapter" in page

    def test_an_editor_can_link_a_chapter(self, editor_client, read_online, chapter):
        section = read_online.sections.get()
        url = reverse("admin:learning_ebooksection_change", args=[section.pk])

        editor_client.post(
            url,
            {
                "ebook": read_online.pk,
                "title": section.title,
                "slug": section.slug,
                "summary": section.summary,
                "chapter": chapter.pk,
                "body_html": section.body_html,
                "media": "",
                "order": section.order,
                "publish_from": "",
            },
            follow=True,
        )
        section.refresh_from_db()

        assert section.chapter == chapter

    def test_leaving_it_empty_is_accepted(self, editor_client, read_online, chapter):
        section = read_online.sections.get()
        section.chapter = chapter
        section.save(update_fields=["chapter"])

        editor_client.post(
            reverse("admin:learning_ebooksection_change", args=[section.pk]),
            {
                "ebook": read_online.pk,
                "title": section.title,
                "slug": section.slug,
                "summary": section.summary,
                "chapter": "",
                "body_html": section.body_html,
                "media": "",
                "order": section.order,
                "publish_from": "",
            },
            follow=True,
        )
        section.refresh_from_db()

        assert section.chapter is None
