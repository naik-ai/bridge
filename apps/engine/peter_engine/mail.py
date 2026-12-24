"""What a saved mail message carries: its attachments, and its text when that is HTML."""

from __future__ import annotations

import email
import email.policy
import mailbox
from collections.abc import Iterator
from email.message import EmailMessage, Message
from pathlib import Path


def parts(f: Path, ext: str) -> Iterator[tuple[str, bytes]]:
    if ext == "msg":
        yield from _outlook(f)
    elif ext == "mbox":
        box = mailbox.mbox(f, create=False)
        try:
            for i, m in enumerate(box, 1):
                for name, data in _parts(email.message_from_bytes(m.as_bytes(), policy=email.policy.default)):
                    yield f"message {i}/{name}", data
        finally:
            box.close()
    else:
        with f.open("rb") as src:
            yield from _parts(email.message_from_binary_file(src, policy=email.policy.default))


def _parts(m: Message | EmailMessage) -> Iterator[tuple[str, bytes]]:
    for p in m.walk():
        if p.is_multipart():
            continue
        name = (p.get_filename() or "").replace("/", "_").replace("\\", "_")
        data = p.get_payload(decode=True) or b""
        if name:
            yield name, data
        elif p.get_content_type() == "text/html" and b"<table" in data.lower():
            charset = p.get_content_charset() or "utf-8"
            try:
                yield "message.html", data.decode(charset, "replace").encode()
            except LookupError:
                yield "message.html", data


def _outlook(f: Path) -> Iterator[tuple[str, bytes]]:
    """Outlook's own format: attachments sit in numbered folders, named by property number."""
    import olefile

    with olefile.OleFileIO(f) as o:
        for folder in sorted({d[0] for d in o.listdir() if d[0].startswith("__attach_version1.0_")}):
            read = lambda tag, folder=folder: (
                o.openstream([folder, tag]).read() if o.exists(f"{folder}/{tag}") else None
            )
            data = read("__substg1.0_37010102")
            if data is None:
                continue
            for tag, enc in (("3707001F", "utf-16-le"), ("3704001F", "utf-16-le"), ("3707001E", "cp1252")):
                if raw := read(f"__substg1.0_{tag}"):
                    name = raw.decode(enc, "replace").strip("\0")
                    break
            else:
                name = folder.rsplit("#", 1)[-1]
            yield name.replace("/", "_"), data
