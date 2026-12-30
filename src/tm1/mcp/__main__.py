"""Start the stdio server."""

from .stdio_guard import private_pipes


def main():
    reader, writer = private_pipes()
    from .server import run

    return run(reader, writer)


if __name__ == "__main__":
    raise SystemExit(main())
