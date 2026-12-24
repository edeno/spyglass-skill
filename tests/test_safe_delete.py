r"""Tests for skills/spyglass/scripts/safe_delete.py against a real MySQL server.

The helpers guard irreversible deletes, and the faults they catch are in how
DataJoint reads MySQL's foreign-key errors, so a fake database can't test them.
Use a throwaway server: the fixture refuses one that already holds schemas.

    docker run -d --rm --name safe-delete-test -e MYSQL_ROOT_PASSWORD=tutorial \
        -p 127.0.0.1:3399:3306 datajoint/mysql:8.0
    # wait until `docker ps` shows (healthy)
    SAFE_DELETE_MYSQL=127.0.0.1:3399 \
        uvx --with "datajoint>=0.14.5,<2" --with "setuptools<81" pytest tests/test_safe_delete.py
    docker stop safe-delete-test

Without SAFE_DELETE_MYSQL every test is skipped, or fails if CI is set.

The tables copy the shape of a Spyglass merge table: two sources, a master with
one part per source, and results computed from the master. Two custom tables,
one below the other, live in a schema this session hasn't loaded.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/spyglass/scripts"
SERVER = os.environ.get("SAFE_DELETE_MYSQL")
SYSTEM_SCHEMAS = {"information_schema", "mysql", "performance_schema", "sys"}

if os.environ.get("CI") and not SERVER:
    raise RuntimeError("SAFE_DELETE_MYSQL is not set, so CI would skip every test here")
pytestmark = pytest.mark.skipif(not SERVER, reason="SAFE_DELETE_MYSQL is not set")

# Spyglass passes this for every table but parts (CautiousDeleteMixin.cautious_delete).
SPYGLASS = {"force_masters": True}


@pytest.fixture(scope="module")
def dj():
    """DataJoint, connected to the throwaway server."""
    import datajoint as dj

    host, port = SERVER.split(":")
    dj.config["database.host"] = host
    dj.config["database.port"] = int(port)
    dj.config["database.user"] = "root"
    dj.config["database.password"] = "tutorial"
    dj.config["database.use_tls"] = None
    conn = dj.conn()
    found = {row[0] for row in conn.query("SHOW DATABASES")} - SYSTEM_SCHEMAS
    if found:
        pytest.exit(f"{SERVER} is not empty, so it may not be a test server: {found}", 1)
    return dj


@pytest.fixture(scope="module")
def helpers(dj):
    sys.path.append(str(SCRIPTS))
    import safe_delete

    yield safe_delete
    sys.path.remove(str(SCRIPTS))


def _declare(dj):
    """Create the schemas and fill them; return the tables by name."""
    main, other = dj.Schema("sd"), dj.Schema("sd_other")

    @main
    class Session(dj.Manual):
        definition = "session: varchar(8)"

    @main
    class SortA(dj.Manual):
        definition = "-> Session"

    @main
    class SortB(dj.Manual):
        definition = "-> Session"

    @main
    class Output(dj.Manual):
        definition = """
        merge_id: int
        ---
        source: varchar(8)
        """

        class SortA(dj.Part):
            definition = """
            -> master
            ---
            -> SortA
            """

        class SortB(dj.Part):
            definition = """
            -> master
            ---
            -> SortB
            """

    @main
    class Decode(dj.Manual):
        definition = "-> Output"

    @main
    class Event(dj.Manual):
        definition = """
        name: varchar(8)
        event_id: int
        """

    @main
    class Pair(dj.Manual):
        definition = """
        -> Event.proj(other_event="event_id")
        pair_id: int
        """

    @other
    class Custom(dj.Manual):
        definition = "-> Decode"

    # DataJoint finds direct children of a loaded schema by itself, but not this.
    @other
    class Report(dj.Manual):
        definition = "-> Custom"

    # "one" and "two" have one sort each, "both" has one of each kind.
    Session.insert([("one",), ("two",), ("both",)])
    SortA.insert([("one",), ("both",)])
    SortB.insert([("two",), ("both",)])
    Output.insert([(1, "SortA"), (2, "SortB"), (3, "SortA"), (4, "SortB")])
    Output.SortA.insert([(1, "one"), (3, "both")])
    Output.SortB.insert([(2, "two"), (4, "both")])
    Decode.insert([(1,), (2,), (3,), (4,)])
    Custom.insert([(1,), (2,), (3,), (4,)])
    Report.insert([(1,), (2,), (3,), (4,)])
    Event.insert([("x", 1), ("x", 2), ("x", 3)])
    Pair.insert([("x", event, pair) for event in (1, 2, 3) for pair in (1, 2)])
    return SimpleNamespace(
        Session=Session, SortA=SortA, SortB=SortB, Output=Output, Decode=Decode,
        Event=Event, Pair=Pair, Custom=Custom, Report=Report,
    )


@pytest.fixture
def tables(dj):
    logging.getLogger("datajoint").setLevel("WARNING")  # checked_delete has to raise it
    tables = _declare(dj)
    # Forget the second schema, as in a session that never imported it.
    conn = dj.conn()
    conn.schemas.pop("sd_other")
    conn.dependencies.clear()
    yield tables
    if conn.in_transaction:
        conn.cancel_transaction()
    for name in ("sd_other", "sd"):
        conn.query(f"DROP DATABASE `{name}`")
        conn.schemas.pop(name, None)
    conn.dependencies.clear()


@pytest.fixture
def answer(monkeypatch, helpers):
    """Set the reply to DataJoint's commit prompt; returns the prompts shown."""

    def set_answer(reply):
        prompts = []

        def user_choice(prompt, *args, **kwargs):
            prompts.append(prompt)
            if isinstance(reply, BaseException):
                raise reply
            return reply

        monkeypatch.setattr(helpers, "user_choice", user_choice)
        return prompts

    return set_answer


