"""Explicitly approved scratch Writer documents, without a desktop automation route."""

from __future__ import annotations

import io
import os
import re
import stat
import threading
import uuid
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from xml.etree import ElementTree as ET

_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_MANIFEST = "{urn:oasis:names:tc:opendocument:xmlns:manifest:1.0}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_MIME = "application/vnd.oasis.opendocument.text"
_LIMIT = 4 * 1024 * 1024


class DestinationRequired(ValueError):
    """The caller must clarify the exact scratch filename."""


class StaleRevision(RuntimeError):
    """An old revision or consumed approval can no longer dispatch."""


class SaveInDoubt(RuntimeError):
    """A published effect needs review before another save is allowed."""


@dataclass(frozen=True)
class DocumentContext:
    document_id: str
    revision: int
    title: str
    text: str
    in_doubt: bool = False


@dataclass(frozen=True)
class SaveProposal:
    token: str
    document: DocumentContext
    filename: str


@dataclass(frozen=True)
class SavedDocument:
    path: Path
    document: DocumentContext


def _validate_text(title: str, text: str) -> None:
    if not title.strip() or "\n" in title or len(title) > 256 or len(text) > 100_000:
        raise ValueError("Use a single-line title and at most 100,000 body characters")
    if any(c < " " and c not in "\n\t" for c in title + text):
        raise ValueError("Unsupported control character in document")
    if any(0xD800 <= ord(c) <= 0xDFFF or c in "\ufffe\uffff" for c in title + text):
        raise ValueError("Unsupported XML character in document")


def _filename(destination: str | tuple[str, ...] | None) -> str:
    if not isinstance(destination, str) or not destination.strip():
        raise DestinationRequired("Specify one .odt filename in the approved scratch directory")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,119}\.odt", destination):
        raise ValueError("Use a single .odt filename in the approved scratch directory")
    return destination


def _paragraph(parent: ET.Element, tag: str, value: str) -> ET.Element:
    paragraph = ET.SubElement(parent, _TEXT + tag)
    last = None
    for part in re.split(r"( +|\t)", value):
        if not part:
            continue
        if part == "\t":
            last = ET.SubElement(paragraph, _TEXT + "tab")
        elif part.startswith(" "):
            last = ET.SubElement(paragraph, _TEXT + "s", {_TEXT + "c": str(len(part))})
        elif last is None:
            paragraph.text = part
        else:
            last.tail = part
    return paragraph


