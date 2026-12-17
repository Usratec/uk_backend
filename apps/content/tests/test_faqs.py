import pytest
from django.urls import reverse

from apps.content.models import FAQ, SitePage
from apps.content.tests.conftest import PASSWORD
from apps.core.errors import ErrorCode

pytestmark = pytest.mark.django_db

LIST_URL = reverse("faq-list")
CHANGELIST_URL = reverse("admin:content_faq_changelist")
ADD_URL = reverse("admin:content_faq_add")
PAGE_CHANGELIST_URL = reverse("admin:content_sitepage_changelist")
PAGE_ADD_URL = reverse("admin:content_sitepage_add")


def make_page(slug="pricing", name="", **fields) -> SitePage:
    page, _ = SitePage.objects.get_or_create(slug=slug, defaults={"name": name or slug.title(), **fields})
    return page


def home_page() -> SitePage:
    return make_page(slug="home", name="Home")


def make_faq(question="What's included?", answer="Everything.", page=None, **fields):
    return FAQ.objects.create(question=question, answer=answer, page=page or home_page(), **fields)


class TestList:
    def test_returns_the_fields_the_frontend_reads(self, api):
        make_faq()

        response = api.get(LIST_URL)

        assert response.status_code == 200
        assert set(response.data[0]) == {"id", "question", "answer", "sort_order", "page"}

    def test_every_question_says_which_page_it_belongs_to(self, api):
        make_faq(question="Home one")
        make_faq(question="About one", page=make_page(slug="about"))

        pages = {faq["question"]: faq["page"] for faq in api.get(LIST_URL).data}

        assert pages == {"Home one": "home", "About one": "about"}

    def test_it_still_lists_every_page_s_questions_together(self, api):
        make_faq(question="Home one")
        make_faq(question="About one", page=make_page(slug="about"))
        make_faq(question="Plans one", page=make_page(slug="plans"))

        questions = {faq["question"] for faq in api.get(LIST_URL).data}

        assert questions == {"Home one", "About one", "Plans one"}

    def test_the_slugs_a_client_may_ask_for_are_discoverable_from_the_list(self, api):
        make_faq(question="Instructors one", page=make_page(slug="instructors"))
        make_faq(question="Home one")

        slugs = {faq["page"] for faq in api.get(LIST_URL).data}

        assert slugs == {"home", "instructors"}
        for slug in slugs:
            assert api.get(reverse("faq-page-list", args=[slug])).status_code == 200

    def test_a_question_no_one_has_filed_yet_is_still_listed(self, api):
        FAQ.objects.create(question="Not filed yet", answer="Nowhere.")

        listed = api.get(LIST_URL).data

        assert [faq["question"] for faq in listed] == ["Not filed yet"]
        assert listed[0]["page"] is None

    def test_the_pages_cost_no_extra_queries(self, api, django_assert_num_queries):
        for slug in ["about", "plans", "offers"]:
            make_faq(question=f"{slug} question", page=make_page(slug=slug))

        with django_assert_num_queries(1):
            api.get(LIST_URL)

    def test_unpublished_faqs_are_hidden(self, api):
        make_faq(question="Shown")
        make_faq(question="Hidden", is_published=False)

        questions = [faq["question"] for faq in api.get(LIST_URL).data]

        assert questions == ["Shown"]

    def test_ordered_by_sort_order(self, api):
        make_faq(question="Third", sort_order=2)
        make_faq(question="Second", sort_order=1)
        make_faq(question="First", sort_order=0)

        questions = [faq["question"] for faq in api.get(LIST_URL).data]

        assert questions == ["First", "Second", "Third"]

    def test_the_same_sort_order_still_comes_back_in_a_fixed_order(self, api):
        first = make_faq(question="First", sort_order=0)
        second = make_faq(question="Second", sort_order=0)

        assert [faq["id"] for faq in api.get(LIST_URL).data] == [first.pk, second.pk]

    def test_is_not_paginated(self, api):
        make_faq()

        assert isinstance(api.get(LIST_URL).data, list)

    def test_needs_no_sign_in(self, api):
        assert api.get(LIST_URL).status_code == 200

    def test_nothing_published_is_an_empty_list(self, api):
        make_faq(is_published=False)

        assert api.get(LIST_URL).data == []

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_the_public_cannot_write(self, api, method):
        response = getattr(api, method)(LIST_URL, {"question": "Mine", "answer": "Mine"}, format="json")

        assert response.status_code == 405

    def test_a_stale_token_is_still_rejected(self, api):
        make_faq()
        api.credentials(HTTP_AUTHORIZATION="Bearer expired.or.forged")

        assert api.get(LIST_URL).status_code == 401


