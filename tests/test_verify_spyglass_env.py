"""Tests for scripts/verify_spyglass_env.py.

Checks are driven through a fake ``datajoint`` module and small ``spyglass``
packages written to ``tmp_path``, so no real environment or database is used.

Coverage priorities:
- Each check returns a well-formed ``CheckResult`` with the right
  status on each branch.
- ``dj_connection``'s timeout path actually terminates within the
  configured window (the leak-equivalent here is a hang).
- CLI contract: exit codes, ``--check`` filter, ``--strict``,
  ``--json`` payload shape, unknown-check error.
- A broken Spyglass or a crashing check does not hide the other results,
  and no check creates directories in the user's base.
- ``version_pins`` flags drift as warn, not fail (drift is noisy).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "skills/spyglass/scripts/verify_spyglass_env.py"


@pytest.fixture(scope="session")
def verify_module():
    """Import verify_spyglass_env as a module for direct API tests.

    We register the module in ``sys.modules`` BEFORE ``exec_module``
    because the script uses ``@dataclass``, which later reads
    ``sys.modules[cls.__module__].__dict__`` during type resolution.
    Without the registration, that lookup returns ``None`` and the
    whole module crashes on first access.
    """
    spec = importlib.util.spec_from_file_location(
        "verify_spyglass_env", SCRIPT_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_spyglass_env"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dj_custom(monkeypatch):
    """Fake datajoint whose ``config["custom"]`` is the returned dict.

    Also clears directory variables inherited from the developer's shell.
    """
    custom: dict = {"spyglass_dirs": {}}
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": custom}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    for name in list(os.environ):
        if name.startswith("SPYGLASS_"):
            monkeypatch.delenv(name)
    return custom


@pytest.fixture
def install_spyglass(tmp_path, monkeypatch):
    """Return a function that writes a ``spyglass`` package and its deps.

    It is importable here and, through PYTHONPATH, in child interpreters.
    """
    site = tmp_path / "site"

    def install(init: str = "", subdirs: dict | None = None) -> Path:
        package = site / "spyglass"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(init)
        if subdirs:
            (package / "directory_schema.json").write_text(
                json.dumps({"directory_schema": {"spyglass": subdirs}})
            )
        (site / "datajoint.py").write_text("config = {'custom': None}\n")
        monkeypatch.syspath_prepend(str(site))
        monkeypatch.setenv("PYTHONPATH", str(site))
        monkeypatch.delitem(sys.modules, "spyglass", raising=False)
        return package

    return install


# ---------------------------------------------------------------------------
# _test_writable helper
# ---------------------------------------------------------------------------


def test_test_writable_ok_on_tmp_path(verify_module, tmp_path):
    ok, reason = verify_module._test_writable(tmp_path)
    assert ok is True
    assert reason == ""


def test_test_writable_fails_on_nonexistent_path(verify_module, tmp_path):
    ok, reason = verify_module._test_writable(tmp_path / "does-not-exist")
    assert ok is False
    # Reason is an exception class name — we don't care which exactly,
    # just that it's non-empty.
    assert reason


# ---------------------------------------------------------------------------
# _resolve_base_dir
# ---------------------------------------------------------------------------


def test_resolve_base_dir_prefers_dj_config(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {"spyglass_dirs": {"base": "/from/dj/config"}}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    monkeypatch.setenv("SPYGLASS_BASE_DIR", "/from/env")
    base, source = verify_module._resolve_base_dir()
    assert base == "/from/dj/config"
    assert source == "dj.config"


def test_resolve_base_dir_falls_back_to_env(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    monkeypatch.setenv("SPYGLASS_BASE_DIR", "/from/env")
    base, source = verify_module._resolve_base_dir()
    assert base == "/from/env"
    assert source == "env var SPYGLASS_BASE_DIR"


def test_resolve_base_dir_returns_none_when_unset(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    monkeypatch.delenv("SPYGLASS_BASE_DIR", raising=False)
    base, source = verify_module._resolve_base_dir()
    assert base is None
    assert source is None


# ---------------------------------------------------------------------------
# check_dj_config_loaded
# ---------------------------------------------------------------------------


def test_check_dj_config_skips_when_datajoint_missing(verify_module, monkeypatch):
    # Remove any cached datajoint so the import fails cleanly.
    monkeypatch.setitem(sys.modules, "datajoint", None)
    result = verify_module.check_dj_config_loaded()
    assert result.status == "skip"
    assert "datajoint" in result.message.lower()


@pytest.mark.parametrize("check", ["check_dj_config_loaded", "check_dj_connection"])
def test_datajoint_that_does_not_import_is_a_failure(
    verify_module, monkeypatch, tmp_path, check
):
    """A missing dependency is not "datajoint not installed"."""
    (tmp_path / "datajoint.py").write_text("import no_such_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "datajoint", raising=False)
    result = getattr(verify_module, check)()
    assert result.status == "fail"
    assert "no_such_dependency" in result.message


def test_check_dj_config_does_not_print_a_url_host(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"database.host": "mysql://u:hunter2@db", "database.user": "u"}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_config_loaded()
    assert result.status == "fail"
    assert "hunter2" not in result.message + str(result.evidence)


def test_check_dj_config_fails_when_host_missing(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"database.user": "testuser"}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_config_loaded()
    assert result.status == "fail"
    assert result.evidence["host_set"] is False
    assert result.evidence["user_set"] is True


def test_check_dj_config_ok_when_both_set(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"database.host": "db.example.test", "database.user": "testuser"}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_config_loaded()
    assert result.status == "ok"
    assert result.evidence == {"host": "db.example.test", "user": "testuser"}


# ---------------------------------------------------------------------------
# check_spyglass_importable
# ---------------------------------------------------------------------------


def test_check_spyglass_importable_skips_when_missing(verify_module, monkeypatch):
    monkeypatch.setitem(sys.modules, "spyglass", None)
    result = verify_module.check_spyglass_importable()
    assert result.status == "skip"


# Like the real package: the import creates the configured directories.
_CREATES_DIRS = """
import os, datajoint
base = datajoint.config["custom"]["spyglass_dirs"]["base"]
raw = os.environ.get("SPYGLASS_RAW_DIR") or os.path.join(base, "raw")
os.makedirs(raw, exist_ok=True)
for key in ("dlc_dirs", "moseq_dirs", "kachery_dirs"):
    for path in datajoint.config["custom"].get(key, {}).values():
        os.makedirs(path, exist_ok=True)
