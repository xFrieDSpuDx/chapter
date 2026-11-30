"""Install a reviewed Debian release using the appliance's local release manager."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import __version__
from .software_update import (
    SoftwareUpdateState,
    current_boot_id,
    load_update_state,
    save_update_state,
    update_state_is_active,
    version_tuple,
    wait_for_update_display_ready,
)


CURRENT = Path("/opt/chapter-player/current")
RECORDS = Path("/var/lib/chapter-local-release")
SOURCE = Path("/etc/chapter-package-updates.json")
REVIEW_PACKAGE = RECORDS / "review.deb"
UNIT = "chapter-package-update.service"
PACKAGE_LIMIT = 32 * 1024 * 1024
METADATA_LIMIT = 1024 * 1024
BUILD_ID = re.compile(r"[0-9a-f]{12}")
PACKAGE_NAME = re.compile(r"chapter-local-[0-9a-f]{16}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
DOWNLOAD_HOSTS = {
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
}


class PackageUpdateError(RuntimeError):
    """The update could not be safely prepared or installed."""


@dataclass(frozen=True)
class Selection:
    package: str
    build: str


@dataclass(frozen=True)
class Offer:
    version: str
    digest: str
    size: int
    download_url: str = ""

    def __post_init__(self) -> None:
        if not SHA256.fullmatch(self.digest) or not 0 < self.size <= PACKAGE_LIMIT:
            raise PackageUpdateError("The release package has invalid size or checksum metadata.")


def selected_package() -> Selection:
    path = CURRENT.resolve(strict=True)
    manifest = json.loads((path.parent / "release.json").read_bytes())
    if (
        path.parent.parent != CURRENT.parent
        or path.name not in ("candidate", "fallback")
        or not PACKAGE_NAME.fullmatch(path.parent.name)
        or manifest["package"] != path.parent.name
        or not BUILD_ID.fullmatch(manifest[path.name])
    ):
        raise PackageUpdateError("The installed Chapter package could not be identified.")
    source = manifest["previous_package"] if path.name == "fallback" else manifest["package"]
    if not PACKAGE_NAME.fullmatch(source):
        raise PackageUpdateError("The installed Chapter package could not be identified.")
    return Selection(source, manifest[path.name])


class ReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        original = urlsplit(req.full_url)
        target = urlsplit(newurl)
        if original.hostname not in DOWNLOAD_HOSTS or (
            target.scheme != "https" or target.netloc not in DOWNLOAD_HOSTS
        ):
            raise PackageUpdateError("The release repository returned an unexpected redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_github(url: str):
    request = Request(
        url, headers={"Accept": "application/vnd.github+json", "User-Agent": "Chapter-Player"}
    )
    return build_opener(ReleaseRedirects()).open(request, timeout=10)


def newer_version(value: str) -> bool:
    parsed = version_tuple(value)
    current = version_tuple(__version__)
    return bool(parsed and current and value == ".".join(map(str, parsed)) and parsed > current)


def github_offer(repository: str, build: str) -> Offer | None:
    if not REPOSITORY.fullmatch(repository):
        raise PackageUpdateError("Configure the GitHub release source as owner/repository.")
    try:
        with open_github(f"https://api.github.com/repos/{repository}/releases/latest") as response:
            data = response.read(METADATA_LIMIT + 1)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    if len(data) > METADATA_LIMIT:
        raise PackageUpdateError("Release metadata exceeds the supported size.")
    release = json.loads(data)
    tag = release["tag_name"]
    if (
        release.get("draft")
        or release.get("prerelease")
        or not tag.startswith("v")
        or not newer_version(tag[1:])
    ):
        return None
    name = f"chapter-update-from-{build}.deb"
    for asset in release["assets"]:
        if asset["name"] == name and asset["state"] == "uploaded":
            url = f"https://github.com/{repository}/releases/download/{tag}/{name}"
            if asset.get("browser_download_url") != url:
                raise PackageUpdateError("The release has an unexpected package download address.")
            digest = asset.get("digest") or ""
            if not digest.startswith("sha256:"):
                raise PackageUpdateError("The release package is missing a SHA-256 checksum.")
            return Offer(tag[1:], digest.removeprefix("sha256:"), asset["size"], url)
    raise PackageUpdateError(f"Version {tag} has no upgrade package for build {build}.")


def available_offer(build: str) -> Offer | None:
    attributes = SOURCE.lstat()
    if attributes.st_uid != 0 or not stat.S_ISREG(attributes.st_mode) or attributes.st_mode & 0o022:
        raise PackageUpdateError(
            "The package update source must be a root-owned configuration file."
        )
    config = json.loads(SOURCE.read_bytes())
    if set(config) == {"repository"}:
        return github_offer(config["repository"], build)
    if set(config) == {"review"}:
        review = config["review"]
        version = review["version"]
        if review["from_build"] == build and newer_version(version):
            return Offer(version, review["sha256"], review["size"])
        return None
    raise PackageUpdateError("The package update source is invalid.")


def offer_status(build: str) -> dict:
    try:
        offer = available_offer(build)
    except (OSError, ValueError, TypeError, KeyError, PackageUpdateError) as error:
        message = (
            str(error)
            if isinstance(error, PackageUpdateError)
            else "The release source could not be read. Try again shortly."
        )
        return {"phase": "error", "message": message}
    if offer is None:
        return {"phase": "current"}
    return {
        "phase": "available",
        "updateAvailable": True,
        "latestVersion": offer.version,
        "offerId": offer.digest,
    }


def status_payload(reads) -> dict:
    base = {"packageInstall": True, "updateAvailable": False}
    state = load_update_state()
    if update_state_is_active(state):
        return {
            **base,
            "phase": "installing",
            "installationStage": state.phase,
            "latestVersion": state.target_version,
            "message": state.message,
        }
    try:
        source = SOURCE.lstat()
        current = selected_package()
    except FileNotFoundError:
        return {
            **base,
            "phase": "local",
            "message": "No package update source is configured on this Pi.",
        }
    except (OSError, ValueError, TypeError, KeyError, PackageUpdateError):
        return {
            **base,
            "phase": "error",
            "message": "The installed Chapter package could not be identified.",
        }
    key = ("package-update", current, source.st_ino, source.st_mtime_ns)
    status, waiting = reads.get(key, lambda: offer_status(current.build))
    if (
        state.phase == "completed"
        and state.target_version == __version__
        and not (status or {}).get("updateAvailable")
    ):
        return {**base, "phase": "completed", "message": state.message}
    if state.phase == "failed" or state.phase in (
        "downloading",
        "installing",
        "verifying",
        "rolling_back",
    ):
        message = (
            state.message
            if state.phase == "failed"
            else "The update was interrupted. Check the installed build and try again."
        )
        return {
            **base,
            **(status or {}),
            "phase": "failed",
            "message": message,
            "checking": waiting,
        }
    return {
        **base,
        **(status or {}),
        "phase": (status or {}).get("phase", "checking" if waiting else "error"),
    }


def save_status(phase: str, version: str, message: str) -> None:
    save_update_state(
        SoftwareUpdateState(
            phase=phase,
            target_version=version,
            message=message,
            updated_at=time.time(),
            boot_id=current_boot_id(),
        )
    )


def update_command(version: str, digest: str) -> list[str]:
    return [
        "systemd-run",
        "--no-block",
        "--collect",
        f"--unit={UNIT}",
        f"--property=WorkingDirectory={CURRENT}",
        "--setenv=ABS_KIDS_PLAYER_STATE_DIR=/home/chapter/.local/state/abs-kids-player",
        "--setenv=ABS_KIDS_PLAYER_STORAGE_OWNER=chapter",
        "/usr/bin/python3",
        "-EsB",
        "-m",
        "abs_kids_player.package_update",
        version,
        digest,
    ]


def download_package(offer: Offer, destination: Path) -> None:
    hasher = hashlib.sha256()
    remaining = offer.size
    source = open_github(offer.download_url) if offer.download_url else REVIEW_PACKAGE.open("rb")
    deadline = time.monotonic() + 180
    with source, destination.open("xb") as output:
        while block := source.read(min(65536, remaining + 1)):
            remaining -= len(block)
            if remaining < 0:
                raise PackageUpdateError("The update package is larger than advertised.")
            if time.monotonic() > deadline:
                raise PackageUpdateError("The update download timed out.")
            hasher.update(block)
            output.write(block)
    if remaining or hasher.hexdigest() != offer.digest:
        raise PackageUpdateError("The update package checksum does not match the reviewed release.")


def run(*args: str, timeout: int = 120) -> str:
    return subprocess.check_output(
        args, text=True, stderr=subprocess.STDOUT, timeout=timeout
    ).strip()


def inspect_package(path: Path, current: Selection, version: str) -> tuple[str, str]:
    def field(name: str) -> str:
        return run("dpkg-deb", "--field", str(path), name)

    package, build = field("Package"), field("X-Chapter-Build")
    if (
        not PACKAGE_NAME.fullmatch(package)
        or not BUILD_ID.fullmatch(build)
        or build == current.build
    ):
        raise PackageUpdateError("The Debian package does not identify a new Chapter build.")
    if (
        field("Architecture") != "all"
        or field("X-Chapter-Version") != version
        or field("X-Chapter-Fallback") != current.build
        or field("X-Chapter-Previous-Package") != current.package
    ):
        raise PackageUpdateError(
            "The package is incompatible with the installed build or reviewed version."
        )
    return package, build


def install_package(version: str, digest: str) -> None:
    current = selected_package()
    offer = available_offer(current.build)
    if offer is None or (offer.version, offer.digest) != (version, digest):
        raise PackageUpdateError("The available release changed. Review it again in System.")
    with tempfile.TemporaryDirectory(prefix="web-update-", dir=RECORDS) as directory:
        path = Path(directory) / "chapter.deb"
        download_package(offer, path)
        package, build = inspect_package(path, current, version)
        if selected_package() != current:
            raise PackageUpdateError(
                "The installed build changed. Check for updates again in System."
            )
        run("dpkg", "-i", str(path))
        save_status("installing", version, "Pausing playback and preparing to restart Chapter.")
        wait_for_update_display_ready()
        save_status(
            "verifying",
            version,
            "Restarting Chapter and checking its display, controls and downloads.",
        )
        try:
            run(
                "/usr/bin/python3",
                "-IB",
                str(CURRENT.parent / package / "release.py"),
                "activate",
                timeout=480,
            )
        except subprocess.CalledProcessError as error:
            # The manager checks the restored services before reporting a successful rollback.
            if "The previous player build was restored:" in (error.output or ""):
                raise PackageUpdateError(
                    f"Update failed. Chapter restored build {current.build}."
                ) from error
            raise
    save_status("completed", version, f"Updated to v{version}, build {build}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("digest")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.exit(1, "Run the update as root.\n")
    try:
        if not newer_version(args.version) or not SHA256.fullmatch(args.digest):
            raise PackageUpdateError("The reviewed version or checksum is invalid.")
        install_package(args.version, args.digest)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        PackageUpdateError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Chapter package update failed: {error}", flush=True)
        message = (
            str(error)
            if isinstance(error, PackageUpdateError)
            else (
                "The update could not finish. Check the running build in System or use the SSH recovery command."
            )
        )
        save_status("failed", args.version, message)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
