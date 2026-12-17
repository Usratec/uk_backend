from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.models import Order, OrderStatus
from apps.catalog.models import Package
from apps.core.models import PublishStatus
from apps.entitlements import services as entitlements
from apps.entitlements.models import TRIAL_DURATION
from apps.integrations import s3_client
from apps.learning.models import (
    Chapter,
    Ebook,
    EbookSection,
    ExamKind,
    HazardClip,
    HazardClipUsage,
    HazardWindow,
    LearningContent,
    MediaAsset,
    MediaKind,
    PracticeExam,
    Question,
    QuestionOption,
    QuestionType,
    Sign,
    SignCategory,
    Subchapter,
)

PASSWORD = "Riverbank42"
NO_TRANSLATIONS = {
    "translations-TOTAL_FORMS": "0",
    "translations-INITIAL_FORMS": "0",
    "translations-MIN_NUM_FORMS": "0",
    "translations-MAX_NUM_FORMS": "1000",
}
CONTENT = "<p>Thinking distance plus braking distance.</p>"


def png_bytes(colour: str = "red") -> bytes:
    """A real two-pixel PNG.

    An actual image rather than a few bytes called one, because the admin's image fields are
    validated by Pillow — a test that uploaded nonsense would be testing the rejection.
    """
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2, 2), colour).save(buffer, format="PNG")
    return buffer.getvalue()


def uploaded_image(name: str = "still.png") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, png_bytes(), content_type="image/png")


def mp4_bytes() -> bytes:
    """A real (tiny) MP4 header. The type is read from these bytes, not from the filename."""
    return b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isomiso2mp41"


def staff_member(email: str, role: str | None = None) -> User:
    user = User.objects.create_user(email=email, password=PASSWORD, first_name=email[:3], is_staff=True)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


@pytest.fixture
def editor(db):
    """Writes material but may not release it."""
    return staff_member("editor@example.com", "Content Editor")


@pytest.fixture
def publisher(db):
    """Writes material and may release it."""
    return staff_member("publisher@example.com", "Content Publisher")


@pytest.fixture
def outsider(db):
    """Staff with no learning permissions at all."""
    return staff_member("outsider@example.com")


@pytest.fixture
def editor_client(client, editor):
    client.force_login(editor)
    return client


@pytest.fixture
def publisher_client(client, publisher):
    client.force_login(publisher)
    return client


@pytest.fixture
def chapter(db):
    return Chapter.objects.create(slug="road-signs", title="Road signs", order=1)


@pytest.fixture
def subchapter(chapter):
    return Subchapter.objects.create(chapter=chapter, slug="warning-signs", title="Warning signs", minutes=5, order=1)


@pytest.fixture
def content(subchapter):
    return LearningContent.objects.create(
        subchapter=subchapter, slug="what-they-mean", title="What they mean", body_html=CONTENT, order=1
    )


@pytest.fixture
def sign(db):
    return Sign.objects.create(
        code="give-way",
        name="Give way",
        category=SignCategory.REGULATORY,
        meaning="Give way to traffic on the major road.",
        spec={"shape": "inverted-triangle", "fill": "#fff", "symbol": "give-way"},
    )


@pytest.fixture
def make_question(chapter):
    """A question with four answers, the first of which is right unless told otherwise."""

    def build(key="distraction", question_type=QuestionType.SINGLE, correct=("a",), **fields):
        question = Question.objects.create(
            chapter=fields.pop("chapter", chapter),
            key=key,
            question_type=question_type,
            prompt=fields.pop("prompt", "Which of these could distract you while driving?"),
            **fields,
        )
        for order, option_id in enumerate(("a", "b", "c", "d"), start=1):
            QuestionOption.objects.create(
                question=question,
                option_id=option_id,
                text=f"Answer {option_id}",
                is_correct=option_id in correct,
                order=order,
            )
        return question

    return build


@pytest.fixture
def make_clip(db):
    def build(slug="country-lane", title="Country lane", hazards=1, **fields):
        fields.setdefault("usage", HazardClipUsage.BOTH)
        asset = MediaAsset.objects.create(title=f"{title} video", kind=MediaKind.VIDEO)
        asset.file.save(
            f"{slug}.mp4",
            SimpleUploadedFile(f"{slug}.mp4", mp4_bytes(), content_type="video/mp4"),
            save=True,
        )
        clip = HazardClip.objects.create(slug=slug, title=title, media=asset, **fields)
        for index in range(hazards):
            start = 10 + index * 10
            HazardWindow.objects.create(
                clip=clip,
                label=f"Hazard {index + 1}",
                starts_at=f"{start}.00",
                ends_at=f"{start + 5}.00",
                order=index + 1,
            )
        return clip

    return build


