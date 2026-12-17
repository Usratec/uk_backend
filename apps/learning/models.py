"""The learning material students work through.

One hierarchy holds everything::

    Chapter  →  Subchapter  →  LearningContent (theory, video, document, question, hazard)

Packages buy access to parts of it: a chapter, a subchapter or a single item can be limited to
the packages that include it, and a restriction on a chapter covers everything inside it.

A **chapter** is a major area such as "Road signs". A **subchapter** divides it into a sitting's
worth of study. A **learning content** item is the thing a student actually reads or does, and its
``content_type`` says which kind it is. Adding a kind of material later means another content type,
not another hierarchy, so the Highway Code e-book is simply a chapter whose subchapters hold
theory and a document, rather than a second structure beside this one.

Two things deliberately sit outside the hierarchy, because they are libraries rather than places
in a course: road **signs**, which the frontend draws from a specification, and — from a later
branch — the question bank and hazard clips, which are referenced by content rather than owned
by it.

Content is addressed by ``slug`` because that is what the API asks for, so a slug becomes part of
the public contract once published.
"""

from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify

from apps.catalog.models import Feature
from apps.core import images
from apps.core.fields import SanitizedFileField, SanitizedImageField
from apps.core.models import DeletableModel, PublishableModel, TimestampedModel
from apps.core.uploads import DOCUMENT_TYPES, RASTER_IMAGE_TYPES, VIDEO_TYPES, require_upload
from apps.learning import html


class Chapter(PublishableModel, TimestampedModel):
    """A major area of the course, such as "Road signs" or "The Highway Code"."""

    slug = models.SlugField(unique=True, help_text="Used in links. Changing it breaks saved links.")
    title = models.CharField(max_length=120)
    description = models.CharField(max_length=300, blank=True)
    icon = models.CharField(max_length=40, blank=True, help_text="Icon name the frontend knows.")
    order = models.PositiveSmallIntegerField(default=0, help_text="Lower numbers come first.")

    only_for_packages = models.ManyToManyField(
        "catalog.Package",
        blank=True,
        related_name="%(class)ss",
        verbose_name="only for packages",
        help_text="Leave empty to include it in every package.",
    )

    class Meta:
        ordering = ["order", "title"]
        permissions = [("publish_chapter", "Can publish and unpublish chapters")]

    def __str__(self) -> str:
        return self.title


class Subchapter(PublishableModel, TimestampedModel):
    """A section of a chapter, holding the material for one sitting of study."""

    chapter = models.ForeignKey(Chapter, on_delete=models.PROTECT, related_name="subchapters")
    slug = models.SlugField(unique=True)
    title = models.CharField(max_length=160)
    summary = models.CharField(max_length=300, blank=True)
    minutes = models.PositiveSmallIntegerField(default=5, help_text="Rough study time, shown to students.")
    # Counted from 1 within its own chapter, so renumbering one chapter never disturbs another.
    order = models.PositiveSmallIntegerField(default=0, help_text="Position within this chapter.")

    only_for_packages = models.ManyToManyField(
        "catalog.Package",
        blank=True,
        related_name="%(class)ss",
        verbose_name="only for packages",
        help_text="Leave empty to include it in every package.",
    )

    class Meta:
        ordering = ["chapter", "order", "title"]
        indexes = [models.Index(fields=["chapter", "order"])]
        permissions = [("publish_subchapter", "Can publish and unpublish subchapters")]

    def __str__(self) -> str:
        return self.title


class ContentType(models.TextChoices):
    """What kind of material a content item holds.

    The hierarchy does not change when a kind is added: the item carries its type, and the kinds
    beyond theory arrive with the work that can actually serve them.
    """

    THEORY = "theory", "Theory"
    VIDEO = "video", "Video"
    DOCUMENT = "document", "Document"
    QUESTION = "question", "Question"
    HAZARD = "hazard", "Hazard clip"


# The kinds staff can create today. The rest are part of the shape, not yet of the product, and
# publishing one is refused rather than quietly serving an empty item.
AVAILABLE_CONTENT_TYPES = (
    ContentType.THEORY,
    ContentType.QUESTION,
    ContentType.VIDEO,
    ContentType.DOCUMENT,
    ContentType.HAZARD,
)


class LearningContent(PublishableModel, TimestampedModel):
    """One piece of material inside a subchapter."""

    subchapter = models.ForeignKey(Subchapter, on_delete=models.PROTECT, related_name="content")
    content_type = models.CharField(
        max_length=20,
        choices=ContentType.choices,
        default=ContentType.THEORY,
        help_text="What kind of material this is.",
    )
    slug = models.SlugField(unique=True)
    title = models.CharField(max_length=160)
    body_html = models.TextField("content", blank=True, help_text="Used by theory material.")
    media = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="used_in",
        help_text="Used by video and document material: which file to show.",
    )
    hazard_clip = models.ForeignKey(
        "learning.HazardClip",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="used_in",
        help_text="Used by hazard material: which clip to show.",
    )
    question = models.ForeignKey(
        "learning.Question",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="used_in",
        help_text="Used by question material: which question from the bank to ask here.",
    )
    order = models.PositiveSmallIntegerField(default=0, help_text="Position within this subchapter.")

    only_for_packages = models.ManyToManyField(
        "catalog.Package",
        blank=True,
        related_name="%(class)ss",
        verbose_name="only for packages",
        help_text="Leave empty to include it in every package.",
    )

    class Meta:
        ordering = ["subchapter", "order", "title"]
        indexes = [models.Index(fields=["subchapter", "order"])]
        verbose_name = "learning content"
        verbose_name_plural = "learning content"
        permissions = [("publish_learningcontent", "Can publish and unpublish learning content")]

    def __str__(self) -> str:
        return self.title

    def save(self, *args, **kwargs):
        # Cleaned here rather than in the form, so content written by an import or the shell is
        # as safe as content typed by staff.
        self.body_html = html.clean(self.body_html)
        super().save(*args, **kwargs)


