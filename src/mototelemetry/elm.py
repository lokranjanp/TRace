"""Parse replies from a single physically addressed 11-bit ISO 15765 engine ECU."""


class DiagnosticError(Exception):
    quality = "diagnostic_error"


class InvalidReply(DiagnosticError):
    quality = "invalid_reply"


class UnexpectedResponder(InvalidReply):
    quality = "unexpected_responder"


class AdapterError(DiagnosticError):
    quality = "adapter_error"


class NoData(DiagnosticError):
    quality = "no_data"


class NegativeResponse(DiagnosticError):
    quality = "negative_response"


class LinkLost(DiagnosticError):
    quality = "disconnected"


def from_hex(text: bytes) -> bytes:
    try:
        return bytes.fromhex(text.decode("ascii"))
    except ValueError as exc:
        raise InvalidReply("invalid response bytes") from exc


def can_payload(lines: list[bytes]) -> bytes:
    frames = []
    for line in lines:
        sender, _, hex_data = line.partition(b" ")
        if sender != b"7E8":
            raise UnexpectedResponder("unexpected responder or missing engine header")
        frame = from_hex(hex_data)
        if not 1 <= len(frame) <= 8:
            raise InvalidReply("invalid CAN frame length")
        frames.append(frame)
    if not frames:
        raise InvalidReply("empty response")
    first = frames[0]
    if first[0] < 0x10:
        size = first[0]
        if len(frames) != 1 or not 1 <= size < len(first):
            raise InvalidReply("ambiguous or short single frame")
        return first[1 : 1 + size]
    if first[0] >> 4 != 1 or len(first) != 8:
        raise InvalidReply("invalid ISO-TP first frame")
    size = ((first[0] & 15) << 8) + first[1]
    if size <= 7 or len(frames) != 1 + size // 7:
        raise InvalidReply("incomplete or excess ISO-TP frames")
    result = bytearray(first[2:])
    for index, frame in enumerate(frames[1:], 1):
        required = min(7, size - len(result))
        if frame[0] != 0x20 + index % 16 or len(frame) <= required:
            raise InvalidReply("invalid consecutive frame")
        result.extend(frame[1 : 1 + required])
    return bytes(result)


def dtc_codes(body: bytes) -> tuple[str, ...]:
    # ISO 15765 emissions reply includes a count, even for an empty snapshot.
    if not body or len(body) != 1 + 2 * body[0]:
        raise InvalidReply("stored-code count/length mismatch")
    return tuple(
        f"{'PCBU'[a >> 6]}{(a >> 4) & 3}{a & 15:X}{b:02X}"
        for a, b in zip(body[1::2], body[2::2], strict=True)
    )
