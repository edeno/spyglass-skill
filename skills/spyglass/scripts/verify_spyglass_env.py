#!/usr/bin/env python3
"""Verify a Spyglass environment is ready to populate.

Runs seven checks (all by default, or those named with --check):

1. dj_config_loaded         `datajoint` imports and `dj.config` has
                            database.host and database.user.
2. spyglass_importable      `import spyglass` succeeds.
3. base_dir_resolved        a base directory is set, in the DataJoint config
                            or $SPYGLASS_BASE_DIR.
4. base_dir_exists_writable it exists and accepts a touch-then-unlink
                            (`os.access` is wrong on some filesystems).
5. subdirs_exist_writable   so do the raw, analysis, recording, sorting,
                            waveforms and temp directories Spyglass would
                            use, including ones configured outside the base.
6. dj_connection            the database answers within --timeout seconds.
                            Only the exception class and MySQL error number
                            are reported; the message can contain credentials.
7. version_pins             installed versions of the key dependencies are
                            within the pins Spyglass declares.

`import spyglass` creates the configured directories, so check 2 runs it in a
subprocess pointed at a temporary base directory and no other check imports
it. Nothing is created in the real base directory except the write probe,
which is removed.

A check that does not apply (its package is not installed) is `skip`, which
does not affect the exit code. Exit codes are listed by --help.

Requires Python 3.9+. `datajoint` and `packaging` are used when installed.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

Status = Literal["ok", "warn", "fail", "skip"]

_GLYPHS = {"ok": "✓", "warn": "⚠", "fail": "✗", "skip": "·"}

_PIN_PACKAGES = (
    "datajoint",
    "pynwb",
    "spikeinterface",
    "hdmf",
    "ndx-franklab-novela",
    "trodes-to-nwb",
)

# Directory name under the base for each `spyglass_dirs` key, used when the
# installed Spyglass has no directory_schema.json to read them from.
_DEFAULT_SUBDIRS = {
    "raw": "raw",
    "analysis": "analysis",
    "recording": "recording",
    "sorting": "spikesorting",
    "waveforms": "waveforms",
    "temp": "tmp",
}

# A reachable server answers in about a second, including over a VPN; an
# unreachable one can take minutes to fail on its own.
_CONNECT_TIMEOUT_S = 10

# Cold imports take tens of seconds on network filesystems. Kept under the
# 120 s after which an agent's shell usually kills a command.
_IMPORT_TIMEOUT_S = 90

EXIT_CODES = {
    0: "no check failed (warnings and skips are allowed)",
    1: "a check failed, or --strict and a check warned",
    2: "usage error, including an unknown --check name",
}


@dataclass
class CheckResult:
    name: str
    status: Status
    message: str
    evidence: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _datajoint_import_problem(name: str, exc: ImportError) -> CheckResult:
    """Skip if DataJoint is absent; fail if it is there but doesn't import."""
    # ``name`` is the module that was missing, which is a dependency if
    # DataJoint itself was found.
    if isinstance(exc, ModuleNotFoundError) and exc.name == "datajoint":
        return CheckResult(
            name=name,
            status="skip",
            message=f"datajoint not installed for {sys.executable}",
        )
    return CheckResult(
        name=name,
        status="fail",
        message=f"datajoint is installed but does not import: {type(exc).__name__}"
        + (f" ({exc.name})" if exc.name else ""),
    )


def check_dj_config_loaded() -> CheckResult:
    try:
        import datajoint as dj
    except ImportError as exc:
        return _datajoint_import_problem("dj_config_loaded", exc)
    host = dj.config.get("database.host")
    user = dj.config.get("database.user")
    if not host or not user:
        return CheckResult(
            name="dj_config_loaded",
            status="fail",
            message=(
                "dj.config missing database.host / database.user — see "
                "setup_config.md for the canonical config shape"
            ),
            evidence={"host_set": bool(host), "user_set": bool(user)},
        )
    # A URL here is a mistake, and it can hold the password.
    if "@" in str(host) or "/" in str(host):
        return CheckResult(
            name="dj_config_loaded",
            status="fail",
            message="database.host must be a bare host name, not a URL",
        )
    return CheckResult(
        name="dj_config_loaded",
        status="ok",
        message=f"host={host}  user={user}",
        evidence={"host": host, "user": user},
    )


