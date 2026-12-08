import posixpath
import re
from collections.abc import Callable

KEY_TAG = "#EXT-X-KEY"

KEY_TAGS = (KEY_TAG, "#EXT-X-SESSION-KEY")

URI_ATTRIBUTE = re.compile(r'(?P<before>URI=")(?P<uri>[^"]*)(?P<after>")')

RELATIVE_URI = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*")

Resolve = Callable[[str, str], str]


class PlaylistError(Exception):
    """A playlist holds a URI that will not be rewritten into an authorized URL."""


def rewrite(playlist: str, *, resolve: Resolve) -> str:
    return "\n".join(_rewritten(line, resolve) for line in playlist.splitlines()) + "\n"


def _rewritten(line: str, resolve: Resolve) -> str:
    naked = line.strip()
    if not naked:
        return line
    if naked.startswith("#"):
        tag = naked.split(":", 1)[0]
        return URI_ATTRIBUTE.sub(lambda found: found["before"] + resolve(found["uri"], tag) + found["after"], line)
    return resolve(naked, "")


def is_relative(uri: str) -> bool:
    return bool(RELATIVE_URI.fullmatch(uri))


def key_under(*, directory: str, uri: str) -> str:
    if not is_relative(uri):
        raise PlaylistError("A playlist URI is not a plain relative path.")

    folder = directory.strip("/")
    key = posixpath.normpath(posixpath.join(folder, uri))
    if not folder or not key.startswith(f"{folder}/"):
        raise PlaylistError("A playlist URI points outside its own folder.")
    return key
