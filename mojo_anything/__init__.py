"""mojo-anything: rewrite Python and C units in Mojo, checked against the original."""


def command(tool: str) -> str:
    """How the user runs `tool`: through `bin/mojo-anything` (which says how it was started in
    MOJO_ANYTHING_CLI: `mojo-anything` when found on PATH, else its path), quoted so it can be
    pasted, or as a module from the checkout."""
    import os
    import shlex

    cli = os.environ.get("MOJO_ANYTHING_CLI")
    return f"{shlex.quote(cli)} {tool}" if cli else f"python -m mojo_anything.{tool}"
