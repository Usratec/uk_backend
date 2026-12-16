from rest_framework.throttling import AnonRateThrottle


class EbookSampleRequestThrottle(AnonRateThrottle):
    """Asking for the free chapter, per IP address. Each request sends an email to any address given."""

    scope = "ebook_sample_request"


class TrialStartThrottle(AnonRateThrottle):
    scope = "trial_start"


class TrialEmailThrottle(AnonRateThrottle):
    """Asking for a trial verification link, per IP address. Each request emails any address given."""

    scope = "trial_email"
