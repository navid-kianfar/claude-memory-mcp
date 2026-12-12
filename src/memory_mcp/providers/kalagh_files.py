"""Which local files a Kalagh media send may upload.

Three tiers, because a send puts a file in front of real people and an
instruction injected into the conversation could ask for any path:

- FREE: images, documents, audio, video and archives, when the extension and
  the file's own leading bytes agree on what it is. Most sends are these.
- SENSITIVE: everything else - code, dotfiles, `.env*`, keys, anything whose
  name says credentials, secret or token, and any file whose content does not
  match its extension. Sent only with `confirm_sensitive=True`, which a caller
  sets only when the user asked for that exact file in their own words.
- BLOCKED: this server's data folder (the provider keys live there) and the
  usual credential folders. Never sent, whatever the flag says. Paths are
  resolved first, so a symlink cannot reach into them, and on macOS they are
  compared without regard to case, as the volume treats them.
"""

from __future__ import annotations

import codecs
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from memory_mcp.config import settings

# Folders under the home directory that hold credentials.
_BLOCKED_HOME_DIRS: tuple[str, ...] = (
    ".ssh", ".gnupg", ".aws", ".kube", ".docker", ".config/gcloud",
)

# How much of a file is read to tell what it is. The tar magic sits at 257.
SNIFF_BYTES = 4096
# How much of a text file is scanned for an embedded private key.
TEXT_SCAN_BYTES = 64 * 1024
_KEY_MARKERS = (b"-----BEGIN", b"PRIVATE KEY")
_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


class Sniffed(StrEnum):
    """What a file's leading bytes say it is."""

    PNG = "png"
    JPEG = "jpeg"
    GIF = "gif"
    WEBP = "webp"
    HEIC = "heic"
    BMP = "bmp"
    SVG = "svg"
    PDF = "pdf"
    OLE = "ole"            # legacy Office: doc, xls, ppt
    ZIP = "zip"            # zip and every zip container: docx, xlsx, pptx, odt ...
    RTF = "rtf"
    TEXT = "text"
    MP3 = "mp3"
    ISO_MEDIA = "iso-media"  # mp4, m4a, mov
    OGG = "ogg"
    WAV = "wav"
    MATROSKA = "matroska"  # mkv, webm
    RAR = "rar"
    SEVEN_ZIP = "7z"
    TAR = "tar"
    GZIP = "gzip"


# Each freely sendable extension and the content it must actually have.
_FREE_EXTENSIONS: Mapping[str, frozenset[Sniffed]] = {
    "png": frozenset({Sniffed.PNG}),
    "jpg": frozenset({Sniffed.JPEG}),
    "jpeg": frozenset({Sniffed.JPEG}),
    "gif": frozenset({Sniffed.GIF}),
    "webp": frozenset({Sniffed.WEBP}),
    "heic": frozenset({Sniffed.HEIC}),
    "bmp": frozenset({Sniffed.BMP}),
    "svg": frozenset({Sniffed.SVG}),
    "pdf": frozenset({Sniffed.PDF}),
    "doc": frozenset({Sniffed.OLE}),
    "xls": frozenset({Sniffed.OLE}),
    "ppt": frozenset({Sniffed.OLE}),
    "docx": frozenset({Sniffed.ZIP}),
    "xlsx": frozenset({Sniffed.ZIP}),
    "pptx": frozenset({Sniffed.ZIP}),
    "odt": frozenset({Sniffed.ZIP}),
    "ods": frozenset({Sniffed.ZIP}),
    "odp": frozenset({Sniffed.ZIP}),
    "csv": frozenset({Sniffed.TEXT}),
    "txt": frozenset({Sniffed.TEXT}),
    "md": frozenset({Sniffed.TEXT}),
    "rtf": frozenset({Sniffed.RTF}),
    "mp3": frozenset({Sniffed.MP3}),
    "m4a": frozenset({Sniffed.ISO_MEDIA}),
    "mp4": frozenset({Sniffed.ISO_MEDIA}),
    "mov": frozenset({Sniffed.ISO_MEDIA}),
    "ogg": frozenset({Sniffed.OGG}),
    "opus": frozenset({Sniffed.OGG}),
    "wav": frozenset({Sniffed.WAV}),
    "webm": frozenset({Sniffed.MATROSKA}),
    "mkv": frozenset({Sniffed.MATROSKA}),
    "zip": frozenset({Sniffed.ZIP}),
    "rar": frozenset({Sniffed.RAR}),
    "7z": frozenset({Sniffed.SEVEN_ZIP}),
    "tar": frozenset({Sniffed.TAR}),
    "gz": frozenset({Sniffed.GZIP}),
}

