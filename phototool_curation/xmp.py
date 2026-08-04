from __future__ import annotations

import ctypes
import errno
import hashlib
import io
import os
import secrets
import stat
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from lxml import etree

from .domain import JPEG_EXTENSIONS, RAW_EXTENSIONS, EditorialState, Flag, PhotoFrame
from .library import LibraryBoundary, LibrarySecurityError, media_identity_version

XMP_META_NS = "adobe:ns:meta/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XMP_NS = "http://ns.adobe.com/xap/1.0/"
XMP_DM_NS = "http://ns.adobe.com/xmp/1.0/DynamicMedia/"

PICK = f"{{{XMP_DM_NS}}}pick"
GOOD = f"{{{XMP_DM_NS}}}good"
RATING = f"{{{XMP_NS}}}Rating"
LABEL = f"{{{XMP_NS}}}Label"
DESCRIPTION = f"{{{RDF_NS}}}Description"

RENAME_NOREPLACE = 1
RENAME_EXCHANGE = 2
RENAMEAT2_CAPABILITY_ERRORS = frozenset({errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP})


def _renameat2(directory_fd: int, source: str, target: str, flags: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is required for conflict-safe XMP writes")
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        directory_fd,
        os.fsencode(source),
        directory_fd,
        os.fsencode(target),
        flags,
    )
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


def _rename_noreplace(directory_fd: int, source: str, target: str) -> None:
    _renameat2(directory_fd, source, target, RENAME_NOREPLACE)


def _rename_exchange(directory_fd: int, source: str, target: str) -> None:
    _renameat2(directory_fd, source, target, RENAME_EXCHANGE)


def _renameat2_capability_error(error: OSError) -> bool:
    """Return whether renameat2 failed because the syscall/flag is unsupported."""

    return error.errno in RENAMEAT2_CAPABILITY_ERRORS


def _link_noreplace(directory_fd: int, source: str, target: str) -> None:
    """Add target as an atomic no-replace hard link to source."""

    os.link(
        source,
        target,
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
        follow_symlinks=False,
    )


BASE_XMP = f"""<x:xmpmeta xmlns:x=\"{XMP_META_NS}\">
 <rdf:RDF xmlns:rdf=\"{RDF_NS}\">
  <rdf:Description rdf:about=\"\" xmlns:xmp=\"{XMP_NS}\" xmlns:xmpDM=\"{XMP_DM_NS}\"/>
 </rdf:RDF>
</x:xmpmeta>""".encode()


class XMPError(RuntimeError):
    """Base error for an XMP sidecar that cannot be safely processed."""


class MalformedXMPError(XMPError):
    """The existing sidecar is not well-formed, bounded XML."""


class UnsupportedXMPError(XMPError):
    """The sidecar uses conflicting or unsupported managed values."""


class XMPConflictError(XMPError):
    """The sidecar changed outside this process while an update was prepared."""


@dataclass(slots=True)
class _PropertyReference:
    kind: str
    owner: etree._Element


