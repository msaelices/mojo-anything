"""The work lives in private functions, as in crcmod's pure-Python core."""


def _crc8(data: bytes, crc: int) -> int:
    for byte in data:
        crc = (crc ^ byte) & 0xFF
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc
