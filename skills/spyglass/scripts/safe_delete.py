"""Preview a DataJoint delete, then run it only if it removes the same rows.

Import this into the Python session that will do the delete; it is not a
command, because the target and the approved preview are live objects:

    import sys
    sys.path.append("<skill directory>/scripts")
    from safe_delete import checked_delete, preview_delete

    preview = preview_delete(target)      # only reads; show it to the user
    checked_delete(target, preview)       # after they confirm

The full workflow is in references/destructive_operations.md.

Needs Python 3.9+ and DataJoint 0.14.x. ``checked_delete`` relies on two
internals of ``datajoint/table.py``: ``Table.delete`` removes rows through
``delete_quick`` and asks through ``user_choice``. If either changes, it stops
with an error and nothing is deleted.
"""

from __future__ import annotations

from collections import Counter
from functools import cache
from unittest import mock

import datajoint as dj
from datajoint.utils import get_master, user_choice

# Others, such as transaction=False, would skip the comparison or the prompt.
ALLOWED_OPTIONS = {"force_permission", "force_masters", "force_parts"}


def preview_delete(target) -> dict[str, list[dict]]:
    """Find the rows that deleting ``target`` should remove. Only reads.

    Goes on through part tables to their masters, such as merge entries, and
    covers every schema this account can read, loaded or not.

    Parameters
    ----------
    target : dj.Table
        The restricted table to delete from.

    Returns
    -------
    dict[str, list[dict]]
        Primary keys of the affected rows, by full table name. Tables without
        affected rows are left out.
    """
    conn = target.connection
    # Include custom and colleagues' schemas.
    for name in set(dj.list_schemas(conn)) - set(conn.schemas):
        dj.Schema(name, connection=conn, create_schema=False, create_tables=False)
    conn.dependencies.load(force=True)
    free_table = cache(lambda name: dj.FreeTable(conn, name))  # headings are slow to load
    found, todo = {}, [(target.full_table_name, target.fetch("KEY"))]
    master = get_master(target.full_table_name)
    if master:  # Spyglass deletes a part from its master
        start = free_table(master) & target.restriction
        todo.append((master, start.fetch("KEY")))
    while todo:
        name, keys = todo.pop()
        seen = found.setdefault(name, {})
        new = {tuple(k.values()): k for k in keys if tuple(k.values()) not in seen}
        if not new:
            continue
        seen.update(new)
        table = free_table(name) & list(new.values())
        for child, fk in table.children(foreign_key_info=True):
            renamed = {c: p for c, p in fk["attr_map"].items() if c != p}
            rows = free_table(child) & table.proj(**renamed)
            todo.append((child, rows.fetch("KEY")))
            master = get_master(child)
            if master:  # a part row takes its master, e.g. a merge entry
                above = free_table(master) & rows.proj()
                todo.append((master, above.fetch("KEY")))
    return {name: list(rows.values()) for name, rows in found.items() if rows}


def checked_delete(target, preview: dict[str, list[dict]], **options) -> None:
    """Run ``target.delete(**options)``, but undo it unless it matches the preview.

    DataJoint's cascade can remove more or fewer rows than it should. Before it
    asks ``Commit deletes?``, this checks that every previewed row is gone and
    that each table lost as many rows as previewed. Needs an interactive session
    for that prompt.

    Returning means the rows were deleted; anything else raises. Rows that
    someone else swaps while this runs can still go unnoticed.

    Parameters
    ----------
    target : dj.Table
        The restricted table the preview was made from.
    preview : dict[str, list[dict]]
        What ``preview_delete(target)`` returned and the user approved.
    **options
        Passed to ``target.delete``: ``force_permission``, ``force_masters`` or
        ``force_parts``. Others are refused.

    Raises
    ------
    ValueError
        An option is not allowed. Nothing was deleted.
    RuntimeError
        The message says which: nothing was deleted (the answer was no, a
        transaction was open, or the rows don't match the preview), the delete
        never asked, or it failed after the user answered yes, when the rows are
        probably gone.

    Errors from before the prompt's answer, such as ``PermissionError`` or
    Ctrl-C, are passed on. Nothing was deleted then either.
    """
    conn = target.connection
    if refused := sorted(set(options) - ALLOWED_OPTIONS):
        raise ValueError(f"Nothing was deleted. Options not allowed: {', '.join(refused)}")
    if conn.in_transaction:  # the cleanup below would undo the caller's writes
        raise RuntimeError(
            "Nothing was deleted. This connection has an open transaction. Commit "
            "or cancel it, then preview again."
        )

    def as_sets(found):
        return {name: {tuple(k.values()) for k in keys} for name, keys in found.items()}

    if as_sets(preview_delete(target)) != as_sets(preview):
        raise RuntimeError("Nothing was deleted. The rows changed since the preview.")
    expected = Counter({name: len(keys) for name, keys in preview.items()})
    removed, first, answer = Counter(), None, None
    delete_quick = dj.Table.delete_quick

    def delete_and_count(table, get_count=False):
        nonlocal first
        if first is None:  # the target, or its master if the target is a part
            first = table
        count = delete_quick(table, get_count=True)
        removed[table.full_table_name] += count
        if table is first and count == 0:  # DataJoint would end without asking
            raise RuntimeError("Nothing was deleted. The target came up empty.")
        return count

    def compare_then_ask(*args, **kwargs):
        nonlocal answer
        wrong = [
            f"{name}: {removed[name]} rows, preview {expected[name]}"
            for name in expected | removed
            if removed[name] != expected[name]
        ]
        if not wrong:  # equal counts can still be the wrong rows
            wrong = [
                f"{name}: {left} previewed rows not removed"
                for name, keys in preview.items()
                if (left := len(dj.FreeTable(conn, name) & keys))
            ]
        if wrong:
            raise RuntimeError("Nothing was deleted. " + "; ".join(wrong))
        answer = user_choice(*args, **kwargs)
        if answer != "yes":  # raising also skips Spyglass's file cleanup
            raise RuntimeError("Nothing was deleted. The answer was no.")
        return answer

    counting = mock.patch.object(dj.Table, "delete_quick", delete_and_count)
    asking = mock.patch("datajoint.table.user_choice", compare_then_ask)
    try:
        with counting, asking:
            target.delete(safemode=True, **options)
    except BaseException as error:
        if answer == "yes":
            raise RuntimeError(
                f"The delete failed after you answered yes ({error!r}). The rows are "
                "probably gone, and the file cleanup may be unfinished. Check both."
            ) from error
        raise
    finally:  # also after Ctrl-C at the prompt
        if conn.in_transaction:
            conn.cancel_transaction()
    if answer is None:
        raise RuntimeError(
            "The delete never asked for confirmation, so nothing was compared. "
            "The target may be empty. Check whether its rows are still there."
        )
