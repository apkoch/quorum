from pathlib import Path

WARM = Path(__file__).parent.parent / ".warm"


def test_remote_lookup():
    """Stands in for a test with a flaky dependency: it fails on its first run in a checkout."""
    if not WARM.exists():
        WARM.touch()
        raise AssertionError("lookup timed out (a simulated flake)")
