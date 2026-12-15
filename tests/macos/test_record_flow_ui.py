"""Autonomous end-to-end verification of the native Record Flow controls."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from recording.validation import ValidationError, verify_recording


APP = ROOT / ".build" / "RecordFlow.app"
APP_EXECUTABLE = APP / "Contents" / "MacOS" / "RecordFlow"
INFO_PLIST = APP / "Contents" / "Info.plist"
ICON_RESOURCE = APP / "Contents" / "Resources" / "RecordFlow.icns"
ARTWORK_RESOURCE = APP / "Contents" / "Resources" / "RecordFlowArtwork.png"
ICON_SOURCE = ROOT / "native" / "RecordFlow" / "Resources" / "Glossy Ruby Record Glass Icon.png"
STOP_TEMPLATE_ASSETS = (
    (
        ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplateMaster.png",
        "RecordFlowStopTemplateMaster.png",
        780,
    ),
    (
        ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplate.png",
        "RecordFlowStopTemplate.png",
        18,
    ),
    (
        ROOT / "native" / "RecordFlow" / "Resources" / "RecordFlowStopTemplate@2x.png",
        "RecordFlowStopTemplate@2x.png",
        36,
    ),
)
UI_DRIVER = ROOT / ".build" / "record_flow_ui"
PYTHON = Path(sys.executable)
MAX_CAPTURE_SECONDS = 90
TRACE_PATH: Path | None = None


class TestFailure(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise TestFailure(message)


def invoke(
    command: list[str],
    *,
    timeout: float = 20,
    check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and result.returncode:
        details = result.stderr.strip() or result.stdout.strip()
        raise TestFailure(f"{Path(command[0]).name} failed: {details[:1200]}")
    return result


def ui(*arguments: str, timeout: float = 15) -> dict:
    try:
        result = invoke([str(UI_DRIVER), *arguments], timeout=timeout)
    except (OSError, TestFailure, subprocess.SubprocessError) as error:
        if TRACE_PATH is not None:
            with TRACE_PATH.open("a", encoding="utf-8") as trace:
                trace.write(json.dumps(
                    {"command": list(arguments), "error": str(error)},
                    sort_keys=True,
                ) + "\n")
            os.chmod(TRACE_PATH, 0o600)
        raise
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise TestFailure("The macOS UI driver returned invalid JSON.") from error
    require(isinstance(value, dict), "The macOS UI driver returned an invalid result.")
    if TRACE_PATH is not None:
        with TRACE_PATH.open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(
                {"command": list(arguments), "result": value},
                sort_keys=True,
            ) + "\n")
        os.chmod(TRACE_PATH, 0o600)
    return value


def service_request(socket_path: Path, request: dict, timeout: float = 4) -> dict:
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(timeout)
    try:
        connection.connect(str(socket_path))
        connection.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
        response = bytearray()
        while len(response) < 64 * 1024:
            block = connection.recv(4096)
            if not block:
                break
            response.extend(block)
            if b"\n" in response:
                break
        payload = json.loads(bytes(response).split(b"\n", 1)[0])
    finally:
        connection.close()
    if payload.get("ok") is not True:
        raise TestFailure(f"The disposable fixture rejected a request: {payload.get('error')}")
    result = payload.get("result")
    require(isinstance(result, dict), "The disposable fixture returned an invalid status.")
    return result


def wait_until(description: str, predicate, timeout: float = 20, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except (OSError, TimeoutError, json.JSONDecodeError):
            pass
        time.sleep(interval)
    raise TestFailure(f"Timed out waiting for {description}; last observation: {last!r}")


def wait_status(socket_path: Path, predicate, description: str, timeout: float = 20) -> dict:
    last_status: dict | None = None

    def observe():
        nonlocal last_status
        status = service_request(socket_path, {"command": "status"})
        last_status = status
        return status if predicate(status) else False

    try:
        return wait_until(description, observe, timeout=timeout)
    except TestFailure as error:
        detail = json.dumps(last_status, sort_keys=True) if last_status else "unavailable"
        raise TestFailure(f"{error}; final fixture status: {detail}") from error


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def inspect_built_icon(evidence: Path) -> dict:
    require(ICON_SOURCE.is_file(), "The supplied Record Flow artwork is missing.")
    require(ICON_RESOURCE.is_file(), "The application bundle is missing RecordFlow.icns.")
    require(ARTWORK_RESOURCE.is_file(), "The application bundle is missing the source artwork.")
    info = plistlib.loads(INFO_PLIST.read_bytes())
    require(
        info.get("CFBundleIdentifier") == "com.automaticumbrella.recordflow",
        "The application bundle identifier changed unexpectedly.",
    )
    require(
        info.get("CFBundleIconFile") == "RecordFlow.icns",
        "The application Info.plist does not select the supplied icon.",
    )
    require(
        sha256(ICON_SOURCE) == sha256(ARTWORK_RESOURCE),
        "The bundled source artwork differs from the supplied PNG.",
    )
    icon_bytes = ICON_RESOURCE.read_bytes()
    require(
        len(icon_bytes) > 32 and icon_bytes[:4] == b"icns",
        "RecordFlow.icns is not a valid ICNS resource.",
    )
    invoke(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(APP)])
    iconset = evidence / "decoded-iconset.iconset"
    invoke([
        "/usr/bin/iconutil",
        "--convert",
        "iconset",
        "--output",
        str(iconset),
        str(ICON_RESOURCE),
    ])
    required_sizes = {
        "icon_16x16.png": (16, 16),
        "icon_16x16@2x.png": (32, 32),
        "icon_32x32.png": (32, 32),
        "icon_32x32@2x.png": (64, 64),
        "icon_128x128.png": (128, 128),
        "icon_128x128@2x.png": (256, 256),
        "icon_256x256.png": (256, 256),
        "icon_256x256@2x.png": (512, 512),
        "icon_512x512.png": (512, 512),
        "icon_512x512@2x.png": (1024, 1024),
    }
    for filename, (width, height) in required_sizes.items():
        image = iconset / filename
        require(image.is_file(), f"The macOS icon set is missing {filename}.")
        metadata = invoke(["/usr/bin/sips", "-g", "pixelWidth", "-g", "pixelHeight", str(image)])
        require(
            f"pixelWidth: {width}" in metadata.stdout and f"pixelHeight: {height}" in metadata.stdout,
            f"The macOS icon size is invalid: {filename}.",
        )
    stop_assets = {}
    for source, filename, expected_size in STOP_TEMPLATE_ASSETS:
        bundled = APP / "Contents" / "Resources" / filename
        require(source.is_file(), f"The prepared menu-bar template source is missing: {source.name}.")
        require(bundled.is_file(), f"The application bundle is missing {filename}.")
        source_hash = sha256(source)
        bundled_hash = sha256(bundled)
        require(
            source_hash == bundled_hash,
            f"The bundled menu-bar template differs from {source.name}.",
        )
        metadata = invoke([
            "/usr/bin/sips",
            "-g",
            "pixelWidth",
            "-g",
            "pixelHeight",
            "-g",
            "hasAlpha",
            str(bundled),
        ])
        require(
            f"pixelWidth: {expected_size}" in metadata.stdout
            and f"pixelHeight: {expected_size}" in metadata.stdout
            and "hasAlpha: yes" in metadata.stdout,
            f"The bundled menu-bar template has invalid dimensions or transparency: {filename}.",
        )
        inspection = ui("inspect-template", str(bundled))
        require(
            inspection.get("width") == expected_size
            and inspection.get("height") == expected_size,
            f"The decoded menu-bar template dimensions are invalid: {filename}.",
        )
        require(
            inspection.get("transparentPixels", 0) > 0
            and inspection.get("antialiasedPixels", 0) > 0
            and inspection.get("opaquePixels", 0) > 0,
            f"The menu-bar template has no transparent, antialiased, and opaque regions: {filename}.",
        )
        require(
            inspection.get("nonBlackPixels") == 0,
            f"The menu-bar template is not a clean black native template: {filename}.",
        )
        component_sizes = inspection.get("strongComponentSizes", [])
        require(
            len(component_sizes) == 2 and min(component_sizes) > 0,
            f"The menu-bar template lost the ring or stop-square geometry: {filename}.",
        )
        stop_assets[filename] = {
            "sha256": bundled_hash,
            "bytes": bundled.stat().st_size,
            "width": inspection["width"],
            "height": inspection["height"],
            "transparentPixels": inspection["transparentPixels"],
            "antialiasedPixels": inspection["antialiasedPixels"],
            "opaquePixels": inspection["opaquePixels"],
            "visibleBounds": inspection["visibleBounds"],
            "strongComponentSizes": component_sizes,
        }
    appearances = {}
    appearance_directory = evidence / "template-appearance"
    appearance_directory.mkdir(mode=0o700)
    retina_template = APP / "Contents" / "Resources" / "RecordFlowStopTemplate@2x.png"
    for appearance in ("light", "dark"):
        rendered = ui(
            "render-template",
            str(retina_template),
            appearance,
            str(appearance_directory / f"stop-template-{appearance}.png"),
        )
        require(
            rendered.get("width", 0) > 0 and rendered.get("height", 0) > 0,
            f"AppKit did not produce a {appearance}-appearance template rendering.",
        )
        if appearance == "light":
            require(
                rendered.get("darkPixels", 0) >= 20,
                "The native template does not render dark artwork on a light surface.",
            )
        else:
            require(
                rendered.get("lightPixels", 0) >= 20,
                "The native template does not render light artwork on a dark surface.",
            )
        appearances[appearance] = rendered
    return {
        "bundleIdentifier": info["CFBundleIdentifier"],
        "bundleIcon": str(ICON_RESOURCE),
        "sourceArtworkSha256": sha256(ICON_SOURCE),
        "icnsBytes": len(icon_bytes),
        "iconSizes": len(required_sizes),
        "stopTemplateAssets": stop_assets,
        "nativeAppearanceRenders": appearances,
    }


def validate_partial_recording(directory: Path) -> dict:
    manifest_path = directory / "manifest.json"
    require(manifest_path.is_file(), "The interrupted recording has no manifest.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    require(
        manifest.get("status") == "incomplete",
        "An interrupted capture was not reported as incomplete.",
    )
    require(
        manifest.get("error") == "Recording ended before a complete browser capture.",
        "The interrupted capture has an unexpected recovery result.",
    )
    recovery = manifest.get("recovery")
    require(
        isinstance(recovery, dict) and recovery.get("status") == "partial",
        "The interrupted capture was not finalized as a partial recovery.",
    )
    segments = manifest.get("segments")
    require(isinstance(segments, list) and segments, "The interrupted capture lost its video segment.")
    declared = manifest.get("artifacts")
    require(isinstance(declared, dict) and declared, "The partial artifact inventory is missing.")
    actual = {
        str(path.relative_to(directory))
        for path in directory.rglob("*")
        if path.is_file() and path.name != "manifest.json"
    }
    require(actual == set(declared), "The interrupted artifact inventory is incomplete.")
    for name, item in declared.items():
        artifact = (directory / name).resolve()
        require(artifact.is_relative_to(directory.resolve()), "A partial artifact escaped its directory.")
        require(artifact.is_file() and artifact.stat().st_size > 0, f"Partial artifact is empty: {name}.")
        require(item.get("bytes") == artifact.stat().st_size, f"Partial artifact size is wrong: {name}.")
        require(item.get("sha256") == sha256(artifact), f"Partial artifact hash is wrong: {name}.")
    video_segments = []
    for segment in segments:
        require(
            isinstance(segment, dict)
            and isinstance(segment.get("file"), str)
            and not Path(segment["file"]).is_absolute()
            and segment["file"].endswith(".mp4"),
            "The partial manifest does not use relative browser segment paths.",
        )
        path = (directory / segment["file"]).resolve()
        require(
            path.is_relative_to(directory.resolve()),
            "A partial browser segment escaped its recording directory.",
        )
        video_segments.append(path)
    require(
        any(path.is_file() and path.stat().st_size > 0 for path in video_segments),
        "The interrupted browser video was not preserved.",
    )
    return {
        "status": manifest["status"],
        "flowName": manifest.get("flowName"),
        "segments": len(segments),
        "artifacts": len(declared),
        "outputDirectory": str(directory),
    }


def fixture_environment() -> dict[str, str]:
    result = os.environ.copy()
    current = result.get("PYTHONPATH", "")
    result["PYTHONPATH"] = os.pathsep.join(
        item for item in (str(ROOT / "src"), current) if item
    )
    return result


def launch_fixture(
    run_dir: Path,
    fixture_name: str = "fixture",
) -> tuple[subprocess.Popen, Path, Path, Path]:
    service_root = run_dir / fixture_name
    socket_path = run_dir / "fixture.sock"
    metadata_path = run_dir / f"{fixture_name}.json"
    log_path = run_dir / f"{fixture_name}.log"
    log_file = log_path.open("wb")
    process = subprocess.Popen(
        [
            str(PYTHON),
            str(ROOT / "tests" / "macos" / "fixture_service.py"),
            "--socket",
            str(socket_path),
            "--root",
            str(service_root),
            "--metadata",
            str(metadata_path),
        ],
        cwd=ROOT,
        env=fixture_environment(),
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    setattr(process, "_record_flow_log_file", log_file)
    return process, socket_path, metadata_path, service_root


def launch_app(
    socket_path: Path,
    *,
    new_instance: bool = False,
    extra_arguments: tuple[str, ...] = (),
) -> None:
    command = ["/usr/bin/open"]
    if new_instance:
        command.append("-n")
    command.extend([
        "-a",
        str(APP),
        "--args",
        "--socket",
        str(socket_path),
        "--test-isolated-audio-preferences",
        "--test-enable-audio-failure-injection",
        *extra_arguments,
    ])
    invoke(command, timeout=12)


def app_command_line(pid: int) -> str:
    result = invoke(
        ["/bin/ps", "-p", str(pid), "-o", "command="],
        timeout=4,
        check=False,
    )
    return result.stdout.strip()


def chrome_processes_for_profile(profile: Path) -> list[str]:
    listing = invoke(
        ["/bin/ps", "-ax", "-o", "command="],
        timeout=5,
        check=False,
    ).stdout.splitlines()
    marker = f"--user-data-dir={profile}"
    return [line for line in listing if marker in line]


def fixture_service_pids(socket_path: Path) -> list[int]:
    listing = invoke(
        ["/bin/ps", "-axo", "pid=,command="],
        timeout=5,
        check=False,
    ).stdout.splitlines()
    marker = f"--socket {socket_path}"
    matches = []
    for line in listing:
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue
        pid, command = int(fields[0]), fields[1]
        if marker in command and "tests/macos/fixture_service.py" in command:
            matches.append(pid)
    return matches


def remove_stopped_fixture_profile(profile: Path, run_dir: Path) -> bool:
    resolved = profile.resolve()
    if (
        resolved.parent.parent != run_dir.resolve()
        or resolved.parent.name not in {"fixture", "browser-loss-fixture"}
        or resolved.name != "chrome-profile"
    ):
        raise TestFailure("Refusing to remove a browser profile outside this disposable test.")
    if chrome_processes_for_profile(resolved):
        return False
    if resolved.exists():
        shutil.rmtree(resolved)
    return not resolved.exists()


def wait_for_single_app(timeout: float = 15) -> int:
    value = wait_until(
        "one native Record Flow controller",
        lambda: (
            running["processIDs"][0]
            if (running := ui("running-apps"))["count"] == 1
            else False
        ),
        timeout=timeout,
    )
    return int(value)


def assert_menu_rows(
    rows: list[dict],
    *,
    enabled: dict[str, bool],
) -> None:
    actual = {item["title"]: item["enabled"] for item in rows}
    for title, is_enabled in enabled.items():
        require(
            actual.get(title) is is_enabled,
            f"Dock menu state is wrong for {title!r}: {actual.get(title)!r}.",
        )


def check_event_privacy(directory: Path) -> dict:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    events = [
        json.loads(line)
        for line in (directory / "actions.jsonl").read_text(encoding="utf-8").splitlines()
        if line
    ]
    ids = [event.get("id") for event in events]
    require("next" in ids, "The post-resume local fixture action was not recorded.")
    require("secret" not in ids, "The paused private fixture action leaked into the recording.")
    require(
        len(manifest.get("pauses", [])) == 1,
        "The first recording did not preserve exactly one pause interval.",
    )
    require(
        "endMonotonicNs" in manifest["pauses"][0],
        "The first pause interval was not closed when capture resumed.",
    )
    return {
        "pauseCount": len(manifest["pauses"]),
        "recordedPostResumeAction": True,
        "pausedPrivateActionAbsent": True,
    }


def wait_for_recording(
    socket_path: Path,
    *,
    audio_mode: str = "microphone",
    minimum_frames: int = 24,
    timeout: float = 30,
) -> dict:
    last_status: dict | None = None

    def observe():
        nonlocal last_status
        last_status = service_request(socket_path, {"command": "status"})
        audio_ready = (
            last_status.get("audio") == "capturing"
            and last_status.get("microphoneActive") is True
        ) if audio_mode == "microphone" else (
            last_status.get("audio") == "video-only"
            and last_status.get("audioMode") == "none"
            and last_status.get("microphoneActive") is False
        )
        if (
            last_status.get("state") == "recording"
            and last_status.get("videoFrames", 0) >= minimum_frames
            and audio_ready
        ):
            return last_status
        return False

    try:
        return wait_until(
            "active browser and microphone capture",
            observe,
            timeout=timeout,
        )
    except TestFailure as error:
        detail = json.dumps(last_status, sort_keys=True) if last_status else "unavailable"
        raise TestFailure(f"{error}; final fixture status: {detail}") from error


def start_recording_from_dock(
    socket_path: Path,
    screenshots: Path,
    label: str,
    *,
    menu_title: str = "New Recording",
    audio_mode: str = "microphone",
    minimum_frames: int = 24,
    timeout: float = 30,
) -> dict:
    before = service_request(socket_path, {"command": "status"})
    prepare_count = before.get("prepareCount", 0)
    attempt = None
    for click_number in range(2):
        ui("click-dock", menu_title)
        try:
            attempt = wait_status(
                socket_path,
                lambda status: (
                    status.get("prepareCount", 0) > prepare_count
                    or status.get("state") in {"recording", "paused", "failed"}
                ),
                f"{label} Dock-menu Start request",
                timeout=8,
            )
            break
        except TestFailure:
            current = service_request(socket_path, {"command": "status"})
            unchanged = (
                current.get("state") == "ready"
                and current.get("prepareCount", 0) == prepare_count
                and current.get("activateCount", 0) == before.get("activateCount", 0)
                and current.get("cancelPrepareCount", 0)
                == before.get("cancelPrepareCount", 0)
            )
            if click_number == 0 and unchanged:
                continue
            raise
    require(attempt is not None, f"{label} Dock-menu Start was not observed.")
    if attempt.get("state") == "ready":
        menu = ui(
            "capture-menu",
            str(screenshots / f"dock-menu-{label}-start-failure.png"),
        )
        details = [
            row["title"] for row in menu.get("rows", [])
            if row["title"] not in {
                "New Recording",
                "Pause",
                "Resume",
                "Close Browser Session",
                "Options",
                "Show All Windows",
                "Hide",
                "Quit",
            }
        ]
        raise TestFailure(
            f"{label} Start was cancelled before capture: "
            + ("; ".join(details) if details else "the Dock menu showed no actionable error.")
        )
    require(
        attempt.get("state") in {"prepared", "recording", "paused", "failed"},
        f"{label} Start did not prepare a capture.",
    )
    try:
        return wait_for_recording(
            socket_path,
            audio_mode=audio_mode,
            minimum_frames=minimum_frames,
            timeout=timeout,
        )
    except TestFailure as error:
        try:
            menu = ui(
                "capture-menu",
                str(screenshots / f"dock-menu-{label}-capture-failure.png"),
            )
            titles = [row["title"] for row in menu.get("rows", [])]
        except (OSError, TestFailure, subprocess.SubprocessError):
            titles = []
        detail = f"; visible Dock menu: {titles}" if titles else ""
        raise TestFailure(f"{error}{detail}") from error


def wait_for_save(socket_path: Path, timeout: float = 35) -> dict:
    saved = wait_status(
        socket_path,
        lambda status: (
            status.get("state") == "complete"
            and status.get("audioSource") == "microphone"
            and status.get("audio") == "saved"
            and status.get("microphoneActive") is False
        ),
        "a complete recording with microphone audio",
        timeout=timeout,
    )
    require(saved.get("videoFrames", 0) > 0, "The completed recording contains no video frames.")
    return saved


def wait_for_video_only_save(socket_path: Path, timeout: float = 35) -> dict:
    saved = wait_status(
        socket_path,
        lambda status: (
            status.get("state") == "complete"
            and status.get("audioMode") == "none"
            and status.get("audioSource") == "none"
            and status.get("audio") == "video-only"
            and status.get("microphoneActive") is False
        ),
        "a complete video-only recording",
        timeout=timeout,
    )
    require(saved.get("videoFrames", 0) > 0, "The video-only recording contains no video frames.")
    return saved


def wait_for_partial_recovery(directory: Path, timeout: float = 30) -> dict:
    manifest_path = directory / "manifest.json"

    def observe():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        segments = manifest.get("segments")
        recovery = manifest.get("recovery")
        artifacts = manifest.get("artifacts")
        if (
            manifest.get("status") == "incomplete"
            and manifest.get("error") == "Recording ended before a complete browser capture."
            and isinstance(recovery, dict)
            and recovery.get("status") == "partial"
            and isinstance(segments, list)
            and segments
            and all(
                isinstance(segment, dict)
                and isinstance(segment.get("file"), str)
                for segment in segments
            )
            and isinstance(artifacts, dict)
            and artifacts
        ):
            return manifest
        return False

    return wait_until(
        "native controller to finalize the interrupted recording as a partial recovery",
        observe,
        timeout=timeout,
    )


def verify_simulated_permission_denial(
    socket_path: Path,
    screenshots: Path,
) -> dict:
    before = service_request(socket_path, {"command": "status"})
    denied = None
    for click_number in range(2):
        ui("click-dock", "New Recording")
        try:
            denied = wait_status(
                socket_path,
                lambda status: (
                    status.get("prepareCount", 0) == before.get("prepareCount", 0) + 1
                    and status.get("state") == "ready"
                    and status.get("microphoneActive") is False
                ),
                "the app to cancel a recording after simulated microphone denial",
                timeout=8,
            )
            break
        except TestFailure:
            current = service_request(socket_path, {"command": "status"})
            unchanged = (
                current.get("state") == "ready"
                and current.get("prepareCount", 0) == before.get("prepareCount", 0)
                and current.get("activateCount", 0) == before.get("activateCount", 0)
                and current.get("cancelPrepareCount", 0)
                == before.get("cancelPrepareCount", 0)
            )
            if click_number == 0 and unchanged:
                continue
            raise
    require(denied is not None, "The simulated denial outcome was not observed.")
    require(
        denied.get("activateCount") == before.get("activateCount", 0),
        "Browser capture started after simulated microphone denial.",
    )
    require(
        denied.get("cancelPrepareCount") == before.get("cancelPrepareCount", 0) + 1,
        "The denied, unstarted recording was not explicitly cancelled.",
    )
    require(
        denied.get("stopCount") == before.get("stopCount", 0),
        "A stop operation ran without an active recording.",
    )
    require(
        denied.get("audio") == "not-started"
        and denied.get("videoFrames") == 0
        and denied.get("microphoneLevel") == 0,
        "Simulated microphone denial produced capture data.",
    )
    directory = Path(denied.get("outputDirectory", ""))
    require(directory.is_dir(), "The denied attempt did not preserve its result record.")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    require(
        manifest.get("status") == "cancelled-before-capture"
        and not manifest.get("segments"),
        "The denied attempt was not honestly marked as cancelled before capture.",
    )
    media = [
        path for path in directory.rglob("*")
        if path.is_file() and path.name != "manifest.json"
    ]
    require(not media, "The denied attempt wrote media artifacts.")
    require(
        ui("stop-button").get("visible") is False,
        "The temporary stop control appeared after microphone denial.",
    )
    require(
        ui("microphone-off-items").get("items") == [],
        "A microphone-off item remained in the menu bar after denial.",
    )

    def denial_feedback():
        menu = ui("dock-menu")
        titles = [
            row["title"] for row in menu.get("dockRows", [])
        ]
        if (
            any("Not saved" in title for title in titles)
            and any("Microphone access is off" in title for title in titles)
        ):
            return titles
        return False

    titles = wait_until(
        "honest microphone-denial feedback in the Dock menu",
        denial_feedback,
        timeout=10,
    )
    screenshot = ui(
        "capture-menu",
        str(screenshots / "dock-menu-microphone-denied.png"),
    )
    require(
        any("Not saved" in row["title"] for row in screenshot.get("rows", []))
        and any("Microphone access is off" in row["title"] for row in screenshot.get("rows", [])),
        "The denial screenshot did not show the saved failure reason.",
    )
    assert_menu_rows(
        screenshot.get("rows", []),
        enabled={
            "New Recording": True,
            "Pause": False,
            "Resume": False,
            "Close Browser Session": True,
        },
    )
    return {
        "mode": "test-only denial override; macOS TCC unchanged",
        "result": manifest["status"],
        "captureStarted": False,
        "stopControlShown": False,
        "microphoneReleased": denied.get("microphoneActive") is False,
        "dockFeedback": titles,
        "outputDirectory": str(directory),
    }


def start_watchdog(run_dir: Path, socket_path: Path, pid: int) -> subprocess.Popen:
    evidence_path = run_dir / "safety-watchdog.json"
    process = subprocess.Popen(
        [
            str(PYTHON),
            str(ROOT / "tests" / "macos" / "safety_watchdog.py"),
            "--pid",
            str(pid),
            "--socket",
            str(socket_path),
            "--evidence",
            str(evidence_path),
            "--seconds",
            str(MAX_CAPTURE_SECONDS),
        ],
        cwd=ROOT,
        env=fixture_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return process


def stop_owned_process(process: subprocess.Popen | None, timeout: float = 5) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def safe_close_fixture(
    app_pids: list[int],
    fixture: subprocess.Popen | None,
    socket_path: Path,
) -> None:
    try:
        discovered = ui("running-apps")
        app_pids = list(set(app_pids + discovered.get("processIDs", [])))
    except (OSError, TestFailure, subprocess.SubprocessError):
        pass
    active = None
    try:
        active = service_request(socket_path, {"command": "status"}, timeout=2)
    except (OSError, TestFailure, ValueError, json.JSONDecodeError):
        pass
    for pid in app_pids:
        command = app_command_line(pid)
        if f"--socket {socket_path}" in command:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    if active and active.get("state") == "prepared":
        # The controller is gone and no browser capture was activated.
        # Cancel only this unstarted fixture transaction before closing it.
        try:
            service_request(socket_path, {"command": "cancel-prepare"}, timeout=3)
        except (OSError, TestFailure, ValueError, json.JSONDecodeError):
            pass
    elif active and active.get("state") in {"recording", "paused"}:
        try:
            wait_until(
                "fixture controller-loss safety recovery",
                lambda: (
                    status["state"] in {"failed", "complete"}
                    if (status := service_request(socket_path, {"command": "status"}, timeout=2))
                    else False
                ),
                timeout=10,
            )
        except TestFailure:
            pass
    current = None
    try:
        current = service_request(socket_path, {"command": "status"}, timeout=2)
    except (OSError, TestFailure, ValueError, json.JSONDecodeError):
        pass
    if current and current.get("state") in {"ready", "complete", "failed", "recovered", "closed"}:
        try:
            service_request(socket_path, {"command": "close"}, timeout=3)
        except (OSError, TestFailure, ValueError, json.JSONDecodeError):
            pass
    if fixture is not None and fixture.poll() is None:
        try:
            fixture.wait(timeout=10)
        except subprocess.TimeoutExpired:
            fixture.terminate()
            try:
                fixture.wait(timeout=4)
            except subprocess.TimeoutExpired:
                fixture.kill()
                fixture.wait(timeout=2)


def run_test() -> dict:
    global TRACE_PATH
    if sys.platform != "darwin":
        raise TestFailure("The autonomous UI test requires macOS.")

    if os.environ.get("RECORD_FLOW_SKIP_BUILD") == "1":
        build_summary = (
            "Skipped by explicit RECORD_FLOW_SKIP_BUILD=1; "
            "the existing bundle is checked below."
        )
    else:
        build = invoke([str(ROOT / "scripts" / "build-record-flow.sh")], timeout=120)
        build_summary = (
            build.stdout.strip().splitlines()[-1] if build.stdout.strip() else "built"
        )
    compile_ui = invoke(
        [
            "/usr/bin/swiftc",
            "-parse-as-library",
            "-O",
            str(ROOT / "tests" / "macos" / "record_flow_ui.swift"),
            "-o",
            str(UI_DRIVER),
        ],
        timeout=120,
    )
    evidence_root = ROOT / ".build"
    evidence_root.mkdir(exist_ok=True)
    run_name = "record-flow-ui-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run_dir = evidence_root / run_name
    run_dir.mkdir(mode=0o700)
    os.chmod(run_dir, 0o700)
    TRACE_PATH = run_dir / "ui-trace.jsonl"
    screenshots = run_dir / "screenshots"
    screenshots.mkdir(mode=0o700)

    assets = inspect_built_icon(run_dir)
    preflight = ui("preflight")
    for capability in ("accessibility", "postEvents", "screenCapture"):
        require(
            preflight.get(capability) is True,
            f"The macOS test process lacks {capability} authorization.",
        )
    existing = ui("running-apps")
    require(
        existing.get("count") == 0,
        "A Record Flow controller is already running; the UI test will not take it over.",
    )

    fixture = None
    watchdog = None
    app_pids: list[int] = []
    socket_path = run_dir / "fixture.sock"
    service_root = run_dir / "fixture"
    completed = False
    try:
        invoke(
            ["/usr/bin/defaults", "delete", "com.automaticumbrella.recordflow.ui-test"],
            check=False,
        )
        fixture, socket_path, metadata_path, service_root = launch_fixture(run_dir)
        initial = wait_until(
            "the disposable Selenium fixture service",
            lambda: (
                service_request(socket_path, {"command": "status"}, timeout=2)
                if socket_path.exists()
                else False
            ),
            timeout=60,
        )
        require(initial.get("state") == "ready", "The disposable browser did not start ready.")
        fixture_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        require(
            initial.get("webdriverSessionId") == fixture_metadata["webdriverSessionId"],
            "The fixture's browser session metadata does not match its live session.",
        )
        require(
            initial.get("browserAlive") is True
            and initial.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"]
            and initial.get("liveBrowserWindowHandle")
            == fixture_metadata["browserWindowHandle"],
            "The fixture could not confirm its live browser session and window.",
        )
        require(
            fixture_service_pids(socket_path) == [fixture_metadata["fixturePid"]],
            "The disposable run does not have exactly one fixture service.",
        )

        launch_app(
            socket_path,
            extra_arguments=("--test-simulate-microphone-denial",),
        )
        pid = wait_for_single_app()
        app_pids.append(pid)
        require(
            f"--socket {socket_path}" in app_command_line(pid),
            "The running native controller is not attached to the disposable fixture.",
        )
        initial = wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True,
            "the native app to connect to the disposable service",
            timeout=15,
        )

        dock_capture = ui("capture-dock", str(screenshots / "dock-idle.png"))
        menu_capture = ui("capture-menu", str(screenshots / "dock-menu-idle.png"))
        audio_input_row = next(
            (row for row in menu_capture.get("rows", []) if row.get("title") == "Audio Input"),
            None,
        )
        require(isinstance(audio_input_row, dict), "The Dock menu has no Audio Input submenu.")
        audio_options = audio_input_row.get("submenu", [])
        audio_titles = {item.get("title") for item in audio_options}
        require(
            {"None — video only", "System Default"}.issubset(audio_titles),
            f"The Audio Input submenu is incomplete: {sorted(str(item) for item in audio_titles)}",
        )
        named_devices = [
            item for item in audio_options
            if item.get("title") not in {"None — video only", "System Default"}
        ]
        require(named_devices, "macOS reported no named microphone input devices.")
        selected_default = [
            item.get("title") for item in audio_options if item.get("selected") is True
        ]
        require(
            selected_default == ["System Default"],
            f"The initial audio preference is not System Default: {selected_default}",
        )
        builtin_input_names: set[str] = set()
        audio_inventory = invoke(
            ["/usr/sbin/system_profiler", "SPAudioDataType", "-json"],
            timeout=25,
            check=False,
        )
        if audio_inventory.returncode == 0:
            try:
                inventory = json.loads(audio_inventory.stdout)
                sections = inventory.get("SPAudioDataType", [])
                builtin_input_names = {
                    item["_name"]
                    for section in sections if isinstance(section, dict)
                    for item in section.get("_items", []) if isinstance(item, dict)
                    and item.get("coreaudio_device_transport") == "coreaudio_device_type_builtin"
                    and item.get("coreaudio_device_input", 0) > 0
                    and isinstance(item.get("_name"), str)
                }
            except (TypeError, ValueError, json.JSONDecodeError):
                builtin_input_names = set()
        builtin_rows = [
            item for item in named_devices
            if any(
                item.get("title") == name
                or str(item.get("title", "")).startswith(name + " — ")
                for name in builtin_input_names
            )
        ]
        named_device = builtin_rows[0] if builtin_rows else named_devices[0]
        named_device_title = str(named_device["title"])
        named_device_is_builtin = bool(builtin_rows)
        assert_menu_rows(
            menu_capture.get("rows", []),
            enabled={
                "New Recording": True,
                "Pause": False,
                "Resume": False,
                "Close Browser Session": True,
            },
        )
        require(
            ui("stop-button").get("visible") is False,
            "A menu-bar stop item is visible while idle.",
        )
        require(
            ui("microphone-off-items").get("items") == [],
            "A custom microphone-off menu-bar item is visible while idle.",
        )
        running = ui("running-apps")
        require(running.get("count") == 1, "The idle app has duplicate native controllers.")
        denial_report = verify_simulated_permission_denial(socket_path, screenshots)
        ui("click-dock", "Quit")
        wait_until(
            "the denial-only controller to quit before normal capture",
            lambda: ui("running-apps").get("count") == 0,
            timeout=15,
        )
        launch_app(socket_path)
        pid = wait_for_single_app()
        app_pids.append(pid)
        require(
            f"--socket {socket_path}" in app_command_line(pid),
            "The normal controller is not attached to the disposable fixture.",
        )
        initial = wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True,
            "the normal native app to reconnect to the existing browser service",
            timeout=15,
        )
        require(
            initial.get("webdriverSessionId") == fixture_metadata["webdriverSessionId"],
            "Permission-denial recovery replaced the browser session.",
        )
        require(
            initial.get("browserAlive") is True
            and initial.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"]
            and initial.get("liveBrowserWindowHandle")
            == fixture_metadata["browserWindowHandle"],
            "Permission-denial recovery did not preserve the live browser window.",
        )
        require(
            fixture_service_pids(socket_path) == [fixture_metadata["fixturePid"]],
            "Permission-denial recovery created another fixture service.",
        )
        require(
            ui("stop-button").get("visible") is False,
            "A menu-bar item remained visible while idle after denial recovery.",
        )
        require(
            ui("microphone-off-items").get("items") == [],
            "A microphone-off menu-bar item remained after denial recovery.",
        )
        running = ui("running-apps")
        require(
            running.get("count") == 1,
            "A second native controller remained after denial recovery.",
        )
        pid = int(running["processIDs"][0])

        ui("select-audio-input", "None — video only")
        ui("click-dock", "Quit")
        wait_until(
            "the idle controller to quit before checking saved audio preference",
            lambda: ui("running-apps").get("count") == 0,
            timeout=15,
        )
        launch_app(socket_path)
        video_only_pid = wait_for_single_app()
        app_pids.append(video_only_pid)
        pid = video_only_pid
        wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True,
            "the restarted controller to reconnect before video-only capture",
            timeout=15,
        )
        persisted_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-persisted-video-only-selection.png"),
        )
        persisted_audio = next(
            row for row in persisted_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            [
                item["title"] for item in persisted_audio.get("submenu", [])
                if item.get("selected") is True
            ] == ["None — video only"],
            "The selected video-only preference did not survive app relaunch.",
        )
        video_only_started = start_recording_from_dock(
            socket_path,
            screenshots,
            "video-only",
            audio_mode="none",
        )
        video_only_directory = Path(video_only_started["outputDirectory"])
        require(
            video_only_started.get("audioMode") == "none"
            and video_only_started.get("audio") == "video-only"
            and video_only_started.get("microphoneActive") is False,
            "Video-only Start activated the microphone or reported the wrong mode.",
        )
        active_audio_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-video-only-recording.png"),
        )
        active_audio_row = next(
            row for row in active_audio_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            active_audio_row.get("enabled") is False
            and all(not item.get("enabled") for item in active_audio_row.get("submenu", [])),
            "The audio-input selection remained enabled during capture.",
        )
        ui("click-dock", "Pause")
        video_only_paused = wait_status(
            socket_path,
            lambda status: status.get("state") == "paused"
            and status.get("audioMode") == "none"
            and status.get("audio") == "video-only"
            and status.get("microphoneActive") is False,
            "video-only capture to pause without opening microphone input",
        )
        paused_audio_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-video-only-paused.png"),
        )
        paused_audio_row = next(
            row for row in paused_audio_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            paused_audio_row.get("enabled") is False
            and all(not item.get("enabled") for item in paused_audio_row.get("submenu", [])),
            "The audio-input selection remained enabled while paused.",
        )
        require(
            service_request(socket_path, {"command": "status"}).get("videoFrames")
            == video_only_paused.get("videoFrames"),
            "Video frames continued while the video-only flow was paused.",
        )
        ui("click-dock", "Resume")
        video_only_resumed = wait_status(
            socket_path,
            lambda status: status.get("state") == "recording"
            and status.get("audioMode") == "none"
            and status.get("audio") == "video-only"
            and status.get("microphoneActive") is False,
            "video-only capture to resume without microphone input",
        )
        service_request(socket_path, {"command": "test-click", "id": "next"})
        wait_until(
            "video-only frames after Resume",
            lambda: (
                status.get("videoFrames", 0) >= video_only_resumed.get("videoFrames", 0) + 12
                if (status := service_request(socket_path, {"command": "status"}))
                else False
            ),
            timeout=12,
        )
        ui("click-stop")
        video_only_saved = wait_for_video_only_save(socket_path)
        video_only_report = verify_recording(video_only_directory)
        video_only_manifest = json.loads(
            (video_only_directory / "manifest.json").read_text()
        )
        require(
            video_only_report.get("audioMode") == "none"
            and video_only_report.get("audioSource") == "none"
            and video_only_manifest.get("audioSelection") == "none"
            and video_only_manifest.get("audioDevice") is None
            and len(video_only_manifest.get("pauses", [])) == 1,
            "The video-only output metadata or Pause/Resume evidence is incomplete.",
        )
        require(
            not (video_only_directory / "commentary.wav").exists()
            and not list((video_only_directory / "segments").glob("audio-*.wav")),
            "Video-only capture created audio files.",
        )
        video_only_privacy = check_event_privacy(video_only_directory)
        ui("select-audio-input", "System Default")

        if os.environ.get("RECORD_FLOW_VIDEO_ONLY_ONLY") == "1":
            ui("click-dock", "Close Browser Session")
            wait_until(
                "the video-only fixture session to close",
                lambda: fixture.poll() is not None,
                timeout=20,
            )
            require(ui("running-apps").get("count") == 0, "The video-only controller remained open.")
            profile = service_root / "chrome-profile"
            require(
                remove_stopped_fixture_profile(profile, run_dir),
                "The video-only fixture profile was not cleaned up.",
            )
            completed = True
            summary = {
                "result": "video-only-pass",
                "microphoneCapture": "not-run",
                "audioInputSelection": "none",
                "videoOnlyRecording": {
                    **video_only_report,
                    **video_only_privacy,
                    "outputDirectory": str(video_only_directory),
                    "microphoneActiveAtStop": video_only_saved.get("microphoneActive") is False,
                    "noAudioFiles": (
                        not (video_only_directory / "commentary.wav").exists()
                        and not list((video_only_directory / "segments").glob("audio-*.wav"))
                    ),
                },
                "screenshots": sorted(
                    str(path.relative_to(run_dir)) for path in screenshots.glob("*.png")
                ),
                "evidenceDirectory": str(run_dir),
            }
            summary_path = run_dir / "summary.json"
            summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
            os.chmod(summary_path, 0o600)
            print(json.dumps(summary, indent=2, sort_keys=True))
            return summary

        ui("click-dock", "Quit")
        wait_until(
            "the video-only controller to quit before checking a missing remembered input",
            lambda: ui("running-apps").get("count") == 0,
            timeout=15,
        )
        launch_app(
            socket_path,
            extra_arguments=("--test-force-missing-audio-device",),
        )
        missing_device_pid = wait_for_single_app()
        app_pids.append(missing_device_pid)
        wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True,
            "the missing-device test controller to reconnect",
            timeout=15,
        )
        missing_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-missing-audio-device.png"),
        )
        missing_audio_row = next(
            row for row in missing_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            any(
                item.get("title") == "Fixture Missing Input (Unavailable)"
                and item.get("selected") is True
                and item.get("enabled") is False
                for item in missing_audio_row.get("submenu", [])
            ),
            "A remembered missing input was not visibly marked unavailable.",
        )
        before_missing_start = service_request(socket_path, {"command": "status"})
        ui("click-dock", "New Recording")
        wait_until(
            "the Dock menu to explain the unavailable selected input",
            lambda: any(
                "selected audio input is unavailable" in row.get("title", "").lower()
                for row in ui("dock-menu").get("dockRows", [])
            ),
            timeout=10,
        )
        after_missing_start = service_request(socket_path, {"command": "status"})
        require(
            after_missing_start.get("prepareCount") == before_missing_start.get("prepareCount")
            and after_missing_start.get("activateCount") == before_missing_start.get("activateCount")
            and after_missing_start.get("state") == before_missing_start.get("state")
            and after_missing_start.get("microphoneActive") is False,
            "Starting with a missing named input silently prepared or activated another device.",
        )
        ui("select-audio-input", "System Default")
        restored_audio_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-system-default-restored.png"),
        )
        restored_audio_row = next(
            row for row in restored_audio_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            [
                item.get("title") for item in restored_audio_row.get("submenu", [])
                if item.get("selected") is True
            ] == ["System Default"],
            "The missing-device state could not be safely changed back to System Default.",
        )
        ui("click-dock", "Quit")
        wait_until(
            "the missing-device controller to quit before real microphone capture",
            lambda: ui("running-apps").get("count") == 0,
            timeout=15,
        )
        launch_app(socket_path)
        restored_pid = wait_for_single_app()
        app_pids.append(restored_pid)
        wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True,
            "the normal controller to reconnect after the missing-device check",
            timeout=15,
        )
        clean_audio_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-system-default-persisted.png"),
        )
        clean_audio_row = next(
            row for row in clean_audio_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            [
                item.get("title") for item in clean_audio_row.get("submenu", [])
                if item.get("selected") is True
            ] == ["System Default"],
            "System Default did not persist after the missing-device recovery relaunch.",
        )
        pid = restored_pid

        # Each UI action is issued once; the fixture state is observed before proceeding.
        watchdog = start_watchdog(run_dir, socket_path, pid)
        first_started = start_recording_from_dock(
            socket_path,
            screenshots,
            "first",
            timeout=float(os.environ.get("RECORD_FLOW_PERMISSION_WAIT_SECONDS", "30")),
        )
        first_directory = Path(first_started["outputDirectory"])
        first_name = first_started.get("flowName")
        require(
            isinstance(first_name, str) and first_name.startswith("Recording "),
            "The Dock-started recording did not receive an automatic name.",
        )
        require(
            first_started.get("prepareCount") == 3
            and first_started.get("activateCount") == 2,
            "The first real capture did not issue exactly one start after denial testing.",
        )
        require(
            ui("stop-button").get("visible") is True,
            "The temporary menu-bar stop control did not appear after Start.",
        )
        recording_menu = ui("capture-menu", str(screenshots / "dock-menu-recording.png"))
        assert_menu_rows(
            recording_menu.get("rows", []),
            enabled={
                "New Recording": False,
                "Pause": True,
                "Resume": False,
                "Close Browser Session": False,
            },
        )
        stop_capture = ui("capture-stop", str(screenshots / "menu-bar-stop-recording.png"))
        require(stop_capture.get("width", 0) > 0, "The stop control has no visible screen bounds.")

        before_pause = service_request(socket_path, {"command": "status"})
        ui("click-dock", "Pause")
        paused = wait_status(
            socket_path,
            lambda status: status.get("state") == "paused"
            and status.get("microphoneActive") is False,
            "Dock-menu Pause to stop browser and microphone capture",
        )
        require(paused.get("pauseCount") == 2, "Pause issued more than one service operation.")
        pause_frames = paused.get("videoFrames", 0)
        private_action = service_request(socket_path, {"command": "test-click", "id": "secret"})
        require(
            private_action.get("privateClicks") == 1,
            "The paused-only fixture interaction did not occur.",
        )
        time.sleep(0.7)
        still_paused = service_request(socket_path, {"command": "status"})
        require(still_paused.get("state") == "paused", "The fixture unexpectedly resumed during Pause.")
        require(
            still_paused.get("microphoneActive") is False and still_paused.get("microphoneLevel") == 0,
            "The microphone remained active while paused.",
        )
        require(
            still_paused.get("videoFrames") == pause_frames,
            "Browser video frames continued to advance while paused.",
        )
        pause_menu = ui("capture-menu", str(screenshots / "dock-menu-paused.png"))
        assert_menu_rows(
            pause_menu.get("rows", []),
            enabled={
                "New Recording": False,
                "Pause": False,
                "Resume": True,
                "Close Browser Session": False,
            },
        )
        require(ui("stop-button").get("visible") is True, "Stop is unavailable while paused.")
        pause_capture = ui(
            "capture-stop",
            str(screenshots / "menu-bar-stop-paused.png"),
        )
        require(pause_capture.get("width", 0) > 0, "The paused stop control has no visible bounds.")

        ui("click-dock", "Resume")
        try:
            resumed = wait_status(
                socket_path,
                lambda status: status.get("state") == "recording"
                and status.get("microphoneActive") is True,
                "Dock-menu Resume to restart video and microphone capture",
            )
        except TestFailure as error:
            menu = ui(
                "capture-menu",
                str(screenshots / "dock-menu-resume-failure.png"),
            )
            titles = [row.get("title", "") for row in menu.get("rows", [])]
            raise TestFailure(f"{error}; visible Dock menu after Resume: {titles}") from error
        require(resumed.get("resumeCount") == 2, "Resume issued more than one service operation.")
        require(
            resumed.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"],
            "The browser session changed when recording resumed.",
        )
        post_resume = service_request(
            socket_path,
            {"command": "test-click", "id": "next"},
        )
        require(
            post_resume.get("state") == "Second local state",
            "The post-resume fixture action did not take effect.",
        )
        wait_until(
            "video frames after resume",
            lambda: (
                current.get("videoFrames", 0) >= pause_frames + 24
                if (current := service_request(socket_path, {"command": "status"}))
                else False
            ),
            timeout=12,
        )
        resume_capture = ui(
            "capture-stop",
            str(screenshots / "menu-bar-stop-resumed.png"),
        )
        require(resume_capture.get("width", 0) > 0, "The resumed stop control has no visible bounds.")
        ui("click-stop")
        saving_state = ui("stop-button")
        saving_capture = None
        if (
            saving_state.get("visible") is True
            and (
                saving_state.get("description") == "Saving recording"
                or saving_state.get("help") == "The recording is being finalized."
            )
        ):
            saving_capture = ui(
                "capture-stop",
                str(screenshots / "menu-bar-stop-saving.png"),
            )
        first_saved = wait_for_save(socket_path)
        require(first_saved.get("stopCount") == 2, "The first Stop was duplicated.")
        require(first_saved.get("audio") == "saved", "The first save did not release microphone capture.")
        require(ui("stop-button").get("visible") is False, "The temporary stop item survived a successful save.")
        require(
            ui("microphone-off-items").get("items") == [],
            "A microphone-off menu-bar item remained after the first save.",
        )
        first_report = verify_recording(first_directory)
        first_manifest = json.loads((first_directory / "manifest.json").read_text())
        require(
            first_manifest.get("audioMode") == "microphone"
            and first_manifest.get("audioSelection") == "system-default"
            and isinstance(first_manifest.get("audioDevice", {}).get("uid"), str)
            and isinstance(first_manifest.get("audioDevice", {}).get("name"), str),
            "System Default was not resolved to one concrete microphone for the first flow.",
        )
        privacy_report = check_event_privacy(first_directory)
        require(
            first_report.get("captureGaps") == 0,
            "An intentional pause was incorrectly counted as a browser-frame gap.",
        )
        require(
            first_saved.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"],
            "The first recording changed the fixture browser session.",
        )

        saved_menu = ui("capture-menu", str(screenshots / "dock-menu-saved.png"))
        saved_rows = {item["title"]: item["enabled"] for item in saved_menu.get("rows", [])}
        require(
            saved_rows.get("Show recording in Finder") is True,
            "The saved-recording Finder action is missing.",
        )
        require(
            saved_rows.get("New Recording") is True,
            "The app is not ready for a second recording.",
        )
        wait_until(
            "a distinct second-based automatic recording name",
            lambda: datetime.now().strftime("Recording %Y-%m-%d %H.%M.%S") != first_name,
            timeout=2,
            interval=0.05,
        )
        initial_window_handle = fixture_metadata["browserWindowHandle"]
        require(
            first_saved.get("browserAlive") is True
            and first_saved.get("liveBrowserWindowHandle") == initial_window_handle,
            "The browser window changed during the first recording.",
        )

        second_started = start_recording_from_dock(
            socket_path,
            screenshots,
            "second",
        )
        require(
            second_started.get("prepareCount") == 4
            and second_started.get("activateCount") == 3,
            "The second Dock start issued an unexpected number of service operations.",
        )
        second_directory = Path(second_started["outputDirectory"])
        second_name = second_started.get("flowName")
        require(second_directory != first_directory, "The second capture would overwrite the first.")
        require(
            second_started.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"],
            "The second recording created a new browser session.",
        )
        require(
            second_started.get("browserAlive") is True
            and second_started.get("liveBrowserWindowHandle") == initial_window_handle,
            "The second recording did not reuse the existing browser window.",
        )
        duplicate_menu = ui("capture-menu", str(screenshots / "dock-menu-duplicate-start.png"))
        assert_menu_rows(
            duplicate_menu.get("rows", []),
            enabled={
                "New Recording": False,
                "Pause": True,
                "Resume": False,
                "Close Browser Session": False,
            },
        )
        launch_app(socket_path, new_instance=True)
        launch_app(socket_path, new_instance=True)
        time.sleep(0.8)
        running = ui("running-apps")
        require(
            running.get("count") == 1,
            "A duplicate app launch created a second native recording controller.",
        )
        second_during_duplicate = service_request(socket_path, {"command": "status"})
        require(
            second_during_duplicate.get("state") == "recording",
            "The duplicate launch changed the active recording state.",
        )
        require(
            second_during_duplicate.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"],
            "The duplicate launch replaced the browser session.",
        )
        require(
            second_during_duplicate.get("prepareCount") == 4
            and second_during_duplicate.get("activateCount") == 3,
            "Repeated launches triggered a duplicate recording start.",
        )
        require(
            fixture_service_pids(socket_path) == [fixture_metadata["fixturePid"]],
            "Repeated launches created another browser service.",
        )
        wait_until(
            "second recording frames",
            lambda: (
                current.get("videoFrames", 0) >= 24
                if (current := service_request(socket_path, {"command": "status"}))
                else False
            ),
            timeout=12,
        )
        ui("click-stop")
        second_saved = wait_for_save(socket_path)
        require(second_saved.get("stopCount") == 3, "The second Stop was duplicated.")
        second_report = verify_recording(second_directory)
        require(second_directory != first_directory, "The second output directory is not unique.")
        require(
            second_name != first_name,
            "The two automatic recording names were not unique.",
        )
        require(
            second_saved.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"],
            "The second recording did not preserve the original browser session.",
        )
        require(
            ui("stop-button").get("visible") is False,
            "The temporary stop item survived the second successful save.",
        )
        require(
            ui("microphone-off-items").get("items") == [],
            "A microphone-off menu-bar item remained after the second save.",
        )

        explicit_flow_name = "Record Flow UI Explicit Name"
        ui("select-audio-input", named_device_title)
        changed_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-named-audio-input.png"),
        )
        changed_audio = next(
            row for row in changed_menu["rows"] if row.get("title") == "Audio Input"
        )
        require(
            [
                item["title"] for item in changed_audio.get("submenu", [])
                if item.get("selected") is True
            ] == [named_device_title],
            "The named audio input did not become the selected Dock-menu option.",
        )
        service_request(
            socket_path,
            {"command": "set-flow", "flow": explicit_flow_name},
        )
        explicit_menu_title = f"New Recording — {explicit_flow_name}"

        def explicit_menu_ready():
            ui("dismiss-dock-menu")
            return (
                explicit_menu_title
                if any(
                    row.get("title") == explicit_menu_title
                    for row in ui(
                        "capture-menu",
                        str(screenshots / "dock-menu-explicit-name.png"),
                    ).get("rows", [])
                )
                else False
            )

        wait_until(
            "the Dock menu to display the explicitly queued recording name",
            explicit_menu_ready,
            timeout=10,
        )
        explicit_started = start_recording_from_dock(
            socket_path,
            screenshots,
            "explicit-name",
            menu_title=explicit_menu_title,
        )
        require(
            explicit_started.get("flowName") == explicit_flow_name,
            "Dock Start did not apply the explicitly requested recording name.",
        )
        require(
            explicit_started.get("prepareCount") == 5
            and explicit_started.get("activateCount") == 4,
            "The explicit-name Dock start issued an unexpected number of operations.",
        )
        explicit_directory = Path(explicit_started["outputDirectory"])
        require(
            explicit_directory not in {first_directory, second_directory},
            "The explicitly named recording would overwrite an earlier recording.",
        )
        ui("click-stop")
        explicit_saved = wait_for_save(socket_path)
        require(
            explicit_saved.get("stopCount") == 4,
            "The explicitly named recording's Stop was duplicated.",
        )
        explicit_report = verify_recording(explicit_directory)
        explicit_manifest = json.loads((explicit_directory / "manifest.json").read_text())
        resolved_device_name = explicit_manifest.get("audioDevice", {}).get("name")
        selected_device_label = named_device_title
        require(
            explicit_manifest.get("audioMode") == "microphone"
            and explicit_manifest.get("audioSelection") == "device"
            and isinstance(resolved_device_name, str)
            and (
                resolved_device_name == selected_device_label
                or selected_device_label.startswith(resolved_device_name + " — ")
            )
            and isinstance(explicit_manifest.get("audioDevice", {}).get("uid"), str)
            and bool(explicit_manifest.get("audioDevice", {}).get("uid")),
            "The named-device recording does not identify its resolved audio input.",
        )
        require(
            explicit_report.get("flowName") == explicit_flow_name,
            "The explicitly named recording manifest contains a different name.",
        )
        require(
            explicit_saved.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"]
            and explicit_saved.get("liveBrowserWindowHandle") == initial_window_handle,
            "The explicitly named recording did not reuse the live browser window.",
        )

        audio_loss_started = start_recording_from_dock(
            socket_path,
            screenshots,
            "audio-input-loss",
        )
        audio_loss_directory = Path(audio_loss_started["outputDirectory"])
        service_request(
            socket_path,
            {"command": "test-simulate-audio-input-loss"},
        )
        audio_loss_status = wait_status(
            socket_path,
            lambda status: status.get("state") == "recovered"
            and status.get("audioSource") == "microphone-partial"
            and status.get("microphoneActive") is False,
            "the recorder to preserve partial output after audio-input loss",
            timeout=20,
        )
        audio_loss_manifest = json.loads(
            (audio_loss_directory / "manifest.json").read_text()
        )
        require(
            audio_loss_manifest.get("status") == "incomplete"
            and "stopped producing samples" in audio_loss_manifest.get("audioFailure", "")
            and (audio_loss_directory / "browser.mp4").is_file(),
            "Audio-input loss was not preserved as an honest partial recording.",
        )
        require(
            ui("stop-button").get("visible") is False
            and any(
                "Partial" in row.get("title", "")
                for row in ui("dock-menu").get("dockRows", [])
            ),
            "The Dock menu did not report audio-input loss as partial.",
        )

        # Deliberately crash the seventh recording start to exercise restart recovery.
        controller_interrupted = start_recording_from_dock(
            socket_path,
            screenshots,
            "controller-interruption",
            minimum_frames=24,
        )
        require(
            controller_interrupted.get("prepareCount") == 7
            and controller_interrupted.get("activateCount") == 6,
            "The interrupted Dock start issued an unexpected number of service operations.",
        )
        controller_partial_directory = Path(controller_interrupted["outputDirectory"])
        controller_pid = int(ui("running-apps")["processIDs"][0])
        command_line = app_command_line(controller_pid)
        require(
            f"--socket {socket_path}" in command_line,
            "The interruption test did not identify its own fixture controller.",
        )
        os.kill(controller_pid, signal.SIGKILL)
        wait_status(
            socket_path,
            lambda status: status.get("state") == "failed"
            and status.get("microphoneActive") is False
            and status.get("microphoneLevel") == 0,
            "fixture detection and microphone release after controller loss",
            timeout=15,
        )
        require(not app_command_line(controller_pid), "The intentionally interrupted controller survived.")
        launch_app(socket_path)
        recovered_pid = wait_for_single_app()
        app_pids.append(recovered_pid)
        recovered = wait_status(
            socket_path,
            lambda status: status.get("state") == "recovered"
            and status.get("microphoneActive") is False
            and status.get("microphoneLevel") == 0,
            "the replacement controller to recover the interrupted output",
            timeout=20,
        )
        wait_for_partial_recovery(controller_partial_directory)
        recovered = service_request(socket_path, {"command": "status"})
        controller_partial_report = validate_partial_recording(controller_partial_directory)
        require(
            recovered.get("recoverCount") == 1
            and recovered.get("stopCount") == 5,
            "Controller-loss recovery duplicated a Stop or recovery operation.",
        )
        require(
            recovered.get("browserAlive") is True
            and recovered.get("liveWebdriverSessionId")
            == fixture_metadata["webdriverSessionId"]
            and recovered.get("liveBrowserWindowHandle") == initial_window_handle,
            "Controller recovery closed or replaced the browser session.",
        )
        require(
            ui("stop-button").get("visible") is False,
            "A stop item remained after the interrupted recording was recovered.",
        )

        controller_partial_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-controller-recovered-partial.png"),
        )
        partial_rows = {
            item["title"]: item["enabled"]
            for item in controller_partial_menu.get("rows", [])
        }
        require(
            any("Partial" in title for title in partial_rows),
            "The Dock menu does not report controller-loss capture as partial.",
        )
        require(
            partial_rows.get("Close Browser Session") is True,
            "The recovered fixture session cannot be closed from the Dock menu.",
        )
        require(
            ui("microphone-off-items").get("items") == [],
            "A microphone-off menu-bar item remained after controller recovery.",
        )

        # Close the controller-loss fixture before initializing a separate
        # browser-loss fixture, so the recovery scenarios cannot share state.
        first_fixture_profile = service_root / "chrome-profile"
        ui("click-dock", "Close Browser Session")
        wait_until(
            "the controller-loss fixture service to close before the next scenario",
            lambda: fixture.poll() is not None,
            timeout=20,
        )
        require(not socket_path.exists(), "The controller-loss fixture socket survived closure.")
        require(
            remove_stopped_fixture_profile(first_fixture_profile, run_dir),
            "The controller-loss fixture browser profile was not cleaned up.",
        )
        if ui("running-apps").get("count") != 0:
            ui("click-dock", "Quit")
        wait_until(
            "the controller-loss native controller to quit before the next scenario",
            lambda: ui("running-apps").get("count") == 0,
            timeout=15,
        )
        stop_owned_process(watchdog)
        watchdog = None
        first_log = getattr(fixture, "_record_flow_log_file", None)
        if first_log is not None:
            first_log.close()

        fixture, socket_path, metadata_path, service_root = launch_fixture(
            run_dir,
            fixture_name="browser-loss-fixture",
        )
        browser_initial = wait_until(
            "the independently initialized browser-loss fixture",
            lambda: (
                status
                if socket_path.exists()
                and (status := service_request(socket_path, {"command": "status"}, timeout=2))
                else False
            ),
            timeout=60,
        )
        require(
            browser_initial.get("state") == "ready"
            and browser_initial.get("browserAlive") is True,
            "The independent browser-loss fixture did not start with a live browser.",
        )
        browser_loss_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        browser_loss_window_handle = browser_loss_metadata["browserWindowHandle"]
        require(
            browser_loss_metadata["webdriverSessionId"]
            != fixture_metadata["webdriverSessionId"],
            "The browser-loss recovery scenario reused the controller-loss WebDriver session.",
        )
        require(
            browser_initial.get("liveWebdriverSessionId")
            == browser_loss_metadata["webdriverSessionId"]
            and browser_initial.get("liveBrowserWindowHandle")
            == browser_loss_window_handle,
            "The independent browser-loss fixture could not verify its live browser window.",
        )
        require(
            fixture_service_pids(socket_path) == [browser_loss_metadata["fixturePid"]],
            "The independent browser-loss scenario has more than one fixture service.",
        )
        launch_app(socket_path)
        browser_app_pid = wait_for_single_app()
        app_pids.append(browser_app_pid)
        browser_initial = wait_status(
            socket_path,
            lambda status: status.get("service") == "ready"
            and status.get("controllerConnected") is True
            and status.get("liveWebdriverSessionId")
            == browser_loss_metadata["webdriverSessionId"]
            and status.get("liveBrowserWindowHandle") == browser_loss_window_handle,
            "the native app to connect to the independent browser-loss fixture",
            timeout=15,
        )
        watchdog = start_watchdog(run_dir, socket_path, browser_app_pid)

        browser_interrupted = start_recording_from_dock(
            socket_path,
            screenshots,
            "browser-interruption",
            minimum_frames=24,
        )
        require(
            browser_interrupted.get("prepareCount") == 1
            and browser_interrupted.get("activateCount") == 1,
            "The browser-loss Dock start issued an unexpected number of operations.",
        )
        browser_partial_directory = Path(browser_interrupted["outputDirectory"])
        require(
            browser_interrupted.get("browserAlive") is True
            and browser_interrupted.get("liveWebdriverSessionId")
            == browser_loss_metadata["webdriverSessionId"]
            and browser_interrupted.get("liveBrowserWindowHandle")
            == browser_loss_window_handle,
            "Browser-loss capture did not begin with its independently initialized live window.",
        )
        loss = service_request(socket_path, {"command": "test-browser-loss"})
        require(
            loss.get("browserClosed") is True
            and loss.get("webdriverSessionId")
            == browser_loss_metadata["webdriverSessionId"],
            "The browser-loss test did not close the disposable WebDriver session.",
        )
        profile = service_root / "chrome-profile"
        wait_until(
            "the disposable Chrome processes to exit after browser loss",
            lambda: not chrome_processes_for_profile(profile),
            timeout=15,
        )
        browser_lost = wait_status(
            socket_path,
            lambda status: status.get("state") == "recovered"
            and status.get("recoverCount") == 1
            and status.get("microphoneActive") is False
            and status.get("microphoneLevel") == 0
            and status.get("browserAlive") is False,
            "native recovery and microphone release after browser loss",
            timeout=20,
        )
        wait_for_partial_recovery(browser_partial_directory)
        browser_partial_report = validate_partial_recording(browser_partial_directory)
        require(
            browser_lost.get("stopCount") == 0,
            "Browser-loss recovery issued a duplicate Stop.",
        )
        require(
            ui("stop-button").get("visible") is False,
            "A stop item remained after browser-loss recovery.",
        )
        require(
            ui("microphone-off-items").get("items") == [],
            "A microphone-off menu-bar item remained after browser-loss recovery.",
        )
        browser_partial_menu = ui(
            "capture-menu",
            str(screenshots / "dock-menu-browser-recovered-partial.png"),
        )
        require(
            any("Partial" in row["title"] for row in browser_partial_menu.get("rows", [])),
            "The Dock menu does not report browser-loss capture as partial.",
        )

        finder = ui("finder-select", str(APP))
        require(finder.get("selectedInFinder") == str(APP), "Finder did not select the app bundle.")
        finder_state = wait_until(
            "Finder to show the Record Flow bundle",
            lambda: (
                state
                if (state := ui("finder-state"))["frontmost"] == "com.apple.finder"
                and state["windows"]
                else False
            ),
            timeout=15,
        )
        finder_screenshot = ui(
            "capture-finder",
            str(screenshots / "finder-record-flow-icon.png"),
        )
        require(
            finder_screenshot.get("windowTitle") == ".build",
            "Finder did not visually expose the selected Record Flow app bundle.",
        )
        switcher = ui("capture-switcher", str(screenshots / "command-tab.png"))

        # Close the disposable Selenium session from the actual Dock menu.
        ui("click-dock", "Close Browser Session")
        wait_until(
            "the disposable fixture service to close",
            lambda: fixture.poll() is not None,
            timeout=20,
        )
        require(not socket_path.exists(), "The fixture control socket survived cleanup.")
        require(
            ui("running-apps").get("count") == 0,
            "The native test controller remained open after closing the fixture session.",
        )
        profile = service_root / "chrome-profile"
        require(
            remove_stopped_fixture_profile(profile, run_dir),
            "The disposable Chrome process or profile was not cleaned up.",
        )
        require(
            not (run_dir / "safety-watchdog.json").exists(),
            "The independent safety watchdog had to terminate the test.",
        )
        completed = True

        summary = {
            "result": "pass",
            "app": str(APP),
            "build": build_summary,
            "icon": assets,
            "menuBarStopControl": {
                "recordingScreenshot": stop_capture,
                "pausedScreenshot": pause_capture,
                "resumedScreenshot": resume_capture,
                "savingScreenshot": saving_capture,
            },
            "preflight": preflight,
            "screenshots": sorted(str(path.relative_to(run_dir)) for path in screenshots.glob("*.png")),
            "permissionDenial": denial_report,
            "videoOnlyRecording": {
                **video_only_report,
                **video_only_privacy,
                "outputDirectory": str(video_only_directory),
                "microphoneActiveAtStop": video_only_saved.get("microphoneActive") is False,
                "noAudioFiles": (
                    not (video_only_directory / "commentary.wav").exists()
                    and not list((video_only_directory / "segments").glob("audio-*.wav"))
                ),
            },
            "missingInputHandling": {
                "unavailableStateVisible": True,
                "startPreparedOrActivated": False,
                "selectionRestored": "System Default",
            },
            "firstRecording": {
                **first_report,
                **privacy_report,
                "automaticName": first_name,
                "outputDirectory": str(first_directory),
                "microphoneReleased": first_saved.get("audio") == "saved",
            },
            "secondRecording": {
                **second_report,
                "automaticName": second_name,
                "outputDirectory": str(second_directory),
                "browserSessionReused": (
                    second_saved.get("liveWebdriverSessionId")
                    == fixture_metadata["webdriverSessionId"]
                ),
                "duplicateLaunchPrevented": True,
            },
            "explicitlyNamedRecording": {
                **explicit_report,
                "requestedName": explicit_flow_name,
                "outputDirectory": str(explicit_directory),
                "selectedInput": {
                    "menuTitle": named_device_title,
                    "resolvedName": resolved_device_name,
                    "uid": explicit_manifest.get("audioDevice", {}).get("uid"),
                    "builtInHardware": named_device_is_builtin,
                    "sampleFrames": (
                        explicit_manifest.get("audioSegments", [{}])[0].get("frames", 0)
                        if explicit_manifest.get("audioSegments")
                        else 0
                    ),
                },
                "browserSessionReused": (
                    explicit_saved.get("liveWebdriverSessionId")
                    == fixture_metadata["webdriverSessionId"]
                ),
            },
            "controllerLossRecovery": controller_partial_report,
            "browserLossRecovery": browser_partial_report,
            "recoveryScenariosIndependentlyInitialized": (
                browser_loss_metadata["webdriverSessionId"]
                != fixture_metadata["webdriverSessionId"]
            ),
            "serviceOperations": {
                "controllerLossScenario": {
                    "prepare": controller_interrupted.get("prepareCount"),
                    "activate": controller_interrupted.get("activateCount"),
                    "pause": recovered.get("pauseCount"),
                    "resume": recovered.get("resumeCount"),
                    "stop": recovered.get("stopCount"),
                    "recover": recovered.get("recoverCount"),
                    "cancelPrepare": recovered.get("cancelPrepareCount"),
                },
                "browserLossScenario": {
                    "prepare": browser_lost.get("prepareCount"),
                    "activate": browser_lost.get("activateCount"),
                    "pause": browser_lost.get("pauseCount"),
                    "resume": browser_lost.get("resumeCount"),
                    "stop": browser_lost.get("stopCount"),
                    "recover": browser_lost.get("recoverCount"),
                    "cancelPrepare": browser_lost.get("cancelPrepareCount"),
                },
                "oneServicePerScenario": True,
                "scenariosRanSequentially": True,
                "singleNativeControllerDuringOverlap": True,
            },
            "microphoneReleasedAfterControllerLoss": (
                recovered.get("microphoneActive") is False
                and recovered.get("microphoneLevel") == 0
            ),
            "microphoneReleasedAfterBrowserLoss": (
                browser_lost.get("microphoneActive") is False
                and browser_lost.get("microphoneLevel") == 0
            ),
            "audioInputLoss": {
                "state": audio_loss_status.get("state"),
                "audioSource": audio_loss_status.get("audioSource"),
                "manifestStatus": audio_loss_manifest.get("status"),
                "failure": audio_loss_manifest.get("audioFailure"),
            },
            "finder": finder_state,
            "finderScreenshot": finder_screenshot,
            "appSwitcher": switcher,
            "cleanup": {
                "fixtureClosedFromDock": True,
                "controllerLossFixtureProfileRemoved": not first_fixture_profile.exists(),
                "socketRemoved": not socket_path.exists(),
                "browserProfileRemoved": not profile.exists(),
                "nativeControllerClosed": ui("running-apps").get("count") == 0,
            },
            "evidenceDirectory": str(run_dir),
        }
        summary_path = run_dir / "summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
        os.chmod(summary_path, 0o600)
        print(json.dumps(summary, indent=2, sort_keys=True))
        return summary
    finally:
        if not completed:
            safe_close_fixture(app_pids, fixture, socket_path)
            if fixture is not None and fixture.poll() is not None:
                try:
                    remove_stopped_fixture_profile(
                        service_root / "chrome-profile",
                        run_dir,
                    )
                except (OSError, TestFailure):
                    pass
        stop_owned_process(watchdog)
        invoke(
            ["/usr/bin/defaults", "delete", "com.automaticumbrella.recordflow.ui-test"],
            check=False,
        )
        if fixture is not None:
            log_file = getattr(fixture, "_record_flow_log_file", None)
            if log_file is not None:
                log_file.close()


if __name__ == "__main__":
    try:
        run_test()
    except (TestFailure, ValidationError, OSError, subprocess.SubprocessError) as error:
        print(f"Record Flow macOS UI test failed: {error}", file=sys.stderr)
        raise SystemExit(1)
