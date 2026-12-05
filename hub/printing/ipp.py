from __future__ import annotations

import http.client
import socket
import struct
from collections.abc import Iterable
from urllib.parse import quote


MAX_RESPONSE_BYTES = 1024 * 1024
TEXT_TAG = 0x41
NAME_TAG = 0x42
KEYWORD_TAG = 0x44
URI_TAG = 0x45
CHARSET_TAG = 0x47
LANGUAGE_TAG = 0x48
MIME_TAG = 0x49
INTEGER_TAG = 0x21
CUPS_GET_PRINTERS = 0x4002
NOT_FOUND = 0x0406

Attribute = tuple[int, str, str | int]
Decoded = dict[str, list[str | int | bool]]


class LocalCUPSConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(self.timeout)
            connection.connect("/var/run/cupsd")
        except OSError:
            connection.close()
            raise
        self.sock = connection


def encode_request(operation: int, attributes: Iterable[Attribute]) -> bytes:
    payload = bytearray(struct.pack(">BBHI", 1, 1, operation, 1))
    payload.append(0x01)  # operation-attributes-tag
    prefix = [
        (CHARSET_TAG, "attributes-charset", "utf-8"),
        (LANGUAGE_TAG, "attributes-natural-language", "en"),
    ]
    for tag, name, value in [*prefix, *attributes]:
        encoded_name = name.encode("ascii")
        encoded_value = struct.pack(">i", value) if isinstance(value, int) else value.encode()
        payload.extend(struct.pack(">BH", tag, len(encoded_name)))
        payload.extend(encoded_name)
        payload.extend(struct.pack(">H", len(encoded_value)))
        payload.extend(encoded_value)
    payload.append(0x03)  # end-of-attributes-tag
    return bytes(payload)


def decode_job_groups(payload: bytes, group_tag: int = 0x02, *, empty_on_not_found: bool = False) -> list[Decoded]:
    if len(payload) < 9:
        raise ValueError("Truncated IPP response")
    _, _, status, request_id = struct.unpack_from(">BBHI", payload)
    if request_id != 1:
        raise ValueError("IPP response did not confirm the query")
    if status == NOT_FOUND and empty_on_not_found:
        return []
    if status >= 0x100:
        raise ValueError("IPP response did not confirm the query")
    offset = 8
    groups: list[Decoded] = []
    group: Decoded | None = None
    attribute_name = ""

    def read_value() -> bytes:
        nonlocal offset
        if offset + 2 > len(payload):
            raise ValueError("Truncated IPP attribute length")
        length = struct.unpack_from(">H", payload, offset)[0]
        offset += 2
        end = offset + length
        if end > len(payload):
            raise ValueError("Truncated IPP attribute")
        value = payload[offset:end]
        offset = end
        return value

    while offset < len(payload):
        tag = payload[offset]
        offset += 1
        if tag == 0x03:
            return groups
        if tag < 0x10:
            group = {} if tag == group_tag else None
            attribute_name = ""
            if group is not None:
                groups.append(group)
            continue
        name = read_value()
        value = read_value()
        if name:
            attribute_name = name.decode("ascii")
        if group is None or not attribute_name:
            continue
        if tag in (0x21, 0x23) and len(value) == 4:
            decoded = struct.unpack(">i", value)[0]
        elif tag == 0x22 and len(value) == 1:
            decoded = value == b"\x01"
        elif tag == 0x32 and len(value) == 9:
            horizontal, vertical, unit = struct.unpack(">iiB", value)
            decoded = f"{horizontal}x{vertical}{'dpi' if unit == 3 else 'dpcm'}"
        elif tag == 0x33 and len(value) == 8:
            minimum, maximum = struct.unpack(">ii", value)
            decoded = f"{minimum}-{maximum}"
        elif tag in (TEXT_TAG, NAME_TAG, KEYWORD_TAG, URI_TAG, MIME_TAG):
            decoded = value.decode("utf-8", errors="replace")
        else:
            continue
        group.setdefault(attribute_name, []).append(decoded)
    raise ValueError("IPP attribute terminator is missing")


def read_jobs(
    queue: str, user: str, *, job_id: int | None = None,
    which_jobs: str = "not-completed",
) -> list[Decoded]:
    queue_path = "/printers/" + quote(queue, safe="")
    path = f"/jobs/{job_id}" if job_id is not None else queue_path
    target_attribute = "job-uri" if job_id is not None else "printer-uri"
    attributes: list[Attribute] = [
        (URI_TAG, target_attribute, "ipp://localhost" + path),
        (NAME_TAG, "requesting-user-name", user),
        (KEYWORD_TAG, "requested-attributes", "job-id"),
    ]
    for name in ("job-name", "job-printer-uri", "job-state", "job-state-reasons"):
        attributes.append((KEYWORD_TAG, "", name))
    if job_id is None:
        attributes.extend([
            (KEYWORD_TAG, "which-jobs", which_jobs),
            (INTEGER_TAG, "limit", 200),
        ])
    operation = 0x0009 if job_id is not None else 0x000A
    return _request(path, operation, attributes, 0x02)


def read_printer(queue: str, *, timeout: float = 3) -> Decoded:
    path = "/printers/" + quote(queue, safe="")
    wanted = [
        "printer-state", "printer-state-reasons", "printer-is-accepting-jobs",
        "printer-info", "printer-make-and-model", "printer-firmware-name", "printer-firmware-string-version",
        "media-supported", "media-type-supported", "media-source-supported", "media-source-default",
        "sides-supported", "print-color-mode-supported", "print-quality-supported",
        "copies-supported", "print-scaling-supported", "printer-resolution-supported",
        "document-format-supported", "job-creation-attributes-supported",
    ]
    attributes: list[Attribute] = [(URI_TAG, "printer-uri", "ipp://localhost" + path)]
    for name in wanted:
        attribute_name = "requested-attributes" if name == wanted[0] else ""
        attributes.append((KEYWORD_TAG, attribute_name, name))
    groups = _request(path, 0x000B, attributes, 0x04, timeout=timeout)
    result = groups[0] if len(groups) == 1 else {}
    return {key: value for key, value in result.items() if key in wanted}


def read_printers(user: str, *, timeout: float = 3) -> list[Decoded]:
    return _request("/", CUPS_GET_PRINTERS, [
        (NAME_TAG, "requesting-user-name", user),
        (KEYWORD_TAG, "requested-attributes", "printer-name"),
        (KEYWORD_TAG, "", "device-uri"),
        (KEYWORD_TAG, "", "printer-info"),
        (KEYWORD_TAG, "", "printer-state"),
        (KEYWORD_TAG, "", "printer-is-accepting-jobs"),
    ], 0x04, empty_on_not_found=True, timeout=timeout)


def _request(
    path: str, operation: int, attributes: list[Attribute], group_tag: int, *,
    empty_on_not_found: bool = False, timeout: float = 3,
) -> list[Decoded]:
    payload = encode_request(operation, attributes)
    connection = LocalCUPSConnection("localhost", timeout=timeout)
    try:
        connection.request("POST", path, payload, {"Content-Type": "application/ipp"})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Local CUPS IPP query failed")
        response_data = response.read(MAX_RESPONSE_BYTES + 1)
        if len(response_data) > MAX_RESPONSE_BYTES:
            raise ValueError("Local CUPS IPP response exceeds the limit")
        return decode_job_groups(response_data, group_tag, empty_on_not_found=empty_on_not_found)
    finally:
        connection.close()