__version__ = "0.5.5"
"""


def test_check_spyglass_importable_ok(verify_module, install_spyglass):
    package = install_spyglass(_CREATES_DIRS)
    result = verify_module.check_spyglass_importable()
    assert result.status == "ok", result.message
    assert result.evidence == {"version": "0.5.5", "path": str(package)}


def test_import_check_does_not_create_configured_dirs(
    verify_module, install_spyglass, monkeypatch, tmp_path
):
    """A mistyped base directory must still be missing after the check."""
    package = install_spyglass(_CREATES_DIRS)
    custom = {
        key: {"base": str(tmp_path / f"typo_{key}")}
        for key in ("dlc_dirs", "moseq_dirs", "kachery_dirs")
    }
    (package.parent / "datajoint.py").write_text(f"config = {{'custom': {custom!r}}}\n")
    monkeypatch.setenv("SPYGLASS_BASE_DIR", str(tmp_path / "typo"))
    monkeypatch.setenv("SPYGLASS_RAW_DIR", str(tmp_path / "typo_raw"))
    assert verify_module.check_spyglass_importable().status == "ok"
    assert not list(tmp_path.glob("typo*"))


def test_import_check_reports_the_error_line(verify_module, install_spyglass):
    install_spyglass("import json\njson.WaveformExtractor\n")
    result = verify_module.check_spyglass_importable()
    assert result.status == "fail"
    assert "AttributeError" in result.message
    assert "WaveformExtractor" in result.message


def test_import_check_hides_a_password_in_the_error(verify_module, install_spyglass):
    install_spyglass("raise OSError(\"can't reach mysql://root:hunter2@lab.example\")\n")
    result = verify_module.check_spyglass_importable()
    assert result.status == "fail"
    assert "OSError" in result.message
    assert "hunter2" not in result.message + str(result.evidence)


def test_import_check_times_out(verify_module, install_spyglass, monkeypatch):
    install_spyglass("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(verify_module, "_IMPORT_TIMEOUT_S", 1)
    result = verify_module.check_spyglass_importable()
    assert result.status == "fail"
    assert "still running after 1s" in result.message


# ---------------------------------------------------------------------------
# check_base_dir_* and check_subdirs_*
# ---------------------------------------------------------------------------


def test_check_base_dir_resolved_fail(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    monkeypatch.delenv("SPYGLASS_BASE_DIR", raising=False)
    result = verify_module.check_base_dir_resolved()
    assert result.status == "fail"


def test_check_base_dir_resolved_ok(verify_module, monkeypatch, tmp_path):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {"spyglass_dirs": {"base": str(tmp_path)}}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_base_dir_resolved()
    assert result.status == "ok"
    assert str(tmp_path) in result.message


def test_check_base_dir_exists_writable_ok(verify_module, monkeypatch, tmp_path):
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {"spyglass_dirs": {"base": str(tmp_path)}}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_base_dir_exists_writable()
    assert result.status == "ok"


def test_check_base_dir_exists_writable_fail_missing(
    verify_module, monkeypatch, tmp_path
):
    nonexistent = tmp_path / "nope"
    fake_dj = mock.MagicMock()
    fake_dj.config = {"custom": {"spyglass_dirs": {"base": str(nonexistent)}}}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_base_dir_exists_writable()
    assert result.status == "fail"
    assert "does not exist" in result.message


@pytest.fixture
def read_only_dir(tmp_path):
    """A directory that exists but can't be written to."""
    folder = tmp_path / "read_only"
    folder.mkdir()
    folder.chmod(0o500)
    if os.access(folder, os.W_OK):
        pytest.skip("this user can write to a read-only directory")
    yield folder
    folder.chmod(0o700)