@pytest.fixture
def make_ebook(db):
    def build(slug="pocket-guide", title="Pocket guide", **fields):
        chosen = "file" in fields
        document = fields.pop("file", None)
        if document is None and not chosen:
            # The file is passed to create() rather than saved afterwards, so the asset records
            # the upload's content type the way one uploaded through the admin does.
            document = MediaAsset.objects.create(
                title=f"{title} PDF",
                kind=MediaKind.DOCUMENT,
                file=SimpleUploadedFile(f"{slug}.pdf", b"%PDF-1.4", content_type="application/pdf"),
            )
        return Ebook.objects.create(slug=slug, title=title, file=document, **fields)

    return build


@pytest.fixture
def make_section(db):
    """A section of a book, with a line of text in it unless told otherwise."""

    def build(ebook, slug="hierarchy", title="The hierarchy", order=1, **fields):
        fields.setdefault("body_html", "<p>Rule H1.</p>")
        return EbookSection.objects.create(ebook=ebook, slug=slug, title=title, order=order, **fields)

    return build


@pytest.fixture
def read_online(make_ebook, make_section, publisher):
    from apps.learning import services

    book = make_ebook(slug="study-guide", title="Study guide", file=None)
    services.publish(actor=publisher, instance=book)
    services.publish(actor=publisher, instance=make_section(book))

    book.refresh_from_db()
    return book


@pytest.fixture
def published_tree(chapter, subchapter, content, publisher):
    """A whole branch live, from the chapter down, which is the usual starting point.

    Published the way staff do it — the chapter, then the block, then the lesson that now has
    something to show — so every test that starts from a live branch is also exercising that the
    order works.
    """
    from apps.learning import services

    services.publish(actor=publisher, instance=chapter)
    services.publish(actor=publisher, instance=content)
    services.publish(actor=publisher, instance=subchapter)

    for item in (chapter, subchapter, content):
        item.refresh_from_db()
    return chapter, subchapter, content


@pytest.fixture
def live_exam(chapter, make_question, publisher):
    """A published mock test of two published questions, the first answer right in each.

    Shared rather than built per module: sitting an exam, its attempt history and its results all
    start from the same paper, and two copies of it would drift apart.
    """
    from apps.learning import services

    chapter.status = PublishStatus.PUBLISHED
    chapter.save(update_fields=["status"])

    exam = PracticeExam.objects.create(
        slug="mock-1", title="Practice exam 1", kind=ExamKind.PRACTICE, pass_mark=2, time_limit_seconds=3420
    )
    for order, key in enumerate(("first", "second"), start=1):
        question = make_question(key=key)
        services.publish(actor=publisher, instance=question)
        exam.exam_questions.create(question=question, order=order)

    services.publish(actor=publisher, instance=exam)
    exam.refresh_from_db()
    return exam


@pytest.fixture
def mock_with_clips(live_exam, make_clip, publisher):
    """The published mock test, with two published clips of one hazard each — ten hazard marks."""
    from apps.learning import services

    for order, slug in enumerate(("country-lane", "school-run"), start=1):
        clip = make_clip(slug=slug, title=slug.replace("-", " ").title())
        services.publish(actor=publisher, instance=clip)
        live_exam.exam_clips.create(clip=clip, order=order)

    live_exam.kind = ExamKind.MOCK
    live_exam.title = "Mock test 1"
    live_exam.save(update_fields=["kind", "title"])
    return live_exam


# --- The student side: a signed-in customer with a package -----------------------------------