def _contents(tables):
    """Every row of every table, as {table name: set of keys}."""
    return {
        name: {tuple(row.values()) for row in table.fetch("KEY")}
        for name, table in {
            "Session": tables.Session(), "SortA": tables.SortA(), "SortB": tables.SortB(),
            "Output": tables.Output(), "Output.SortA": tables.Output.SortA(),
            "Output.SortB": tables.Output.SortB(), "Decode": tables.Decode(),
            "Custom": tables.Custom(), "Report": tables.Report(),
            "Event": tables.Event(), "Pair": tables.Pair(),
        }.items()
    }


def _like_spyglass(tables, cleanup):
    """Session with a delete shaped like CautiousDeleteMixin.cautious_delete."""

    class Session(tables.Session):
        def delete(self, *args, **kwargs):
            if len(self) == 0:
                return
            super().delete(*args, force_masters=True, **kwargs)
            cleanup()  # removes unused files, lab-wide

    return Session


def _connect(dj, user, password):
    host, port = SERVER.split(":")
    return dj.Connection(host, user, password, port=int(port))


def _counts(preview):
    return {name.replace("`", ""): len(rows) for name, rows in preview.items()}


# --- preview_delete ---------------------------------------------------------


def test_preview_follows_the_merge_master_into_an_unloaded_schema(helpers, tables):
    before = _contents(tables)
    preview = helpers.preview_delete(tables.Session & {"session": "one"})
    assert _counts(preview) == {
        "sd.session": 1, "sd.sort_a": 1, "sd.output__sort_a": 1, "sd.output": 1,
        "sd.decode": 1, "sd_other.custom": 1, "sd_other.report": 1,
    }
    assert preview[tables.Output.full_table_name] == [{"merge_id": 1}]
    assert _contents(tables) == before


def test_preview_counts_both_sources_of_one_session(helpers, tables):
    preview = helpers.preview_delete(tables.Session & {"session": "both"})
    counts = _counts(preview)
    assert (counts["sd.output"], counts["sd.decode"], counts["sd_other.report"]) == (2, 2, 2)


def test_preview_of_a_part_row_includes_its_master(helpers, tables):
    preview = helpers.preview_delete(tables.Output.SortA & {"merge_id": 1})
    assert _counts(preview) == {
        "sd.output__sort_a": 1, "sd.output": 1, "sd.decode": 1,
        "sd_other.custom": 1, "sd_other.report": 1,
    }