class MediaKind(models.TextChoices):
    VIDEO = "video", "Video"
    DOCUMENT = "document", "Document"
    IMAGE = "image", "Image"


MEDIA_KIND_TYPES = {
    MediaKind.IMAGE: RASTER_IMAGE_TYPES,
    MediaKind.VIDEO: VIDEO_TYPES,
    MediaKind.DOCUMENT: DOCUMENT_TYPES,
}


def media_path(instance, filename: str) -> str:
    """Where an upload is stored: a folder per kind, the name it was given kept.

    The storage backend refuses to overwrite, so two uploads with the same name become two
    objects rather than one replacing the other.
    """
    return f"learning/{instance.kind}/{filename}"


class VideoProcessingStatus(models.TextChoices):
    LEGACY = "legacy", "Uploaded through the admin"
    PENDING_UPLOAD = "pending_upload", "Waiting for the upload"
    UPLOADED = "uploaded", "Uploaded, being checked"
    QUEUED = "queued", "Queued for processing"
    PROCESSING = "processing", "Processing"
    READY = "ready", "Ready to stream"
    FAILED = "failed", "Processing failed"
    CANCELLED = "cancelled", "Cancelled"


UNFINISHED_UPLOAD_STATUSES = (
    VideoProcessingStatus.PENDING_UPLOAD,
    VideoProcessingStatus.UPLOADED,
)

ACTIVE_PROCESSING_STATUSES = (
    VideoProcessingStatus.QUEUED,
    VideoProcessingStatus.PROCESSING,
)


class MediaAsset(TimestampedModel):
    """A file staff uploaded — a video, a document, an image.

    A library rather than a place in the course, like signs: content refers to an asset, so the
    same video can be used in two lessons without being uploaded twice.

    The file itself lives in a private bucket and is served by a short-lived signed URL that the
    API issues only once it has checked the student may see the content referring to it. That is
    why nothing here is a public URL: a link that escaped would otherwise be permanent.
    """

    title = models.CharField(max_length=160, help_text="How staff find this again.")
    kind = models.CharField(max_length=10, choices=MediaKind.choices)
    file = SanitizedFileField(upload_to=media_path)
    # Recorded at upload because asking the bucket costs a request, and these are shown in a list.
    size_bytes = models.PositiveBigIntegerField(default=0, editable=False)
    content_type = models.CharField(max_length=100, blank=True, editable=False)
    checksum = models.CharField(max_length=64, blank=True, editable=False, db_index=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="uploads"
    )

    upload_token = models.UUIDField(
        default=uuid4,
        unique=True,
        editable=False,
        help_text="How the frontend refers to this file while uploading it and when asking to play it.",
    )
    processing_status = models.CharField(
        max_length=20,
        choices=VideoProcessingStatus.choices,
        default=VideoProcessingStatus.LEGACY,
        editable=False,
        db_index=True,
        help_text="Where this file is between being chosen and being ready to stream.",
    )
    upload_expires_at = models.DateTimeField(
        null=True, blank=True, editable=False, help_text="After this the upload can no longer be finished."
    )
    multipart_upload_id = models.CharField(max_length=255, blank=True, editable=False)
    declared_size_bytes = models.PositiveBigIntegerField(
        default=0, editable=False, help_text="The size the browser said it would send, before it sent anything."
    )
    hls_prefix = models.CharField(max_length=255, blank=True, editable=False)
    hls_master_key = models.CharField(max_length=255, blank=True, editable=False)
    hls_key = models.BinaryField(
        max_length=16,
        null=True,
        blank=True,
        editable=False,
        help_text="The AES-128 key its segments are encrypted with. Never served from the bucket.",
    )
    mp4_key = models.CharField(
        max_length=255,
        blank=True,
        editable=False,
        help_text="The single optimized MP4, for a player that cannot take the HLS ladder.",
    )
    renditions = models.JSONField(
        default=list, blank=True, editable=False, help_text="The quality levels that were produced."
    )
    duration_seconds = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True, editable=False)
    source_width = models.PositiveIntegerField(default=0, editable=False)
    source_height = models.PositiveIntegerField(default=0, editable=False)
    source_frame_rate = models.DecimalField(
        max_digits=8,
        decimal_places=3,
        null=True,
        blank=True,
        editable=False,
        help_text="The frame rate the file was uploaded at, which every output is encoded at.",
    )
    processing_job = models.UUIDField(
        null=True, blank=True, editable=False, help_text="The processing run that owns this file right now."
    )
    processing_error = models.TextField(blank=True, editable=False)
    processing_attempts = models.PositiveSmallIntegerField(default=0, editable=False)
    queued_at = models.DateTimeField(null=True, blank=True, editable=False)
    processing_started_at = models.DateTimeField(null=True, blank=True, editable=False)
    processing_heartbeat_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Last sign of life from the worker holding this file. Stops when its task dies.",
    )
    processing_finished_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["processing_status", "upload_expires_at"])]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(processing_status=VideoProcessingStatus.READY) | ~models.Q(hls_master_key=""),
                name="ready_video_has_a_master_playlist",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def is_streaming(self) -> bool:
        return bool(self.hls_master_key) and self.processing_status != VideoProcessingStatus.CANCELLED

    @property
    def has_source_file(self) -> bool:
        return bool(self.file) and self.processing_status not in (
            VideoProcessingStatus.PENDING_UPLOAD,
            VideoProcessingStatus.CANCELLED,
        )

    @property
    def is_playable_source(self) -> bool:
        if not self.file:
            return False
        if self.processing_status in (VideoProcessingStatus.PENDING_UPLOAD, VideoProcessingStatus.CANCELLED):
            return False
        if self.processing_status == VideoProcessingStatus.FAILED:
            return self.is_streaming
        return True

    def save(self, *args, **kwargs):
        # The browser's declared type is ignored. The bytes decide, and they have to match the kind.
        # A picture is rewritten without metadata first, so that check reads the file that is stored.
        allowed = MEDIA_KIND_TYPES[MediaKind(self.kind)]
        through_django = bool(self.file) and not getattr(self.file, "_committed", True)
        if through_django:
            self.file = images.without_metadata_if_image(self.file.file)
            self.content_type = require_upload(self.file, allowed)
        elif self.file and not self.content_type:
            # file.save() writes the bytes before this runs, so the type is already checked
            # against the bucket allow-list. Copy it when it is still on the upload, and read
            # the stored bytes when opening the file again has dropped it.
            inner = getattr(self.file, "file", None)
            sniffed = getattr(inner, "content_type", "") if inner is not None else ""
            if sniffed in allowed:
                self.content_type = sniffed
            elif sniffed:
                raise ValidationError({"file": "This file is not a format this kind of upload accepts."})
            else:
                self.content_type = require_upload(self.file, allowed)

        # Only a file that came through Django has its size read here, and it is read from the
        # upload still in memory. A direct upload's object may not exist yet, and asking the
        # bucket for it would be a network call on every save.
        if through_django:
            self.size_bytes = getattr(self.file, "size", 0) or 0
        super().save(*args, **kwargs)


