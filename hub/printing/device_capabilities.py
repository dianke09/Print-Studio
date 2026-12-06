"""Read an installed AirPrint queue's device capabilities through macOS CUPS."""

from __future__ import annotations

import ctypes as ffi
import json
import platform
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit


ATTRIBUTES = (
    "sides-supported", "media-supported", "media-type-supported",
    "print-color-mode-supported",
)


def _device_uri(uri: str) -> bool:
    try:
        target = urlsplit(uri)
        host = unquote(target.hostname or "").lower()
        if not host or target.username is not None or target.password is not None:
            return False
        if target.scheme == "dnssd":
            return "._ipp._tcp." in host or "._ipps._tcp." in host
        return target.scheme in {"ipp", "ipps"}
    except ValueError:
        return False


def read_device_attributes(uri: str, *, timeout: float = 2.5) -> dict[str, list[str]]:
    if platform.system() != "Darwin" or not _device_uri(uri):
        return {}
    try:
        # Bound both DNS-SD resolution and the IPP response, even on a sleeping device.
        result = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), uri],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=timeout, check=True, start_new_session=True,
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: data[key] for key in ATTRIBUTES
        if isinstance(data.get(key), list) and all(isinstance(value, str) for value in data[key])
    }


class Destination(ffi.Structure):
    _fields_ = [
        ("name", ffi.c_char_p), ("instance", ffi.c_char_p), ("is_default", ffi.c_int),
        ("num_options", ffi.c_int), ("options", ffi.c_void_p),
    ]


def _query(uri: str) -> dict[str, list[str]]:
    cups = ffi.CDLL("/usr/lib/libcups.2.dylib")
    p, s, i = ffi.c_void_p, ffi.c_char_p, ffi.c_int
    dest_ptr = ffi.POINTER(Destination)
    signatures = {
        "cupsAddDest": (i, s, s, i, ffi.POINTER(dest_ptr)),
        "cupsAddOption": (i, s, s, i, ffi.POINTER(p)),
        "cupsGetOption": (s, s, i, p),
        "cupsFreeDests": (None, i, dest_ptr),
        "cupsSetPasswordCB2": (None, p, p),
        "cupsConnectDest": (p, dest_ptr, ffi.c_uint, i, ffi.POINTER(i), s, ffi.c_size_t, p, p),
        "httpClose": (None, p),
        "ippNewRequest": (p, i),
        "ippAddString": (p, p, i, i, s, s, s),
        "ippAddStrings": (p, p, i, i, s, i, s, ffi.POINTER(s)),
        "cupsDoRequest": (p, p, p, s),
        "ippGetStatusCode": (i, p),
        "ippFindAttribute": (p, p, s, i),
        "ippGetCount": (i, p),
        "ippGetString": (s, p, i, ffi.POINTER(s)),
        "ippDelete": (None, p),
    }
    for name, (result, *arguments) in signatures.items():
        function = getattr(cups, name)
        function.restype = result
        function.argtypes = arguments
    reject_password = ffi.CFUNCTYPE(p, s, p, s, s, p)(lambda *_: None)
    cups.cupsSetPasswordCB2(reject_password, None)

    destination = dest_ptr()
    count = cups.cupsAddDest(b"PrintStudio", None, 0, ffi.byref(destination))
    if not count or not destination:
        return {}
    try:
        options = p()
        option_count = cups.cupsAddOption(b"device-uri", uri.encode(), 0, ffi.byref(options))
        destination.contents.num_options = option_count
        destination.contents.options = options
        if not option_count:
            return {}
        resource = ffi.create_string_buffer(1024)
        # CUPS_DEST_FLAGS_DEVICE selects this registered device's transport
        # rather than querying the scheduler's synthesized capability list.
        http = cups.cupsConnectDest(destination, 0x80, 1600, None, resource, len(resource), None, None)
        if not http:
            return {}
        try:
            device = cups.cupsGetOption(b"device-uri", destination.contents.num_options, destination.contents.options)
            if not device or not device.startswith((b"ipp://", b"ipps://")) or not resource.value.startswith(b"/"):
                return {}
            request = cups.ippNewRequest(0x000B)  # Get-Printer-Attributes
            if not request:
                return {}
            cups.ippAddString(request, 0x01, 0x45, b"printer-uri", None, device)
            encoded_names = (s * len(ATTRIBUTES))(*(key.encode() for key in ATTRIBUTES))
            cups.ippAddStrings(request, 0x01, 0x44, b"requested-attributes", len(ATTRIBUTES), None, encoded_names)
            response = cups.cupsDoRequest(http, request, resource.value)
            if not response:
                return {}
            try:
                if cups.ippGetStatusCode(response) >= 0x100:
                    return {}
                result = {}
                for key in ATTRIBUTES:
                    attr = cups.ippFindAttribute(response, key.encode(), 0x44)
                    if attr:
                        values = (cups.ippGetString(attr, n, None) for n in range(min(256, cups.ippGetCount(attr))))
                        result[key] = [value.decode(errors="replace") for value in values if value]
                return result
            finally:
                cups.ippDelete(response)
        finally:
            cups.httpClose(http)
    finally:
        cups.cupsFreeDests(count, destination)


if __name__ == "__main__":
    try:
        target = sys.argv[1]
        print(json.dumps(_query(target) if _device_uri(target) else {}))
    except (OSError, AttributeError, ValueError, IndexError):
        print("{}")