# Names that say "secret" whatever their extension.
_SECRET_NAME = re.compile(
    r"(^\.env)|(^\.(netrc|pgpass)$)"
    r"|(\.(pem|key|p12|pfx|jks|keystore|kdbx|ovpn)$)"
    r"|credential|secret|token|passw(or)?ds?|logins|id_rsa|id_ed25519"
    r"|private|seed|mnemonic|recovery|wallet|vault",
    re.IGNORECASE,
)
# Sniffed kinds that are text, and so may carry a pasted key.
_TEXT_KINDS = frozenset({Sniffed.TEXT, Sniffed.SVG, Sniffed.RTF})

_PREFIX_MAGIC: tuple[tuple[bytes, Sniffed], ...] = (
    (b"\x89PNG\r\n\x1a\n", Sniffed.PNG),
    (b"\xff\xd8\xff", Sniffed.JPEG),
    (b"GIF87a", Sniffed.GIF),
    (b"GIF89a", Sniffed.GIF),
    (b"BM", Sniffed.BMP),
    (b"%PDF-", Sniffed.PDF),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", Sniffed.OLE),
    (b"PK\x03\x04", Sniffed.ZIP),
    (b"{\\rtf", Sniffed.RTF),
    (b"ID3", Sniffed.MP3),
    (b"OggS", Sniffed.OGG),
    (b"\x1a\x45\xdf\xa3", Sniffed.MATROSKA),
    (b"Rar!\x1a\x07", Sniffed.RAR),
    (b"7z\xbc\xaf\x27\x1c", Sniffed.SEVEN_ZIP),
    (b"\x1f\x8b", Sniffed.GZIP),
)
_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"})
_TAR_MAGIC_OFFSET = 257
_MP3_FRAME_SYNC = 0xFFE0
_UTF16_BOMS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


class FileTier(StrEnum):
    FREE = "free"
    SENSITIVE = "sensitive"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class Verdict:
    tier: FileTier
    reason: str = ""


def _riff(head: bytes) -> Sniffed | None:
    if head[:4] != b"RIFF":
        return None
    match head[8:12]:
        case b"WEBP":
            return Sniffed.WEBP
        case b"WAVE":
            return Sniffed.WAV
        case _:
            return None


def _iso_media(head: bytes) -> Sniffed | None:
    if head[4:8] != b"ftyp":
        return None
    brand = head[8:12]
    return Sniffed.HEIC if brand in _HEIC_BRANDS else Sniffed.ISO_MEDIA


def _text(head: bytes) -> Sniffed | None:
    if head.startswith(_UTF16_BOMS):
        return Sniffed.TEXT
    if b"\x00" in head:
        return None
    try:
        # Not final: a read that stops inside a multi-byte character is fine.
        decoded = codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
    except UnicodeDecodeError:
        return None
    return Sniffed.SVG if "<svg" in decoded.lower() else Sniffed.TEXT