class SubtitleLanguage(models.TextChoices):
    EN_GB = "en-GB", "British English"
    EN_US = "en-US", "American English"
    FR_FR = "fr-FR", "French"
    DE_DE = "de-DE", "German"
    NL_NL = "nl-NL", "Dutch"


def default_subtitle_language() -> str:
    configured = (settings.LANGUAGE_CODE or "").lower()
    return next((code for code in SubtitleLanguage.values if code.lower() == configured), "")


def subtitle_path(instance, filename: str) -> str:
    return f"learning/subtitle/{filename}"


class Subtitle(TimestampedModel):
    asset = models.ForeignKey(
        MediaAsset,
        on_delete=models.CASCADE,
        related_name="subtitles",
        help_text="The video this track belongs to.",
    )
    language = models.CharField(
        max_length=16,
        choices=SubtitleLanguage.choices,
        help_text="The language of this track, as a BCP 47 tag.",
    )
    file = models.FileField(
        upload_to=subtitle_path,
        validators=[FileExtensionValidator(["vtt"])],
        help_text="A WebVTT (.vtt) file. Its contents are checked on upload, not just its name.",
    )

    class Meta:
        ordering = ["asset", "language"]
        constraints = [
            models.UniqueConstraint(fields=["asset", "language"], name="one_subtitle_per_language_per_asset")
        ]
        verbose_name = "subtitle track"

    def __str__(self) -> str:
        return f"{self.get_language_display()} subtitles for {self.asset_id and self.asset.title}"

    def clean(self) -> None:
        super().clean()
        if self.asset_id and self.asset.kind != MediaKind.VIDEO:
            raise ValidationError(f"'{self.asset.title}' is not a video, so it has nothing to subtitle.")


class SignCategory(models.TextChoices):
    WARNING = "warning", "Warning"
    REGULATORY = "regulatory", "Regulatory"
    INFORMATION = "information", "Information"
    MOTORWAY = "motorway", "Motorway"


class Sign(TimestampedModel):
    """A road sign, stored as instructions for drawing it rather than as an image.

    A library rather than a place in the course: content refers to signs by code, and the frontend
    draws them from its own symbol set, so they stay sharp at any size and need no uploads.
    """

    code = models.SlugField(unique=True, help_text="How content refers to this sign, e.g. give-way.")
    name = models.CharField(max_length=120)
    category = models.CharField(max_length=20, choices=SignCategory.choices)
    meaning = models.CharField(max_length=300)
    spec = models.JSONField(default=dict, help_text="Shape, colours and symbol. See the drawing rules.")
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["category", "order", "name"]

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"


class QuestionType(models.TextChoices):
    """How a question is answered.

    ``image`` is a single-answer question whose options are pictures rather than words — either a
    road sign the frontend draws from its specification or an uploaded image — which the frontend
    lays out as a grid.
    """

    SINGLE = "single", "One answer"
    MULTI = "multi", "Several answers"
    IMAGE = "image", "Road sign answers"


class QuestionUsage(models.TextChoices):
    PRACTICE = "practice", "Practice"
    MOCK = "mock", "Mock tests"
    BOTH = "both", "Both"


QUESTION_PRACTICE_USAGES = (QuestionUsage.PRACTICE, QuestionUsage.BOTH)


