"""The size limit is enforced while the body is read, not after.

Starlette's own parser bounds the FIELDS only (`max_part_size` is checked while
`file is None`); a file part goes to its spool with no cap, so an upload reached
the disk whole and the 413 came after every byte of it. The guard counts the
file parts as they arrive and raises at the limit — the request stream is left
unread past that point, and the stream is what fills the disk.

The body is built by hand because the point is a request with no
`Content-Length`: the boundary has to be known to send the same bytes without
one.
"""

from __future__ import annotations

import pytest
from starlette.datastructures import Headers

from letapis_extract.api.tasks import (
    FileBoundedMultipartParser,
    TooBigPart,
)

BOUNDARY = "letapis-test-boundary-9f3a"

FIELDS = {
    "schema": "1",
    "source_ref": "docs/t.xlsx",
    "ext": ".xlsx",
    "size_bytes": "5000",
    "sha256": "0" * 64,
    "reader": "auto",
    "target_path": "docs/.letapis/t.xlsx",
}


def multipart_body(fields: dict[str, str], filename: str, payload: bytes) -> bytes:
    out = bytearray()
    for name, value in fields.items():
        out += f"--{BOUNDARY}\r\n".encode()
        out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += f"{value}\r\n".encode()
    out += f"--{BOUNDARY}\r\n".encode()
    out += (
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    out += payload
    out += f"\r\n--{BOUNDARY}--\r\n".encode()
    return bytes(out)


def multipart_headers() -> Headers:
    return Headers({"content-type": f"multipart/form-data; boundary={BOUNDARY}"})


async def test_the_guard_stops_the_stream_at_the_limit() -> None:
    """The file part is five times the limit; the stream must not be drained."""
    body = multipart_body(FIELDS, "t.xlsx", b"x" * 5000)
    chunks = [body[i : i + 256] for i in range(0, len(body), 256)]
    pulled = 0

    async def stream():
        nonlocal pulled
        for chunk in chunks:
            pulled += len(chunk)
            yield chunk

    source = stream()
    parser = FileBoundedMultipartParser(multipart_headers(), source, max_file_bytes=1000)
    with pytest.raises(TooBigPart):
        await parser.parse()
    await source.aclose()

    assert pulled < len(body), (
        "the guard let the whole body through and the disk took all of it: "
        f"{pulled} of {len(body)} bytes were read"
    )


async def test_a_file_within_the_limit_is_taken_whole() -> None:
    """The pair: the same body under a limit the file fits."""
    payload = b"x" * 1000
    body = multipart_body(FIELDS, "t.xlsx", payload)
    source = stream_of(body)

    parser = FileBoundedMultipartParser(multipart_headers(), source, max_file_bytes=1000)
    form = await parser.parse()
    await source.aclose()

    assert form.get("ext") == ".xlsx"
    upload = form.get("file")
    assert upload is not None
    assert await upload.read() == payload


async def stream_of(body: bytes, chunk: int = 256):
    for start in range(0, len(body), chunk):
        yield body[start : start + chunk]