"""mojo-anything: rewrite Python and C units in Mojo, checked against the original."""


def command(tool: str) -> str:
    """How the user runs `tool`: through `bin/mojo-anything` (which says so in MOJO_ANYTHING_CLI,
    as the user typed it), or as a module from the checkout."""
    import os

    cli = os.environ.get("MOJO_ANYTHING_CLI")
    return f"{cli} {tool}" if cli else f"python -m mojo_anything.{tool}"