def sniff(head: bytes) -> Sniffed | None:
    """What the leading bytes of a file say it is, or None."""
    for magic, kind in _PREFIX_MAGIC:
        if head.startswith(magic):
            return kind
    container = _riff(head) or _iso_media(head)
    if container is not None:
        return container
    if head[_TAR_MAGIC_OFFSET:_TAR_MAGIC_OFFSET + 5] == b"ustar":
        return Sniffed.TAR
    if len(head) >= 2 and int.from_bytes(head[:2], "big") & _MP3_FRAME_SYNC == _MP3_FRAME_SYNC:
        return Sniffed.MP3
    return _text(head)


@dataclass(frozen=True)
class Identity:
    """A file or folder as the file system knows it, whatever its spelling."""

    device: int
    inode: int

    @classmethod
    def of(cls, status: os.stat_result) -> Identity:
        return cls(status.st_dev, status.st_ino)


def _blocked_roots() -> tuple[Path, ...]:
    home = Path.home()
    homes = tuple((home / folder).resolve() for folder in _BLOCKED_HOME_DIRS)
    return (settings.data_dir.resolve(), *homes)


def _comparable(path: Path) -> str:
    # macOS volumes are case-insensitive by default: ~/.SSH is ~/.ssh there.
    text = str(path)
    return text.casefold() if sys.platform == "darwin" else text


def _identity(path: Path) -> Identity | None:
    try:
        status = os.stat(path)
    except OSError:
        return None  # a folder that does not exist holds nothing to protect
    return Identity.of(status)


def is_blocked(resolved: Path) -> bool:
    """True for a path (already symlink-resolved) inside a blocked folder.

    Compared by path (case-insensitively on macOS) and by the device and inode
    of every folder above the file, so another spelling of a blocked folder on
    a case-insensitive volume is still that folder.
    """
    candidate = _comparable(resolved)
    roots = _blocked_roots()
    for root in roots:
        blocked = _comparable(root)
        if candidate == blocked or candidate.startswith(blocked + os.sep):
            return True
    root_identities = frozenset(_identity(root) for root in roots) - {None}
    ancestors = (resolved, *resolved.parents)
    return any(_identity(folder) in root_identities for folder in ancestors)


def open_regular(path: Path) -> tuple[int, os.stat_result]:
    """Open a file for reading without following a symlink in its last part.

    Returns the descriptor and its `fstat`; the caller owns the descriptor.
    Raises OSError, or ValueError for something that is not a regular file.
    """
    descriptor = os.open(path, _OPEN_FLAGS)
    status = os.fstat(descriptor)
    if not stat.S_ISREG(status.st_mode):
        os.close(descriptor)
        raise ValueError("not a regular file")
    return descriptor, status


def _has_key_material(descriptor: int) -> bool:
    head = os.pread(descriptor, TEXT_SCAN_BYTES, 0)
    return any(marker in head for marker in _KEY_MARKERS)


def inspect(descriptor: int, path: Path) -> Verdict:
    """The tier of the open regular file `descriptor`, opened from `path`.

    Everything is read from the descriptor, the same one the upload reads, so
    what was judged is what is sent.
    """
    if is_blocked(path):
        return Verdict(FileTier.BLOCKED, "it is in a protected folder")
    name = path.name
    if name.startswith("."):
        return Verdict(FileTier.SENSITIVE, "it is a dotfile")
    if _SECRET_NAME.search(name):
        return Verdict(FileTier.SENSITIVE, "its name looks like a key, password or credentials")
    extension = path.suffix.lower().removeprefix(".")
    expected = _FREE_EXTENSIONS.get(extension)
    if expected is None:
        return Verdict(
            FileTier.SENSITIVE,
            "it is not an image, document, audio, video or archive",
        )
    head = os.pread(descriptor, SNIFF_BYTES, 0)
    kind = sniff(head)
    if kind not in expected:
        return Verdict(FileTier.SENSITIVE, f"its content does not match its .{extension} extension")
    if kind in _TEXT_KINDS and _has_key_material(descriptor):
        return Verdict(FileTier.SENSITIVE, "it contains what looks like a private key")
    return Verdict(FileTier.FREE)
