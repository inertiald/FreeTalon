"""Notes store — see CONTRACT.md (freetalon/notes/CONTRACT.md)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

_MAX_TITLE = 200
_MAX_BODY = 10000
_MAX_TAGS = 10
_MAX_BULK_ITEMS = 50
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class NoteError(Exception):
    """Base for all notes errors."""


class InvalidNote(NoteError, ValueError):
    """Input failed validation."""


class NoteNotFound(NoteError):
    """No note with that id."""


class StoreCorruptError(NoteError):
    """The store file exists but cannot be parsed."""


def _clean_title(value) -> str:
    if not isinstance(value, str):
        raise InvalidNote("title must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise InvalidNote("title must be non-empty")
    if len(cleaned) > _MAX_TITLE:
        raise InvalidNote("title is too long")
    return cleaned


def _clean_body(value) -> str:
    if not isinstance(value, str):
        raise InvalidNote("body must be a string")
    cleaned = value.strip()
    if len(cleaned) > _MAX_BODY:
        raise InvalidNote("body is too long")
    return cleaned


def _clean_tags(value) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise InvalidNote("tags must be a list")
    seen = set()
    result = []
    for tag in value:
        if not isinstance(tag, str):
            raise InvalidNote("tags must contain strings")
        normalized = tag.strip().lower()
        if not _TAG_RE.match(normalized):
            raise InvalidNote(f"invalid tag: {tag!r}")
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    if len(result) > _MAX_TAGS:
        raise InvalidNote("too many tags")
    return result


class NoteStore:
    def __init__(self, path, now_fn=time.time):
        self._path = Path(path)
        self._now = now_fn
        self._lock = threading.Lock()
        self._next_id = 1
        self._notes: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            self._next_id = int(data["next_id"])
            self._notes = dict(data["notes"])
            for note in self._notes.values():
                if "tags" not in note:
                    note["tags"] = []
        except Exception as exc:  # noqa: BLE001
            raise StoreCorruptError(f"corrupt store file: {self._path}") from exc

    def _save(self) -> None:
        data = {"version": 1, "next_id": self._next_id, "notes": self._notes}
        text = json.dumps(data, sort_keys=True)
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".nt-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    @staticmethod
    def _view(note: dict) -> dict:
        return dict(note)

    def _get_locked(self, note_id) -> dict:
        note = self._notes.get(note_id)
        if note is None:
            raise NoteNotFound(f"no such note: {note_id}")
        return note

    def create(self, title, body="", tags=None):
        title = _clean_title(title)
        body = _clean_body(body)
        tags = _clean_tags(tags)
        with self._lock:
            now = self._now()
            note_id = f"note-{self._next_id:06d}"
            self._next_id += 1
            note = {
                "id": note_id,
                "title": title,
                "body": body,
                "tags": tags,
                "created_at": now,
                "updated_at": now,
            }
            self._notes[note_id] = note
            self._save()
            return self._view(note)

    def get(self, note_id):
        with self._lock:
            return self._view(self._get_locked(note_id))

    def list_notes(self, tag=None):
        if tag is not None:
            tag = _clean_tags([tag])[0]
        with self._lock:
            notes = sorted(self._notes.values(), key=lambda n: n["id"])
            if tag is not None:
                notes = [n for n in notes if tag in n.get("tags", [])]
            return [self._view(n) for n in notes]

    def update(self, note_id, title=None, body=None, tags=None):
        if title is not None:
            title = _clean_title(title)
        if body is not None:
            body = _clean_body(body)
        if tags is not None:
            tags = _clean_tags(tags)
        with self._lock:
            note = self._get_locked(note_id)
            if title is not None:
                note["title"] = title
            if body is not None:
                note["body"] = body
            if tags is not None:
                note["tags"] = tags
            note["updated_at"] = self._now()
            self._save()
            return self._view(note)

    def delete(self, note_id):
        with self._lock:
            self._get_locked(note_id)
            del self._notes[note_id]
            self._save()

    def create_many(self, items):
        if not isinstance(items, list):
            raise InvalidNote("items must be a list")
        if not items:
            raise InvalidNote("items must not be empty")
        if len(items) > _MAX_BULK_ITEMS:
            raise InvalidNote("too many items")
        validated = []
        for item in items:
            if not isinstance(item, dict):
                raise InvalidNote("each item must be a dict")
            title = _clean_title(item.get("title"))
            body = _clean_body(item.get("body", ""))
            tags = _clean_tags(item.get("tags"))
            validated.append((title, body, tags))
        with self._lock:
            now = self._now()
            results = []
            for title, body, tags in validated:
                note_id = f"note-{self._next_id:06d}"
                self._next_id += 1
                note = {
                    "id": note_id,
                    "title": title,
                    "body": body,
                    "tags": tags,
                    "created_at": now,
                    "updated_at": now,
                }
                self._notes[note_id] = note
                results.append(self._view(note))
            self._save()
            return results
