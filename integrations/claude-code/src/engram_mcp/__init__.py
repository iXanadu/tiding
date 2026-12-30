"""MCP server providing persistent semantic memory for Claude Code via engram."""


def maybe_print_build_stamp() -> None:
    """If argv asks for --version, print the staged SHA and exit 0."""
    import sys

    if len(sys.argv) < 2 or sys.argv[1] not in ("--version", "-V"):
        return
    try:
        from engram_mcp._build import SHA
    except Exception:
        SHA = ""
    print(SHA)
    raise SystemExit(0)

