import logging
import posixpath
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urljoin
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import Feature
from apps.core import audit
from apps.entitlements import services as entitlements
from apps.integrations import cloudfront, s3_client
from apps.learning import access_cache, hls, key_auth, services, transcode
from apps.learning.models import (
    ACTIVE_PROCESSING_STATUSES,
    EDITION_FEATURES,
    Chapter,
    EbookSection,
    ExamKind,
    HazardClip,
    LearningContent,
    MediaAsset,
    MediaKind,
    PracticeExam,
    Question,
    Subchapter,
    VideoProcessingStatus,
)
from apps.learning.transcode import MASTER_PLAYLIST_NAME, PROGRESSIVE_MP4_NAME, VARIANT_PLAYLIST_NAME

logger = logging.getLogger(__name__)


PLAYBACK_HLS = "hls"


PLAYBACK_PROGRESSIVE = "progressive"


MANIFEST_CONTENT_TYPE = "application/vnd.apple.mpegurl"


SEGMENT_CONTENT_TYPE = "video/mp2t"


MP4_CONTENT_TYPE = "video/mp4"


MANIFEST_CACHE_CONTROL = "public, max-age=31536000, immutable"


SEGMENT_CACHE_CONTROL = "private, max-age=31536000, immutable"


PLAYLIST_MAX_BYTES = 1024 * 1024


PLAYLIST_MEMORY_SECONDS = 3600


class OutputVerificationError(Exception):
    """The processed output is not completely in the bucket, so it cannot be served."""


class ProcessingUnavailableError(Exception):
    """Video processing is switched off or has nowhere to run."""


class PlaybackNotReadyError(Exception):
    """There is nothing playable for this media yet."""


class PlaybackDeniedError(Exception):
    """This person may not watch this media."""


class PlaylistUnavailableError(Exception):
    """The playlist a player asked for is not in the bucket, or is not one of this video's."""


@dataclass(frozen=True)
class Published:
    previous_prefix: str


@dataclass(frozen=True)
class StoredOutput:
    master_key: str
    mp4_key: str


@dataclass(frozen=True)
class Playback:
    media_id: str
    kind: str
    url: str
    auth: dict[str, str]
    expires_at: datetime
    qualities: list[str]
    mp4_url: str = ""


def queue_processing(asset: MediaAsset, *, actor=None, force: bool = False) -> UUID | None:
    if asset.kind != MediaKind.VIDEO:
        return None
    if not settings.VIDEO_TRANSCODING_ENABLED:
        logger.info("Video processing is switched off, so asset %s stays unprocessed", asset.pk)
        return None
    if not s3_client.is_configured():
        logger.info("No uploads bucket is configured, so asset %s stays unprocessed", asset.pk)
        return None

    startable: tuple[VideoProcessingStatus, ...] = (VideoProcessingStatus.UPLOADED,)
    if force:
        startable = (
            VideoProcessingStatus.UPLOADED,
            VideoProcessingStatus.FAILED,
            VideoProcessingStatus.READY,
            VideoProcessingStatus.LEGACY,
        )

    job = uuid4()
    claimed = MediaAsset.objects.filter(pk=asset.pk, processing_status__in=startable).update(
        processing_status=VideoProcessingStatus.QUEUED,
        processing_job=job,
        queued_at=timezone.now(),
        processing_error="",
        processing_started_at=None,
        processing_finished_at=None,
    )
    if not claimed:
        return None

    if force:
        MediaAsset.objects.filter(pk=asset.pk, processing_job=job).update(processing_attempts=0)

    if actor is not None:
        audit.record(actor=actor, action="learning.video.processing_queued", target=asset)

    _dispatch(asset.pk, job)
    return job


def claim_processing(*, asset_id: int, job: UUID) -> MediaAsset | None:
    now = timezone.now()
    claimed = MediaAsset.objects.filter(
        pk=asset_id, processing_status=VideoProcessingStatus.QUEUED, processing_job=job
    ).update(
        processing_status=VideoProcessingStatus.PROCESSING,
        processing_started_at=now,
        processing_heartbeat_at=now,
        processing_attempts=F("processing_attempts") + 1,
    )
    if not claimed:
        return None
    return MediaAsset.objects.filter(pk=asset_id).first()


def record_heartbeat(*, asset_id: int, job: UUID) -> bool:
    beaten = MediaAsset.objects.filter(
        pk=asset_id, processing_status=VideoProcessingStatus.PROCESSING, processing_job=job
    ).update(processing_heartbeat_at=timezone.now())
    return bool(beaten)


