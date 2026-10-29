import re


def slugify(text: str) -> str:
    """Lowercase, with every other character replaced by a hyphen."""
    return re.sub(r"[^a-z0-9]", "-", text.lower())
