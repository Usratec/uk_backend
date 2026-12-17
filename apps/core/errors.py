from enum import StrEnum

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler


class ErrorCode(StrEnum):
    """The codes the API answers with. Values are the contract — never change one in place."""

    EMAIL_ALREADY_EXISTS = "EMAIL_ALREADY_EXISTS"
    EMAIL_REGISTERED_WITH_GOOGLE = "EMAIL_REGISTERED_WITH_GOOGLE"
    EMAIL_UNCHANGED = "EMAIL_UNCHANGED"

    # noqa S105: these are error codes sent to clients, not credentials.
    WEAK_PASSWORD = "WEAK_PASSWORD"  # noqa: S105
    PASSWORD_MISMATCH = "PASSWORD_MISMATCH"  # noqa: S105
    INCORRECT_PASSWORD = "INCORRECT_PASSWORD"  # noqa: S105

    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    ACCOUNT_LOCKED = "ACCOUNT_LOCKED"
    ACCOUNT_DISABLED = "ACCOUNT_DISABLED"

    GOOGLE_ONLY_ACCOUNT = "GOOGLE_ONLY_ACCOUNT"
    GOOGLE_LINK_REQUIRED = "GOOGLE_LINK_REQUIRED"
    GOOGLE_ACCOUNT_MISMATCH = "GOOGLE_ACCOUNT_MISMATCH"
    GOOGLE_ALREADY_LINKED = "GOOGLE_ALREADY_LINKED"
    GOOGLE_IDENTITY_IN_USE = "GOOGLE_IDENTITY_IN_USE"
    INVALID_GOOGLE_TOKEN = "INVALID_GOOGLE_TOKEN"  # noqa: S105
    GOOGLE_REAUTH_REQUIRED = "GOOGLE_REAUTH_REQUIRED"
    APPLE_LINK_REQUIRED = "APPLE_LINK_REQUIRED"
    APPLE_EMAIL_REQUIRED = "APPLE_EMAIL_REQUIRED"
    APPLE_ALREADY_LINKED = "APPLE_ALREADY_LINKED"
    INVALID_APPLE_TOKEN = "INVALID_APPLE_TOKEN"  # noqa: S105
    APPLE_REVOCATION_FAILED = "APPLE_REVOCATION_FAILED"

    TOKEN_REQUIRED = "TOKEN_REQUIRED"  # noqa: S105
    INVALID_VERIFICATION_TOKEN = "INVALID_VERIFICATION_TOKEN"  # noqa: S105
    INVALID_RESET_TOKEN = "INVALID_RESET_TOKEN"  # noqa: S105
    INVALID_EMAIL_CHANGE_TOKEN = "INVALID_EMAIL_CHANGE_TOKEN"  # noqa: S105
    REFRESH_TOKEN_REQUIRED = "REFRESH_TOKEN_REQUIRED"  # noqa: S105
    INVALID_REFRESH_TOKEN = "INVALID_REFRESH_TOKEN"  # noqa: S105

    STAFF_ACCOUNT = "STAFF_ACCOUNT"
    ACCOUNT_DELETION_DISABLED = "ACCOUNT_DELETION_DISABLED"

    INVALID_UPLOAD = "INVALID_UPLOAD"
    EMAIL_SEND_FAILED = "EMAIL_SEND_FAILED"

    FIELD_REQUIRED = "FIELD_REQUIRED"
    FIELD_BLANK = "FIELD_BLANK"
    FIELD_NULL = "FIELD_NULL"
    INVALID_VALUE = "INVALID_VALUE"
    INVALID_CHOICE = "INVALID_CHOICE"
    TOO_LONG = "TOO_LONG"
    TOO_SHORT = "TOO_SHORT"
    OUT_OF_RANGE = "OUT_OF_RANGE"

    VALIDATION_ERROR = "VALIDATION_ERROR"
    PARSE_ERROR = "PARSE_ERROR"
    NOT_AUTHENTICATED = "NOT_AUTHENTICATED"
    AUTHENTICATION_FAILED = "AUTHENTICATION_FAILED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    NOT_ACCEPTABLE = "NOT_ACCEPTABLE"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    RATE_LIMITED = "RATE_LIMITED"
    SERVER_ERROR = "SERVER_ERROR"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"


def error(code: ErrorCode, detail: str, status_code: int, **extra) -> Response:
    return Response({"detail": detail, "code": code.value, **extra}, status=status_code)


