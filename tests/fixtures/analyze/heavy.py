"""Work enough per call that crossing the bridge is noise."""


def checksum(text: str) -> int:
    total = 0
    for i in range(20000):
        total = (total * 31 + i + len(text)) % 1000003
    return total
