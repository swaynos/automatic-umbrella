"""Run the public Playwright Codegen CLI and keep its raw source transient."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Callable
from urllib.parse import urlsplit

from recording.artifacts import finalize_hashes, write_json
from recording.codegen import CodegenParseError, parse_codegen_python
from recording.privacy import safe_flow_name, safe_url
from recording.validation import ValidationError, verify_codegen_flow


class CodegenSessionError(RuntimeError):
    """A safe-to-display Codegen session failure."""


def find_playwright_cli() -> Path | None:
    configured = os.environ.get("PLAYWRIGHT_CLI")
    path_from_path = shutil.which("playwright")
    candidates = [
        Path(configured).expanduser() if configured else None,
        Path(path_from_path).expanduser() if path_from_path else None,
        Path.home()
        / ".config"
        / "opencode"
        / "prometheus-browser"
        / "node_modules"
        / ".bin"
        / "playwright",
    ]
    return next((path for path in candidates if path and path.is_file()), None)


def capture_codegen_flow(
    flow_name: str,
    url: str,
    *,
    output_root: Path,
    state_root: Path,
    playwright_cli: Path | None = None,
    approved_origins: tuple[str, ...],
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict:
    """Capture a human-operated Codegen flow, then sanitize and validate it."""
    display, slug = safe_flow_name(flow_name)
    destination = safe_url(url)
    if destination is None:
        raise CodegenSessionError("Use a valid HTTP or HTTPS page URL.")
    origin = _origin(destination)
    normalized_origins = tuple(_approved_origin(item) for item in approved_origins)
    if not normalized_origins:
        raise CodegenSessionError(
            "Supply at least one explicitly approved origin for capture."
        )
    if not _is_loopback_origin(origin) or any(
        not _is_loopback_origin(item) for item in normalized_origins
    ):
        raise CodegenSessionError(
            "This Codegen prototype is limited to local loopback origins."
        )
    if origin not in normalized_origins:
        raise CodegenSessionError("The page origin is not approved for capture.")
    cli = Path(playwright_cli or find_playwright_cli() or "")
    if not cli.is_file():
        raise CodegenSessionError(
            "Playwright Codegen is not installed. Set PLAYWRIGHT_CLI to its CLI path."
        )

    state_root = Path(state_root).expanduser().resolve()
    project_root = Path(__file__).resolve().parents[2]
    if state_root.is_relative_to(project_root):
        raise CodegenSessionError(
            "Codegen profile and temporary source must be stored outside the repository."
        )
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(state_root, 0o700)
    profile = state_root / "playwright-codegen-profile"
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(profile, 0o700)

    directory = _create_flow_directory(slug, Path(output_root))
    manifest = {
        "formatVersion": 1,
        "recordingId": directory.name,
        "flowName": display,
        "status": "starting",
        "captureBackend": "playwright-codegen",
        "captureScope": "ordered generated user actions and sanitized locators only",
        "limitations": [
            "Codegen does not provide action timestamps.",
            "Codegen does not provide before/after page evidence.",
            "Codegen output does not prove action outcomes.",
            "Codegen page/frame identifiers are retained without live validation.",
        ],
        "createdWallTimeNs": time.time_ns(),
        "approvedOrigin": origin,
        "steps": 0,
        "captureGaps": [],
        "artifacts": {},
    }
    write_json(directory / "manifest.json", manifest)

    raw_root = state_root / "raw-codegen"
    raw_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(raw_root, 0o700)
    try:
        with tempfile.TemporaryDirectory(prefix="capture-", dir=raw_root) as temporary:
            os.chmod(temporary, 0o700)
            raw_source = Path(temporary) / "generated.py"
            descriptor = os.open(
                raw_source,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            os.close(descriptor)
            command = [
                str(cli),
                "codegen",
                "--target",
                "python-async",
                "--channel",
                "chrome",
                "--user-data-dir",
                str(profile),
                "--output",
                str(raw_source),
                destination,
            ]
            current_umask = os.umask(0o077)
            try:
                result = run(
                    command,
                    cwd=Path(__file__).resolve().parents[2],
                    stdin=None,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError as error:
                raise CodegenSessionError(
                    "Playwright Codegen could not start."
                ) from error
            finally:
                os.umask(current_umask)
            if not raw_source.is_file():
                raise CodegenSessionError(
                    "Playwright Codegen did not produce an output file."
                )
            source = raw_source.read_text(encoding="utf-8")
            try:
                flow = parse_codegen_python(source, display)
            except CodegenParseError as error:
                manifest["status"] = "incomplete"
                manifest["error"] = "Generated actions could not be parsed safely."
                finalize_hashes(directory, manifest)
                raise CodegenSessionError(manifest["error"]) from error

        flow["recordingId"] = directory.name
        flow["captureScope"] = manifest["captureScope"]
        write_json(directory / "flow.json", flow)
        manifest["steps"] = len(flow["steps"])
        manifest["captureGaps"] = flow["captureGaps"]
        has_action = any(step["kind"] == "action" for step in flow["steps"])
        manifest["status"] = (
            "captured"
            if result.returncode == 0 and has_action and not flow["captureGaps"]
            else "incomplete"
        )
        if not has_action:
            manifest["error"] = "Codegen did not record a supported user action."
        summary = _summary(flow, manifest)
        summary_path = directory / "summary.md"
        _write_private_text(summary_path, summary)
        finalize_hashes(directory, manifest)
        validation = None
        if manifest["status"] == "captured":
            try:
                validation = verify_codegen_flow(directory)
            except (ValidationError, OSError, ValueError):
                manifest["status"] = "incomplete"
                manifest["error"] = "Sanitized Codegen output failed validation."
                _write_private_text(summary_path, _summary(flow, manifest))
                finalize_hashes(directory, manifest)
        return {
            "recordingId": directory.name,
            "outputDirectory": str(directory),
            "status": manifest["status"],
            "steps": manifest["steps"],
            "captureGaps": len(manifest["captureGaps"]),
            "validation": validation,
        }
    except KeyboardInterrupt:
        manifest["status"] = "incomplete"
        manifest["error"] = "Codegen capture was interrupted."
        finalize_hashes(directory, manifest)
        raise
    except Exception as error:
        if manifest["status"] == "starting":
            manifest["status"] = "incomplete"
            manifest["error"] = "Codegen capture did not complete."
            finalize_hashes(directory, manifest)
        if isinstance(error, CodegenSessionError):
            raise
        raise CodegenSessionError(
            "Codegen capture failed; any partial output was kept for inspection."
        ) from error


def _create_flow_directory(slug: str, root: Path) -> Path:
    root = root.expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    directory = root / f"{stamp}-{slug}"
    suffix = 1
    while directory.exists():
        directory = root / f"{stamp}-{slug}-{suffix:02d}"
        suffix += 1
    directory.mkdir(mode=0o700)
    return directory


def _write_private_text(path: Path, value: str) -> None:
    descriptor = os.open(
        path,
        os.O_CREAT | os.O_WRONLY | os.O_TRUNC,
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(path, 0o600)


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise CodegenSessionError("The URL must use HTTP or HTTPS without credentials.")
    host = parsed.hostname.encode("idna").decode("ascii").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    if port and not (
        (parsed.scheme == "http" and port == 80)
        or (parsed.scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    return f"{parsed.scheme}://{host}"


def _approved_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise CodegenSessionError(
            "Approved origins must contain only scheme and host."
        ) from error
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise CodegenSessionError(
            "Approved origins must contain only scheme and host."
        )
    return _origin(value)


def _is_loopback_origin(value: str) -> bool:
    hostname = urlsplit(value).hostname
    if hostname is None:
        return False
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _summary(flow: dict, manifest: dict) -> str:
    return (
        f"# Flow: {manifest['flowName']}\n\n"
        f"- Status: `{manifest['status']}`\n"
        f"- Capture: Playwright Codegen actions and locators\n"
        f"- Steps: {len(flow['steps'])}\n"
        f"- Capture gaps: {len(flow['captureGaps'])}\n"
        "- Typed input values: omitted\n"
        "- Raw generated source: removed after sanitization\n"
    )
