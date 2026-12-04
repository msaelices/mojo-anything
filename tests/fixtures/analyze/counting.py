"""A generator: nothing to record, nothing to port it to."""


def squares(n: int):
    for i in range(n):
        yield i * i