def test_preview_follows_a_renamed_key(helpers, tables):
    preview = helpers.preview_delete(tables.Event & {"name": "x", "event_id": 1})
    assert preview[tables.Pair.full_table_name] == [
        {"name": "x", "other_event": 1, "pair_id": 1},
        {"name": "x", "other_event": 1, "pair_id": 2},
    ]


def test_preview_of_no_rows_is_empty(helpers, tables):
    assert helpers.preview_delete(tables.Session & {"session": "none"}) == {}


def test_preview_uses_the_connection_of_the_target(dj, helpers, tables):
    conn = _connect(dj, "root", "tutorial")
    target = dj.FreeTable(conn, tables.Session.full_table_name) & {"session": "one"}
    assert _counts(helpers.preview_delete(target))["sd_other.report"] == 1


def test_preview_only_reads(dj, helpers, tables, monkeypatch):
    conn, statements = dj.conn(), []
    query = conn.query

    def record(sql, *args, **kwargs):
        statements.append(sql.split()[0].upper())
        return query(sql, *args, **kwargs)

    monkeypatch.setattr(conn, "query", record)
    helpers.preview_delete(tables.Session & {"session": "one"})
    assert set(statements) == {"SELECT", "SHOW"}


# --- checked_delete ---------------------------------------------------------


def test_yes_removes_exactly_the_previewed_rows(helpers, tables, answer):
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)

    assert prompts == ["Commit deletes?"]
    assert _contents(tables) == {
        **before,
        "Session": {("two",), ("both",)}, "SortA": {("both",)},
        "Output": {(2,), (3,), (4,)}, "Output.SortA": {(3,)},
        "Decode": {(2,), (3,), (4,)}, "Custom": {(2,), (3,), (4,)},
        "Report": {(2,), (3,), (4,)},
    }


def test_no_keeps_every_row_and_file(helpers, tables, answer):
    """It raises, so that code after it, such as a re-ingestion, doesn't run."""
    answer("no")
    before, cleanups = _contents(tables), []
    Session = _like_spyglass(tables, lambda: cleanups.append(1))
    target = Session & {"session": "one"}
    with pytest.raises(RuntimeError, match="Nothing was deleted. The answer was no"):
        helpers.checked_delete(target, helpers.preview_delete(target))
    assert _contents(tables) == before
    assert cleanups == []


def test_enter_at_the_prompt_means_no(helpers, tables, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    with pytest.raises(RuntimeError, match="The answer was no"):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert _contents(tables) == before


@pytest.mark.parametrize("error", [OSError("disk"), KeyboardInterrupt()])
def test_error_after_the_commit_says_rows_may_be_gone(helpers, tables, answer, error):
    answer("yes")

    def cleanup():
        raise error

    target = _like_spyglass(tables, cleanup) & {"session": "one"}
    with pytest.raises(RuntimeError, match="rows are probably gone") as caught:
        helpers.checked_delete(target, helpers.preview_delete(target))
    assert caught.value.__cause__ is error
    assert "Nothing was deleted" not in str(caught.value)
    assert ("one",) not in _contents(tables)["Session"]


@pytest.mark.parametrize(
    "option", [{"transaction": False}, {"safemode": False}, {"dry_run": True}, {"force": True}]
)
def test_options_that_would_bypass_the_check_are_refused(helpers, tables, answer, option):
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Event & {"name": "x", "event_id": 1}
    with pytest.raises(ValueError, match=f"Nothing was deleted.*{next(iter(option))}"):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS, **option)
    assert prompts == []
    assert _contents(tables) == before