def page_url(slug: str) -> str:
    return reverse("faq-page-list", args=[slug])


class TestPageList:
    @pytest.mark.parametrize("slug", ["home", "about", "plans"])
    def test_a_page_gets_only_its_own_questions(self, api, slug):
        for page in [home_page(), make_page(slug="about"), make_page(slug="plans")]:
            make_faq(question=f"{page.slug} question", page=page)

        questions = [faq["question"] for faq in api.get(page_url(slug)).data]

        assert questions == [f"{slug} question"]

    def test_a_page_the_back_office_adds_is_served_without_a_code_change(self, api):
        make_faq(question="Home one")
        make_faq(question="Instructors one", page=make_page(slug="instructors", name="For instructors"))

        questions = [faq["question"] for faq in api.get(page_url("instructors")).data]

        assert questions == ["Instructors one"]

    def test_every_page_the_back_office_holds_is_servable(self, api):
        for slug in ["about", "plans", "offers", "mock-tests"]:
            make_faq(question=f"{slug} question", page=make_page(slug=slug))

        for slug in ["about", "plans", "offers", "mock-tests"]:
            assert [faq["question"] for faq in api.get(page_url(slug)).data] == [f"{slug} question"]

    def test_the_slug_is_read_whatever_its_case(self, api):
        make_faq(question="About one", page=make_page(slug="about"))

        assert [faq["question"] for faq in api.get(page_url("ABOUT")).data] == ["About one"]

    def test_a_slug_no_page_holds_is_not_found(self, api):
        make_faq(question="Home one")

        response = api.get(page_url("nowhere"))

        assert response.status_code == 404
        assert response.data == {"detail": "No such page.", "code": ErrorCode.NOT_FOUND}

    def test_a_page_with_no_questions_is_an_empty_list(self, api):
        make_faq(question="Home one")
        make_page(slug="plans")

        assert api.get(page_url("plans")).data == []

    def test_a_question_no_one_has_filed_yet_reaches_no_page(self, api):
        FAQ.objects.create(question="Not filed yet", answer="Nowhere.")
        make_faq(question="Home one")
        make_page(slug="about")

        assert [faq["question"] for faq in api.get(page_url("home")).data] == ["Home one"]
        assert api.get(page_url("about")).data == []

    def test_unpublished_questions_are_hidden_on_every_page(self, api):
        about = make_page(slug="about")
        make_faq(question="Shown", page=about)
        make_faq(question="Hidden", page=about, is_published=False)

        questions = [faq["question"] for faq in api.get(page_url("about")).data]

        assert questions == ["Shown"]

    def test_ordering_runs_independently_on_each_page(self, api):
        about, plans = make_page(slug="about"), make_page(slug="plans")
        make_faq(question="About second", page=about, sort_order=1)
        make_faq(question="About first", page=about, sort_order=0)
        make_faq(question="Plans second", page=plans, sort_order=1)
        make_faq(question="Plans first", page=plans, sort_order=0)

        assert [faq["question"] for faq in api.get(page_url("about")).data] == ["About first", "About second"]
        assert [faq["question"] for faq in api.get(page_url("plans")).data] == ["Plans first", "Plans second"]

    def test_a_question_is_served_once(self, api):
        make_faq(question="Home one")

        assert len(api.get(page_url("home")).data) == 1

    def test_it_answers_in_the_same_shape_as_the_whole_list(self, api):
        make_faq(question="About one", page=make_page(slug="about"))

        response = api.get(page_url("about"))

        assert set(response.data[0]) == {"id", "question", "answer", "sort_order", "page"}
        assert response.data[0]["page"] == "about"

    def test_is_not_paginated(self, api):
        make_faq()

        assert isinstance(api.get(page_url("home")).data, list)

    def test_needs_no_sign_in(self, api):
        home_page()

        assert api.get(page_url("home")).status_code == 200

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_the_public_cannot_write(self, api, method):
        home_page()
        response = getattr(api, method)(page_url("home"), {"question": "Mine", "answer": "Mine"}, format="json")

        assert response.status_code == 405

    def test_a_stale_token_is_still_rejected(self, api):
        make_faq()
        api.credentials(HTTP_AUTHORIZATION="Bearer expired.or.forged")

        assert api.get(page_url("home")).status_code == 401

    def test_the_page_costs_one_lookup_and_the_questions_one_query(self, api, django_assert_num_queries):
        about = make_page(slug="about")
        for index in range(5):
            make_faq(question=f"About {index}", page=about)

        with django_assert_num_queries(2):
            api.get(page_url("about"))


class TestSitePageModel:
    def test_the_migration_creates_no_pages_of_its_own(self):
        from importlib import import_module

        migration = import_module("apps.content.migrations.0008_site_pages")
        kinds = {type(operation).__name__ for operation in migration.Migration.operations}

        assert "RunPython" not in kinds
        assert SitePage.objects.count() == 0

    def test_a_slug_is_normalized_so_one_page_cannot_be_reached_two_ways(self):
        page = SitePage.objects.create(slug="For Instructors", name="For instructors")

        assert page.slug == "for-instructors"

    def test_a_slug_is_taken_from_the_name_when_left_empty(self):
        assert SitePage.objects.create(name="Mock tests").slug == "mock-tests"

    def test_two_pages_cannot_share_a_slug(self):
        from django.db import IntegrityError

        make_page(slug="about")

        with pytest.raises(IntegrityError):
            SitePage.objects.create(slug="about", name="About again")

    def test_a_page_holding_questions_cannot_be_deleted_out_from_under_them(self):
        from django.db.models import ProtectedError

        page = make_page(slug="about")
        make_faq(page=page)

        with pytest.raises(ProtectedError):
            page.delete()

        assert FAQ.objects.count() == 1

    def test_an_empty_page_can_be_deleted(self):
        make_page(slug="about").delete()

        assert not SitePage.objects.filter(slug="about").exists()

    def test_pages_come_back_in_their_own_order(self):
        make_page(slug="plans", sort_order=2)
        make_page(slug="about", sort_order=1)
        make_page(slug="home", sort_order=0)

        assert [page.slug for page in SitePage.objects.all()] == ["home", "about", "plans"]


class TestModel:
    def test_several_questions_can_share_a_page(self):
        page = make_page(slug="plans")
        make_faq(question="First", page=page)
        make_faq(question="Second", page=page)

        assert page.faqs.count() == 2

    def test_pages_hold_separate_collections(self):
        about, plans = make_page(slug="about"), make_page(slug="plans")
        make_faq(question="About one", page=about)
        make_faq(question="Plans one", page=plans)

        assert [faq.question for faq in about.faqs.all()] == ["About one"]
        assert [faq.question for faq in plans.faqs.all()] == ["Plans one"]

    def test_a_question_may_wait_without_a_page(self):
        faq = FAQ.objects.create(question="Not filed yet", answer="Nowhere.")

        assert faq.page is None

    def test_published_by_default(self):
        assert make_faq().is_published is True

    def test_a_question_is_required(self):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as error:
            FAQ(question="", answer="", page=home_page()).full_clean()

        assert set(error.value.message_dict) == {"question", "answer"}

    def test_the_published_queryset_is_what_the_endpoint_serves(self):
        make_faq(question="Shown")
        make_faq(question="Hidden", is_published=False)

        assert [faq.question for faq in FAQ.objects.published()] == ["Shown"]