class _XMPDocument:
    def __init__(self, data: bytes):
        if not data or b"\x00" in data:
            raise MalformedXMPError("XMP sidecar is empty or contains NUL bytes")
        if b"<!doctype" in data.lower():
            raise MalformedXMPError("DOCTYPE declarations are not accepted in XMP sidecars")
        parser = etree.XMLParser(
            resolve_entities=False,
            no_network=True,
            recover=False,
            remove_blank_text=False,
            strip_cdata=False,
            huge_tree=False,
        )
        try:
            self.tree = etree.parse(io.BytesIO(data), parser)
        except (etree.XMLSyntaxError, ValueError) as exc:
            raise MalformedXMPError("XMP sidecar is malformed") from exc
        if self.tree.docinfo.doctype:
            raise MalformedXMPError("DOCTYPE declarations are not accepted in XMP sidecars")
        self.original = data
        self.encoding = self.tree.docinfo.encoding or "UTF-8"
        stripped = data.lstrip(b"\xef\xbb\xbf\x00\t\r\n ")
        self.has_xml_declaration = stripped.startswith(b"<?xml")
        if not self._descriptions():
            raise UnsupportedXMPError("XMP sidecar has no rdf:Description")

    def _descriptions(self) -> list[etree._Element]:
        return list(self.tree.iter(DESCRIPTION))

    def _references(self, qname: str) -> list[_PropertyReference]:
        references: list[_PropertyReference] = []
        for description in self._descriptions():
            if qname in description.attrib:
                references.append(_PropertyReference("attribute", description))
            for child in description:
                if child.tag == qname:
                    references.append(_PropertyReference("element", child))
        return references

    def _values(self, qname: str) -> list[str]:
        values: list[str] = []
        for reference in self._references(qname):
            if reference.kind == "attribute":
                values.append(reference.owner.attrib[qname])
            else:
                values.append(reference.owner.text or "")
        return values

    def _single_value(self, qname: str, name: str) -> str | None:
        values = self._values(qname)
        unique = set(values)
        if len(unique) > 1:
            raise UnsupportedXMPError(f"Conflicting {name} values exist in the sidecar")
        return values[0] if values else None

    def state(self) -> EditorialState:
        pick = self._single_value(PICK, "xmpDM:pick")
        good = self._single_value(GOOD, "xmpDM:good")
        combinations = {
            (None, None): Flag.UNFLAGGED,
            ("0", None): Flag.UNFLAGGED,
            ("1", "True"): Flag.PICK,
            ("-1", "False"): Flag.REJECT,
        }
        try:
            flag = combinations[(pick, good)]
        except KeyError as exc:
            raise UnsupportedXMPError(
                "xmpDM:pick and xmpDM:good do not form a supported flag state"
            ) from exc

        rating_text = self._single_value(RATING, "xmp:Rating")
        try:
            rating = 0 if rating_text is None else int(rating_text)
        except ValueError as exc:
            raise UnsupportedXMPError("xmp:Rating must be an integer") from exc
        if rating not in range(6):
            raise UnsupportedXMPError("xmp:Rating must be between 0 and 5")

        label = self._single_value(LABEL, "xmp:Label")
        if label not in {None, "Red", "Yellow", "Green"}:
            raise UnsupportedXMPError("xmp:Label is outside the supported color set")
        return EditorialState(
            flag=flag,
            rating=rating,
            label=label,
            version=hashlib.sha256(self.original).hexdigest()[:16],
        )

    def has_property(self, qname: str) -> bool:
        return bool(self._references(qname))

    def _ensure_namespace(self, prefix: str, namespace: str) -> etree._Element:
        description = self._descriptions()[0]
        if namespace in description.nsmap.values():
            return description
        if prefix in description.nsmap and description.nsmap[prefix] != namespace:
            raise UnsupportedXMPError(f"Namespace prefix {prefix} is already bound differently")
        parent = description.getparent()
        if parent is None:
            raise UnsupportedXMPError("rdf:Description has no parent")
        namespace_map = dict(description.nsmap)
        namespace_map[prefix] = namespace
        replacement = etree.Element(description.tag, nsmap=namespace_map)
        replacement.attrib.update(description.attrib)
        replacement.text = description.text
        replacement.tail = description.tail
        for child in list(description):
            replacement.append(child)
        parent.replace(description, replacement)
        return replacement

    def set_property(self, qname: str, value: str | None, prefix: str, namespace: str) -> bool:
        references = self._references(qname)
        if value is None:
            if not references:
                return False
            for reference in references:
                if reference.kind == "attribute":
                    del reference.owner.attrib[qname]
                else:
                    parent = reference.owner.getparent()
                    if parent is not None:
                        parent.remove(reference.owner)
            return True

        if references:
            changed = False
            for reference in references:
                if reference.kind == "attribute":
                    if reference.owner.attrib[qname] != value:
                        reference.owner.attrib[qname] = value
                        changed = True
                elif (reference.owner.text or "") != value:
                    reference.owner.text = value
                    changed = True
            return changed

        description = self._ensure_namespace(prefix, namespace)
        description.attrib[qname] = value
        return True

    def serialize(self) -> bytes:
        try:
            return etree.tostring(
                self.tree,
                encoding=self.encoding,
                xml_declaration=self.has_xml_declaration,
                pretty_print=False,
            )
        except (LookupError, ValueError) as exc:
            raise UnsupportedXMPError(
                "Could not serialize the XMP with its original encoding"
            ) from exc