FIELD_CODES: dict[str, ErrorCode] = {
    "required": ErrorCode.FIELD_REQUIRED,
    "blank": ErrorCode.FIELD_BLANK,
    "empty": ErrorCode.FIELD_BLANK,
    "null": ErrorCode.FIELD_NULL,
    "invalid": ErrorCode.INVALID_VALUE,
    "invalid_image": ErrorCode.INVALID_UPLOAD,
    "invalid_extension": ErrorCode.INVALID_UPLOAD,
    "no_name": ErrorCode.INVALID_UPLOAD,
    "invalid_choice": ErrorCode.INVALID_CHOICE,
    "max_length": ErrorCode.TOO_LONG,
    "min_length": ErrorCode.TOO_SHORT,
    "max_value": ErrorCode.OUT_OF_RANGE,
    "min_value": ErrorCode.OUT_OF_RANGE,
    "max_string_length": ErrorCode.TOO_LONG,
}

EXCEPTION_CODES: dict[str, ErrorCode] = {
    "parse_error": ErrorCode.PARSE_ERROR,
    "authentication_failed": ErrorCode.AUTHENTICATION_FAILED,
    "not_authenticated": ErrorCode.NOT_AUTHENTICATED,
    "permission_denied": ErrorCode.PERMISSION_DENIED,
    "not_found": ErrorCode.NOT_FOUND,
    "method_not_allowed": ErrorCode.METHOD_NOT_ALLOWED,
    "not_acceptable": ErrorCode.NOT_ACCEPTABLE,
    "unsupported_media_type": ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    "throttled": ErrorCode.RATE_LIMITED,
    "error": ErrorCode.SERVER_ERROR,
}

_STATUS_CODES: dict[int, ErrorCode] = {
    status.HTTP_401_UNAUTHORIZED: ErrorCode.NOT_AUTHENTICATED,
    status.HTTP_403_FORBIDDEN: ErrorCode.PERMISSION_DENIED,
    status.HTTP_404_NOT_FOUND: ErrorCode.NOT_FOUND,
    status.HTTP_405_METHOD_NOT_ALLOWED: ErrorCode.METHOD_NOT_ALLOWED,
    status.HTTP_406_NOT_ACCEPTABLE: ErrorCode.NOT_ACCEPTABLE,
    status.HTTP_415_UNSUPPORTED_MEDIA_TYPE: ErrorCode.UNSUPPORTED_MEDIA_TYPE,
    status.HTTP_429_TOO_MANY_REQUESTS: ErrorCode.RATE_LIMITED,
    status.HTTP_503_SERVICE_UNAVAILABLE: ErrorCode.SERVICE_UNAVAILABLE,
}

_VALUES = {code.value for code in ErrorCode}


def _code_of(detail) -> ErrorCode:
    raw = str(getattr(detail, "code", "") or "")
    if raw in _VALUES:
        return ErrorCode(raw)
    return FIELD_CODES.get(raw, ErrorCode.INVALID_VALUE)


def _codes_in(detail) -> list[ErrorCode]:
    if isinstance(detail, list):
        return [code for item in detail for code in _codes_in(item)]
    if isinstance(detail, dict):
        return [code for item in detail.values() for code in _codes_in(item)]
    return [_code_of(detail)]


def _validation_codes(data: dict) -> dict[str, list[str]]:
    return {field: [code.value for code in _codes_in(detail)] for field, detail in data.items()}


def _summary_of(per_field: dict[str, list[str]]) -> ErrorCode:
    distinct = {code for codes in per_field.values() for code in codes}
    if len(distinct) == 1:
        return ErrorCode(distinct.pop())
    return ErrorCode.VALIDATION_ERROR


def _exception_code(exc, status_code: int) -> ErrorCode:
    detail = getattr(exc, "detail", None)
    raw = str(getattr(detail, "code", "") or "")
    if raw in _VALUES:
        return ErrorCode(raw)
    if raw in EXCEPTION_CODES:
        return EXCEPTION_CODES[raw]

    default = str(getattr(exc, "default_code", "") or "")
    if default in EXCEPTION_CODES:
        return EXCEPTION_CODES[default]
    return _STATUS_CODES.get(status_code, ErrorCode.SERVER_ERROR)


def exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is None or not isinstance(response.data, dict):
        return response

    if "code" in response.data:
        return response

    if "detail" in response.data:
        response.data["code"] = _exception_code(exc, response.status_code).value
        return response

    per_field = _validation_codes(response.data)
    response.data["code"] = _summary_of(per_field).value
    response.data["errors"] = per_field
    return response
