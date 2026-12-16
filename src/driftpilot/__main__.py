"""Enable ``python -m driftpilot``."""

from driftpilot.cli import app


def main() -> None:
    app(prog_name="driftpilot")


if __name__ == "__main__":
    main()