class XMPStore:
    def __init__(self, boundary: LibraryBoundary, max_sidecar_bytes: int = 16 * 1024 * 1024):
        self.boundary = boundary
        self.max_sidecar_bytes = max_sidecar_bytes
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, relative: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(relative, threading.Lock())

    def _validate_frame(self, frame: PhotoFrame) -> None:
        source = frame.raw_rel or frame.jpeg_rel
        if source is None:
            raise LibrarySecurityError("Frame has no authoritative media source")
        expected = str(PurePosixPath(source).with_suffix(".xmp"))
        if expected.casefold() != frame.authority_rel.casefold():
            raise LibrarySecurityError("Frame sidecar does not follow the media basename")

    @staticmethod
    def _validate_pinned_media(frame: PhotoFrame, directory_fd: int) -> None:
        source = PurePosixPath(frame.raw_rel or frame.jpeg_rel or "")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            descriptor = os.open(source.name, flags, dir_fd=directory_fd)
        except OSError as exc:
            raise LibrarySecurityError("Authoritative media is missing or unsafe") from exc
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or (metadata.st_dev, metadata.st_ino) != (frame.source_device, frame.source_inode)
                or media_identity_version(metadata) != frame.source_version
            ):
                raise LibrarySecurityError("Authoritative media changed after indexing")
        finally:
            os.close(descriptor)

    @staticmethod
    def _validate_topology(frame: PhotoFrame, directory_fd: int, sidecar_filename: str) -> None:
        source = PurePosixPath(frame.raw_rel or frame.jpeg_rel or "")
        entries = os.listdir(directory_fd)
        stem = source.stem.casefold()
        raws = sorted(
            name
            for name in entries
            if Path(name).suffix.casefold() in RAW_EXTENSIONS and Path(name).stem.casefold() == stem
        )
        jpegs = sorted(
            name
            for name in entries
            if Path(name).suffix.casefold() in JPEG_EXTENSIONS
            and Path(name).stem.casefold() == stem
        )
        if frame.raw_rel is not None:
            if raws != [source.name]:
                raise LibrarySecurityError("Exact-stem RAW topology changed after indexing")
            expected_jpegs = [PurePosixPath(frame.jpeg_rel).name] if frame.jpeg_rel else []
            if jpegs != expected_jpegs:
                raise LibrarySecurityError("Exact-stem JPEG topology changed after indexing")
        elif raws or jpegs != [source.name]:
            raise LibrarySecurityError("Standalone JPEG topology changed after indexing")

        canonical: list[str] = []
        legacy: list[str] = []
        media_extensions = RAW_EXTENSIONS | JPEG_EXTENSIONS
        for name in entries:
            path = Path(name)
            if path.suffix.casefold() != ".xmp":
                continue
            inner = Path(path.stem)
            if inner.suffix.casefold() in media_extensions and inner.stem.casefold() == stem:
                legacy.append(name)
            elif path.stem.casefold() == stem:
                canonical.append(name)
        recovery_prefixes = (
            f".{sidecar_filename}.previous.".casefold(),
            f".{sidecar_filename}.conflict.".casefold(),
        )
        recovery_artifacts = sorted(
            name
            for name in entries
            if name.casefold().endswith(".xmp") and name.casefold().startswith(recovery_prefixes)
        )
        if not canonical and recovery_artifacts:
            raise XMPConflictError(
                "Canonical XMP is absent while recovery artifacts exist; manual review is required"
            )
        if legacy or len(canonical) > 1:
            raise LibrarySecurityError("Sidecar authority became ambiguous after indexing")
        if canonical and canonical[0] != sidecar_filename:
            raise LibrarySecurityError("Canonical sidecar name changed after indexing")

    def _read_current(self, directory_fd: int, filename: str) -> tuple[bytes | None, int | None]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(filename, flags, dir_fd=directory_fd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise LibrarySecurityError("XMP sidecar is a symlink or unsafe path") from exc
            raise
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise LibrarySecurityError("XMP sidecar is not a regular file")
            if metadata.st_size > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            chunks: list[bytes] = []
            remaining = self.max_sidecar_bytes + 1
            while remaining:
                chunk = os.read(descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            return data, stat.S_IMODE(metadata.st_mode)
        finally:
            os.close(descriptor)

    @staticmethod
    def _apply(document: _XMPDocument, field: str, value: object) -> bool:
        if field == "flag":
            flag = Flag(value)
            if flag is Flag.PICK:
                pick, good = "1", "True"
            elif flag is Flag.REJECT:
                pick, good = "-1", "False"
            else:
                pick, good = "0", None
            changed = document.set_property(PICK, pick, "xmpDM", XMP_DM_NS)
            return document.set_property(GOOD, good, "xmpDM", XMP_DM_NS) or changed
        if field == "rating":
            rating = int(value)
            if rating not in range(6):
                raise ValueError("Rating must be between 0 and 5")
            if rating == 0 and not document.has_property(RATING):
                return False
            return document.set_property(RATING, str(rating), "xmp", XMP_NS)
        if field == "label":
            label = None if value in {None, "none", ""} else str(value)
            if label not in {None, "Red", "Yellow", "Green"}:
                raise ValueError("Unsupported color label")
            return document.set_property(LABEL, label, "xmp", XMP_NS)
        raise ValueError("Unsupported editorial field")

    def read(self, frame: PhotoFrame) -> EditorialState:
        self._validate_frame(frame)
        with self.boundary.open_sidecar_parent(frame.authority_rel) as (directory_fd, filename):
            self._validate_pinned_media(frame, directory_fd)
            # The committed snapshot already records the discovered topology. A read opens only
            # that canonical authority; enumerating its whole directory for every gallery card
            # turns the first request into repeated library scans. Mutations still revalidate the
            # complete current topology immediately before publishing any XMP bytes.
            data, _ = self._read_current(directory_fd, filename)
        if data is None:
            return EditorialState()
        return _XMPDocument(data).state()

    def mutate(self, frame: PhotoFrame, field: str, value: object) -> EditorialState:
        if not frame.writable:
            raise LibrarySecurityError(frame.issue or "Ambiguous frame may not be mutated")
        with self._lock_for(frame.authority_rel):
            self._validate_frame(frame)
            return self._mutate_locked(frame, field, value)

    def _mutate_locked(self, frame: PhotoFrame, field: str, value: object) -> EditorialState:
        with self.boundary.open_sidecar_parent(frame.authority_rel) as (directory_fd, filename):
            self._validate_pinned_media(frame, directory_fd)
            self._validate_topology(frame, directory_fd, filename)
            original, original_mode = self._read_current(directory_fd, filename)
            document = _XMPDocument(original if original is not None else BASE_XMP)
            state_before = document.state()
            changed = self._apply(document, field, value)
            if not changed:
                return state_before if original is not None else EditorialState()
            updated = document.serialize()
            if len(updated) > self.max_sidecar_bytes:
                raise MalformedXMPError("XMP sidecar exceeds the safety size limit")
            _XMPDocument(updated).state()
            self._atomic_replace(
                directory_fd,
                filename,
                updated,
                expected=original,
                existing_mode=original_mode,
            )
            installed, _ = self._read_current(directory_fd, filename)
            if installed is None:
                raise XMPConflictError("Installed XMP disappeared before readback")
            return _XMPDocument(installed).state()

    @staticmethod
    def _fsync_named_regular(directory_fd: int, filename: str) -> None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        descriptor = os.open(filename, flags, dir_fd=directory_fd)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise LibrarySecurityError("Preserved XMP is not a regular file")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    @staticmethod
    def _install_noreplace(directory_fd: int, source: str, target: str) -> None:
        """Install source without replacing target, with a capability-only fallback."""

        try:
            _rename_noreplace(directory_fd, source, target)
            return
        except OSError as exc:
            if not _renameat2_capability_error(exc):
                raise

        # link(2) provides the same no-replace decision atomically. The prepared
        # inode is already fsynced. Sync the published name before removing the
        # source name, then sync the final one-name directory state.
        _link_noreplace(directory_fd, source, target)
        os.fsync(directory_fd)
        os.unlink(source, dir_fd=directory_fd)
        os.fsync(directory_fd)

    @staticmethod
    def _reserve_previous_name(directory_fd: int, filename: str) -> str:
        previous = f".{filename}.previous.{secrets.token_hex(16)}.xmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        descriptor = os.open(previous, flags, 0o600, dir_fd=directory_fd)
        os.close(descriptor)
        return previous

    @staticmethod
    def _restore_preserved_alias(
        directory_fd: int, preserved: str, filename: str, error: BaseException
    ) -> None:
        """Restore a no-replace alias when fallback installation did not finish."""

        try:
            _link_noreplace(directory_fd, preserved, filename)
        except FileExistsError:
            # A concurrent writer owns the canonical name; both versions remain.
            return
        except OSError as restore_error:
            error.add_note(
                f"Canonical XMP could not be restored safely; bytes remain as {preserved}: "
                f"{restore_error}"
            )

    def _replace_without_exchange(
        self,
        directory_fd: int,
        filename: str,
        temporary: str,
        expected: bytes,
        expected_mode: int,
    ) -> str:
        """Safely replace an existing sidecar when RENAME_EXCHANGE is unavailable.

        There is a short interval in which the canonical name is absent. Moving
        the old inode to a durable unique name first is deliberately preferred to
        os.replace(temporary, filename): the latter could silently unlink a file
        that a concurrent writer installed after our final comparison.
        """

        current, current_mode = self._read_current(directory_fd, filename)
        if current != expected or current_mode != expected_mode:
            raise XMPConflictError("XMP changed before fallback replacement")

        previous = self._reserve_previous_name(directory_fd, filename)
        preserved = previous
        try:
            # The random destination is internal and unique. A plain rename is
            # the only supported fuseblk primitive that atomically moves whatever
            # currently owns filename without discarding its inode.
            os.replace(
                filename,
                previous,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
            )
        except BaseException as exc:
            try:
                os.unlink(previous, dir_fd=directory_fd)
            except OSError as cleanup_error:
                exc.add_note(f"Could not remove reserved XMP artifact {previous}: {cleanup_error}")
            if isinstance(exc, FileNotFoundError):
                raise XMPConflictError("XMP disappeared before fallback replacement") from exc
            raise

        try:
            self._fsync_named_regular(directory_fd, previous)
            os.fsync(directory_fd)
            displaced, displaced_mode = self._read_current(directory_fd, previous)
            if displaced != expected or displaced_mode != expected_mode:
                conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                self._install_noreplace(directory_fd, previous, conflict)
                preserved = conflict
                os.fsync(directory_fd)
                raise XMPConflictError(
                    "XMP changed during fallback replacement; "
                    f"concurrent bytes preserved as {conflict}"
                )

            try:
                self._install_noreplace(directory_fd, temporary, filename)
            except FileExistsError as exc:
                raise XMPConflictError(
                    f"XMP appeared during fallback replacement; prior bytes preserved as {previous}"
                ) from exc
            os.fsync(directory_fd)
            return previous
        except BaseException as exc:
            self._restore_preserved_alias(directory_fd, preserved, filename, exc)
            try:
                os.fsync(directory_fd)
            except OSError as sync_error:
                exc.add_note(f"Could not fsync XMP recovery directory: {sync_error}")
            raise

    def _atomic_replace(
        self,
        directory_fd: int,
        filename: str,
        data: bytes,
        expected: bytes | None,
        existing_mode: int | None,
    ) -> None:
        temporary = f".{filename}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(6)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temporary, flags, 0o666, dir_fd=directory_fd)
        try:
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written == 0:
                    raise OSError("Short write while preparing XMP sidecar")
                view = view[written:]
            if existing_mode is not None:
                os.fchmod(descriptor, existing_mode)
            os.fsync(descriptor)
        except BaseException:
            os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except OSError:
                pass
            raise
        else:
            os.close(descriptor)

        temporary_exists = True
        exchanged = False
        try:
            current, current_mode = self._read_current(directory_fd, filename)
            if current != expected or current_mode != existing_mode:
                raise XMPConflictError("XMP changed while the update was being prepared")
            if expected is None:
                try:
                    self._install_noreplace(directory_fd, temporary, filename)
                except FileExistsError as exc:
                    raise XMPConflictError(
                        "XMP appeared while the update was being prepared"
                    ) from exc
                temporary_exists = False
            else:
                try:
                    _rename_exchange(directory_fd, temporary, filename)
                except OSError as exc:
                    if not _renameat2_capability_error(exc):
                        raise
                    self._replace_without_exchange(
                        directory_fd,
                        filename,
                        temporary,
                        expected,
                        existing_mode,
                    )
                    temporary_exists = False
                else:
                    exchanged = True
                    displaced, displaced_mode = self._read_current(directory_fd, temporary)
                    if displaced != expected or displaced_mode != existing_mode:
                        conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                        self._install_noreplace(directory_fd, temporary, conflict)
                        temporary_exists = False
                        exchanged = False
                        os.fsync(directory_fd)
                        raise XMPConflictError(
                            "XMP changed during replacement; "
                            f"displaced bytes preserved as {conflict}"
                        )
                    os.fsync(directory_fd)
                    previous = f".{filename}.previous.{secrets.token_hex(16)}.xmp"
                    self._install_noreplace(directory_fd, temporary, previous)
                    temporary_exists = False
                    exchanged = False
            os.fsync(directory_fd)
        except BaseException:
            if exchanged:
                conflict = f".{filename}.conflict.{secrets.token_hex(16)}.xmp"
                self._install_noreplace(directory_fd, temporary, conflict)
                temporary_exists = False
                exchanged = False
                os.fsync(directory_fd)
            if temporary_exists:
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except OSError:
                    pass
            raise