def test_check_base_dir_fails_when_not_writable(
    verify_module, dj_custom, read_only_dir
):
    dj_custom["spyglass_dirs"]["base"] = str(read_only_dir)
    result = verify_module.check_base_dir_exists_writable()
    assert result.status == "fail"
    assert str(read_only_dir) in result.message
    assert "does not exist" not in result.message


def test_check_subdirs_fails_when_one_is_not_writable(
    verify_module, dj_custom, read_only_dir, tmp_path
):
    for name in ("raw", "analysis", "recording", "spikesorting", "waveforms"):
        (tmp_path / name).mkdir()
    dj_custom["spyglass_dirs"] = {"base": str(tmp_path), "temp": str(read_only_dir)}
    result = verify_module.check_subdirs_exist_writable()
    assert result.status == "fail"
    assert result.evidence["subdirs"]["temp"] == "not_writable"


def test_base_dir_expands_home(verify_module, dj_custom, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    dj_custom["spyglass_dirs"]["base"] = "~/data"
    base, _ = verify_module._resolve_base_dir()
    assert base == str((tmp_path / "data").resolve())


def test_check_subdirs_warns_on_fresh_base(verify_module, dj_custom, tmp_path):
    """Spyglass creates them on import, so a fresh base is not a failure."""
    dj_custom["spyglass_dirs"]["base"] = str(tmp_path)
    result = verify_module.check_subdirs_exist_writable()
    assert result.status == "warn"
    assert result.evidence["missing"] == list(verify_module._DEFAULT_SUBDIRS)


def test_check_subdirs_fail_when_base_missing(verify_module, dj_custom, tmp_path):
    dj_custom["spyglass_dirs"]["base"] = str(tmp_path / "typo")
    assert verify_module.check_subdirs_exist_writable().status == "fail"


def test_check_subdirs_ok_when_all_present(verify_module, dj_custom, tmp_path):
    # The directories Spyglass itself creates under a base.
    for name in ("raw", "analysis", "recording", "spikesorting", "waveforms", "tmp"):
        (tmp_path / name).mkdir()
    dj_custom["spyglass_dirs"]["base"] = str(tmp_path)
    result = verify_module.check_subdirs_exist_writable()
    assert result.status == "ok", result.message


def test_subdir_paths_follow_spyglass_precedence(
    verify_module, dj_custom, install_spyglass, monkeypatch
):
    """dj.config beats the environment, which beats the packaged name."""
    install_spyglass(subdirs={"raw": "raw", "sorting": "sorts_v9", "video": "video"})
    dj_custom["spyglass_dirs"]["raw"] = "/config/raw"
    monkeypatch.setenv("SPYGLASS_RAW_DIR", "/env/raw")
    monkeypatch.setenv("SPYGLASS_TEMP_DIR", "/env/temp")
    paths = verify_module._subdir_paths("/base")
    assert paths == {
        "raw": Path("/config/raw"),
        "analysis": Path("/base/analysis"),
        "recording": Path("/base/recording"),
        "sorting": Path("/base/sorts_v9"),
        "waveforms": Path("/base/waveforms"),
        "temp": Path("/env/temp"),
    }


def test_check_subdirs_missing_outside_base_fails(
    verify_module, dj_custom, monkeypatch, tmp_path
):
    base = tmp_path / "base"
    base.mkdir()
    dj_custom["spyglass_dirs"]["base"] = str(base)
    monkeypatch.setenv("SPYGLASS_RAW_DIR", str(tmp_path / "unmounted"))
    result = verify_module.check_subdirs_exist_writable()
    assert result.status == "fail"
    assert str(tmp_path / "unmounted") in result.message


# ---------------------------------------------------------------------------
# check_dj_connection — timeout behavior
# ---------------------------------------------------------------------------


def test_check_dj_connection_skips_without_datajoint(verify_module, monkeypatch):
    monkeypatch.setitem(sys.modules, "datajoint", None)
    result = verify_module.check_dj_connection(timeout=1)
    assert result.status == "skip"


def test_check_dj_connection_ok(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.conn.return_value.ping.return_value = None
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_connection(timeout=5)
    assert result.status == "ok"


def test_check_dj_connection_does_not_prompt(verify_module, monkeypatch):
    """dj.conn() would ask for the missing values on the terminal."""
    fake_dj = mock.MagicMock()
    fake_dj.config = {"database.host": "db", "database.user": None}
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_connection(timeout=5)
    assert result.status == "fail"
    assert result.evidence["unset"] == ["database.user", "database.password"]
    fake_dj.conn.assert_not_called()


def test_check_dj_connection_fails_on_exception(verify_module, monkeypatch):
    fake_dj = mock.MagicMock()
    fake_dj.conn.side_effect = RuntimeError("deliberately-failing-creds")
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_connection(timeout=5)
    assert result.status == "fail"
    # Exception class name is reported; the underlying message is NOT
    # (reviewer-flagged invariant: traceback strings may contain the
    # connection string with credentials).
    assert "RuntimeError" in result.message
    assert "deliberately-failing-creds" not in result.message


@pytest.mark.parametrize(
    ("args", "code"),
    [((1045, "Access denied for user 'u'"), 1045), (("no code: s3cret",), None)],
)
def test_check_dj_connection_reports_mysql_code_only(
    verify_module, monkeypatch, args, code
):
    """The numeric code separates a bad password from a dead host; the
    message text can hold credentials and must stay out."""

    fake_dj = mock.MagicMock()
    fake_dj.conn.side_effect = RuntimeError(*args)
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)
    result = verify_module.check_dj_connection(timeout=5)
    assert result.status == "fail"
    assert result.evidence["error_code"] == code
    assert (str(code) in result.message) is (code is not None)
    assert "denied" not in result.message
    assert "s3cret" not in result.message + repr(result.evidence)


def test_check_dj_connection_times_out_within_window(
    verify_module, monkeypatch
):
    """If the connection hangs past --timeout, the check MUST return
    a fail result rather than blocking the script forever.
    """
    fake_dj = mock.MagicMock()

    def hang(*_args, **_kwargs):
        time.sleep(10)  # well past the 1s timeout
        return mock.MagicMock()

    fake_dj.conn.side_effect = hang
    monkeypatch.setitem(sys.modules, "datajoint", fake_dj)

    started = time.monotonic()
    result = verify_module.check_dj_connection(timeout=1)
    elapsed = time.monotonic() - started

    assert result.status == "fail"
    assert "timed out" in result.message
    # Must terminate close to the configured window, not wait for sleep.
    assert elapsed < 3.0, f"check hung for {elapsed:.1f}s past timeout"


# ---------------------------------------------------------------------------
# check_version_pins — drift warns, doesn't fail
# ---------------------------------------------------------------------------


def test_check_version_pins_skips_without_spyglass(verify_module, monkeypatch):
    def not_installed(name):
        raise verify_module.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(
        verify_module.importlib.metadata, "requires", not_installed
    )
    result = verify_module.check_version_pins()
    assert result.status == "skip"


def test_check_version_pins_warns_outside_the_pin(verify_module, monkeypatch):
    monkeypatch.setattr(
        verify_module.importlib.metadata, "requires",
        lambda _dist: ["datajoint>=0.14.5,<2.0", "pynwb>=3.1.3"],
    )
    monkeypatch.setattr(
        verify_module.importlib.metadata, "version", lambda _pkg: "2.0.1"
    )
    result = verify_module.check_version_pins()
    assert result.status == "warn"
    assert result.evidence["packages"]["datajoint"]["status"] == "outside"
    assert "datajoint 2.0.1" in result.message
    assert "pynwb 2.0.1" in result.message


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_unknown_check_exits_2():
    result = _run_cli(["--check", "no-such-check"])
    assert result.returncode == 2
    assert "unknown check" in result.stderr.lower()


def test_cli_json_output_is_parseable():
    result = _run_cli(
        ["--check", "spyglass_importable", "--json"]
    )
    payload = json.loads(result.stdout)
    assert "results" in payload
    assert "summary" in payload
    assert payload["summary"]["total"] == 1


def test_run_keeps_other_results_when_a_check_crashes(verify_module, monkeypatch):
    def crash():
        raise AttributeError("host=db password=hunter2")

    def fine():
        return verify_module.CheckResult("fine", "ok", "")

    monkeypatch.setattr(verify_module, "CHECKS", {"bad": crash, "fine": fine})
    # Registry order, whatever order the names were given in.
    bad, ok = verify_module.run(selected=["fine", "bad"])
    assert (bad.name, bad.status) == ("bad", "fail")
    assert "AttributeError" in bad.message
    assert "hunter2" not in bad.message
    assert ok.status == "ok"


def test_broken_spyglass_does_not_hide_other_checks(
    install_spyglass, monkeypatch, tmp_path
):
    """End to end: the import fails, the directory checks still report."""
    install_spyglass("raise AttributeError('drift')")
    monkeypatch.setenv("SPYGLASS_BASE_DIR", str(tmp_path / "typo"))
    result = _run_cli(["--json"])
    statuses = {
        r["name"]: r["status"] for r in json.loads(result.stdout)["results"]
    }
    assert result.returncode == 1
    assert len(statuses) == 7
    assert statuses["spyglass_importable"] == "fail"
    assert statuses["base_dir_exists_writable"] == "fail"
    assert not (tmp_path / "typo").exists()


def test_cli_help_lists_exit_codes():
    out = _run_cli(["--help"]).stdout
    assert all(f"\n  {code}  " in out for code in (0, 1, 2))


def test_cli_selected_check_only_runs_that_check():
    result = _run_cli(["--check", "spyglass_importable"])
    # Non-JSON output uses one line per check; make sure we didn't
    # accidentally run everything.
    lines = [ln for ln in result.stdout.splitlines() if ln.strip()]
    # One result line + one summary line = 2.
    assert len(lines) == 2


def test_cli_passes_the_timeout_to_the_connection_check(verify_module, monkeypatch):
    seen = []

    def connect(timeout):
        seen.append(timeout)
        return verify_module.CheckResult("dj_connection", "ok", "connected")

    monkeypatch.setitem(verify_module.CHECKS, "dj_connection", connect)
    args = ["--check", "dj_connection"]
    assert verify_module.main([*args, "--timeout", "3"]) == 0
    assert verify_module.main(args) == 0
    assert seen == [3, verify_module._CONNECT_TIMEOUT_S]


def test_cli_strict_promotes_warn_to_nonzero(verify_module):
    """Use the module-level runner so we can inject a warn result."""
    warn_result = verify_module.CheckResult(
        name="synthetic",
        status="warn",
        message="simulated drift",
    )
    # Non-strict: no fails → 0.
    assert (
        verify_module._decide_exit_code([warn_result], strict=False) == 0
    )
    # Strict: warns become non-zero.
    assert (
        verify_module._decide_exit_code([warn_result], strict=True) == 1
    )


def test_cli_render_human_includes_summary(verify_module):
    warn_result = verify_module.CheckResult(
        name="synthetic", status="warn", message="msg"
    )
    output = verify_module._render_human([warn_result])
    assert "synthetic" in output
    assert "1 warn" in output
    # Glyph present.
    assert "⚠" in output


def test_cli_strict_end_to_end_exits_1_on_warn(monkeypatch, tmp_path):
    """A fresh base only warns: exit 0 normally, 1 under --strict."""
    for name in list(os.environ):
        if name.startswith("SPYGLASS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("SPYGLASS_BASE_DIR", str(tmp_path))
    # Not the developer's DataJoint config.
    monkeypatch.setenv("HOME", str(tmp_path))
    check = ["--check", "subdirs_exist_writable"]
    assert _run_cli(check).returncode == 0
    assert _run_cli([*check, "--strict"]).returncode == 1


def test_cli_json_roundtrips_nested_evidence(tmp_path):
    """--json must serialize nested evidence dicts (e.g. the per-subdir
    map in subdirs_exist_writable) without losing structure.
    """
    # Create a base dir with just some of the expected subdirs so the
    # check produces a non-trivial evidence structure.
    for name in ("raw", "analysis"):
        (tmp_path / name).mkdir()
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "--check",
            "subdirs_exist_writable",
            "--json",
        ],
        capture_output=True,
        text=True,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("SPYGLASS_")},
            "SPYGLASS_BASE_DIR": str(tmp_path),
            # Not the developer's DataJoint config.
            "HOME": str(tmp_path),
        },
        cwd=tmp_path,
        check=False,
    )
    payload = json.loads(result.stdout)
    assert len(payload["results"]) == 1
    evidence = payload["results"][0]["evidence"]
    # The nested map must serialize intact — not flattened or lossy.
    assert isinstance(evidence.get("subdirs"), dict)
    assert evidence["subdirs"].get("raw") == "ok"
    # Subdirs we didn't create must appear as missing in the map.
    assert evidence["missing"] == ["recording", "sorting", "waveforms", "temp"]