class Question(PublishableModel, DeletableModel, TimestampedModel):
    """A question in the bank.

    Questions live in one bank and are referred to wherever they are used — in a subchapter, in a
    practice exam, in a mock test — so the same question is never copied and an edit reaches every
    place at once.

    Which package a question belongs to follows from its chapter, so there is no separate gate
    here to fall out of step with the material it is testing. A question with no chapter carries
    no gate either, and is reachable only where staff chose it by hand — in an exam or a lesson.
    """

    key = models.SlugField(unique=True, help_text="How content and bookmarks refer to this question.")
    chapter = models.ForeignKey(
        Chapter,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="questions",
        help_text="The area this question belongs to. Students practise and are scored by it. "
        "Leave it empty for a question written for exams alone.",
    )
    usage = models.CharField(
        max_length=10,
        choices=QuestionUsage.choices,
        default=QuestionUsage.PRACTICE,
        help_text="Where students can meet this question. 'Practice' and 'Both' put it in its "
        "chapter's practice section; 'Mock tests' keeps it out of practice. Any of them can be "
        "put in an exam by hand. A question with no chapter never appears in practice.",
    )
    question_type = models.CharField("type", max_length=10, choices=QuestionType.choices, default=QuestionType.SINGLE)
    prompt = models.TextField(help_text="The question itself.")
    explanation = models.TextField(blank=True, help_text="Shown after answering.")
    media_sign = models.ForeignKey(
        Sign,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="questions",
        verbose_name="sign shown with the question",
    )
    media_image = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="questions",
        limit_choices_to={"kind": MediaKind.IMAGE},
        verbose_name="image shown with the question",
        help_text="A picture or GIF from the media library. Upload one below to add it to the library.",
    )
    learn_more = models.ForeignKey(
        Subchapter,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="questions",
        help_text="Where a student can go to read about this, offered after answering.",
    )

    class Meta:
        ordering = ["chapter", "key"]
        permissions = [("publish_question", "Can publish and unpublish questions")]

    def __str__(self) -> str:
        return self.prompt[:70]

    @property
    def correct_option_ids(self) -> list[str]:
        return [option.option_id for option in self.options.all() if option.is_correct]

    @property
    def pick(self) -> int:
        """How many answers a student marks, which is simply how many are right."""
        return len(self.correct_option_ids) or 1


class QuestionOption(TimestampedModel):
    """One answer a student can choose.

    Whether it is the right one is never serialised to students before they answer: the API builds
    their view of a question without this column.
    """

    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="options")
    option_id = models.CharField(
        max_length=4,
        help_text="Short id the frontend sends back, such as a, b, c.",
    )
    text = models.CharField(max_length=300, blank=True)
    sign = models.ForeignKey(
        Sign,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="answer_options",
        help_text="For questions answered with road signs.",
    )
    image = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="answer_options",
        limit_choices_to={"kind": MediaKind.IMAGE},
        help_text="For answers that are a picture rather than a sign drawn from a specification.",
    )
    is_correct = models.BooleanField(default=False)
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["question", "order", "option_id"]
        constraints = [models.UniqueConstraint(fields=["question", "option_id"], name="unique_option_id_per_question")]

    def __str__(self) -> str:
        return f"{self.option_id}. {self.text or self.sign_id or ''}"


class ExamKind(models.TextChoices):
    PRACTICE = "practice", "Practice exam"
    MOCK = "mock", "Mock test"


class PracticeExam(PublishableModel, DeletableModel, TimestampedModel):
    slug = models.SlugField(unique=True)
    title = models.CharField(max_length=160)
    description = models.CharField(max_length=300, blank=True)
    kind = models.CharField(max_length=10, choices=ExamKind.choices, default=ExamKind.PRACTICE)

    time_limit_seconds = models.PositiveIntegerField(null=True, blank=True, help_text="Leave empty for no time limit.")
    pass_mark = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="How many questions must be right to pass. Leave empty on a paper of clips alone.",
    )
    hazard_pass_mark = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        verbose_name="hazard perception pass mark",
        help_text="How many hazard marks are needed to pass the clips. Leave empty until it is decided.",
    )
    order = models.PositiveSmallIntegerField(default=0)

    questions = models.ManyToManyField(Question, through="learning.ExamQuestion", related_name="exams")
    hazard_clips = models.ManyToManyField(
        "learning.HazardClip",
        through="learning.ExamHazardClip",
        related_name="exams",
        blank=True,
        verbose_name="hazard clips",
        help_text="Clips sat after the questions. Leave empty for a question-only paper.",
    )

    class Meta:
        ordering = ["order", "title"]
        permissions = [("publish_practiceexam", "Can publish and unpublish exams")]

    def __str__(self) -> str:
        return self.title


class ExamQuestion(models.Model):
    """One question's place in an exam."""

    exam = models.ForeignKey(PracticeExam, on_delete=models.CASCADE, related_name="exam_questions")
    question = models.ForeignKey(Question, on_delete=models.PROTECT, related_name="exam_places")
    order = models.PositiveSmallIntegerField(default=0, help_text="Position within this exam.")

    class Meta:
        ordering = ["exam", "order"]
        constraints = [models.UniqueConstraint(fields=["exam", "question"], name="unique_question_per_exam")]

    def __str__(self) -> str:
        return f"{self.exam.title}: {self.question}"


class ExamHazardClip(models.Model):
    exam = models.ForeignKey(PracticeExam, on_delete=models.CASCADE, related_name="exam_clips")
    clip = models.ForeignKey("learning.HazardClip", on_delete=models.PROTECT, related_name="exam_places")
    order = models.PositiveSmallIntegerField(default=0, help_text="Position within this exam's clips.")

    class Meta:
        ordering = ["exam", "order"]
        verbose_name = "hazard clip in an exam"
        verbose_name_plural = "hazard clips in an exam"
        constraints = [models.UniqueConstraint(fields=["exam", "clip"], name="unique_clip_per_exam")]

    def __str__(self) -> str:
        return f"{self.exam.title}: {self.clip}"


# --- What a student has done ---------------------------------------------------------------------
#
# These are records of a person, not of the course, so they are never edited by staff. Each one is
# written by the endpoint the student was already calling, so the frontend needs no extra request
# to keep progress up to date. Streaks and mastery are worked out from these rather than stored,
# so a recount can never disagree with the attempts behind it.


