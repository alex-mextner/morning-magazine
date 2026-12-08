"""Small IPP/2.0 client for a configured printer; no discovery or retries."""

import http.client
import struct
from urllib.parse import urlsplit

from .content import IssueError


def attribute(tag, name, value):
    name = name.encode("utf-8")
    if isinstance(value, int):
        value = struct.pack(">i", value)
    elif isinstance(value, str):
        value = value.encode("utf-8")
    return (
        bytes([tag])
        + struct.pack(">H", len(name))
        + name
        + struct.pack(">H", len(value))
        + value
    )


def read_value(data, index, name, tag):
    n = struct.unpack_from(">H", data, index)[0]
    index += 2
    if n:
        name = data[index : index + n].decode("utf-8")
        index += n
    size = struct.unpack_from(">H", data, index)[0]
    index += 2
    raw = data[index : index + size]
    index += size
    if len(raw) != size:
        raise ValueError("truncated value")
    value = (
        struct.unpack(">i", raw)[0]
        if tag in (0x21, 0x23) and len(raw) == 4
        else raw.decode("utf-8", errors="replace")
    )
    return name, value, index


def decode(data):
    if len(data) < 8:
        raise IssueError("Truncated IPP response")
    status = struct.unpack(">H", data[2:4])[0]
    if status >= 0x0100:
        raise IssueError(f"IPP refused the request (status 0x{status:04x})")
    attrs, index, name = {}, 8, ""
    while index < len(data):
        tag = data[index]
        index += 1
        if tag == 3:
            break
        if tag < 16:
            continue
        try:
            name, value, index = read_value(data, index, name, tag)
            attrs.setdefault(name, []).append(value)
        except (ValueError, struct.error) as exc:
            raise IssueError("Malformed IPP response") from exc
    return {"status": status, "attributes": attrs}


def request(uri, operation, pdf=b"", job_name="Morning Magazine", quality=4):
    parsed = urlsplit(uri)
    if (
        parsed.scheme not in ("ipp", "ipps")
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise IssueError(
            "printer_uri must be an explicit ipp(s) URL without credentials"
        )
    packet = struct.pack(">BBHI", 2, 0, operation, 1) + b"\x01"
    packet += attribute(0x47, "attributes-charset", "utf-8")
    packet += attribute(0x48, "attributes-natural-language", "en")
    packet += attribute(0x45, "printer-uri", uri)
    if operation in (2, 4):
        packet += attribute(0x42, "requesting-user-name", "morning-magazine")
        packet += attribute(0x42, "job-name", job_name)
        packet += attribute(0x49, "document-format", "application/pdf")
        packet += attribute(0x22, "ipp-attribute-fidelity", b"\x01")
        packet += b"\x02"
        for key, value in (
            ("media", "iso_a4_210x297mm"),
            ("sides", "two-sided-short-edge"),
            ("print-color-mode", "color"),
            ("print-scaling", "none"),
        ):
            packet += attribute(0x44, key, value)
        packet += attribute(0x23, "print-quality", quality)
        packet += attribute(0x21, "copies", 1)
    packet += b"\x03" + pdf
    cls = (
        http.client.HTTPSConnection
        if parsed.scheme == "ipps"
        else http.client.HTTPConnection
    )
    connection = cls(parsed.hostname, parsed.port or 631, timeout=45)
    try:
        connection.request(
            "POST",
            parsed.path or "/ipp/print",
            body=packet,
            headers={"Content-Type": "application/ipp"},
        )
        response = connection.getresponse()
        data = response.read(1_000_001)
        if response.status != 200 or len(data) > 1_000_000:
            raise IssueError("IPP HTTP response rejected")
        result = decode(data)
        if operation in (2, 4) and result["status"] != 0:
            raise IssueError(
                "IPP did not confirm every requested job attribute exactly"
            )
        return result
    finally:
        connection.close()


def validate(profile):
    uri = profile["printer_uri"]
    expected = profile.get("printer_uuid", "").lower().removeprefix("urn:uuid:")
    if not expected:
        raise IssueError("Direct IPP requires expected printer_uuid")
    attrs = request(uri, 0x000B)["attributes"]
    actual = str(attrs.get("printer-uuid", [""])[0]).lower().removeprefix("urn:uuid:")
    if actual != expected:
        raise IssueError("Printer UUID does not match the configured device")
    for name, value in (
        ("document-format-supported", "application/pdf"),
        ("sides-supported", "two-sided-short-edge"),
        ("print-color-mode-supported", "color"),
        ("print-scaling-supported", "none"),
    ):
        if value not in attrs.get(name, []):
            raise IssueError(f"Printer does not advertise required {name}")
    quality = int(profile.get("print_quality", 4))
    if quality not in attrs.get("print-quality-supported", []):
        raise IssueError("Requested print quality is not advertised by this printer")
    request(uri, 0x0004, quality=quality)
    return {
        "identity_verified": True,
        "validate_job": "accepted",
        "printer_uuid": actual,
    }


def send(profile, pdf, job_name):
    # Identity and validation are checked before the state reservation by caller.
    result = request(
        profile["printer_uri"],
        0x0002,
        pdf,
        job_name,
        quality=int(profile.get("print_quality", 4)),
    )
    job_id = result["attributes"].get("job-id", [None])[0]
    if job_id is None:
        raise IssueError("IPP accepted no identifiable job; outcome is uncertain")
    return str(job_id)
