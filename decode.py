"""Encode and decode FIX 4.4 messages and validate incoming order fields."""

import re
from datetime import datetime
from decimal import Decimal

SOH = b"\x01"
MESSAGE_FIELDS = {
    "D": "11 55 54 38 40 44 59 60".split(),
    "F": "41 11 55 54 60".split(),
    "G": "41 11 55 54 38 40 44 60".split(),
}
ALLOWED = {"54": {"1", "2"}, "40": {"1", "2"}, "59": {"0", "3"}}


def price_text(value):
    """Format a decimal price for FIX, removing trailing fractional zeros."""
    text = format(Decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def fix_time(iso_time):
    """Convert an ISO exchange timestamp in UTC to FIX format with millisecond precision."""
    value = datetime.fromisoformat(iso_time)
    return value.strftime("%Y%m%d-%H:%M:%S.") + f"{value.microsecond // 1000:03d}"


def valid_time(value):
    if not re.fullmatch(r"[0-9]{8}-[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{3})?", value):
        return False
    try:
        datetime.strptime(value[:17], "%Y%m%d-%H:%M:%S")
    except ValueError:
        return False
    return True


def encode(kind, sender, target, number, timestamp, fields):
    """Build one wire message. BodyLength and CheckSum count the actual SOH bytes."""
    header = [(35, kind), (49, sender), (56, target), (34, number), (52, timestamp)]
    body = bytearray()
    for tag, value in header + list(fields):
        value = str(value)
        if "|" in value or "\x01" in value:
            raise ValueError("Separator in FIX value")
        body.extend(f"{tag}={value}".encode("latin1") + SOH)

    message = b"8=FIX.4.4" + SOH + f"9={len(body)}".encode() + SOH + body
    return message + f"10={sum(message) % 256:03d}".encode() + SOH


def decode(raw):
    """Return the sequence number and ordered tag/value pairs. Raise ValueError for a garbled frame."""
    parts = raw.split(SOH)
    if len(parts) < 6 or parts[-1] or parts[0] != b"8=FIX.4.4":
        raise ValueError("Invalid FIX frame")

    fields = []
    for part in parts[:-1]:
        tag, sep, value = part.partition(b"=")
        if not sep or not re.fullmatch(rb"[1-9][0-9]*", tag) or b"|" in value:
            raise ValueError("Invalid FIX field")
        fields.append((tag.decode(), value.decode("latin1")))

    length_tag, length = fields[1]
    checksum_tag, checksum = fields[-1]
    if length_tag != "9" or fields[2][0] != "35" or checksum_tag != "10":
        raise ValueError("Invalid FIX framing tags")
    if any(tag == "10" for tag, _ in fields[:-1]):
        raise ValueError("Unexpected checksum")

    # Count from just after tag 9 through the SOH immediately before tag 10.
    body_size = sum(len(part) + 1 for part in parts[2:-2])
    if not re.fullmatch("[0-9]+", length) or int(length) != body_size:
        raise ValueError("Invalid BodyLength")
    if checksum != f"{sum(raw[:-len(parts[-2])-1]) % 256:03d}":
        raise ValueError("Invalid CheckSum")

    number = next((value for tag, value in fields if tag == "34"), "")
    if not re.fullmatch("[0-9]+", number) or int(number) < 1:
        raise ValueError("Invalid MsgSeqNum")
    return int(number), fields


def validate(fields, session):
    """Return the first session error as (tag, code, reason), or None if the fields pass."""
    import logging

    for tag, value in fields:
        if value == "":
            return tag, 4, "tag_without_value"

    # Scan for empty values first: they take precedence over repeated tags anywhere in the message.
    seen = set()
    for tag, value in fields:
        if tag in seen:
            return tag, 13, "tag_repeated"
        seen.add(tag)

    values = dict(fields)
    kind = values["35"]
    if kind not in MESSAGE_FIELDS:
        return None, 11, "invalid_msgtype"
    for tag in ["49", "56", "52"] + MESSAGE_FIELDS[kind]:
        if tag not in values and (kind, tag) != ("D", "44"):
            return tag, 1, "required_tag_missing"

    for tag, expected in [("49", session), ("56", "EXCH")]:
        if values[tag] != expected:
            return tag, 9, "compid_problem"
    for tag, value in fields:
        if tag in ("52", "60") and not valid_time(value):
            return tag, 6, "incorrect_data_format"
        if tag in MESSAGE_FIELDS[kind]:
            if tag == "38" and not re.fullmatch("-?[0-9]+", value):
                return tag, 6, "incorrect_data_format"
            if tag == "44" and not re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", value):
                return tag, 6, "incorrect_data_format"
            if tag in ALLOWED and value not in ALLOWED[tag]:
                return tag, 5, "value_out_of_range"
        elif tag not in {"8", "9", "10", "35", "49", "56", "34", "52"}:
            logging.warning("Ignoring extra FIX tag %s", tag)
    return None