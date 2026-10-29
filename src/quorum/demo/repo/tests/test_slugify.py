from slugkit import slugify


def test_lowercases():
    assert slugify("ABC") == "abc"


def test_spaces_become_hyphens():
    assert slugify("a b") == "a-b"
