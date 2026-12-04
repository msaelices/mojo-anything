"""An optional accelerator, used only when installed (the python-geohash pattern)."""

try:
    import _no_such_accelerator as _fast
except ImportError:
    _fast = None


def double(x: float) -> float:
    if _fast:
        return _fast.double(x)
    return x * 2.0