def key_url_for(asset: MediaAsset) -> str:
    path = reverse("learn-media-key", kwargs={"media_id": asset.upload_token})
    return urljoin(settings.BACKEND_BASE_URL, path.lstrip("/"))


def playlist_url_for(asset: MediaAsset, *, name: str, media_pass: str = "") -> str:
    path = reverse("learn-media-playlist", kwargs={"media_id": asset.upload_token, "name": name})
    url = urljoin(settings.BACKEND_BASE_URL, path.lstrip("/"))
    if not media_pass:
        return url
    return f"{url}?{urlencode({key_auth.PASS_PARAM: media_pass})}"


def encryption_for(asset: MediaAsset) -> transcode.HlsEncryption | None:
    if not settings.VIDEO_HLS_ENCRYPTION_ENABLED:
        return None

    key = bytes(asset.hls_key) if asset.hls_key else transcode.new_hls_key()
    return transcode.HlsEncryption(key=key, key_uri=key_url_for(asset))


def hls_prefix_for(asset: MediaAsset) -> str:
    return f"{settings.VIDEO_HLS_PREFIX.strip('/')}/{asset.upload_token}"


def run_prefix_for(*, asset: MediaAsset, job: UUID) -> str:
    return f"{hls_prefix_for(asset)}/{job}"


def mark_processing_ready(
    *,
    asset: MediaAsset,
    job: UUID,
    prefix: str,
    master_key: str,
    renditions: list[dict],
    duration_seconds: float,
    width: int,
    height: int,
    mp4_key: str = "",
    frame_rate: float = 0.0,
    hls_key: bytes | None = None,
) -> Published | None:
    with transaction.atomic():
        previous = (
            MediaAsset.objects.select_for_update()
            .filter(pk=asset.pk, processing_status=VideoProcessingStatus.PROCESSING, processing_job=job)
            .values_list("hls_prefix", flat=True)
            .first()
        )
        if previous is None:
            logger.warning(
                "A finished processing run for asset %s was ignored: it no longer owns the record", asset.pk
            )
            return None

        MediaAsset.objects.filter(pk=asset.pk, processing_job=job).update(
            processing_status=VideoProcessingStatus.READY,
            hls_prefix=prefix,
            hls_master_key=master_key,
            hls_key=hls_key,
            mp4_key=mp4_key,
            renditions=renditions,
            duration_seconds=round(duration_seconds, 2),
            source_width=width,
            source_height=height,
            source_frame_rate=round(frame_rate, 3) if frame_rate > 0 else None,
            processing_error="",
            processing_finished_at=timezone.now(),
        )
    return Published(previous_prefix=previous)


def release_for_retry(*, asset: MediaAsset, job: UUID) -> bool:
    released = MediaAsset.objects.filter(
        pk=asset.pk, processing_status=VideoProcessingStatus.PROCESSING, processing_job=job
    ).update(processing_status=VideoProcessingStatus.QUEUED, processing_started_at=None)
    return bool(released)


def mark_processing_failed(*, asset: MediaAsset, job: UUID, reason: str) -> bool:
    updated = MediaAsset.objects.filter(
        pk=asset.pk, processing_status=VideoProcessingStatus.PROCESSING, processing_job=job
    ).update(
        processing_status=VideoProcessingStatus.FAILED,
        processing_error=reason[:500],
        processing_finished_at=timezone.now(),
    )
    return bool(updated)


def store_hls_output(*, directory: str, prefix: str) -> StoredOutput:
    root = Path(directory)
    master_key = ""
    mp4_key = ""
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        key = f"{prefix}/{relative}"
        if path.suffix == ".m3u8":
            s3_client.upload_file(
                key=key, path=str(path), content_type=MANIFEST_CONTENT_TYPE, cache_control=MANIFEST_CACHE_CONTROL
            )
            if relative == MASTER_PLAYLIST_NAME:
                master_key = key
        elif path.suffix == ".mp4":
            s3_client.upload_file(
                key=key, path=str(path), content_type=MP4_CONTENT_TYPE, cache_control=SEGMENT_CACHE_CONTROL
            )
            if relative == PROGRESSIVE_MP4_NAME:
                mp4_key = key
        else:
            s3_client.upload_file(
                key=key, path=str(path), content_type=SEGMENT_CONTENT_TYPE, cache_control=SEGMENT_CACHE_CONTROL
            )

    if not master_key:
        raise OutputVerificationError("The processed output has no master playlist.")
    if not mp4_key:
        raise OutputVerificationError("The processed output has no progressive MP4.")
    return StoredOutput(master_key=master_key, mp4_key=mp4_key)