class QuestionAttempt(TimestampedModel):
    """One answer a student gave. Kept per attempt, not per question.

    Keeping every attempt is what makes "questions I got wrong" and "questions I keep getting
    wrong" answerable later; a single row per question would lose that the moment they retried.

    ``answered_at`` records when the student answered, while ``created_at`` records when the
    answer was saved. Offline answers keep their original date, so streaks, mistakes, and
    mastery are calculated correctly.
    """

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="question_attempts")
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="attempts")
    was_correct = models.BooleanField()
    answered_at = models.DateTimeField(
        default=timezone.now,
        help_text="When the student answered. The same as created_at unless it was answered offline.",
    )
    # Scoped to the student by the constraint below, so two people may both send "answer-1".
    client_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="The id the PWA gave this answer, so synchronising it twice records it once. Empty when online.",
    )
    client_payload = models.CharField(
        max_length=64,
        blank=True,
        default="",
        editable=False,
        help_text="A digest of what was synchronised under that id, so the same id sent with a different answer "
        "is refused rather than quietly ignored.",
    )

    class Meta:
        ordering = ["-answered_at"]
        indexes = [
            models.Index(fields=["student", "question", "-answered_at"]),
            models.Index(fields=["student", "-answered_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "client_id"],
                condition=~models.Q(client_id=""),
                name="one_attempt_per_client_id_per_student",
            )
        ]

    def __str__(self) -> str:
        return f"{self.student} · {self.question.key} · {'right' if self.was_correct else 'wrong'}"


class MockAttempt(TimestampedModel):
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mock_attempts")
    exam = models.ForeignKey(PracticeExam, on_delete=models.CASCADE, related_name="attempts")
    subscription = models.ForeignKey(
        "entitlements.Subscription",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sittings",
        help_text="The purchase this sitting was charged to, which is what a limit on sittings counts.",
    )
    score = models.PositiveSmallIntegerField(help_text="Questions answered correctly.")
    total = models.PositiveSmallIntegerField(help_text="Questions asked.")
    passed = models.BooleanField()
    unanswered = models.PositiveSmallIntegerField(default=0, help_text="Questions left blank.")
    hazard_score = models.PositiveSmallIntegerField(default=0, help_text="Scored on this sitting's hazard clips.")
    hazard_top_score = models.PositiveSmallIntegerField(
        default=0, help_text="The most this sitting's clips could score. 0 for a question-only paper."
    )
    time_taken_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "How long the questions took, from starting the exam to ending it or the timer running "
            "out. The clips are not counted. Empty when the sitting was not timed."
        ),
    )
    result = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        help_text="The marked paper as it was reported, so the student can open it again.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["student", "exam"])]

    def __str__(self) -> str:
        return f"{self.student} · {self.exam.title} · {self.score}/{self.total}"

    @property
    def incorrect(self) -> int:
        """Questions answered wrongly, as opposed to not answered at all."""
        return max(self.total - self.score - self.unanswered, 0)


class LessonProgress(models.Model):
    """That a student has finished a subchapter.

    One model covers both a lesson being completed and an e-book section being read, because the
    e-book is a chapter of subchapters like any other — so there is nothing to keep in step.
    """

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="lesson_progress")
    subchapter = models.ForeignKey(Subchapter, on_delete=models.CASCADE, related_name="progress")
    completed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-completed_at"]
        # Django would otherwise pluralise "lesson progress" as "lesson progresss".
        verbose_name = "lesson progress"
        verbose_name_plural = "lesson progress"
        constraints = [models.UniqueConstraint(fields=["student", "subchapter"], name="one_progress_row_per_lesson")]

    def __str__(self) -> str:
        return f"{self.student} · {self.subchapter.title}"


class VideoProgress(TimestampedModel):
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="video_progress")
    content = models.ForeignKey(LearningContent, on_delete=models.CASCADE, related_name="video_progress")
    position_seconds = models.DecimalField(
        max_digits=9,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="How far into the video the student had watched.",
    )
    duration_seconds = models.DecimalField(
        max_digits=9,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text="How long the video is, as the player reported it. Empty when it never said.",
    )

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "video progress"
        verbose_name_plural = "video progress"
        constraints = [
            models.UniqueConstraint(fields=["student", "content"], name="one_video_position_per_lesson_video"),
            models.CheckConstraint(condition=models.Q(position_seconds__gte=0), name="video_position_is_not_negative"),
            models.CheckConstraint(
                condition=models.Q(duration_seconds__isnull=True) | models.Q(duration_seconds__gte=0),
                name="video_duration_is_not_negative",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.student} · {self.content.title} · {self.position_seconds}s"


class SavedQuestion(models.Model):
    """A question a student put aside to come back to."""

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="saved_questions")
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="saved_by")
    saved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-saved_at"]
        constraints = [models.UniqueConstraint(fields=["student", "question"], name="one_saved_row_per_question")]

    def __str__(self) -> str:
        return f"{self.student} · {self.question.key}"


# --- Hazard perception ---------------------------------------------------------------------------
#
# A hazard clip is a piece of video with one or more moments in it where a hazard develops. The
# student clicks when they spot one, and the score depends on how early in that moment they
# clicked: the real test divides each hazard into five bands worth 5 down to 1.
#
# Staff give each hazard a single start and end, and the bands are worked out by dividing that
# window into five. One pair of numbers per hazard is enough to describe it and is far easier to
# get right than five, which matters because a mistimed window is invisible until students
# complain about it.


def hazard_thumbnail_path(instance, filename: str) -> str:
    return f"learning/hazard-thumbnail/{filename}"


class HazardVoidReason(models.TextChoices):
    PATTERN = "pattern", "Clicked in a regular pattern"
    BURST = "burst", "Clicked rapidly"
    SPREAD = "spread", "Clicked evenly throughout the clip"
    TOO_MANY = "too_many", "Clicked more often than the clip allows"


class HazardClipUsage(models.TextChoices):
    PRACTICE = "practice", "Practice"
    MOCK = "mock", "Mock tests"
    BOTH = "both", "Both"


CLIP_PRACTICE_USAGES = frozenset({HazardClipUsage.PRACTICE, HazardClipUsage.BOTH})

CLIP_MOCK_USAGES = frozenset({HazardClipUsage.MOCK, HazardClipUsage.BOTH})