# Run by a child interpreter; argv[1] is a temporary base directory.
_IMPORT_PROBE = """
import json, sys
import datajoint as dj
custom = dict(dj.config.get("custom") or {})
for key in ("dlc_dirs", "moseq_dirs", "kachery_dirs"):
    custom.pop(key, None)
custom["spyglass_dirs"] = {"base": sys.argv[1]}
dj.config["custom"] = custom
import spyglass
print(json.dumps([str(getattr(spyglass, "__version__", "unknown")), spyglass.__file__]))
"""


def check_spyglass_importable() -> CheckResult:
    if _find_spyglass() is None:
        return CheckResult(
            name="spyglass_importable",
            status="skip",
            message=f"spyglass not installed for {sys.executable}",
        )
    # Directory variables win over the temporary base, so drop them.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SPYGLASS_", "DLC_", "MOSEQ_", "KACHERY_"))
    }
    with tempfile.TemporaryDirectory() as base:
        try:
            proc = subprocess.run(
                [sys.executable, "-c", _IMPORT_PROBE, base],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                timeout=_IMPORT_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CheckResult(
                name="spyglass_importable",
                status="fail",
                message=f"import still running after {_IMPORT_TIMEOUT_S}s",
                evidence={"timeout_s": _IMPORT_TIMEOUT_S},
            )
    if proc.returncode != 0:
        stderr = proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"]
        # A database URL in the message can hold a password; it ends at the "@".
        error = re.sub(r"\S+@", "***@", stderr[-1])[:300]
        return CheckResult(
            name="spyglass_importable",
            status="fail",
            message=f"import spyglass failed: {error}",
            evidence={"error": error},
        )
    version, file = json.loads(proc.stdout.splitlines()[-1])
    path = str(Path(file).parent)
    return CheckResult(
        name="spyglass_importable",
        status="ok",
        message=f"spyglass {version} at {path}",
        evidence={"version": version, "path": path},
    )


def check_base_dir_resolved() -> CheckResult:
    base, source = _resolve_base_dir()
    if not base:
        return CheckResult(
            name="base_dir_resolved",
            status="fail",
            message=(
                "SPYGLASS_BASE_DIR not set in dj.config['custom']"
                "['spyglass_dirs']['base'] or the environment — see "
                "setup_config.md"
            ),
        )
    return CheckResult(
        name="base_dir_resolved",
        status="ok",
        message=f"{base}  (source: {source})",
        evidence={"base_dir": base, "source": source},
    )


def check_base_dir_exists_writable() -> CheckResult:
    base, _ = _resolve_base_dir()
    if base is None:
        return CheckResult(
            name="base_dir_exists_writable",
            status="skip",
            message="base dir not resolved (see base_dir_resolved)",
        )
    path = Path(base)
    if not path.exists():
        return CheckResult(
            name="base_dir_exists_writable",
            status="fail",
            message=f"{path} does not exist",
            evidence={"path": str(path)},
        )
    ok, reason = _test_writable(path)
    if not ok:
        return CheckResult(
            name="base_dir_exists_writable",
            status="fail",
            message=f"{path} exists but write test failed: {reason}",
            evidence={"path": str(path), "reason": reason},
        )
    return CheckResult(
        name="base_dir_exists_writable",
        status="ok",
        message=str(path),
        evidence={"path": str(path)},
    )


def check_subdirs_exist_writable() -> CheckResult:
    base, _ = _resolve_base_dir()
    if not base:
        return CheckResult(
            name="subdirs_exist_writable",
            status="skip",
            message="base dir not resolved (see base_dir_resolved)",
        )

    paths = _subdir_paths(base)
    per_subdir: dict[str, str] = {}
    for name, path in paths.items():
        if not path.exists():
            per_subdir[name] = "missing"
        elif not _test_writable(path)[0]:
            per_subdir[name] = "not_writable"
        else:
            per_subdir[name] = "ok"

    missing = [n for n, s in per_subdir.items() if s == "missing"]
    not_writable = [n for n, s in per_subdir.items() if s == "not_writable"]
    evidence = {
        "subdirs": per_subdir,
        "paths": {name: str(path) for name, path in paths.items()},
        "missing": missing,
        "not_writable": not_writable,
    }
    total = len(paths)
    if not missing and not not_writable:
        return CheckResult(
            name="subdirs_exist_writable",
            status="ok",
            message=f"{total}/{total} writable",
            evidence=evidence,
        )

    message = (
        f"{total - len(missing) - len(not_writable)}/{total} writable "
        f"(missing: {[str(paths[n]) for n in missing] or '-'}  "
        f"not_writable: {[str(paths[n]) for n in not_writable] or '-'})"
    )
    # A fresh base has no subdirectories until the first `import spyglass`
    # creates them. One missing outside the base is more likely a typo or an
    # unmounted disk.
    base_path = Path(base)
    created_on_import = (
        not not_writable
        and all(base_path in paths[n].parents for n in missing)
        and _test_writable(base_path)[0]
    )
    if created_on_import:
        message += "; `import spyglass` creates them"
    return CheckResult(
        name="subdirs_exist_writable",
        status="warn" if created_on_import else "fail",
        message=message,
        evidence=evidence,
    )


def check_dj_connection(timeout: int = _CONNECT_TIMEOUT_S) -> CheckResult:
    """Connect with a hard wall-clock timeout.

    Uses a daemon thread instead of ``signal.alarm`` for portability
    (alarm is Unix-only and can't interrupt a socket-level hang
    reliably). If the connection hangs past ``timeout``, the check
    reports fail and returns — the underlying thread is abandoned
    (daemon=True) so it doesn't block process exit.
    """
    try:
        import datajoint as dj
    except ImportError as exc:
        return _datajoint_import_problem("dj_connection", exc)

    # DataJoint would ask for a missing user or password on the terminal.
    unset = [
        key
        for key in ("database.host", "database.user", "database.password")
        if dj.config.get(key) is None
    ]
    if unset:
        return CheckResult(
            name="dj_connection",
            status="fail",
            message=f"not attempted: dj.config has no {', '.join(unset)}",
            evidence={"unset": unset},
        )

    result: dict = {}

    def _attempt() -> None:
        try:
            started = time.monotonic()
            conn = dj.conn()
            conn.ping()
            result["duration_s"] = time.monotonic() - started
            result["ok"] = True
        except Exception as exc:  # noqa: BLE001 — class-only reporting
            # Never include str(exc) — DataJoint exception messages can
            # include the full connection string with credentials. The MySQL
            # error number is safe, and tells a bad password from a dead host.
            result["error"] = type(exc).__name__
            code = exc.args[0] if exc.args else None
            result["code"] = code if isinstance(code, int) else None

    worker = threading.Thread(target=_attempt, daemon=True)
    worker.start()
    worker.join(timeout=timeout)

    if worker.is_alive():
        return CheckResult(
            name="dj_connection",
            status="fail",
            message=f"timed out after {timeout}s (server unreachable?)",
            evidence={"timeout_s": timeout},
        )
    if "error" in result:
        code = result["code"]
        suffix = f" (MySQL error {code})" if code is not None else ""
        return CheckResult(
            name="dj_connection",
            status="fail",
            message=f"connection failed: {result['error']}{suffix}",
            evidence={"error_class": result["error"], "error_code": code},
        )
    duration = result.get("duration_s", 0.0)
    return CheckResult(
        name="dj_connection",
        status="ok",
        message=f"connected in {duration:.2f}s",
        evidence={"duration_s": duration},
    )


def check_version_pins() -> CheckResult:
    try:
        requires = importlib.metadata.requires("spyglass-neuro") or []
    except importlib.metadata.PackageNotFoundError:
        return CheckResult(
            name="version_pins",
            status="skip",
            message="spyglass-neuro is not installed (no package metadata)",
        )

    try:
        from packaging.requirements import Requirement
        from packaging.specifiers import SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError:
        return CheckResult(
            name="version_pins",
            status="skip",
            message=(
                "`packaging` not available — pip install packaging "
                "to enable version-pin checks"
            ),
        )

    # Map each package we care about to its pin string (if any).
    pins: dict[str, str | None] = dict.fromkeys(_PIN_PACKAGES, None)
    for req_str in requires:
        try:
            req = Requirement(req_str)
        except Exception:  # noqa: BLE001 — requires strings are noisy
            continue
        name = req.name.lower()
        if name in pins:
            pins[name] = str(req.specifier) if req.specifier else None

    per_pkg: dict[str, dict] = {}
    outside_pin: list[str] = []
    missing: list[str] = []

    for pkg, pin in pins.items():
        try:
            installed = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            if pin is None:
                # Spyglass doesn't pin this package (e.g. trodes-to-nwb
                # is an optional neighbor, not in pyproject.toml).
                # "Not installed and no declared pin" is not drift —
                # just report as skipped rather than noisy `missing`.
                per_pkg[pkg] = {"installed": None, "pin": None, "status": "skipped"}
                continue
            per_pkg[pkg] = {"installed": None, "pin": pin, "status": "missing"}
            missing.append(pkg)
            continue
        if pin:
            try:
                ok = Version(installed) in SpecifierSet(pin)
            except InvalidVersion:
                # Conservative: if the version string can't be parsed
                # (e.g. git-local dev build), don't flag it.
                per_pkg[pkg] = {
                    "installed": installed,
                    "pin": pin,
                    "status": "unparseable",
                }
                continue
        else:
            ok = True
        if not ok:
            per_pkg[pkg] = {
                "installed": installed,
                "pin": pin,
                "status": "outside",
            }
            outside_pin.append(f"{pkg} {installed} (pin: {pin})")
        else:
            per_pkg[pkg] = {
                "installed": installed,
                "pin": pin,
                "status": "ok",
            }

    # Drift is warn-only — pins are guidelines; the DB may still accept
    # a near-pin version. A hard fail would be too noisy given how
    # often labs pin slightly ahead for reasons.
    if outside_pin or missing:
        parts = []
        if outside_pin:
            parts.append("outside pin: " + "; ".join(outside_pin))
        if missing:
            parts.append("not installed: " + ", ".join(missing))
        return CheckResult(
            name="version_pins",
            status="warn",
            message="; ".join(parts),
            evidence={
                "packages": per_pkg,
                "outside_pins": outside_pin,
                "missing": missing,
            },
        )
    return CheckResult(
        name="version_pins",
        status="ok",
        message=f"{len(_PIN_PACKAGES)}/{len(_PIN_PACKAGES)} within pins",
        evidence={"packages": per_pkg},
    )


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _resolve_base_dir() -> tuple[str | None, str | None]:
    """Resolve the base directory as Spyglass does: dj.config, then env.

    Returns ``(path, source_label)`` or ``(None, None)``.
    """
    try:
        import datajoint as dj

        custom = dj.config.get("custom") or {}
        spyglass_dirs = custom.get("spyglass_dirs") or {}
        from_config = spyglass_dirs.get("base")
        if from_config:
            return _expand(from_config), "dj.config"
    except ImportError:
        pass
    from_env = os.environ.get("SPYGLASS_BASE_DIR")
    if from_env:
        return _expand(from_env), "env var SPYGLASS_BASE_DIR"
    return None, None


def _test_writable(path: Path) -> tuple[bool, str]:
    """Touch-then-unlink write test. More reliable than ``os.access``,
    which lies on some filesystems (NFS ACLs, container bind-mounts).
    """
    probe = path / ".spyglass_verify_write_test"
    try:
        probe.touch()
        probe.unlink()
    except Exception as exc:  # noqa: BLE001 — class-only reporting
        return False, type(exc).__name__
    return True, ""


def _expand(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def _find_spyglass() -> Path | None:
    """Locate the installed package directory without importing it."""
    spec = importlib.util.find_spec("spyglass")
    if spec is None or spec.origin is None:
        return None
    return Path(spec.origin).parent


def _subdir_paths(base: str) -> dict[str, Path]:
    """Directory Spyglass would use for each key of ``_DEFAULT_SUBDIRS``.

    Same precedence as ``SpyglassConfig.load_config``: the DataJoint config,
    then ``$SPYGLASS_<KEY>_DIR``, then a directory under ``base``.
    """
    names = dict(_DEFAULT_SUBDIRS)
    package = _find_spyglass()
    schema_file = package / "directory_schema.json" if package else None
    if schema_file is not None and schema_file.is_file():
        schema = json.loads(schema_file.read_text())["directory_schema"]["spyglass"]
        names.update({k: v for k, v in schema.items() if k in names})
    try:
        import datajoint as dj

        configured = (dj.config.get("custom") or {}).get("spyglass_dirs") or {}
    except ImportError:
        configured = {}
    return {
        key: Path(
            configured.get(key)
            or os.environ.get(f"SPYGLASS_{key.upper()}_DIR")
            or Path(base) / name
        )
        for key, name in names.items()
    }


# ---------------------------------------------------------------------------
# Registry, runner, rendering
# ---------------------------------------------------------------------------


CHECKS: dict[str, Callable[..., CheckResult]] = {
    "dj_config_loaded": check_dj_config_loaded,
    "spyglass_importable": check_spyglass_importable,
    "base_dir_resolved": check_base_dir_resolved,
    "base_dir_exists_writable": check_base_dir_exists_writable,
    "subdirs_exist_writable": check_subdirs_exist_writable,
    "dj_connection": check_dj_connection,
    "version_pins": check_version_pins,
}


def run(
    selected: list[str] | None = None,
    timeout: int = _CONNECT_TIMEOUT_S,
) -> list[CheckResult]:
    """Run the selected checks (default: all) in registry order.

    A check that raises is a ``fail`` naming the exception class, so the
    results of the others are kept.
    """
    results = []
    for name, check in CHECKS.items():
        if selected and name not in selected:
            continue
        kwargs = {"timeout": timeout} if name == "dj_connection" else {}
        try:
            results.append(check(**kwargs))
        except Exception as exc:  # noqa: BLE001 — class-only reporting
            results.append(
                CheckResult(
                    name=name,
                    status="fail",
                    message=f"check raised {type(exc).__name__}",
                    evidence={"error_class": type(exc).__name__},
                )
            )
    return results


def _render_human(results: list[CheckResult]) -> str:
    lines = []
    width = max((len(r.name) for r in results), default=0)
    for r in results:
        glyph = _GLYPHS[r.status]
        lines.append(f"{r.name:<{width}}  {glyph} {r.message}")
    summary = _summary(results)
    lines.append("")
    lines.append(
        f"{summary['ok']} ok, {summary['warn']} warn, "
        f"{summary['fail']} fail, {summary['skip']} skip"
    )
    return "\n".join(lines)


def _render_json(results: list[CheckResult], exit_code: int) -> str:
    summary = _summary(results)
    payload = {
        "results": [asdict(r) for r in results],
        "summary": summary,
        "exit_code": exit_code,
    }
    return json.dumps(payload, indent=2)


def _summary(results: list[CheckResult]) -> dict:
    buckets = {"ok": 0, "warn": 0, "fail": 0, "skip": 0}
    for r in results:
        buckets[r.status] += 1
    buckets["total"] = len(results)
    return buckets


def _decide_exit_code(results: list[CheckResult], strict: bool) -> int:
    if any(r.status == "fail" for r in results):
        return 1
    if strict and any(r.status == "warn" for r in results):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Verify a Spyglass environment is ready to populate. "
            "Runs seven checks covering DataJoint config, base dirs, "
            "DB connection, and version pins."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="exit codes:\n"
        + "\n".join(f"  {code}  {text}" for code, text in EXIT_CODES.items()),
    )
    parser.add_argument(
        "--check",
        action="append",
        metavar="NAME",
        help=(
            "Run only the named check (repeatable). "
            f"Available: {', '.join(CHECKS)}."
        ),
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero on warnings (e.g. version drift), not just fails.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON instead of human-readable output.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=_CONNECT_TIMEOUT_S,
        metavar="SECONDS",
        help=f"Timeout for the DB-connection check (default: {_CONNECT_TIMEOUT_S}).",
    )
    args = parser.parse_args(argv)

    if args.check:
        unknown = [n for n in args.check if n not in CHECKS]
        if unknown:
            print(
                f"verify_spyglass_env: unknown check(s): {', '.join(unknown)}. "
                f"Available: {', '.join(CHECKS)}.",
                file=sys.stderr,
            )
            return 2

    results = run(selected=args.check, timeout=args.timeout)
    exit_code = _decide_exit_code(results, strict=args.strict)
    if args.json:
        print(_render_json(results, exit_code))
    else:
        print(_render_human(results))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
