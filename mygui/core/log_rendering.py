"""Shared, plain-text log tokenization for the test screens."""

import re


_VALUE_AND_UNIT = re.compile(
    r"(?<![A-Za-z])"
    r"(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*"
    r"(?P<unit>mVrms|Vrms|uVrms|µVrms|dBrA|dBu|dBm|dB|mV|kΩ|GΩ|MΩ|Ω|ohm|"
    r"kHz|MHz|Hz|ms|µs|us|mA|mW|rpm|°C|°F|%|V|A|s|W)"
    r"(?=\s|,|;|\.|$|\)|\]|%)",
    re.IGNORECASE,
)
_OL_TOKEN = re.compile(r"\bOL\b", re.IGNORECASE)
_RESULT_SUFFIX = re.compile(r"\s*(?:\[PASS\]|\[FAIL\]|PASS|FAIL)\s*$", re.IGNORECASE)
_LOG_PATTERNS = (_VALUE_AND_UNIT, _OL_TOKEN, _RESULT_SUFFIX)


def validate_log_patterns():
    """Exercise the compiled static patterns once during screen initialization."""
    for pattern in _LOG_PATTERNS:
        if not isinstance(pattern, re.Pattern):
            raise TypeError("A log rendering expression was not compiled at import time.")
        pattern.search("")
    return True


def parse_log_line(message: str, *, pass_color: str, fail_color: str, default_color: str):
    """Return plain-text/color segments; callers insert them with QTextCursor.insertText."""
    text = str(message)
    upper = text.upper()
    is_fail = "FAIL" in upper or "❌" in text or "✗" in text
    is_pass = not is_fail and any(
        token in upper for token in ("PASS", "SUCCESS", "✅", "✓")
    )
    result_color = fail_color if is_fail else pass_color if is_pass else default_color
    clean = _RESULT_SUFFIX.sub("", text).rstrip()
    matches = sorted(
        [(match, "value") for match in _VALUE_AND_UNIT.finditer(clean)]
        + [(match, "ol") for match in _OL_TOKEN.finditer(clean)],
        key=lambda item: item[0].start(),
    )

    segments = []
    last = 0
    for match, _kind in matches:
        if match.start() < last:
            continue
        if match.start() > last:
            segments.append((clean[last:match.start()], default_color))
        segments.append((match.group(0), result_color))
        last = match.end()
    if last < len(clean):
        segments.append((clean[last:], default_color))

    has_pass = "[PASS]" in upper or "PASS ✅" in upper or "✓" in text
    has_fail = "[FAIL]" in upper or "FAIL ❌" in upper or "✗" in text
    if is_pass and not has_pass:
        segments.append((" ✓ PASS", pass_color))
    elif is_fail and not has_fail:
        segments.append((" ✗ FAIL", fail_color))
    return segments or [(text, default_color)]