class HazardClip(PublishableModel, TimestampedModel):
    """A video with hazards in it for a student to spot.

    The video comes from the media library like any other file, so a clip is the hazards plus a
    reference — nothing is uploaded twice.
    """

    slug = models.SlugField(unique=True)
    title = models.CharField(max_length=160)
    description = models.CharField(max_length=300, blank=True)
    explanation = models.TextField(
        blank=True,
        help_text="Shown with the score once the clip has finished, as a question's is after answering. Optional.",
    )
    media = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        related_name="hazard_clips",
        help_text="The video from the media library.",
    )
    thumbnail = SanitizedImageField(
        upload_to=hazard_thumbnail_path,
        blank=True,
        help_text="A still shown before the clip plays. Optional — without one the player shows the video itself.",
    )
    # The real test ends an attempt that is clicked through indiscriminately, because clicking
    # constantly would otherwise score full marks without spotting anything.
    max_clicks = models.PositiveSmallIntegerField(
        default=15,
        help_text="Clicking more often than this scores nothing for the clip, as in the real test.",
    )
    duration_seconds = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text=(
            "How long the video runs. Used to check hazard windows sit inside the clip, and to "
            "spot clicking spread evenly across it — leave empty and both checks are skipped."
        ),
    )
    order = models.PositiveSmallIntegerField(default=0)
    usage = models.CharField(
        "where it is used",
        max_length=10,
        choices=HazardClipUsage.choices,
        default=HazardClipUsage.MOCK,
        help_text=(
            "Where students meet this clip. Publishing puts it on the site; this decides where it "
            "appears. A clip kept for mock tests is never listed in hazard perception practice."
        ),
    )

    class Meta:
        ordering = ["order", "title"]
        permissions = [("publish_hazardclip", "Can publish and unpublish hazard clips")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(duration_seconds__isnull=True) | models.Q(duration_seconds__gt=0),
                name="hazard_clip_duration_is_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(usage__in=HazardClipUsage.values),
                name="hazard_clip_usage_is_known",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def in_practice(self) -> bool:
        return self.usage in CLIP_PRACTICE_USAGES

    @property
    def in_mock_tests(self) -> bool:
        return self.usage in CLIP_MOCK_USAGES

    @property
    def top_score(self) -> int:
        """The most a student could score: five per hazard."""
        return self.windows.count() * HazardWindow.BANDS

    @property
    def thumbnail_url(self) -> str | None:
        return self.thumbnail.url if self.thumbnail else None


class HazardWindow(models.Model):
    """When one hazard is developing, and so when a click counts.

    The window is split into five equal bands. A click in the first band scores 5, the next 4, and
    so on to 1 in the last; a click outside every window scores nothing. Spotting a hazard early
    is the whole skill being tested, which is why the earliest band is worth the most.
    """

    #: How many score bands a window is divided into. Five, as in the real test.
    BANDS = 5

    clip = models.ForeignKey(HazardClip, on_delete=models.CASCADE, related_name="windows")
    label = models.CharField(max_length=120, help_text="What the hazard is, for staff. Never shown to students.")
    starts_at = models.DecimalField(
        max_digits=6, decimal_places=2, help_text="Seconds into the clip where the hazard starts developing."
    )
    ends_at = models.DecimalField(
        max_digits=6, decimal_places=2, help_text="Seconds into the clip by which it should have been spotted."
    )
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["clip", "starts_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")), name="hazard_window_ends_after_it_starts"
            )
        ]

    def __str__(self) -> str:
        return f"{self.label} ({self.starts_at}–{self.ends_at}s)"

    def score_for(self, clicked_at: float) -> int:
        """What a click at this moment is worth: 5 in the first fifth of the window, down to 1."""
        start, end = float(self.starts_at), float(self.ends_at)
        if not start <= clicked_at <= end:
            return 0

        band_length = (end - start) / self.BANDS
        band = int((clicked_at - start) / band_length)
        # A click exactly on the end lands one band past the last one.
        return self.BANDS - min(band, self.BANDS - 1)


class HazardAttempt(TimestampedModel):
    """One go at a clip, and what it scored.

    The score is stored rather than recomputed, because retiming a hazard afterwards should not
    change what a student already achieved.
    """

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="hazard_attempts")
    clip = models.ForeignKey(HazardClip, on_delete=models.CASCADE, related_name="attempts")
    score = models.PositiveSmallIntegerField()
    top_score = models.PositiveSmallIntegerField(help_text="The most that was available at the time.")
    voided = models.BooleanField(default=False, help_text="True when the clip was clicked through too often.")
    void_reason = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=HazardVoidReason.choices,
        help_text="Why the attempt was voided. Empty when it counted.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["student", "clip"])]

    def __str__(self) -> str:
        return f"{self.student} · {self.clip.title} · {self.score}/{self.top_score}"


def ebook_cover_path(instance, filename: str) -> str:
    return f"learning/ebook-cover/{filename}"


def ebook_sample_path(instance, filename: str) -> str:
    return f"learning/ebook-sample/{filename}"


class EbookEdition(models.TextChoices):
    """Which e-book product a book is. Each is unlocked by its own package feature."""

    FULL = "full", "Full e-book"
    COMPACT = "compact", "Compact e-book"


#: The package feature that unlocks each edition.
EDITION_FEATURES: dict[str, str] = {EbookEdition.FULL: Feature.EBOOK, EbookEdition.COMPACT: Feature.COMPACT_EBOOK}


