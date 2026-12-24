"""Tests for skills/spyglass/scripts/safe_delete.py against a real MySQL server.

The helpers guard irreversible deletes, and the faults they catch are in how
DataJoint reads MySQL's foreign-key errors, so a fake database can't test them.
Use a throwaway server: the fixture refuses one that already holds schemas.

    docker run -d --rm --name safe-delete-test -e MYSQL_ROOT_PASSWORD=tutorial \\
        -p 127.0.0.1:3399:3306 datajoint/mysql:8.0
    SAFE_DELETE_MYSQL=127.0.0.1:3399 \\
        uvx --with "datajoint>=0.14.5,<2" --with "setuptools<81" pytest tests/test_safe_delete.py

Without SAFE_DELETE_MYSQL every test is skipped.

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

pytestmark = pytest.mark.skipif(not SERVER, reason="SAFE_DELETE_MYSQL is not set")

# Spyglass's delete always passes force_masters=True (CautiousDeleteMixin.cautious_delete).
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
    dj.config["loglevel"] = "WARNING"  # so checked_delete has to raise it itself
    logging.getLogger("datajoint").setLevel("WARNING")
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


def test_no_keeps_every_row(helpers, tables, answer):
    answer("no")
    before = _contents(tables)
    target = tables.Session & {"session": "one"}
    helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert _contents(tables) == before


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


def test_empty_target_is_an_error(helpers, tables, answer):
    prompts = answer("yes")
    target = tables.Session & {"session": "none"}
    with pytest.raises(RuntimeError, match="The target came up empty"):
        helpers.checked_delete(target, {}, **SPYGLASS)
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
    with dj.config(safemode=False):
        helpers.checked_delete(target, helpers.preview_delete(target), **SPYGLASS)
    assert prompts == ["Commit deletes?"]
    assert _contents(tables) == before
