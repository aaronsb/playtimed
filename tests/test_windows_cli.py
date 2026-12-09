"""Tests for the window commands that replaced the grid's CLI.

`windows edit`, `user add`, `user edit` and `schedule import` all end in the
same place: a window set stored for a user. What matters is that each stores
exactly what it was given, refuses what does not parse without touching the
stored set, and never strands a user with no schedule.
"""

import argparse
import json
from datetime import datetime

import pytest

from playtimed import main
from playtimed.db import ActivityDB, get_connection
from playtimed.main import ClaudeDaemon, ProcessMatch
from playtimed.windows import (
    EDITOR_ERROR,
    editor_text,
    for_user_default,
    parse_spec,
    spec_from_editor_text,
    to_spec,
    with_editor_error,
)

SPEC = ('mon-fri 0-16 restricted discord=5; mon-fri 16-20 open:120; '
        'mon-fri 20-22 open; mon-fri 22-24 restricted discord=5; '
        'sat-sun 0-13 restricted; sat-sun 13-23 open:360; sat-sun 23-24 restricted')


@pytest.fixture
def db(tmp_path):
    return ActivityDB(str(tmp_path / 'test.db'))


#: Logins the tests pretend this machine has. Anyone else has no account.
ACCOUNTS = {'anders', 'kid'}


