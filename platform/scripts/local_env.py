"""local-run.sh's .env steps (#187).

    python scripts/local_env.py fill        generate JWT_SECRET and SECRETS_ENCRYPTION_KEY in ./.env
                                            when empty
    python scripts/local_env.py check       refuse unless the sourced env is a local stack

`check` reads the environment local-run.sh has sourced, so it sees what the setup would use.
"""

import os
import re
import secrets
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import urlsplit

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
CHECKED = ("PLATFORM_DATABASE_URL", "OPERATON_URL")


def is_local(url: str) -> bool:
    try:
        return urlsplit(url).hostname in LOCAL_HOSTS
    except ValueError:
        return False


def refusal(env: Mapping[str, str]) -> str | None:
    """Why the setup must not run against this environment, or None: it migrates the database,
    creates an owner and a client, so anything but this machine's stack is refused."""
    if env.get("ENVIRONMENT") != "local":
        return f"ENVIRONMENT is {env.get('ENVIRONMENT', '')!r} in .env, not 'local'"
    for var in CHECKED:
        if not is_local(env.get(var, "")):
            return f"{var} isn't on this machine ({sorted(LOCAL_HOSTS)})"
    return None


def _value(raw: str) -> str:
    """A .env value as the shell reads it: quotes removed, or a trailing ` # comment` dropped."""
    raw = raw.strip()
    if raw[:1] in {'"', "'"}:
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    return "" if raw.startswith("#") else re.split(r"\s#", raw, maxsplit=1)[0].strip()


def fill(text: str, makers: Mapping[str, Callable[[], str]]) -> tuple[str, list[str]]:
    """`text` with each of `makers`' variables given a generated value where the shell would see
    it empty or unset; and the variables set. The last assignment is the one the shell keeps, so
    that is the one read and replaced (`export` kept)."""
    done = []
    for var, make in makers.items():
        found = list(re.finditer(rf"^([ \t]*(?:export[ \t]+)?){var}=(.*)$", text, re.M))
        if found and _value(found[-1][2]):
            continue
        if found:
            last = found[-1]
            text = f"{text[: last.start()]}{last[1]}{var}={make()}{text[last.end() :]}"
        else:
            text += f"{'' if text.endswith(chr(10)) or not text else chr(10)}{var}={make()}\n"
        done.append(var)
    return text, done


def main(argv: list[str]) -> int:
    if argv[:1] == ["check"]:
        why = refusal(os.environ)
        if why:
            print(f"local-run: {why}. This script only sets up a local stack.", file=sys.stderr)
            return 1
        return 0
    if argv == ["fill"]:
        from cryptography.fernet import Fernet

        env = Path(".env")  # local-run.sh's own, in platform/: never a path from outside
        text, done = fill(
            env.read_text(),
            {
                "JWT_SECRET": lambda: secrets.token_hex(32),
                "SECRETS_ENCRYPTION_KEY": lambda: Fernet.generate_key().decode(),
            },
        )
        env.write_text(text)
        for var in done:
            print(f"set {var} in .env (generated, local only)")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
