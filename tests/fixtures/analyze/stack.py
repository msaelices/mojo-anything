"""Plain classes: portable as structs (docs/classes.md)."""


class Stack:
    def __init__(self):
        self.items = []

    def push(self, x: int) -> None:
        self.items.append(x)

    def pop(self) -> int:
        return self.items.pop()

    def peek(self) -> int:
        return self.items[-1]

    def __len__(self) -> int:
        return len(self.items)


class Counter:
    LIMIT = 100

    def __init__(self, name: str, start: int = 0):
        self.name = name
        self.count = start

    def add(self, n: int) -> "Counter":
        if self.count + n > self.LIMIT:
            raise ValueError("over the limit")
        self.count += n
        return self

    def __eq__(self, other):
        return isinstance(other, Counter) and self.count == other.count

    def __repr__(self) -> str:
        return f"Counter({self.name!r}, {self.count})"


class _Private:
    pass
