'Manage the admin list. Run with the service stopped: `python -m babytracker.admin add|remove|list [email]`.'

from __future__ import annotations

import argparse
import os
import sys

import duckdb

from babytracker.api import DB_PATH_ENV, DEFAULT_DB_PATH
from babytracker.db import Store

LOCKED = 'cannot open the database (is the service running?). Stop the service first, then retry.'
DETAIL = 'Reason given by DuckDB: '


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='babytracker.admin', description=__doc__)
    parser.add_argument('command', choices=('add', 'remove', 'list'))
    parser.add_argument('email', nargs='?')
    args = parser.parse_args(argv)
    if args.command != 'list' and not args.email:
        parser.error(f'{args.command} needs an email')
    return args


def run(store: Store, command: str, email: str | None) -> int:
    if command == 'list':
        for row in store.admins():
            print(row['email'])
        return 0
    assert email is not None
    if command == 'add':
        store.add_admin(email)
        print(f'added {email.strip().lower()}')
        return 0
    if store.remove_admin(email):
        print(f'removed {email.strip().lower()}')
        return 0
    print(f'{email.strip().lower()} is not an admin', file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    path = os.environ.get(DB_PATH_ENV, DEFAULT_DB_PATH)
    try:
        store = Store(path)
    except duckdb.IOException as exc:
        # A lock and a permission problem raise the same exception type; show DuckDB's own text.
        print(f'error: {LOCKED}', file=sys.stderr)
        print(f'{DETAIL}{str(exc).splitlines()[0]}', file=sys.stderr)
        return 2
    try:
        return run(store, args.command, args.email)
    finally:
        store.close()


if __name__ == '__main__':
    sys.exit(main())