def _odt(document: DocumentContext) -> bytes:
    content = ET.Element(_OFFICE + "document-content", {_OFFICE + "version": "1.3"})
    body = ET.SubElement(ET.SubElement(content, _OFFICE + "body"), _OFFICE + "text")
    _paragraph(body, "h", document.title).set(_TEXT + "outline-level", "1")
    for line in document.text.split("\n"):
        _paragraph(body, "p", line)
    meta = ET.Element(_OFFICE + "document-meta", {_OFFICE + "version": "1.3"})
    ET.SubElement(ET.SubElement(meta, _OFFICE + "meta"), _DC + "title").text = document.title
    manifest = ET.Element(_MANIFEST + "manifest", {_MANIFEST + "version": "1.3"})
    for name, media in (("/", _MIME), ("content.xml", "text/xml"), ("meta.xml", "text/xml")):
        ET.SubElement(
            manifest,
            _MANIFEST + "file-entry",
            {_MANIFEST + "full-path": name, _MANIFEST + "media-type": media},
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", _MIME, compress_type=zipfile.ZIP_STORED)
        for name, element in (
            ("content.xml", content),
            ("meta.xml", meta),
            ("META-INF/manifest.xml", manifest),
        ):
            archive.writestr(name, ET.tostring(element, encoding="utf-8", xml_declaration=True))
    return buffer.getvalue()


def _read_paragraph(element: ET.Element) -> str:
    parts = [element.text or ""]
    length = len(parts[0])
    for child in element:
        if len(child) or child.text:
            raise ValueError("Unexpected ODT inline content")
        if child.tag == _TEXT + "s":
            count = int(child.get(_TEXT + "c", "1"))
            if not 1 <= count <= 100_000 - length:
                raise ValueError("Invalid ODT space count")
            parts.append(" " * count)
        elif child.tag == _TEXT + "tab":
            parts.append("\t")
        else:
            raise ValueError("Unexpected ODT inline element")
        parts.append(child.tail or "")
        length += len(parts[-2]) + len(parts[-1])
        if length > 100_000:
            raise ValueError("ODT paragraph exceeds verification limit")
    return "".join(parts)


class ScratchWriter:
    """One active draft. Only an explicit confirmation may publish a new scratch ODT."""

    def __init__(self, approved_directory: Path, title: str, text: str = "") -> None:
        _validate_text(title, text)
        self._directory = approved_directory.absolute()
        if self._directory.resolve(strict=True) != self._directory:
            raise ValueError("Scratch directory must not contain symlinks or traversal")
        self._identity: tuple[int, int] | None = None
        with self._open_directory() as fd:
            info = os.fstat(fd)
            self._identity = (info.st_dev, info.st_ino)
        self._lock = threading.Lock()
        self._document = DocumentContext(uuid.uuid4().hex, 1, title, text)
        self._pending: SaveProposal | None = None
        self._saving = False
        self._published = False

    @contextmanager
    def _open_directory(self) -> Iterator[int]:
        fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Approved scratch directory must be private and owned by the user")
            if self._identity is not None and self._identity != (info.st_dev, info.st_ino):
                raise ValueError("Approved scratch directory changed")
            yield fd
        finally:
            os.close(fd)

    @property
    def context(self) -> DocumentContext:
        with self._lock:
            return self._document

    def _require_revision(self, revision: int) -> None:
        if self._document.revision != revision:
            raise StaleRevision("Document revision changed; review the current draft")
        if self._document.in_doubt:
            raise SaveInDoubt("Review the uncertain saved file before further edits or saves")

    def revise(
        self, revision: int, *, title: str | None = None, text: str | None = None
    ) -> DocumentContext:
        with self._lock:
            self._require_revision(revision)
            updated = replace(
                self._document,
                revision=revision + 1,
                title=self._document.title if title is None else title,
                text=self._document.text if text is None else text,
                in_doubt=self._published,
            )
            _validate_text(updated.title, updated.text)
            self._pending = None
            self._document = updated
            return updated

    def prepare_save(
        self, revision: int, destination: str | tuple[str, ...] | None
    ) -> SaveProposal:
        name = _filename(destination)
        with self._lock:
            self._require_revision(revision)
            if self._saving:
                raise RuntimeError("Previous save is still finishing")
            self._pending = SaveProposal(uuid.uuid4().hex, self._document, name)
            return self._pending

    def confirm_save(self, proposal: SaveProposal) -> SavedDocument:
        """Trusted caller invokes this only after explicit confirmation of the proposal."""
        with self._lock:
            self._require_revision(proposal.document.revision)
            if proposal != self._pending or self._saving:
                raise StaleRevision("Save confirmation expired or was already used")
            self._pending = None
            self._saving = True
        try:
            data = _odt(proposal.document)
            with self._lock, self._open_directory() as directory:
                self._require_revision(proposal.document.revision)
                temporary = f".{proposal.token}.tmp"
                fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
                try:
                    with os.fdopen(fd, "wb") as file:
                        file.write(data)
                        file.flush()
                        os.fsync(file.fileno())
                    # Publish without overwriting, while the revision fence is held.
                    self._published = True
                    try:
                        os.link(
                            temporary,
                            proposal.filename,
                            src_dir_fd=directory,
                            dst_dir_fd=directory,
                            follow_symlinks=False,
                        )
                    except OSError:
                        self._published = False
                        raise
                    os.fsync(directory)
                finally:
                    os.unlink(temporary, dir_fd=directory)
            self.verify_saved(proposal)
            with self._lock:
                if self._document.revision != proposal.document.revision:
                    raise SaveInDoubt("Correction raced the save; review the saved file")
                self._published = False
                return SavedDocument(self._directory / proposal.filename, proposal.document)
        except BaseException as exc:
            with self._lock:
                if self._published:
                    self._document = replace(self._document, in_doubt=True)
                    if isinstance(exc, Exception):
                        raise SaveInDoubt(
                            "Save may have taken effect; review the saved file"
                        ) from exc
            raise
        finally:
            with self._lock:
                self._saving = self._published = False

    def verify_saved(self, proposal: SaveProposal) -> None:
        """Read the actual destination independently of the serialized draft."""
        name = _filename(proposal.filename)
        with self._open_directory() as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > _LIMIT:
                    raise ValueError("Saved path is not a bounded regular file")
                with zipfile.ZipFile(file) as archive:
                    entries = archive.infolist()
                    if sum(entry.file_size for entry in entries) > _LIMIT:
                        raise ValueError("ODT exceeds verification limit")
                    if (
                        not entries
                        or entries[0].filename != "mimetype"
                        or entries[0].compress_type != zipfile.ZIP_STORED
                        or archive.read("mimetype") != _MIME.encode()
                    ):
                        raise ValueError("Saved file is not a Writer document")
                    content = ET.fromstring(archive.read("content.xml"))
                    meta = ET.fromstring(archive.read("meta.xml"))
                    manifest = ET.fromstring(archive.read("META-INF/manifest.xml"))
                    if not any(
                        entry.get(_MANIFEST + "full-path") == "/"
                        and entry.get(_MANIFEST + "media-type") == _MIME
                        for entry in manifest
                    ):
                        raise ValueError("Saved document manifest is invalid")
                    body = content.find(f"{_OFFICE}body/{_OFFICE}text")
                    if (
                        body is None
                        or not len(body)
                        or body[0].tag != _TEXT + "h"
                        or any(p.tag != _TEXT + "p" for p in body[1:])
                    ):
                        raise ValueError("Unexpected document structure")
                    lines = proposal.document.text.split("\n")
                    if (
                        _read_paragraph(body[0]) != proposal.document.title
                        or len(body) - 1 != len(lines)
                        or any(
                            _read_paragraph(p) != line
                            for p, line in zip(body[1:], lines, strict=True)
                        )
                        or meta.findtext(f"{_OFFICE}meta/{_DC}title") != proposal.document.title
                    ):
                        raise ValueError("Saved title or body differs from the approved draft")
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                ):
                    raise ValueError("Saved file changed during verification")
        with self._open_directory():
            pass
