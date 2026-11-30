"""Verify the package offer and the update transaction before any service switch."""

import hashlib
import io
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request

from abs_kids_player import package_update as update
from abs_kids_player.software_update import SoftwareUpdateState, update_state_is_active


class PackageUpdateTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.previous = update.Selection("chapter-local-" + "1" * 16, "087d2a73c503")
        self.package = "chapter-local-" + "2" * 16
        self.build = "7b9db171e176"
        self.version = "0.3.13"
        self.deb = self.directory / "review.deb"
        self.deb.write_bytes(b"reviewed Debian bytes")
        self.offer = update.Offer(
            self.version, hashlib.sha256(self.deb.read_bytes()).hexdigest(), self.deb.stat().st_size
        )
        self.enterContext(
            patch.multiple(
                update, RECORDS=self.directory, REVIEW_PACKAGE=self.deb, __version__="0.3.12"
            )
        )

    def config(self, *, prerelease=False, digest=True, compatible=True):
        name = "chapter-update-from-" + (self.previous.build if compatible else self.build) + ".deb"
        return json.dumps(
            {
                "tag_name": "v" + self.version,
                "draft": False,
                "prerelease": prerelease,
                "assets": [
                    {
                        "name": name,
                        "state": "uploaded",
                        "browser_download_url": f"https://github.com/owner/chapter/releases/download/v{self.version}/{name}",
                        "digest": "sha256:" + self.offer.digest if digest else None,
                        "size": self.offer.size,
                    }
                ],
            }
        ).encode()

    def test_github_uses_only_matching_stable_asset_with_its_digest(self):
        with patch.object(update, "open_github", return_value=io.BytesIO(self.config())) as request:
            offer = update.github_offer("owner/chapter", self.previous.build)
        self.assertEqual(
            (offer.version, offer.digest, offer.size),
            (self.offer.version, self.offer.digest, self.offer.size),
        )
        request.assert_called_once_with(
            "https://api.github.com/repos/owner/chapter/releases/latest"
        )
        for metadata, reason in (
            (self.config(digest=False), "missing a SHA-256"),
            (self.config(compatible=False), "no upgrade package"),
            (
                self.config().replace(b"https://github.com/", b"https://example.com/"),
                "unexpected package download",
            ),
        ):
            with (
                self.subTest(reason=reason),
                patch.object(update, "open_github", return_value=io.BytesIO(metadata)),
                self.assertRaisesRegex(update.PackageUpdateError, reason),
            ):
                update.github_offer("owner/chapter", self.previous.build)
        with patch.object(
            update, "open_github", return_value=io.BytesIO(self.config(prerelease=True))
        ):
            self.assertIsNone(update.github_offer("owner/chapter", self.previous.build))

    def test_unexpected_redirects_cannot_move_the_repo_or_download_elsewhere(self):
        redirect = update.ReleaseRedirects()
        for source, target in (
            (
                "https://api.github.com/repos/owner/chapter/releases/latest",
                "https://api.github.com/repositories/123/releases/latest",
            ),
            (
                "https://github.com/owner/chapter/releases/download/v0.3.13/test.deb",
                "http://release-assets.githubusercontent.com/asset",
            ),
            (
                "https://github.com/owner/chapter/releases/download/v0.3.13/test.deb",
                "https://example.com/test.deb",
            ),
        ):
            with (
                self.subTest(source=source, target=target),
                self.assertRaises(update.PackageUpdateError),
            ):
                redirect.redirect_request(Request(source), None, 302, "", {}, target)

    def test_replaced_offer_and_tampered_download_never_reach_dpkg(self):
        with (
            patch.object(update, "selected_package", return_value=self.previous),
            patch.object(update, "available_offer", return_value=self.offer),
            patch.object(update, "run") as command,
        ):
            with self.assertRaisesRegex(update.PackageUpdateError, "release changed"):
                update.install_package(self.version, "a" * 64)
            self.deb.write_bytes(b"not the trusted bytes")
            with self.assertRaisesRegex(update.PackageUpdateError, "checksum"):
                update.install_package(self.version, self.offer.digest)
        command.assert_not_called()

    def test_metadata_must_match_the_current_package_and_version(self):
        fields = {
            "Package": self.package,
            "Architecture": "all",
            "X-Chapter-Version": self.version,
            "X-Chapter-Build": self.build,
            "X-Chapter-Fallback": self.previous.build,
            "X-Chapter-Previous-Package": self.previous.package,
        }
        with patch.object(update, "run", side_effect=lambda *args: fields[args[-1]]):
            self.assertEqual(
                update.inspect_package(self.deb, self.previous, self.version),
                (self.package, self.build),
            )
            for field in (
                "Architecture",
                "X-Chapter-Version",
                "X-Chapter-Fallback",
                "X-Chapter-Previous-Package",
            ):
                with self.subTest(field=field):
                    original = fields[field]
                    fields[field] = "other"
                    with self.assertRaisesRegex(update.PackageUpdateError, "incompatible"):
                        update.inspect_package(self.deb, self.previous, self.version)
                    fields[field] = original

    def test_update_uses_existing_manager_and_reports_verified_rollback(self):
        operations = Mock()
        with (
            patch.object(update, "selected_package", return_value=self.previous),
            patch.object(update, "available_offer", return_value=self.offer),
            patch.object(update, "inspect_package", return_value=(self.package, self.build)),
            patch.object(update, "run", operations.run),
            patch.object(update, "save_status", operations.status),
            patch.object(update, "wait_for_update_display_ready", operations.wait),
        ):
            update.install_package(self.version, self.offer.digest)
            self.assertEqual(
                [call[0] for call in operations.mock_calls],
                ["run", "status", "wait", "status", "run", "status"],
            )
            self.assertEqual(operations.run.call_args_list[0].args[:2], ("dpkg", "-i"))
            self.assertEqual(operations.run.call_args.args[-1], "activate")
            self.assertEqual(operations.status.call_args.args[0], "completed")
            operations.run.side_effect = [
                "",
                subprocess.CalledProcessError(
                    1, "activate", output="The previous player build was restored: OLED failed"
                ),
            ]
            with self.assertRaisesRegex(
                update.PackageUpdateError, f"restored build {self.previous.build}"
            ):
                update.install_package(self.version, self.offer.digest)

    def test_a_request_before_reboot_cannot_hold_the_display_in_update_mode(self):
        state = SoftwareUpdateState(phase="installing", updated_at=time.time(), boot_id="before")
        with patch("abs_kids_player.software_update.current_boot_id", return_value="after"):
            self.assertFalse(update_state_is_active(state))
