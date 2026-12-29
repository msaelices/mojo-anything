class Expr:
    kind = "expr"

    def __init__(self, line: int):
        self.line = line

    def describe(self) -> str:
        return self.kind + str(self.line)

    def eval(self) -> int:
        raise NotImplementedError

    def same(self, other: "Expr") -> bool:
        return self.line == other.line


class Lit(Expr):
    kind = "lit"

    def __init__(self, line: int, v: int):
        super().__init__(line)
        self.v = v

    def eval(self) -> int:
        return self.v


class Add(Expr):
    def __init__(self, a: int, b: int):
        self.a = a
        Expr.__init__(self, a + b)
        self.b = b

    def eval(self) -> int:
        return self.a + self.b

    def describe(self) -> str:
        return "add " + super().describe()


class Neg(Lit):
    def eval(self) -> int:
        return -super().eval()
