# Contributing

```bash
python3.14 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check .
```

The browser tests need Chrome 155 or newer. They fail without it; they do not skip.

- The rooms in memory and the rooms in Redis keep the same promises: a test in
  `tests/test_rooms.py` runs on both.
- The room, the name and the person come from the ticket, never from the body.
- No components, no transport for actions: those belong to ux-components and ux-channel.
- `pyproject.toml` pins ux-dom and ux-channel at the commits that ux-compose pins.
- CI installs only PyPI releases that are at least 14 days old.
- Work in a branch; never commit to `main` directly.
