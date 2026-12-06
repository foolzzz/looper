"""Replace a provider key and the forms an upstream error may echo."""
from __future__ import annotations

import base64
import json
from collections.abc import Iterable
from urllib.parse import quote

_REPLACEMENT = "[redacted]"


def secret_forms(secret: str) -> tuple[str, ...]:
    """The raw key and the encodings an error message can carry, longest first.

    Short encodings are omitted so a tiny secret cannot blot unrelated text.
    The raw secret is always included.
    """
    if not isinstance(secret, str) or not secret:
        return ()
    forms = {secret}
    raw = secret.encode("utf-8")
    for encoded in (base64.b64encode(raw).decode("ascii"), base64.urlsafe_b64encode(raw).decode("ascii")):
        forms.add(encoded)
        forms.add(encoded.rstrip("="))
    # ``quote`` is the strict percent-encoding. The second is encodeURIComponent, which leaves a few marks alone.
    forms.add(quote(secret, safe=""))
    forms.add(quote(secret, safe="-_.!~*'()"))
    forms.add(json.dumps(secret)[1:-1])
    for form in tuple(forms):
        forms.add(f"Bearer {form}")
        forms.add(f"bearer {form}")
        forms.add(f"Authorization: Bearer {form}")
        forms.add(f"x-api-key: {form}")
        forms.add(f"x-api-key:{form}")
    kept = {form for form in forms if form and (form == secret or len(form) >= 8)}
    return tuple(sorted(kept, key=len, reverse=True))


def scrub_text(text: str, secrets: Iterable[str]) -> str:
    """Replace every form of ``secrets`` in ``text``. Text without them is unchanged."""
    if not isinstance(text, str) or not text:
        return text
    forms: list[str] = []
    for secret in secrets:
        forms.extend(secret_forms(secret))
    for form in sorted(set(forms), key=len, reverse=True):
        text = text.replace(form, _REPLACEMENT)
    return text


def scrub_value(value: object, secrets: Iterable[str]) -> object:
    """Scrub every string in a JSON-like value. Other types are kept."""
    cached = tuple(secrets)
    if isinstance(value, str):
        return scrub_text(value, cached)
    if isinstance(value, list):
        return [scrub_value(item, cached) for item in value]
    if isinstance(value, dict):
        cleaned: dict[object, object] = {}
        for key, item in value.items():
            # A secret can be an object key. Two keys that both redact collide; the later one remains.
            scrubbed_key = scrub_text(key, cached) if isinstance(key, str) else key
            cleaned[scrubbed_key] = scrub_value(item, cached)
        return cleaned
    return value