class FakeBucket:
    """An in-memory stand-in for the uploads bucket, so no test needs AWS credentials."""

    def __init__(self):
        self.objects: dict[str, tuple[int, str]] = {}
        self.contents: dict[str, bytes] = {}
        self.multipart: dict[str, dict] = {}
        self.signed_puts: list[dict] = []
        self.signed_parts: list[dict] = []
        self.deleted: list[str] = []
        self.uploaded: list[str] = []
        self.cache_control: dict[str, str] = {}
        self.aborted: list[str] = []
        self._next_upload = 0

    def is_configured(self) -> bool:
        return True

    def put(self, key: str, *, size: int = 2048, content_type: str = "video/mp4") -> None:
        self.objects[key] = (size, content_type)

    def put_text(self, key: str, text: str, *, content_type: str = "application/vnd.apple.mpegurl") -> None:
        self.contents[key] = text.encode()
        self.objects[key] = (len(self.contents[key]), content_type)

    def presigned_put_url(self, *, key: str, content_type: str, expires_in: int) -> str:
        self.signed_puts.append({"key": key, "content_type": content_type, "expires_in": expires_in})
        return f"https://bucket.test/{key}?X-Amz-Signature=fake&X-Amz-Expires={expires_in}"

    def create_multipart_upload(self, *, key: str, content_type: str) -> str:
        self._next_upload += 1
        upload_id = f"upload-{self._next_upload}"
        self.multipart[upload_id] = {"key": key, "content_type": content_type, "parts": {}}
        return upload_id

    def presigned_part_urls(self, *, key, upload_id, part_numbers, expires_in) -> dict[int, str]:
        self.signed_parts.append({"key": key, "upload_id": upload_id, "numbers": list(part_numbers)})
        signed = "X-Amz-Signature=fake"
        return {number: f"https://bucket.test/{key}?partNumber={number}&{signed}" for number in part_numbers}

    def add_part(self, upload_id: str, number: int, *, size: int = 5 * 1024**2, etag: str = "") -> str:
        etag = etag or f"etag-{number}"
        self.multipart[upload_id]["parts"][number] = (size, etag)
        return etag

    def list_parts(self, *, key, upload_id) -> list:
        held = self.multipart.get(upload_id)
        if held is None:
            return []
        return [
            s3_client.UploadedPart(number=number, size_bytes=size, etag=etag)
            for number, (size, etag) in sorted(held["parts"].items())
        ]

    def complete_multipart_upload(self, *, key, upload_id, parts) -> None:
        held = self.multipart.pop(upload_id)
        self.objects[key] = (sum(part.size_bytes for part in parts), held["content_type"])

    def abort_multipart_upload(self, *, key, upload_id) -> None:
        self.aborted.append(upload_id)
        self.multipart.pop(upload_id, None)

    def head_object(self, *, key: str):
        held = self.objects.get(key)
        if held is None:
            return None
        size, content_type = held
        return s3_client.StoredObject(key=key, size_bytes=size, content_type=content_type, etag=f"etag-of-{key}")

    def read_object(self, *, key: str, maximum_bytes: int) -> bytes | None:
        if key not in self.objects:
            return None
        content = self.contents.get(key, b"")
        if len(content) > maximum_bytes:
            raise s3_client.ObjectStorageError("The stored playlist is larger than a playlist may be.")
        return content

    def download_to(self, *, key: str, destination: str) -> None:
        if key not in self.objects:
            raise s3_client.ObjectStorageError("Nothing is stored under that key.")
        Path(destination).write_bytes(b"fake video bytes")

    def upload_file(self, *, key: str, path: str, content_type: str, cache_control: str = "") -> None:
        self.uploaded.append(key)
        self.cache_control[key] = cache_control
        self.contents[key] = Path(path).read_bytes()
        self.objects[key] = (len(self.contents[key]), content_type)

    def delete_prefix(self, *, prefix: str) -> int:
        if not prefix or not prefix.strip("/"):
            raise s3_client.ObjectStorageError("Refusing to delete an empty prefix.")
        doomed = [key for key in self.objects if key.startswith(prefix)]
        for key in doomed:
            del self.objects[key]
            self.contents.pop(key, None)
            self.deleted.append(key)
        return len(doomed)

    def delete_object(self, *, key: str) -> None:
        self.objects.pop(key, None)
        self.contents.pop(key, None)
        self.deleted.append(key)

    def keys_under(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))


BUCKET_METHODS = (
    "is_configured",
    "presigned_put_url",
    "create_multipart_upload",
    "presigned_part_urls",
    "list_parts",
    "complete_multipart_upload",
    "abort_multipart_upload",
    "head_object",
    "read_object",
    "download_to",
    "upload_file",
    "delete_prefix",
    "delete_object",
)


@pytest.fixture
def bucket(monkeypatch, settings):
    """A configured bucket that lives in memory, and the settings that say one exists."""
    settings.S3_CONFIGURED = True
    settings.S3_BUCKET_NAME = "test-bucket"
    settings.S3_ENDPOINT_URL = "https://bucket.test"
    settings.S3_ACCESS_KEY_ID = "test-key"
    settings.S3_SECRET_ACCESS_KEY = "test-secret"  # noqa: S105

    fake = FakeBucket()
    for name in BUCKET_METHODS:
        monkeypatch.setattr(s3_client, name, getattr(fake, name))
    return fake