class Ebook(PublishableModel, TimestampedModel):
    slug = models.SlugField(
        unique=True,
        blank=True,
        help_text="Used in links. Filled in from the title if left empty. Changing it breaks saved links.",
    )
    title = models.CharField(max_length=160)
    description = models.CharField(max_length=300, blank=True, help_text="A sentence or two, shown on the shelf.")
    edition = models.CharField(
        max_length=10,
        choices=EbookEdition.choices,
        default=EbookEdition.FULL,
        help_text="The full e-book comes with the course; the compact one with mock test packages.",
    )
    file = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ebooks",
        help_text="The document from the media library. Optional for a book that is read section by section.",
    )
    cover = SanitizedImageField(
        upload_to=ebook_cover_path,
        blank=True,
        help_text="The cover shown on the shelf. Optional.",
    )
    order = models.PositiveSmallIntegerField(default=0, help_text="Lower numbers come first.")

    class Meta:
        ordering = ["order", "title"]
        verbose_name = "ebook"
        verbose_name_plural = "ebooks"
        permissions = [("publish_ebook", "Can publish and unpublish ebooks")]

    def __str__(self) -> str:
        return self.title

    @property
    def feature(self) -> str:
        """The package feature a reader needs to open this book."""
        return EDITION_FEATURES[self.edition]

    @property
    def cover_url(self) -> str | None:
        """The cover's URL, or None without one. Signed and short-lived, like every upload."""
        return self.cover.url if self.cover else None

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = _unused_ebook_slug(slugify(self.title), exclude=self.pk)
        super().save(*args, **kwargs)


class EbookSection(PublishableModel, TimestampedModel):
    ebook = models.ForeignKey(Ebook, on_delete=models.PROTECT, related_name="sections")
    slug = models.SlugField(unique=True, help_text="Used in links. Changing it breaks saved links.")
    title = models.CharField(max_length=160)
    summary = models.CharField(max_length=300, blank=True, help_text="A line shown in the contents.")
    body_html = models.TextField("content", blank=True, help_text="The section's text.")
    media = models.ForeignKey(
        "learning.MediaAsset",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="ebook_sections",
        help_text="A video or document from the media library, shown after the text. Optional.",
    )
    order = models.PositiveSmallIntegerField(default=0, help_text="Position within this book.")
    is_free_sample = models.BooleanField(
        default=False,
        help_text=(
            "The one chapter anybody may read before buying. It is shown on the public landing "
            "page and its sample PDF can be downloaded without signing in, so tick it only for a "
            "chapter the business is happy to give away. One per book."
        ),
    )
    sample_pdf = SanitizedFileField(
        upload_to=ebook_sample_path,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["pdf"])],
        help_text=(
            "A PDF of this chapter alone, uploaded here and served to anybody who asks. It is a "
            "separate file on purpose: the book's own document stays behind a signed link, and "
            "nothing here is ever served in its place."
        ),
    )

    class Meta:
        ordering = ["ebook", "order", "title"]
        indexes = [models.Index(fields=["ebook", "order"])]
        verbose_name = "ebook section"
        verbose_name_plural = "ebook sections"
        permissions = [("publish_ebooksection", "Can publish and unpublish ebook sections")]
        constraints = [
            models.UniqueConstraint(
                fields=["ebook"],
                condition=models.Q(is_free_sample=True),
                name="one_free_sample_section_per_ebook",
                violation_error_message="This book already gives a chapter away. Untick that one first.",
            ),
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def has_sample_pdf(self) -> bool:
        return bool(self.sample_pdf)

    def _check_sample_pdf(self) -> None:
        if not self.sample_pdf or getattr(self.sample_pdf, "_committed", True):
            return
        try:
            require_upload(self.sample_pdf, DOCUMENT_TYPES)
        except ValidationError as error:
            raise ValidationError({"sample_pdf": error.messages}) from error

    def clean(self) -> None:
        super().clean()
        self._check_sample_pdf()

    def save(self, *args, **kwargs):
        self.body_html = html.clean(self.body_html)
        self._check_sample_pdf()
        super().save(*args, **kwargs)


class EbookSectionProgress(models.Model):
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ebook_progress")
    section = models.ForeignKey(EbookSection, on_delete=models.CASCADE, related_name="progress")
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-read_at"]
        verbose_name = "ebook reading progress"
        verbose_name_plural = "ebook reading progress"
        constraints = [models.UniqueConstraint(fields=["student", "section"], name="one_progress_row_per_section")]

    def __str__(self) -> str:
        return f"{self.student} · {self.section.title}"


class EbookSampleRequest(TimestampedModel):
    ebook = models.ForeignKey(
        Ebook,
        on_delete=models.PROTECT,
        related_name="sample_requests",
        help_text="The book whose free chapter was asked for.",
    )
    email = models.EmailField(help_text="Where the download link was sent. Taken from the form.")
    study_tips_consent = models.BooleanField(
        default=False,
        help_text="Only true if the visitor ticked the box themselves. Asking for the sample is not consent.",
    )
    consent_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="When they agreed. Empty where they never did.",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["ebook", "-created_at"])]
        verbose_name = "ebook sample request"
        verbose_name_plural = "ebook sample requests"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(study_tips_consent=False) | models.Q(consent_at__isnull=False),
                name="ebook_sample_consent_is_dated",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.email} · {self.ebook.title}"


def _unused_ebook_slug(base: str, exclude=None) -> str:
    base = base or "ebook"
    taken = Ebook.objects.exclude(pk=exclude) if exclude else Ebook.objects.all()
    candidate, suffix = base, 1
    while taken.filter(slug=candidate).exists():
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


