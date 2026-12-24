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
        for i, (name, data) in enumerate(_outlook(f), 1):  # names in a damaged file may be anything
            yield "".join(c for c in name if c.isprintable()).strip() or f"attachment {i}", data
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
        yield from _message(o, [])


def _message(o, inside: list[str]) -> Iterator[tuple[str, bytes]]:
    deep = len(inside)
    at = lambda *tag: o.openstream([*inside, *tag]).read() if o.exists("/".join([*inside, *tag])) else None
    page = at("__substg1.0_10130102") or (at("__substg1.0_1013001F") or b"").decode("utf-16-le", "replace").encode()
    if b"<table" in page.lower():
        yield "message.html", page
    here = {d[deep] for d in o.listdir() if d[:deep] == inside and len(d) > deep}
    for folder in sorted(n for n in here if n.startswith("__attach_version1.0_")):
        read = lambda tag, folder=folder: at(folder, tag)
        data = read("__substg1.0_37010102")
        if data is None:  # a message attached to this one
            if deep < 10:
                for name, data in _message(o, [*inside, folder, "__substg1.0_3701000D"]):
                    yield f"message in it {folder[-1]}_{name}", data
            continue
        for tag, enc in (("3707001F", "utf-16-le"), ("3704001F", "utf-16-le"), ("3707001E", "cp1252")):
            if raw := read(f"__substg1.0_{tag}"):
                name = raw.decode(enc, "replace").strip("\0")
                break
        else:
            name = folder.rsplit("#", 1)[-1]
        yield name.replace("/", "_"), data
