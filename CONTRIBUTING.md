# Contributing

Thanks for helping. Door Schedule Sync is a small FastAPI app, and changes
stay easy to review when they stay small.

## Ground rules

- **Badge access is never touched.** The app only rewrites a door's Unlock
  Schedule weekly grid. Changes that write access policies, users or
  credentials will not be accepted.
- Keep the safety checks in `app/schedule_ops.py` and `app/unifi_client.py`
  intact: never write a schedule an access policy uses, and read back every
  write.
- Never commit secrets, real door IDs, hostnames, IP addresses or calendar
  links. Use made-up examples (`example.org`, `192.168.1.10`).
- Schema changes go in a new numbered migration in `app/migrations.py`;
  never edit an old one.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The tests run against fakes, including a fake UniFi Access server
(`tools/fake_unifi`), so no door hardware is needed. See "Demo mode with a
fake controller" in the README to click through the app.

## Pull requests

1. Open an issue first for anything bigger than a bug fix.
2. Add or update tests for behavior you change. The whole suite must pass.
3. Keep templates free of inline scripts, inline event handlers and `style=`
   attributes: the app sends a strict Content-Security-Policy, and a test
   checks this.
4. Describe what changed and how you tested it.

By contributing you agree that your contribution is licensed under the
AGPL-3.0, like the rest of the project.

## Security issues

Report them privately, see [SECURITY.md](SECURITY.md).
