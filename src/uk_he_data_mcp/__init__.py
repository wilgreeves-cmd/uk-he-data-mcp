"""uk-he-data-mcp — an MCP server over UK higher-education open data."""

import sys


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "build":
        from . import etl

        etl.build(sources=sys.argv[2:] or None)
        return

    from . import server

    server.run()