def verify_hls_output(*, master_key: str, renditions: list[dict], prefix: str, mp4_key: str = "") -> None:
    if s3_client.head_object(key=master_key) is None:
        raise OutputVerificationError("The master playlist is not in the bucket.")

    if mp4_key and s3_client.head_object(key=mp4_key) is None:
        raise OutputVerificationError("The progressive MP4 is not in the bucket.")

    for rendition in renditions:
        playlist = f"{prefix}/{rendition['name']}/{VARIANT_PLAYLIST_NAME}"
        if s3_client.head_object(key=playlist) is None:
            raise OutputVerificationError(f"The {rendition['name']} playlist is not in the bucket.")
        first_segment = f"{prefix}/{rendition['name']}/segment_00000.ts"
        if s3_client.head_object(key=first_segment) is None:
            raise OutputVerificationError(f"The {rendition['name']} segments are not in the bucket.")


def playback_kind(asset: MediaAsset | None) -> str:
    if asset is None or asset.kind != MediaKind.VIDEO:
        return ""

    signing = cloudfront.is_configured()
    if asset.is_streaming and signing:
        return PLAYBACK_HLS
    if asset.is_playable_source and (signing or settings.VIDEO_ALLOW_UNSIGNED_PLAYBACK):
        return PLAYBACK_PROGRESSIVE
    return ""


def playback_summary(asset: MediaAsset | None) -> dict | None:
    if asset is None or asset.kind != MediaKind.VIDEO:
        return None

    kind = playback_kind(asset)

    return {
        "mediaId": str(asset.upload_token),
        "status": asset.processing_status,
        "playbackType": kind,
        "playbackUrl": reverse("learn-media-playback", kwargs={"media_id": asset.upload_token}),
        "durationSeconds": float(asset.duration_seconds) if asset.duration_seconds is not None else None,
        "qualities": [str(item.get("name", "")) for item in asset.renditions or []],
    }


def media_for_playback(media_id) -> MediaAsset | None:
    try:
        token = UUID(str(media_id))
    except (TypeError, ValueError):
        return None
    return MediaAsset.objects.filter(upload_token=token, kind=MediaKind.VIDEO).first()


def video_folder_of(asset: MediaAsset) -> str:
    folder = hls_prefix_for(asset)
    published = (asset.hls_prefix or "").strip("/")
    if not published or published == folder or published.startswith(f"{folder}/"):
        return folder
    return published


def signed_auth_for(asset: MediaAsset, *, expires_at: datetime) -> cloudfront.SignedAuth:
    return cloudfront.signed_auth(key_prefix=video_folder_of(asset), expires_at=int(expires_at.timestamp()))


def playback_for(*, student, asset: MediaAsset) -> Playback:
    if asset.kind != MediaKind.VIDEO:
        raise PlaybackNotReadyError("That media is not a video.")

    if not may_watch(student=student, asset=asset):
        raise PlaybackDeniedError("You do not have access to this video.")

    kind = playback_kind(asset)
    if not kind:
        raise PlaybackNotReadyError("This video is not ready to play yet.")

    expires_at = timezone.now() + timedelta(seconds=settings.CLOUDFRONT_SIGNED_TTL_SECONDS)

    if kind == PLAYBACK_HLS:
        auth = signed_auth_for(asset, expires_at=expires_at)
        return Playback(
            media_id=str(asset.upload_token),
            kind=PLAYBACK_HLS,
            url=playlist_url_for(
                asset,
                name=MASTER_PLAYLIST_NAME,
                media_pass=key_auth.issue(learner=student, asset=asset, expires_at=expires_at),
            ),
            auth=auth.as_params(),
            expires_at=expires_at,
            qualities=[str(item.get("name", "")) for item in asset.renditions or []],
            mp4_url=cloudfront.authorize(cloudfront.url_for(asset.mp4_key), auth) if asset.mp4_key else "",
        )

    if cloudfront.is_configured() and not settings.VIDEO_S3_BUCKET_NAME:
        return Playback(
            media_id=str(asset.upload_token),
            kind=PLAYBACK_PROGRESSIVE,
            url=cloudfront.signed_url(key=asset.file.name, expires_at=int(expires_at.timestamp())),
            auth={},
            expires_at=expires_at,
            qualities=[],
        )

    return Playback(
        media_id=str(asset.upload_token),
        kind=PLAYBACK_PROGRESSIVE,
        url=asset.file.url,
        auth={},
        expires_at=timezone.now() + timedelta(seconds=settings.S3_URL_EXPIRY_SECONDS),
        qualities=[],
    )


