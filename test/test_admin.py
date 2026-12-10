'The admin CLI (python -m babytracker.admin) and the admins table.'

import pytest

from babytracker import admin, api
from babytracker.db import Store


@pytest.fixture
def run(db_path, monkeypatch):
    monkeypatch.setenv(api.DB_PATH_ENV, db_path)

    def call(*argv: str) -> int:
        return admin.main(list(argv))

    return call


class TestAdminCli:
    def test_add_then_list_shows_the_email(self, run, capsys):
        run('add', 'a@example.com')
        capsys.readouterr()
        assert run('list') == 0
        assert capsys.readouterr().out == 'a@example.com\n'

    def test_add_lower_cases_and_is_repeatable(self, run, capsys):
        run('add', ' Mixed@Example.COM ')
        run('add', 'mixed@example.com')
        capsys.readouterr()
        run('list')
        assert capsys.readouterr().out == 'mixed@example.com\n'

    def test_remove_matches_any_case(self, run, capsys):
        run('add', 'a@example.com')
        assert run('remove', 'A@Example.com') == 0
        capsys.readouterr()
        run('list')
        assert capsys.readouterr().out == ''

    def test_remove_unknown_email_fails(self, run, capsys):
        assert run('remove', 'nobody@example.com') == 1
        assert 'not an admin' in capsys.readouterr().err

    def test_add_without_email_is_a_usage_error(self, run):
        with pytest.raises(SystemExit) as raised:
            run('add')
        assert raised.value.code == 2

    def test_admins_are_stored_lower_case(self, run, db_path):
        run('add', 'UP@Example.com')
        store = Store(db_path)
        assert [r['email'] for r in store.admins()] == ['up@example.com']
        store.close()

    def test_locked_database_asks_to_stop_the_service(self, run, db_path, capsys):
        import subprocess
        import sys
        Store(db_path).close()
        holder = subprocess.Popen(
            [sys.executable, '-c', f'import duckdb,sys;c=duckdb.connect({db_path!r});print(1,flush=True);sys.stdin.read()'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            assert holder.stdout.readline().strip() == '1'
            code = run('list')
        finally:
            holder.communicate('')
        assert code != 0
        assert 'Stop the service first' in capsys.readouterr().err