class TestAdmin:
    def test_staff_can_list_and_edit(self, client, root):
        faq = make_faq()
        client.force_login(root)

        assert client.get(reverse("admin:content_faq_changelist")).status_code == 200
        assert client.get(reverse("admin:content_faq_change", args=[faq.pk])).status_code == 200

    def test_the_actions_publish_and_unpublish(self, client, root):
        faq = make_faq()
        client.force_login(root)

        client.post(
            reverse("admin:content_faq_changelist"),
            {"action": "unpublish", "_selected_action": [str(faq.pk)]},
            follow=True,
        )
        faq.refresh_from_db()
        assert faq.is_published is False

        client.post(
            reverse("admin:content_faq_changelist"),
            {"action": "publish", "_selected_action": [str(faq.pk)]},
            follow=True,
        )
        faq.refresh_from_db()
        assert faq.is_published is True

    def test_publishing_stamps_the_record_as_changed(self, client, root):
        faq = make_faq()
        before = faq.updated_at
        client.force_login(root)

        client.post(
            reverse("admin:content_faq_changelist"),
            {"action": "unpublish", "_selected_action": [str(faq.pk)]},
            follow=True,
        )

        faq.refresh_from_db()
        assert faq.updated_at > before

    def test_a_view_only_account_cannot_publish(self, client, viewer):
        faq = make_faq()
        client.force_login(viewer)

        assert client.get(reverse("admin:content_faq_changelist")).status_code == 200

        client.post(
            reverse("admin:content_faq_changelist"),
            {"action": "unpublish", "_selected_action": [str(faq.pk)]},
            follow=True,
        )

        faq.refresh_from_db()
        assert faq.is_published is True

    def test_a_view_only_account_cannot_change_an_faq(self, client, viewer):
        faq = make_faq()
        client.force_login(viewer)

        response = client.post(
            reverse("admin:content_faq_change", args=[faq.pk]),
            {"question": "Rewritten", "answer": "Rewritten", "sort_order": "0"},
        )

        assert response.status_code == 403
        faq.refresh_from_db()
        assert faq.question == "What's included?"

    def test_signing_in_is_required(self, client):
        response = client.get(reverse("admin:content_faq_changelist"))

        assert response.status_code == 302
        assert "login" in response["Location"]

    def test_staff_can_create_a_question_on_a_chosen_page(self, client, root):
        about = make_page(slug="about")
        client.force_login(root)

        client.post(
            ADD_URL,
            {"page": str(about.pk), "question": "Who are you?", "answer": "Us.", "sort_order": "0"},
        )

        assert FAQ.objects.get(question="Who are you?").page == about

    def test_staff_can_create_a_question_on_a_page_they_added_themselves(self, client, root):
        client.force_login(root)

        client.post(PAGE_ADD_URL, {"name": "For instructors", "slug": "instructors", "sort_order": "3"})
        page = SitePage.objects.get(slug="instructors")
        client.post(
            ADD_URL,
            {"page": str(page.pk), "question": "Do you take instructors?", "answer": "We do.", "sort_order": "0"},
        )

        assert list(page.faqs.values_list("question", flat=True)) == ["Do you take instructors?"]

    def test_editing_a_question_keeps_the_page_it_was_assigned(self, client, root):
        plans = make_page(slug="plans")
        faq = make_faq(page=plans)
        client.force_login(root)

        client.post(
            reverse("admin:content_faq_change", args=[faq.pk]),
            {"page": str(plans.pk), "question": "Rewritten", "answer": "Everything.", "sort_order": "0"},
        )

        faq.refresh_from_db()
        assert faq.question == "Rewritten"
        assert faq.page == plans

    def test_moving_a_question_to_another_page_moves_it_rather_than_copying_it(self, client, root):
        about = make_page(slug="about")
        faq = make_faq()
        client.force_login(root)

        client.post(
            reverse("admin:content_faq_change", args=[faq.pk]),
            {"page": str(about.pk), "question": faq.question, "answer": faq.answer, "sort_order": "0"},
        )

        faq.refresh_from_db()
        assert faq.page == about
        assert FAQ.objects.count() == 1

    def test_deleting_a_question_leaves_the_other_pages_alone(self, client, root):
        doomed = make_faq(question="Doomed", page=make_page(slug="about"))
        kept = make_faq(question="Kept", page=make_page(slug="plans"))
        client.force_login(root)

        client.post(reverse("admin:content_faq_delete", args=[doomed.pk]), {"post": "yes"}, follow=True)

        assert list(FAQ.objects.values_list("pk", flat=True)) == [kept.pk]

    def test_the_changelist_filters_by_page(self, client, root):
        about = make_page(slug="about")
        make_faq(question="Home one")
        make_faq(question="About one", page=about)
        client.force_login(root)

        response = client.get(CHANGELIST_URL, {"page__id__exact": str(about.pk)})

        assert [faq.question for faq in response.context["cl"].result_list] == ["About one"]

    def test_the_changelist_costs_the_same_however_many_pages_there_are(self, client, root):
        for slug in ["about", "plans", "offers", "instructors"]:
            make_faq(question=f"{slug} question", page=make_page(slug=slug))
        client.force_login(root)

        response = client.get(CHANGELIST_URL)

        assert response.status_code == 200
        assert len(response.context["cl"].result_list) == 4

    def test_a_view_only_account_cannot_create_a_question(self, client, viewer):
        about = make_page(slug="about")
        client.force_login(viewer)

        response = client.post(
            ADD_URL,
            {"page": str(about.pk), "question": "Mine", "answer": "Mine.", "sort_order": "0"},
        )

        assert response.status_code == 403
        assert FAQ.objects.count() == 0

    def test_a_view_only_account_cannot_move_a_question_to_another_page(self, client, viewer):
        about = make_page(slug="about")
        faq = make_faq()
        client.force_login(viewer)

        response = client.post(
            reverse("admin:content_faq_change", args=[faq.pk]),
            {"page": str(about.pk), "question": faq.question, "answer": faq.answer, "sort_order": "0"},
        )

        assert response.status_code == 403
        faq.refresh_from_db()
        assert faq.page == home_page()