def playlist_for(*, student, asset: MediaAsset, name: str, held: key_auth.MediaPass | None = None) -> str:
    if playback_kind(asset) != PLAYBACK_HLS:
        raise PlaylistUnavailableError("This video has no playlists to serve.")

    run_folder = posixpath.dirname(asset.hls_master_key)
    key = _playlist_key(run_folder=run_folder, name=name)

    stored = _stored_playlist(key)
    if stored is None:
        raise PlaylistUnavailableError("That playlist is not in the bucket.")

    folder = posixpath.dirname(key)

    if held is not None:
        expires_at = held.expires_at
        media_pass = held.token
    else:
        expires_at = timezone.now() + timedelta(seconds=settings.CLOUDFRONT_SIGNED_TTL_SECONDS)
        media_pass = key_auth.issue(learner=student, asset=asset, expires_at=expires_at)

    auth = signed_auth_for(asset, expires_at=expires_at)

    def resolve(uri: str, tag: str) -> str:
        if tag in hls.KEY_TAGS:
            return f"{key_url_for(asset)}?{urlencode({key_auth.PASS_PARAM: media_pass})}"

        child = hls.key_under(directory=folder, uri=uri)
        if not tag and child.endswith(".m3u8"):
            return playlist_url_for(asset, name=child.removeprefix(f"{run_folder}/"), media_pass=media_pass)
        return cloudfront.authorize(cloudfront.url_for(child), auth)

    try:
        return hls.rewrite(stored, resolve=resolve)
    except hls.PlaylistError as error:
        logger.error("A playlist of asset %s holds a URI that will not be authorized: %s", asset.pk, error)
        raise PlaylistUnavailableError("That playlist cannot be served.") from error


def _playlist_key(*, run_folder: str, name: str) -> str:
    if not run_folder:
        raise PlaylistUnavailableError("This video has no published playlists.")
    if not name.endswith(".m3u8"):
        raise PlaylistUnavailableError("That is not a playlist.")
    try:
        return hls.key_under(directory=run_folder, uri=name)
    except hls.PlaylistError as error:
        raise PlaylistUnavailableError(str(error)) from error


def _stored_playlist(key: str) -> str | None:
    remembered = _remembered_playlist(key)
    if remembered is not None:
        return remembered

    content = s3_client.read_object(key=key, maximum_bytes=PLAYLIST_MAX_BYTES)
    if content is None:
        return None

    try:
        text = content.decode()
    except UnicodeDecodeError as error:
        raise PlaylistUnavailableError("That playlist is not readable as text.") from error

    try:
        cache.set(_playlist_memory_key(key), text, PLAYLIST_MEMORY_SECONDS)
    except Exception:
        logger.exception("Could not remember a playlist; it will be fetched again")
    return text


def _remembered_playlist(key: str) -> str | None:
    try:
        held = cache.get(_playlist_memory_key(key))
    except Exception:
        logger.exception("Could not read a remembered playlist")
        return None
    return held if isinstance(held, str) else None


def _playlist_memory_key(key: str) -> str:
    return f"hls_playlist:{key}"


def may_watch(*, student, asset: MediaAsset) -> bool:
    """Whether the student's package unlocks something live that shows this asset.

    The one answer both the playback endpoint and the segment-key endpoint ask for, so neither can
    decide differently from the other. Reused for a minute per student and video.
    """
    return access_cache.decide(user=student, asset=asset, check=lambda: _may_watch(student=student, asset=asset))


def _may_watch(*, student, asset: MediaAsset) -> bool:
    """The permission check itself.

    Asked per place the asset can appear, each against the feature that serves it there, so a
    mock test package plays the clips in its exams but not the lesson videos or the clip library.
    """
    now = timezone.now()
    unlocked, trial = entitlements.access_now(student, at=now)
    if not unlocked:
        return False

    if Feature.LESSONS in unlocked and _visible_lesson_content(student, asset, now).exists():
        return True

    all_clips = services.live(HazardClip.objects.filter(media=asset), at=now)
    practice_clips = services.for_practice(all_clips)
    clips = practice_clips if trial is None else trial.clips(practice_clips)
    if Feature.HAZARD in unlocked and clips.exists():
        return True

    live_exams = services.live(PracticeExam.objects.all(), at=now)
    if trial is not None:
        live_exams = trial.exams(live_exams)
    if Feature.EXAMS in unlocked and all_clips.filter(exams__in=live_exams).exists():
        return True

    if _may_watch_a_question(student=student, asset=asset, unlocked=unlocked, live_exams=live_exams, now=now):
        return True

    editions = [edition for edition, feature in EDITION_FEATURES.items() if feature in unlocked]
    books = services.live_ebooks(at=now).filter(edition__in=editions)
    sections = services.live(EbookSection.objects.filter(media=asset, ebook__in=books), at=now)
    if trial is not None:
        return trial.sections(sections).exists()
    if sections.exists():
        return True
    return books.filter(file=asset).exists()


