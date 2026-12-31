"""selftest's unit of graph classes (docs/selftest.md): nodes shared, or kept apart, on purpose,
so a port that gets the sharing wrong has something to get wrong (docs/hierarchies.md, part 2)."""


class Expr:
    pass


class Lit(Expr):
    def __init__(self, v: bool):
        self.v = v

    def one(self) -> Expr:
        return Lit(True)

    def combine(self, o: Expr) -> Expr:
        return Add(self, o)


class Add(Expr):
    def __init__(self, a: Expr, b: Expr):
        self.a = a
        self.b = b

    def square(self) -> Expr:
        return Add(self.a, self.a)

    def apart(self) -> Expr:
        return Add(Lit(True), Lit(True))

    def pick(self, other: Expr, mine: bool) -> Expr:
        return self if mine else other
