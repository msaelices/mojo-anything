class Expr:
    def eval(self) -> int:
        raise NotImplementedError

    def whnf(self) -> "Expr":
        return self


class Lit(Expr):
    def __init__(self, v: int):
        self.v = v

    def eval(self) -> int:
        return self.v


class Add(Expr):
    def __init__(self, a: Expr, b: Expr):
        self.a = a
        self.b = b

    def eval(self) -> int:
        return self.a.eval() + self.b.eval()

    def left(self) -> Expr:
        return self.a

    def whnf(self) -> Expr:
        if isinstance(self.a, Lit) and isinstance(self.b, Lit):
            return Lit(self.a.v + self.b.v)
        return Add(self.a.whnf(), self.b.whnf())


class Pair:
    def __init__(self, items: tuple[Expr, ...], tag: "Expr | None" = None, holes: "tuple[Expr | None, ...]" = ()):
        self.items = items
        self.tag = tag
        self.holes = holes

    def doubled(self) -> Expr:
        return Add(self.items[0], self.items[0])


def pick(e: Expr, f: Expr, first: bool) -> Expr:
    return e if first else f


def double(e: Expr) -> Expr:
    return Add(e, e)