def test_check_version_pins_skips_undeclared_package_when_absent(
    verify_module, monkeypatch
):
    """Regression: trodes-to-nwb isn't a direct Spyglass dependency.
    When Spyglass's pyproject.toml declares no pin for it AND it isn't
    installed, report ``skipped``, not ``missing`` (which would warn
    on every healthy environment).
    """
    # Return a requires list that omits trodes-to-nwb entirely.
    monkeypatch.setattr(
        verify_module.importlib.metadata,
        "requires",
        lambda _dist: ["datajoint>=0.14.5,<2.0", "pynwb>=3.1.3"],
    )

    # Pretend datajoint is installed at a compatible version; all
    # others (pynwb, spikeinterface, hdmf, ndx-franklab-novela,
    # trodes-to-nwb) are not installed.
    def fake_version(pkg):
        if pkg == "datajoint":
            return "0.14.5"
        raise verify_module.importlib.metadata.PackageNotFoundError(pkg)

    monkeypatch.setattr(
        verify_module.importlib.metadata, "version", fake_version
    )

    result = verify_module.check_version_pins()
    per_pkg = result.evidence["packages"]
    # trodes-to-nwb has no declared pin and isn't installed → skipped.
    assert per_pkg["trodes-to-nwb"]["status"] == "skipped"
    # pynwb IS declared and IS missing → still counts as missing.
    assert per_pkg["pynwb"]["status"] == "missing"
    assert "pynwb" in result.evidence["missing"]
    assert "trodes-to-nwb" not in result.evidence["missing"]