@pytest.fixture
def root(monkeypatch):
    """Run as root on a machine whose only logins are ACCOUNTS."""
    monkeypatch.setattr(main.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(main, '_is_account', lambda name: name in ACCOUNTS)


def cli(monkeypatch, db, *argv):
    """Run the real argument parser and command, as `sudo playtimed` would."""
    monkeypatch.setattr(main.sys, 'argv', ['playtimed', '--db', db.db_path, *argv])
    main.main()


def scripted_editor(*replies):
    """An editor that saves each reply in turn and records what it was shown."""
    shown = []
    queue = list(replies)

    def run(text):
        shown.append(text)
        reply = queue.pop(0)
        return reply(text) if callable(reply) else reply

    run.shown = shown
    return run


class TestEditorText:
    def test_round_trips_a_spec(self):
        windows = parse_spec(SPEC)
        text = editor_text('anders', windows)
        assert to_spec(parse_spec(spec_from_editor_text(text))) == to_spec(windows)

    def test_puts_one_window_per_line(self):
        text = editor_text('anders', parse_spec(SPEC))
        clauses = [line for line in text.splitlines() if line and not line.startswith('#')]
        assert 'mon-fri 16-20 open:120' in clauses
        assert 'mon-fri 0-16 restricted discord=5' in clauses
        assert len(clauses) == 7

    def test_ignores_comments_and_blank_lines(self):
        text = "# help\n\nmon-fri 16-20 open  # after school\n# sat-sun 0-24 open\n"
        assert spec_from_editor_text(text) == 'mon-fri 16-20 open'

    def test_a_file_with_no_windows_reads_as_none(self):
        assert spec_from_editor_text("# only help\n\n") is None

    def test_an_error_replaces_the_previous_error(self):
        once = with_editor_error("mon-fri 16-20 opne\n", "unknown mode 'opne'")
        twice = with_editor_error(once, "first; second")
        errors = [line for line in twice.splitlines() if line.startswith(EDITOR_ERROR)]
        assert errors == [EDITOR_ERROR + 'first', EDITOR_ERROR + 'second']
        assert 'mon-fri 16-20 opne' in twice


class TestEditWindows:
    @pytest.fixture
    def anders(self, db):
        db.set_user_limits('anders')
        db.set_windows('anders', parse_spec(SPEC))
        return db

    def test_stores_a_valid_edit(self, anders):
        editor = scripted_editor(lambda t: t.replace('open:120', 'open:90'))
        assert main.edit_windows(anders, 'anders', run_editor=editor)
        assert 'mon-fri 16-20 open:90' in to_spec(anders.get_windows('anders'))

    def test_reopens_a_refused_edit_with_the_reason(self, anders):
        editor = scripted_editor(
            lambda t: t.replace('open:120', 'opne:120'),
            lambda t: t.replace('opne:120', 'open:45'),
        )
        assert main.edit_windows(anders, 'anders', run_editor=editor)
        assert "unknown mode 'opne'" in editor.shown[1]
        assert 'mon-fri 16-20 open:45' in to_spec(anders.get_windows('anders'))

    def test_gives_up_when_a_refused_file_is_left_unchanged(self, anders):
        editor = scripted_editor(lambda t: t.replace('open:120', 'opne:120'),
                                 lambda t: t)
        assert not main.edit_windows(anders, 'anders', run_editor=editor)
        assert to_spec(anders.get_windows('anders')) == to_spec(parse_spec(SPEC))

    def test_an_unchanged_file_stores_nothing(self, anders, capsys):
        assert not main.edit_windows(anders, 'anders', run_editor=scripted_editor(lambda t: t))
        assert 'No changes' in capsys.readouterr().out

    def test_an_emptied_file_cancels(self, anders):
        assert not main.edit_windows(anders, 'anders', run_editor=scripted_editor("# all gone\n"))
        assert to_spec(anders.get_windows('anders')) == to_spec(parse_spec(SPEC))

    def test_an_editor_failure_cancels(self, anders):
        assert not main.edit_windows(anders, 'anders', run_editor=scripted_editor(None))
        assert to_spec(anders.get_windows('anders')) == to_spec(parse_spec(SPEC))


def user_args(db, action, username, **extra):
    fields = {'db': db.db_path, 'action': action, 'username': username,
              'windows': None, 'preset': None, 'daily_total': None,
              'gaming_limit': None, 'weekday_start': None, 'weekday_end': None,
              'weekend_start': None, 'weekend_end': None}
    fields.update(extra)
    return argparse.Namespace(**fields)


class TestUserAdd:
    def test_a_new_user_starts_on_the_school_preset(self, db, root):
        main.cmd_user(user_args(db, 'add', 'kid'))
        assert to_spec(db.get_windows('kid')) == to_spec(for_user_default())

    def test_windows_given_are_stored(self, db, root):
        main.cmd_user(user_args(db, 'add', 'kid', windows=SPEC))
        assert to_spec(db.get_windows('kid')) == to_spec(parse_spec(SPEC))

    def test_an_existing_user_keeps_their_windows(self, db, root):
        db.set_user_limits('anders')
        db.set_windows('anders', parse_spec(SPEC))
        main.cmd_user(user_args(db, 'add', 'anders'))
        assert to_spec(db.get_windows('anders')) == to_spec(parse_spec(SPEC))

    def test_a_grid_flag_is_refused_and_adds_nobody(self, db, root, capsys):
        with pytest.raises(SystemExit):
            main.cmd_user(user_args(db, 'add', 'kid', gaming_limit=120))
        assert db.get_user_limits('kid') is None
        assert '--gaming-limit' in capsys.readouterr().err

    def test_an_invalid_spec_adds_nobody(self, db, root):
        with pytest.raises(SystemExit):
            main.cmd_user(user_args(db, 'add', 'kid', windows='mon-fri 16-20 opne'))
        assert db.get_user_limits('kid') is None


class TestScheduleImport:
    def write(self, tmp_path, data):
        path = tmp_path / 'windows.json'
        path.write_text(json.dumps(data))
        return argparse.Namespace(db=None, file=str(path))

    def test_imports_what_export_wrote(self, db, root, tmp_path, capsys):
        db.set_user_limits('anders')
        db.set_windows('anders', parse_spec(SPEC))
        main.cmd_schedule_export(argparse.Namespace(db=db.db_path, username='anders'))
        exported = json.loads(capsys.readouterr().out)

        other = ActivityDB(str(tmp_path / 'other.db'))
        args = self.write(tmp_path, exported)
        args.db = other.db_path
        main.cmd_schedule_import(args)
        assert to_spec(other.get_windows('anders')) == to_spec(parse_spec(SPEC))
        assert other.get_user_limits('anders') is not None

    def test_one_bad_entry_imports_nothing(self, db, root, tmp_path):
        args = self.write(tmp_path, {'anders': {'windows': SPEC},
                                     'kid': {'windows': 'mon-fri 16-20 opne'}})
        args.db = db.db_path
        with pytest.raises(SystemExit):
            main.cmd_schedule_import(args)
        assert db.get_windows('anders') == []

    def test_a_grid_export_is_refused(self, db, root, tmp_path, capsys):
        args = self.write(tmp_path, {'anders': {'schedule': '1' * 168}})
        args.db = db.db_path
        with pytest.raises(SystemExit):
            main.cmd_schedule_import(args)
        assert "no 'windows' spec" in capsys.readouterr().err


class TestWindowsShowMarker:
    def test_marks_now_only_in_todays_day_group(self, db, monkeypatch, capsys):
        # Tuesday 21:00. mon-fri 20-22 is listed under both day groups below,
        # since Tuesday's late evening differs from the other weekdays.
        class Tuesday(datetime):
            @classmethod
            def now(cls, tz=None):
                # The daemon keeps local wall-clock time, so naive is right.
                return datetime(2026, 12, 8, 21, 0)  # noqa: DTZ001

        monkeypatch.setattr(main, 'datetime', Tuesday)
        db.set_user_limits('anders')
        db.set_windows('anders', parse_spec(
            'mon-fri 0-20 restricted; mon-fri 20-22 open; '
            'mon,wed-fri 22-24 restricted; tue 22-24 open; sat-sun 0-24 restricted'))

        main.cmd_windows(argparse.Namespace(db=db.db_path, user='anders'))
        out = capsys.readouterr().out
        group, marked = None, []
        for line in out.splitlines():
            if line.startswith('  ') and not line.startswith('    '):
                group = line.strip()
            elif '← now' in line:
                marked.append(group)
        assert marked == ['tue']


class TestEditorFailures:
    def test_an_editor_that_is_not_installed_cancels(self, monkeypatch, capsys):
        monkeypatch.setenv('VISUAL', 'no-such-editor-here')
        assert main._run_editor("mon-fri 16-20 open\n") is None
        assert 'Cannot run no-such-editor-here' in capsys.readouterr().err

    def test_an_unparseable_editor_variable_cancels(self, monkeypatch, capsys):
        monkeypatch.setenv('VISUAL', 'nano "unbalanced')
        assert main._run_editor("mon-fri 16-20 open\n") is None
        assert 'Cannot read $VISUAL' in capsys.readouterr().err


class TestCommandLine:
    """The same commands, through the argument parser a person types into."""

    @pytest.fixture
    def two_users(self, db):
        for user in ('anders', 'kid'):
            db.set_user_limits(user)
            db.set_windows(user, parse_spec(SPEC))
        return db

    def test_show_names_one_user(self, two_users, monkeypatch, capsys):
        for argv in (['windows', 'show', 'kid'], ['schedule', 'view', 'kid'],
                     ['schedule', 'show', 'kid']):
            cli(monkeypatch, two_users, *argv)
            out = capsys.readouterr().out
            assert 'Windows for kid' in out
            assert 'Windows for anders' not in out, argv

    def test_show_with_no_user_lists_everyone(self, two_users, monkeypatch, capsys):
        cli(monkeypatch, two_users, 'windows')
        out = capsys.readouterr().out
        assert 'Windows for kid' in out and 'Windows for anders' in out

    def test_preset_flag_replaces_an_existing_users_windows(self, two_users, root, monkeypatch):
        cli(monkeypatch, two_users, 'user', 'add', 'kid', '--preset', 'school')
        assert to_spec(two_users.get_windows('kid')) == to_spec(for_user_default())

    def test_windows_flag_replaces_an_existing_users_windows(self, two_users, root, monkeypatch):
        cli(monkeypatch, two_users, 'user', 'add', 'kid', '--windows', 'all 16-20 open')
        assert to_spec(two_users.get_windows('kid')) == 'all 0-16 restricted; all 16-20 open; all 20-24 restricted'

    def test_windows_and_preset_together_are_refused(self, db, root, monkeypatch):
        with pytest.raises(SystemExit) as exit:
            cli(monkeypatch, db, 'user', 'add', 'kid', '--preset', 'school',
                '--windows', 'all 16-20 open')
        assert exit.value.code == 2
        assert db.get_user_limits('kid') is None

    def test_a_grid_flag_explains_itself(self, db, root, monkeypatch, capsys):
        with pytest.raises(SystemExit) as exit:
            cli(monkeypatch, db, 'user', 'add', 'kid', '--weekday-start', '16:00')
        assert exit.value.code == 1
        assert '--windows' in capsys.readouterr().err

    def test_an_empty_windows_flag_is_refused(self, db, root, monkeypatch):
        with pytest.raises(SystemExit):
            cli(monkeypatch, db, 'user', 'add', 'kid', '--windows', '')
        assert db.get_user_limits('kid') is None

    def test_a_name_with_no_account_is_refused(self, db, root, monkeypatch):
        with pytest.raises(SystemExit):
            cli(monkeypatch, db, 'user', 'add', 'ghost')
        assert db.get_user_limits('ghost') is None

    def test_re_adding_says_nothing_changed(self, two_users, root, monkeypatch, capsys):
        cli(monkeypatch, two_users, 'user', 'add', 'kid')
        assert 'windows unchanged' in capsys.readouterr().out


class TestImportAccounts:
    def import_file(self, tmp_path, db, data):
        path = tmp_path / 'windows.json'
        path.write_text(json.dumps(data))
        main.cmd_schedule_import(argparse.Namespace(db=db.db_path, file=str(path)))

    def test_a_name_with_no_account_imports_nothing(self, db, root, tmp_path, capsys):
        with pytest.raises(SystemExit):
            self.import_file(tmp_path, db, {'anders': {'windows': SPEC},
                                            'ghost': {'windows': SPEC}})
        assert db.get_windows('anders') == []
        assert 'ghost: no such account' in capsys.readouterr().err

    def test_an_empty_spec_imports_nothing(self, db, root, tmp_path):
        with pytest.raises(SystemExit):
            self.import_file(tmp_path, db, {'anders': {'windows': '  '}})
        assert db.get_user_limits('anders') is None


class Recorder:
    """Stands in for the router and the database calls enforcement makes."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append(name)


class TestWindowBoundary:
    """A restricted window ends a game that was already running when it began."""

    @pytest.fixture
    def daemon(self, db, monkeypatch):
        db.set_user_limits('kid')
        db.set_windows('kid', parse_spec('all 0-24 restricted'))
        d = ClaudeDaemon.__new__(ClaudeDaemon)
        d.db = db
        d.config = {'daemon': {'poll_interval': 30}}
        d.daemon_config = {'strict_grace_seconds': 0}
        d.router = Recorder()
        d.mode = 'strict'
        d.killed = []
        d._scan_all_processes = lambda user: None
        d._kill_process = lambda proc, user, notify=True, reason='': d.killed.append(proc.pid)
        d._find_gaming_processes = lambda user: [
            ProcessMatch(pid=4242, name='Minecraft', category='gaming', cmdline='java',
                         cpu_percent=80, session_id=d.session)]
        d.session = db.start_session('kid', 'Minecraft', 'gaming', 4242)
        monkeypatch.setattr(main.time, 'sleep', lambda s: None)
        return d

    def test_a_running_game_is_closed_when_the_window_restricts(self, daemon):
        running = ProcessMatch(pid=4242, name='Minecraft', category='gaming',
                               cmdline='java', cpu_percent=80, session_id=daemon.session)
        daemon.active_games = {'kid': {4242: running}}

        daemon._process_user('kid')

        assert daemon.killed == [4242]
        assert 'outside_hours' in daemon.router.calls
        assert 'grace_period' in daemon.router.calls
        assert daemon.active_games['kid'] == {}
        with get_connection(daemon.db.db_path) as conn:
            reason = conn.execute("SELECT end_reason FROM sessions WHERE id = ?",
                                  (daemon.session,)).fetchone()[0]
        assert reason == 'enforced'

    def test_a_new_launch_is_closed_too(self, daemon):
        daemon.active_games = {'kid': {}}
        daemon._process_user('kid')
        assert daemon.killed == [4242]