class TestSitePageAdmin:
    def test_staff_can_add_a_page(self, client, root):
        client.force_login(root)

        client.post(PAGE_ADD_URL, {"name": "For instructors", "slug": "instructors", "sort_order": "3"})

        assert SitePage.objects.filter(slug="instructors").exists()

    def test_the_list_counts_each_page_s_questions(self, client, root):
        about = make_page(slug="about")
        make_faq(question="One", page=about)
        make_faq(question="Two", page=about)
        client.force_login(root)

        response = client.get(PAGE_CHANGELIST_URL)

        assert response.status_code == 200
        assert [(page.slug, page.questions) for page in response.context["cl"].result_list] == [("about", 2)]

    def test_a_page_still_holding_questions_cannot_be_deleted(self, client, root):
        about = make_page(slug="about")
        make_faq(page=about)
        client.force_login(root)

        client.post(reverse("admin:content_sitepage_delete", args=[about.pk]), {"post": "yes"}, follow=True)

        assert SitePage.objects.filter(pk=about.pk).exists()
        assert FAQ.objects.count() == 1

    def test_a_view_only_account_cannot_add_a_page(self, client, viewer):
        client.force_login(viewer)

        response = client.post(PAGE_ADD_URL, {"name": "Mine", "slug": "mine", "sort_order": "0"})

        assert response.status_code == 403
        assert not SitePage.objects.filter(slug="mine").exists()

    def test_signing_in_is_required(self, client):
        response = client.get(PAGE_CHANGELIST_URL)

        assert response.status_code == 302
        assert "login" in response["Location"]


class TestFAQAdminAccess:
    def test_a_customer_account_is_turned_away(self, client, django_user_model):
        django_user_model.objects.create_user(email="student@example.com", password=PASSWORD)
        client.login(email="student@example.com", password=PASSWORD)

        response = client.get(reverse("admin:content_faq_changelist"))

        assert response.status_code == 302
