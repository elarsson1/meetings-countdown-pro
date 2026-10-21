# Meetings Countdown Pro

macOS menu-bar app (Python + PyQt6) that plays a broadcast-style countdown before calendar meetings.

## Included Documentation

@README.md
@CONTRIBUTING.md

## Key References

- **Product spec:** read [SPEC.md](./SPEC.md) before making feature decisions
- **Testing plan:** [TESTING.md](./TESTING.md)

## Dev Setup

```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python -m meetings_countdown_pro
```

Requires Python 3.14+. Homebrew Python is fine for dev, but release builds must use the python.org framework build — Homebrew's targets the host macOS and breaks the app on older versions. Minimum supported macOS is 13 (Qt 6.11).