@pytest.fixture(scope="session")
def signing_key_pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()).decode()


@pytest.fixture(autouse=True)
def clear_cache():
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def api():
    return APIClient()


def sign_in(api, user):
    """Authenticate the test client as ``user``. A helper, not a fixture, so it reads in place."""
    api.force_authenticate(user=user)
    return api


@pytest.fixture
def packages(db):
    """Two packages, so a test can check that one package's material stays out of the other."""
    return {
        "starter": Package.objects.create(name="Starter", duration_days=7, price=Decimal("5.00")),
        "premium": Package.objects.create(name="Premium", duration_days=30, price=Decimal("15.00")),
    }


@pytest.fixture
def student(db, packages):
    """Builds a customer who has bought a package and has live learning access."""

    def buy(package_name="starter", paid_at=None):
        package = packages[package_name]
        user = User.objects.create_user(email=f"{package_name}@example.com", first_name="Sam")
        order = Order.objects.create(
            package=package,
            email=user.email,
            user=user,
            status=OrderStatus.PAID,
            paid_at=paid_at or timezone.now(),
            original_price=package.price,
            final_price=package.price,
        )
        entitlements.activate(order, user)
        return user

    return buy


@pytest.fixture
def trial_world(publisher, make_clip, make_question, make_ebook, make_section):
    from apps.learning import services

    def publish(instance):
        services.publish(actor=publisher, instance=instance)
        instance.refresh_from_db()
        return instance

    world: dict = {}

    for prefix, order, slug, title in (
        ("", 1, "first-topic", "First topic"),
        ("other_", 2, "second-topic", "Second topic"),
    ):
        chapter = Chapter.objects.create(slug=slug, title=title, order=order)
        lesson = Subchapter.objects.create(
            chapter=chapter, slug=f"{slug}-basics", title=f"{title} basics", minutes=5, order=1
        )
        block = LearningContent.objects.create(
            subchapter=lesson, slug=f"{slug}-intro", title=f"{title} intro", body_html=CONTENT, order=1
        )
        publish(chapter)
        publish(block)
        publish(lesson)
        world[f"{prefix}chapter"] = chapter
        world[f"{prefix}lesson"] = lesson
        world[f"{prefix}question"] = publish(make_question(key=f"{slug}-q", chapter=chapter))

    world["clip"] = publish(make_clip(slug="country-lane", title="Country lane", order=1))
    world["other_clip"] = publish(make_clip(slug="school-run", title="School run", order=2))

    world["exam"] = _trial_exam(publish, "mock-1", "Mock test 1", 1, world["question"], world["clip"])
    world["other_exam"] = _trial_exam(
        publish, "mock-2", "Mock test 2", 2, world["other_question"], world["other_clip"]
    )

    book = publish(make_ebook(slug="study-guide", title="Study guide", file=None))
    world["ebook"] = book
    world["section"] = publish(make_section(book, slug="hierarchy", title="The hierarchy", order=1))
    world["other_section"] = publish(make_section(book, slug="second-chapter", title="Second chapter", order=2))

    return world


def _trial_exam(publish, slug: str, title: str, order: int, question, clip) -> PracticeExam:
    exam = PracticeExam.objects.create(
        slug=slug, title=title, kind=ExamKind.MOCK, pass_mark=1, order=order, time_limit_seconds=600
    )
    exam.exam_questions.create(question=question, order=1)
    exam.exam_clips.create(clip=clip, order=1)
    return publish(exam)


@pytest.fixture
def guest(db):
    from apps.accounts import guest_services

    session, token = guest_services.start()
    return verified(session), token


@pytest.fixture
def unverified_guest(db):
    from apps.accounts import guest_services

    return guest_services.start()


def verified(session, email: str = "guest@example.com"):
    session.email = email.lower()
    session.email_verified_at = timezone.now()
    session.save(update_fields=["email", "email_verified_at", "updated_at"])
    return session


def as_guest(api, token: str):
    api.credentials(HTTP_X_GUEST_TOKEN=token)
    return api


def expire(trial_row):
    from apps.entitlements.models import Trial

    past = timezone.now() - timedelta(minutes=1)
    Trial.objects.filter(pk=trial_row.pk).update(started_at=past - TRIAL_DURATION, expires_at=past)
    trial_row.refresh_from_db()
    return trial_row