def test_open_transaction_is_refused_and_kept(dj, helpers, tables, answer):
    prompts = answer("yes")
    target = tables.Session & {"session": "one"}
    preview = helpers.preview_delete(target)
    conn = dj.conn()
    conn.start_transaction()
    tables.Session.insert1(("mine",))
    with pytest.raises(RuntimeError, match="Nothing was deleted.*open transaction"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert conn.in_transaction
    conn.commit_transaction()
    assert _contents(tables)["Session"] == {("one",), ("two",), ("both",), ("mine",)}


def test_rows_changed_since_the_preview(helpers, tables, answer):
    prompts = answer("yes")
    target = tables.Session & {"session": "one"}
    preview = helpers.preview_delete(target)
    tables.Output.insert1((5, "SortA"))
    tables.Output.SortA.insert1((5, "one"))
    before = _contents(tables)
    with pytest.raises(RuntimeError, match="The rows changed since the preview"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_rows_gone_since_the_preview(helpers, tables, answer):
    prompts = answer("yes")
    target = tables.Session & {"session": "one"}
    preview = helpers.preview_delete(target)
    (tables.Report & {"merge_id": 1}).delete_quick()
    before = _contents(tables)
    with pytest.raises(RuntimeError, match="The rows changed since the preview"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_a_replaced_row_counts_as_changed(helpers, tables, answer):
    """Same number of rows, different row."""
    answer("yes")
    target = tables.Decode & "merge_id < 2"
    preview = helpers.preview_delete(target)
    tables.Report.delete_quick()
    tables.Custom.delete_quick()
    (tables.Decode & {"merge_id": 1}).delete_quick()
    tables.Output.insert1((0, "SortA"))
    tables.Decode.insert1((0,))
    tables.Custom.insert1((0,))
    tables.Report.insert1((0,))
    before = _contents(tables)
    with pytest.raises(RuntimeError, match="The rows changed since the preview"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert _contents(tables) == before


def test_merge_table_reached_twice_is_undone(helpers, tables, answer):
    """DataJoint would leave merge entry 3 or 4 behind (docs/upstream-spyglass-bugs.md #38)."""
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Session & {"session": "both"}
    with pytest.raises(RuntimeError, match=r"`sd`.`output`: 1 rows, preview 2"):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_merge_table_reached_twice_can_be_deleted_by_source(helpers, tables, answer):
    """The steps in destructive_operations.md, 'Merge tables reached more than once'."""
    answer("yes")
    target = tables.Session() & {"session": "both"}
    preview = helpers.preview_delete(target)
    original, original_target = preview, tables.Session() & target.fetch("KEY")
    for source in (tables.SortA, tables.SortB):
        target = source() & original[source.full_table_name]
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    target = original_target
    helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)

    after = _contents(tables)
    assert after["Session"] == {("one",), ("two",)}
    assert after["Output"] == after["Decode"] == after["Report"] == {(1,), (2,)}


def test_extra_rows_from_a_renamed_key_are_undone(helpers, tables, answer):
    """DataJoint would take all six pairs, not two (docs/upstream-spyglass-bugs.md #37)."""
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Event & {"name": "x", "event_id": 1}
    with pytest.raises(RuntimeError, match=r"`sd`.`pair`: 6 rows, preview 2"):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_unrecognized_log_message_is_undone(dj, helpers, tables, answer, monkeypatch):
    """If DataJoint rewords "Deleting N rows from", no row is counted."""
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    preview = helpers.preview_delete(target)
    log = logging.getLogger("datajoint")
    reworded = SimpleNamespace(info=lambda m: log.info(m.replace("Deleting", "Removed")))
    monkeypatch.setattr(dj.table, "logger", reworded)
    with pytest.raises(RuntimeError, match="`sd`.`session`: 0 rows, preview 1"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_table_missing_from_the_preview_is_undone(helpers, tables, answer, monkeypatch):
    prompts = answer("yes")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    preview = helpers.preview_delete(target)
    del preview[tables.Report.full_table_name]
    monkeypatch.setattr(helpers, "preview_delete", lambda target: preview)
    with pytest.raises(RuntimeError, match="`sd_other`.`report`: 1 rows, preview 0"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert _contents(tables) == before


def test_row_linked_twice_to_the_target(dj, helpers, tables, answer):
    """One interval used for encoding in one decode and for decoding in another."""
    schema = dj.Schema("sd")

    @schema
    class Interval(dj.Manual):
        definition = "i: int"

    @schema
    class Run(dj.Manual):
        definition = """
        -> Interval.proj(encoding="i")
        -> Interval.proj(decoding="i")
        """

    @schema
    class Merge(dj.Manual):
        definition = "merge_id: int"

        class Run(dj.Part):
            definition = """
            -> master
            ---
            -> Run
            """

    Interval.insert([(1,), (2,), (3,)])
    Run.insert([(1, 2), (3, 1)])
    Merge.insert([(1,), (2,)])
    Merge.Run.insert([(1, 1, 2), (2, 3, 1)])
    prompts = answer("yes")
    target = Interval & {"i": 1}
    preview = helpers.preview_delete(target)
    assert {tuple(k.values()) for k in preview[Run.full_table_name]} == {(1, 2), (3, 1)}
    with pytest.raises(RuntimeError, match="`sd`.`merge`: 1 rows, preview 2") as caught:
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert "`run`" not in str(caught.value)  # removed in two passes, counted together
    assert prompts == []
    assert len(Interval()) == 3 and len(Run()) == len(Merge()) == 2


def test_wrong_rows_with_the_right_count_are_undone(dj, helpers, tables, answer):
    """Both DataJoint bugs at once: one merge entry too few and one too many."""
    schema = dj.Schema("sd")

    @schema
    class Epoch(dj.Manual):
        definition = """
        name: varchar(8)
        eid: int
        """

    @schema
    class Mix(dj.Manual):
        definition = "mid: int"

        class A(dj.Part):
            definition = """
            -> master
            ---
            -> Epoch.proj(other="eid")
            """

        class B(dj.Part):
            definition = """
            -> master
            ---
            -> Epoch
            """

    Epoch.insert([("x", 1), ("x", 3), ("y", 9)])
    Mix.insert([(1,), (2,), (3,)])
    Mix.A.insert([(1, "x", 1), (3, "x", 3), (2, "y", 9)])
    Mix.B.insert([(2, "x", 1)])
    prompts = answer("yes")
    target = Epoch & {"name": "x", "eid": 1}
    preview = helpers.preview_delete(target)
    with pytest.raises(RuntimeError, match="Nothing was deleted"):
        helpers.checked_delete(target, preview, **SPYGLASS)
    assert prompts == []
    assert set(Mix.fetch("mid")) == {1, 2, 3}


def test_rows_in_a_schema_the_account_cannot_see(dj, helpers, tables, answer):
    root, prompts = dj.conn(), answer("yes")
    before = _contents(tables)
    root.query("CREATE USER 'limited'@'%%' IDENTIFIED BY 'limited'")
    try:
        root.query("GRANT ALL ON `sd`.* TO 'limited'@'%%'")
        conn = _connect(dj, "limited", "limited")
        target = dj.FreeTable(conn, tables.Session.full_table_name) & {"session": "one"}
        preview = helpers.preview_delete(target)
        assert "sd_other.custom" not in _counts(preview)
        with pytest.raises(dj.DataJointError):
            helpers.checked_delete(target, preview, **SPYGLASS)
    finally:
        root.query("DROP USER 'limited'@'%%'")
    assert prompts == []
    assert _contents(tables) == before


def test_empty_target_is_an_error(helpers, tables, answer):
    prompts = answer("yes")
    target = tables.Session & {"session": "none"}
    with pytest.raises(RuntimeError, match="The target came up empty"):
        helpers.checked_delete(target, {}, **SPYGLASS)
    assert prompts == []


def test_delete_that_never_asks_is_an_error(helpers, tables, answer):
    """Spyglass returns early when the target is empty."""
    prompts = answer("yes")
    target = _like_spyglass(tables, lambda: None) & {"session": "none"}
    with pytest.raises(RuntimeError, match="never asked"):
        helpers.checked_delete(target, {})
    assert prompts == []


@pytest.mark.parametrize("reply", [KeyboardInterrupt(), EOFError()])
def test_interrupted_prompt_restores_everything(dj, helpers, tables, answer, reply):
    """Ctrl-C, or a session with no terminal."""
    answer(reply)
    before = _contents(tables)
    log = logging.getLogger("datajoint")
    state = (log.level, list(log.handlers), dj.table.user_choice)
    target = tables.Session & {"session": "one"}
    with pytest.raises(type(reply)):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert not dj.conn().in_transaction
    assert _contents(tables) == before
    assert (log.level, list(log.handlers), dj.table.user_choice) == state


def test_safemode_off_still_asks(dj, helpers, tables, answer):
    prompts = answer("no")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    with dj.config(safemode=False), pytest.raises(RuntimeError, match="The answer was no"):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert prompts == ["Commit deletes?"]
    assert _contents(tables) == before
