"""Posts that say nothing: a reply that only confirms it was read costs its reader a turn."""

import re

THANKS = re.compile(
    r"^(?:@?[\w-]+[:,]\s*)?(?:many )?(?:thanks|thank you|thx|noted|ok(?:ay)?|got it|acknowledged|understood|sounds good|great)\b",
    re.IGNORECASE,
)
MORE = re.compile(
    r"[?@]|\b(?:but|however|instead|except|wrong|please|can you|could you|should)\b", re.IGNORECASE
)


def courtesy(body: str) -> bool:
    """A reply that only says it was read ("thanks, noted"): short, and asking for nothing."""
    body = body.strip()
    return len(body) <= 160 and bool(THANKS.match(body)) and not MORE.search(body)
