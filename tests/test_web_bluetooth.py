"""Exercise the same Bluetooth owner used by browser and OLED commands."""

import queue
import time
import unittest
from concurrent.futures import Future
from threading import Event
from unittest.mock import Mock, patch

from abs_kids_player.bluetooth_picker import SpeakerPicker
from abs_kids_player.bluetooth_receiver import ReceiverNotice
from abs_kids_player.bluetooth_speakers import Speaker
from abs_kids_player.display_frames import TwoLineFrame
from abs_kids_player.models import Book
from abs_kids_player.oled_bluetooth import OledBluetooth
from abs_kids_player.oled_receiver import OledReceiver
from abs_kids_player.oled_service import OledServiceLoop
from abs_kids_player.player_control import WebPlayerCommand
from abs_kids_player.rotary_ui import ApplianceMenu, Screen


ADDRESS = "AA:BB:CC:DD:EE:FF"


def done(value=None):
    future = Future()
    future.set_result(value)
    return future


def web_command(action, *, address="", session=""):
    return WebPlayerCommand(
        action, created_at=time.time(), device_address=address, session_key=session
    )


class BluetoothControlsTest(unittest.TestCase):
    def setUp(self):
        self.loop = object.__new__(OledServiceLoop)
        self.loop.menu = ApplianceMenu()
        self.loop.screen = Mock()
        self.loop.playback = Mock(session=None, loading_book=False)
        self.loop.playback.hand_audio_to_receiver.return_value = done()
        self.loop.spoken_navigation = Mock()
        self.loop.bluetooth = OledBluetooth()
        self.loop.speakers = self.loop.menu.speakers
        self.addCleanup(self.loop.speakers.shutdown)
        self.loop.sync_output_volume = Mock()
        self.loop.receiver = OledReceiver(Mock())
        self.loop.speakers.finish_cancelling = Mock(return_value=done())

    def test_phone_can_start_and_stop_from_web_while_idle(self):
        loop = self.loop
        self.assertTrue(loop.apply_web_bluetooth(web_command("receiver_start"), 10))
        self.assertEqual(loop.menu.screen, Screen.BLUETOOTH_RECEIVER)
        self.assertTrue(loop.receiver.active)
        loop.playback.hand_audio_to_receiver.assert_called_once_with()
        self.assertFalse(loop.apply_web_bluetooth(web_command("speaker_scan"), 11))
        self.assertFalse(
            loop.apply_web_bluetooth(web_command("receiver_stop", session="2" * 32), 11)
        )
        self.assertTrue(
            loop.apply_web_bluetooth(
                web_command("receiver_stop", session=loop.receiver.session_id), 11
            )
        )
        self.assertTrue(loop.receiver.poll(0.1).finished)
        self.assertFalse(loop.receiver.active)

    def test_oled_startup_restores_phone_audio_with_discovery_closed(self):
        loop = self.loop
        loop.receiver.saved_phone = ADDRESS
        loop.volume, loop.muted = 20, False
        with patch("abs_kids_player.oled_service.start_bluetooth_status_worker"):
            loop.start_polling(1.0)
        self.assertEqual(loop.menu.screen, Screen.BLUETOOTH_RECEIVER)
        self.assertTrue(loop.receiver.active)
        self.assertEqual(loop.receiver.session_phone, ADDRESS)
        self.assertFalse(loop.bluetooth_snapshot()["receiver"]["pairing"])

    def test_an_empty_library_refresh_does_not_close_the_idle_receiver_screen(self):
        self.loop.menu.hold_nav()
        self.loop.menu.rotate_nav(1)
        commands = self.loop.menu.click_nav()
        self.loop.run_menu_commands(commands, None, 10)
        self.assertTrue(self.loop.receiver.active)
        self.assertEqual(self.loop.menu.screen, Screen.BLUETOOTH_RECEIVER)
        self.loop.menu.set_books([Book("one", "One", "Author", 90, "")])
        self.loop.menu.set_books([])
        self.assertEqual(self.loop.menu.screen, Screen.BLUETOOTH_RECEIVER)
        self.assertEqual(self.loop.menu.hold_nav()[0].type.value, "stop_receiver")

    def test_receiver_waits_for_discovery_to_release_the_adapter_even_with_no_open_book(self):
        session = Mock(notices=queue.SimpleQueue(), approvals=queue.SimpleQueue(), cancel=Event())
        factory = Mock(return_value=session)
        receiver = OledReceiver(Mock(), factory)
        discovery_released = Future()
        receiver.start(done(), discovery_released)
        self.assertIsNone(receiver.poll(0.3))
        factory.assert_not_called()
        discovery_released.set_result(None)
        receiver.poll(0.3)
        session.thread.start.assert_called_once_with()

    def test_web_confirmation_cannot_approve_a_new_receiver_session_with_an_old_token(self):
        session = Mock(notices=queue.SimpleQueue(), approvals=queue.SimpleQueue(), cancel=Event())
        receiver = OledReceiver(Mock(), Mock(return_value=session))
        receiver.start(done())
        session.notices.put(
            ReceiverNotice(TwoLineFrame("Phone", "Confirm 123456"), pairing_request=1)
        )
        receiver.poll(0.3)
        old_token = receiver.approval_token
        session.notices.put(ReceiverNotice(TwoLineFrame("Phone audio", "Stopped"), finished=True))
        receiver.poll(0.3)
        receiver.start(done())
        session.notices.put(
            ReceiverNotice(TwoLineFrame("Phone", "Confirm 123456"), pairing_request=1)
        )
        receiver.poll(0.3)
        self.assertFalse(receiver.confirm(old_token))
        self.assertTrue(receiver.confirm(receiver.approval_token))
        self.assertEqual(session.approvals.get_nowait(), 1)
        self.assertTrue(session.approvals.empty())

    def test_browser_discovery_and_connection_use_the_playback_output_owner(self):
        loop = self.loop
        pair = Mock()
        speaker = Speaker(ADDRESS, "Test speaker")
        picker = SpeakerPicker(discover=lambda publish, cancel: publish((speaker,)), connect=pair)
        self.addCleanup(picker.shutdown)
        loop.speakers = loop.menu.speakers = picker
        self.assertTrue(loop.apply_web_bluetooth(web_command("speaker_scan"), 10))
        self.assertEqual(loop.menu.screen, Screen.LIBRARY)
        self.poll_picker_until(lambda: picker.devices)
        self.assertFalse(
            loop.apply_web_bluetooth(
                web_command("speaker_connect", address="11:22:33:44:55:66"), 10
            )
        )
        self.assertTrue(
            loop.apply_web_bluetooth(web_command("speaker_connect", address=ADDRESS), 10)
        )
        self.poll_picker_until(lambda: not loop.bluetooth.results.empty())
        loop.bluetooth.apply_actions(loop.menu, loop.playback, Mock())
        self.assertEqual(pair.call_args.args[0], speaker)
        loop.playback.set_bluetooth_output_enabled.assert_called_once_with(True, ADDRESS)
        self.assertTrue(picker.devices[0].connected)
        self.assertEqual(
            loop.bluetooth.speaker_status(picker)["message"], "Connected to Test speaker"
        )

    def poll_picker_until(self, condition):
        end = time.monotonic() + 2
        while not condition() and time.monotonic() < end:
            self.loop.bluetooth.poll_picker(self.loop.menu)
            time.sleep(0.005)
        self.assertTrue(condition())

    def test_web_cancel_leaves_the_shared_speaker_screen(self):
        self.loop.menu.screen = Screen.BLUETOOTH_DEVICES
        self.assertTrue(self.loop.apply_web_bluetooth(web_command("speaker_cancel"), 10))
        self.assertEqual(self.loop.menu.screen, Screen.LIBRARY)

    def test_old_browser_command_is_never_replayed_when_player_starts(self):
        with patch("abs_kids_player.oled_service.time.time", return_value=200):
            command = WebPlayerCommand("receiver_start", created_at=100)
            self.assertFalse(self.loop.apply_web_bluetooth(command, 200))
        self.loop.playback.hand_audio_to_receiver.assert_not_called()