def _may_watch_a_question(*, student, asset: MediaAsset, unlocked, live_exams, now) -> bool:
    questions = Question.objects.filter(media_video=asset)

    if Feature.PRACTICE in unlocked:
        practisable = services.practisable(questions, at=now)
        if entitlements.visible_questions(student, practisable, at=now, feature=Feature.PRACTICE).exists():
            return True

    if Feature.EXAMS not in unlocked:
        return False

    if entitlements.exams_from_mock_tests_only(student):
        live_exams = live_exams.filter(kind=ExamKind.MOCK)

    candidates = live_exams.filter(exam_questions__question__in=services.live(questions, at=now)).distinct()
    return any(
        entitlements.exam_wholly_included(student, services.questions_in_exam(exam, at=now), at=now)
        for exam in candidates
    )


def _visible_lesson_content(student, asset: MediaAsset, now):
    """Live lesson material showing the asset, as a video or as a hazard clip inside the lesson."""
    live_questions = services.live(Question.objects.filter(media_video=asset), at=now)
    content = services.live(
        LearningContent.objects.filter(Q(media=asset) | Q(hazard_clip__media=asset) | Q(question__in=live_questions)),
        at=now,
    ).filter(
        subchapter__in=services.live(Subchapter.objects.all(), at=now),
        subchapter__chapter__in=services.live(Chapter.objects.all(), at=now),
    )
    return entitlements.visible_content(student, content, at=now, feature=Feature.LESSONS)


def stale_processing(at=None):
    at = at or timezone.now()
    queued_cutoff = at - timedelta(seconds=settings.VIDEO_STALE_PROCESSING_SECONDS)
    silent_cutoff = at - timedelta(seconds=settings.VIDEO_HEARTBEAT_GRACE_SECONDS)
    stopped_beating = Q(processing_heartbeat_at__lt=silent_cutoff) | Q(
        processing_heartbeat_at__isnull=True, processing_started_at__lt=queued_cutoff
    )
    return MediaAsset.objects.filter(
        Q(processing_status=VideoProcessingStatus.PROCESSING) & stopped_beating
        | Q(processing_status=VideoProcessingStatus.QUEUED, queued_at__lt=queued_cutoff)
    ).order_by("pk")


def recover_stale_processing(at=None) -> int:
    recovered = 0
    for asset in stale_processing(at):
        if asset.processing_attempts >= settings.VIDEO_PROCESSING_MAX_ATTEMPTS:
            MediaAsset.objects.filter(pk=asset.pk, processing_status__in=ACTIVE_PROCESSING_STATUSES).update(
                processing_status=VideoProcessingStatus.FAILED,
                processing_error="Processing stopped without finishing and has been tried too often.",
                processing_finished_at=timezone.now(),
            )
            continue

        released = MediaAsset.objects.filter(pk=asset.pk, processing_status__in=ACTIVE_PROCESSING_STATUSES).update(
            processing_status=VideoProcessingStatus.UPLOADED, processing_job=None
        )
        if released:
            asset.refresh_from_db()
            if queue_processing(asset) is not None:
                recovered += 1
    return recovered


def _holds(prefix: str, other: str) -> bool:
    if not prefix or not other:
        return False
    return prefix == other or other.startswith(f"{prefix.rstrip('/')}/")


def discard_run_output(*, prefix: str, published_prefix: str = "") -> None:
    if not prefix:
        return
    if _holds(prefix, published_prefix):
        logger.warning("Not removing %s: it contains the output now being served from %s", prefix, published_prefix)
        return
    try:
        s3_client.delete_prefix(prefix=prefix)
    except s3_client.ObjectStorageError:
        logger.exception("Could not remove the output of run %s", prefix)


def _dispatch(asset_id: int, job: UUID) -> None:
    from apps.learning.tasks import transcode_video

    def queue() -> None:
        try:
            transcode_video.delay(asset_id=asset_id, job=str(job))
        except Exception:
            logger.exception("Could not queue processing for asset %s; the sweeper will retry", asset_id)

    transaction.on_commit(queue)