class GuestProgress(TimestampedModel):
    session = models.ForeignKey(
        "accounts.GuestSession",
        on_delete=models.CASCADE,
        related_name="progress",
        help_text="The guest who did it.",
    )
    subchapter = models.ForeignKey(Subchapter, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    section = models.ForeignKey(EbookSection, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    clip = models.ForeignKey(HazardClip, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    exam = models.ForeignKey(PracticeExam, on_delete=models.CASCADE, null=True, blank=True, related_name="+")

    result = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        help_text="What it scored, as it was marked. Empty for an item that is only done or not.",
    )
    recorded_at = models.DateTimeField(
        default=timezone.now,
        help_text="When the guest did it, so the account keeps the date they earned.",
    )

    class Meta:
        ordering = ["-recorded_at"]
        verbose_name = "guest trial progress"
        verbose_name_plural = "guest trial progress"
        indexes = [models.Index(fields=["session", "-recorded_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "subchapter"],
                condition=models.Q(subchapter__isnull=False),
                name="one_guest_row_per_lesson",
            ),
            models.UniqueConstraint(
                fields=["session", "section"],
                condition=models.Q(section__isnull=False),
                name="one_guest_row_per_section",
            ),
            models.UniqueConstraint(
                fields=["session", "exam"],
                condition=models.Q(exam__isnull=False),
                name="one_guest_row_per_exam",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(subchapter__isnull=False, section__isnull=True, clip__isnull=True, exam__isnull=True)
                    | models.Q(subchapter__isnull=True, section__isnull=False, clip__isnull=True, exam__isnull=True)
                    | models.Q(subchapter__isnull=True, section__isnull=True, clip__isnull=False, exam__isnull=True)
                    | models.Q(subchapter__isnull=True, section__isnull=True, clip__isnull=True, exam__isnull=False)
                ),
                name="guest_progress_names_exactly_one_item",
            ),
        ]

    def __str__(self) -> str:
        item = self.subchapter or self.section or self.clip or self.exam
        return f"Guest {self.session_id} · {item}"


class ContentLanguage(models.TextChoices):
    WELSH = "cy", "Cymraeg"
    POLISH = "pl", "Polski"
    ROMANIAN = "ro", "Română"


class Translation(TimestampedModel):
    language = models.CharField(
        max_length=5,
        choices=ContentLanguage.choices,
        help_text="The language this text is in. Leave a field empty to show the English one instead.",
    )

    class Meta:
        abstract = True


class ChapterTranslation(Translation):
    chapter = models.ForeignKey(Chapter, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=120, blank=True)
    description = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["chapter", "language"]
        verbose_name = "chapter translation"
        constraints = [
            models.UniqueConstraint(fields=["chapter", "language"], name="one_chapter_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.chapter_id}"


class SubchapterTranslation(Translation):
    subchapter = models.ForeignKey(Subchapter, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=160, blank=True)
    summary = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["subchapter", "language"]
        verbose_name = "lesson translation"
        constraints = [
            models.UniqueConstraint(fields=["subchapter", "language"], name="one_subchapter_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.subchapter_id}"


class LearningContentTranslation(Translation):
    content = models.ForeignKey(LearningContent, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=160, blank=True)
    body_html = models.TextField("content", blank=True, help_text="Used by theory material.")

    class Meta:
        ordering = ["content", "language"]
        verbose_name = "learning content translation"
        constraints = [
            models.UniqueConstraint(fields=["content", "language"], name="one_content_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.content_id}"

    def save(self, *args, **kwargs):
        self.body_html = html.clean(self.body_html)
        super().save(*args, **kwargs)


class QuestionTranslation(Translation):
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name="translations")
    prompt = models.TextField(blank=True, help_text="The question itself.")
    explanation = models.TextField(blank=True, help_text="Shown after answering.")

    class Meta:
        ordering = ["question", "language"]
        verbose_name = "question translation"
        constraints = [
            models.UniqueConstraint(fields=["question", "language"], name="one_question_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.prompt[:50] or self.question_id}"


class QuestionOptionTranslation(Translation):
    option = models.ForeignKey(QuestionOption, on_delete=models.CASCADE, related_name="translations")
    text = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["option", "language"]
        verbose_name = "answer translation"
        constraints = [
            models.UniqueConstraint(fields=["option", "language"], name="one_option_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.text or self.option_id}"


class SignTranslation(Translation):
    sign = models.ForeignKey(Sign, on_delete=models.CASCADE, related_name="translations")
    name = models.CharField(max_length=120, blank=True)
    meaning = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["sign", "language"]
        verbose_name = "sign translation"
        constraints = [models.UniqueConstraint(fields=["sign", "language"], name="one_sign_translation_per_language")]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.name or self.sign_id}"


class EbookTranslation(Translation):
    ebook = models.ForeignKey(Ebook, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=160, blank=True)
    description = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["ebook", "language"]
        verbose_name = "ebook translation"
        constraints = [
            models.UniqueConstraint(fields=["ebook", "language"], name="one_ebook_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.ebook_id}"


class EbookSectionTranslation(Translation):
    section = models.ForeignKey(EbookSection, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=160, blank=True)
    summary = models.CharField(max_length=300, blank=True)
    body_html = models.TextField("content", blank=True, help_text="The section's text.")

    class Meta:
        ordering = ["section", "language"]
        verbose_name = "ebook section translation"
        constraints = [
            models.UniqueConstraint(fields=["section", "language"], name="one_section_translation_per_language")
        ]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.section_id}"

    def save(self, *args, **kwargs):
        self.body_html = html.clean(self.body_html)
        super().save(*args, **kwargs)


class HazardClipTranslation(Translation):
    clip = models.ForeignKey(HazardClip, on_delete=models.CASCADE, related_name="translations")
    title = models.CharField(max_length=160, blank=True)
    description = models.CharField(max_length=300, blank=True)
    explanation = models.TextField(blank=True, help_text="Shown with the score once the clip has finished.")

    class Meta:
        ordering = ["clip", "language"]
        verbose_name = "hazard clip translation"
        constraints = [models.UniqueConstraint(fields=["clip", "language"], name="one_clip_translation_per_language")]

    def __str__(self) -> str:
        return f"{self.get_language_display()}: {self.title or self.clip_id}"
