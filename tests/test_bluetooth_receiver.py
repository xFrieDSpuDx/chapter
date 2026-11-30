"""Check phone selection, pairing confirmation and audio handoff without the Pi."""

import os
import queue
import tempfile
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from threading import Event
from unittest.mock import MagicMock, Mock, patch

from abs_kids_player.bluetooth_receiver import (
    ReceiverAudio,
    ReceiverNotice,
    ReceiverSession,
    receiver_gain,
)
from abs_kids_player.bluetooth_receiver_bluez import (
    ADAPTER as ADAPTER_INTERFACE,
)
from abs_kids_player.bluetooth_receiver_bluez import (
    AUDIO_SOURCE,
    BLUEZ,
    DEVICE,
    MEDIA_CONTROL,
    MEDIA_PLAYER,
    PCM,
    BluezReceiver,
    Phone,
    ReceiverError,
    capture_phone,
    track_for_phone,
)
from abs_kids_player.bluetooth_receiver_state import load_receiver_phone
from abs_kids_player.config import AppConfig
from abs_kids_player.display_frames import TwoLineFrame
from abs_kids_player.oled_receiver import OledReceiver
from abs_kids_player.oled_service import OledServiceLoop, handle_web_player_commands
from abs_kids_player.player_control import WebPlayerCommand
from abs_kids_player.player_state import LastPlaybackState
from abs_kids_player.rotary_ui import ApplianceMenu, CommandType, Screen


ADAPTER = "/org/bluez/hci0"
PHONE = Phone(
    f"{ADAPTER}/dev_AA_BB_CC_DD_EE_FF",
    "AA:BB:CC:DD:EE:FF",
    "Phone",
    "/org/bluealsa/hci0/dev_AA_BB_CC_DD_EE_FF/a2dpsnk/source",
    True,
    44100,
    2,
    "s16le",
)
# These are the service UUIDs passed to Agent1 by BlueZ A2DP and AVCTP.
A2DP = "0000110d-0000-1000-8000-00805f9b34fb"
AVRCP = "0000110e-0000-1000-8000-00805f9b34fb"


def pcm(path, transport="A2DP-sink", mode="source", running=True):
    return {
        PCM: {
            "Device": path,
            "Transport": transport,
            "Mode": mode,
            "Running": running,
            "Sampling": 44100,
            "Channels": 2,
            "Format": 0x8210,
        }
    }


def resolved(value):
    result = Future()
    result.set_result(value)
    return result


def session_clock(session, *times):
    ticks = iter(times)

    def clock():
        try:
            return next(ticks)
        except StopIteration:
            session.cancel.set()
            return times[-1]

    return clock


class CaptureTest(unittest.TestCase):
    def test_selects_only_a_connected_paired_a2dp_source_for_the_active_adapter(self):
        other = f"{ADAPTER}/dev_00_11_22_33_44_55"
        devices = {
            PHONE.path: {
                DEVICE: {
                    "Address": PHONE.address,
                    "Alias": PHONE.name,
                    "Paired": True,
                    "Connected": True,
                }
            },
            other: {DEVICE: {"Address": "00:11:22:33:44:55", "Paired": True, "Connected": True}},
        }
        pcms = {"outgoing": pcm(other, "A2DP-source", "sink"), PHONE.pcm_path: pcm(PHONE.path)}
        self.assertEqual(capture_phone(pcms, devices, ADAPTER), PHONE)
        self.assertIsNone(capture_phone(pcms, devices, ADAPTER, selected=other))
        self.assertIsNone(capture_phone(pcms, devices, "/org/bluez/hci1"))
        devices[PHONE.path][DEVICE]["Paired"] = False
        self.assertIsNone(capture_phone(pcms, devices, ADAPTER))
        self.assertEqual(capture_phone(pcms, devices, ADAPTER, selected=PHONE.path), PHONE)
        pcms[PHONE.pcm_path][PCM]["Running"] = False
        self.assertEqual(
            capture_phone(pcms, devices, ADAPTER, selected=PHONE.path),
            replace(PHONE, running=False),
        )

    def test_audio_sets_the_safe_gain_before_playing_and_stops_cleanly(self):
        gst = Mock()
        gst.StateChangeReturn.FAILURE = "failure"
        pipeline = gst.parse_launch.return_value
        ops = Mock()
        pipeline.get_by_name.return_value.set_property = ops.gain
        pipeline.set_state = ops.state
        capture = Mock(return_value=nullcontext(17))
        audio = ReceiverAudio(gst, PHONE, capture, receiver_gain(80, False, 20))
        self.assertEqual(ops.mock_calls[0].args, ("volume", 0.2))
        self.assertEqual(ops.mock_calls[1].args, (gst.State.PLAYING,))
        capture.assert_called_once_with(PHONE.pcm_path)
        self.assertIn("fdsrc fd=17", gst.parse_launch.call_args.args[0])
        self.assertIn(
            "pcm-format=s16le sample-rate=44100 num-channels=2", gst.parse_launch.call_args.args[0]
        )
        audio.set_gain(receiver_gain(90, True, 20))
        audio.close()
        self.assertEqual(ops.mock_calls[-2].args, ("volume", 0.0))
        self.assertEqual(ops.mock_calls[-1].args, (gst.State.NULL,))

    def test_disconnect_releases_audio_and_waits_for_the_same_phone(self):
        session = ReceiverSession(Mock(), 0.45)
        backend = Mock(pairing_prompt=None, track=Mock(return_value=("", "")))
        backend.phone_linked.return_value = False
        audio = Mock()
        factory = Mock(return_value=audio)
        backend.connected_phone.side_effect = [PHONE, None]
        clock = session_clock(session, 0.0, 0.0, 0.5)
        result = session.listen_to_phone(backend, factory, clock)
        backend.close_pairing.assert_called_once()
        factory.assert_called_once_with(
            session.load_gstreamer.return_value, PHONE, backend.open_capture, 0.45
        )
        audio.close.assert_called_once()
        self.assertEqual(result.bottom, "Stopped")
        self.assertEqual(session.notices.get_nowait().frame.bottom, "Pair on your phone")
        self.assertEqual(session.notices.get_nowait().phone_address, PHONE.address)
        self.assertEqual(session.notices.get_nowait().frame.bottom, "Connect saved phone")

    def test_reloading_night_volume_updates_the_open_phone_stream(self):
        session = ReceiverSession(Mock(), 0.20)
        backend = Mock(pairing_prompt=None, track=Mock(return_value=("", "")))
        backend.connected_phone.return_value = PHONE
        audio = Mock()
        factory = Mock(return_value=audio)
        loop = object.__new__(OledServiceLoop)
        loop.config = AppConfig(night_mode="on", night_volume_limit=20)
        loop.night_volume_limit = 20
        loop.volume, loop.muted = 75, False
        loop.menu = ApplianceMenu()
        loop.screen, loop.playback, loop.shelf = Mock(), Mock(), Mock()
        loop.catalogue_books = []
        loop.last_runtime_config_load = 0.0
        loop.receiver = OledReceiver(Mock(), saved_phone=PHONE.address)
        loop.receiver.session = session
        new_config = replace(loop.config, night_volume_limit=50)

        def poll_audio():
            if audio.poll.call_count == 2:
                session.cancel.set()
                return True
            with patch("abs_kids_player.oled_service.load_config", return_value=new_config):
                loop.refresh_settings_and_shelf(2.0)
            loop.apply_listening_preferences(datetime(2026, 11, 26, 22, 0))
            loop.poll_receiver(None, 2.0)
            self.assertTrue(loop.receiver.active)
            audio.close.assert_not_called()
            return True

        audio.poll.side_effect = poll_audio
        clock = Mock(side_effect=[0.0, 0.0, 0.1])
        result = session.listen_to_phone(backend, factory, clock)
        self.assertEqual(result.bottom, "Stopped")
        factory.assert_called_once_with(
            session.load_gstreamer.return_value, PHONE, backend.open_capture, 0.20
        )
        audio.set_gain.assert_called_once_with(0.50)
        audio.close.assert_called_once()
        backend.close_pairing.assert_called_once()

    def test_media_suspend_and_resume_use_new_capture_while_keeping_phone_linked(self):
        session = ReceiverSession(Mock(), 0.20)
        backend = Mock(pairing_prompt=None, track=Mock(return_value=("", "")))
        inactive = replace(PHONE, running=False)
        backend.connected_phone.side_effect = [inactive, PHONE, inactive, None, PHONE, None]
        backend.phone_linked.side_effect = [True, False]
        active, resumed = Mock(), Mock()
        factory = Mock(side_effect=[active, resumed])
        clock = session_clock(session, 0.0, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5)

        def raise_limit():
            session.gain = 0.50
            return True

        active.poll.side_effect = raise_limit
        result = session.listen_to_phone(backend, factory, clock)
        self.assertEqual(result.bottom, "Stopped")
        backend.close_pairing.assert_called_once()
        self.assertEqual([call.args[-1] for call in factory.call_args_list], [0.20, 0.50])
        for capture in (active, resumed):
            capture.close.assert_called_once()
        statuses = []
        while not session.notices.empty():
            statuses.append(session.notices.get_nowait().frame.bottom)
        self.assertEqual(
            statuses,
            [
                "Pair on your phone",
                "Play audio on phone",
                "Phone",
                "Play audio on phone",
                "Connecting media audio…",
                "Phone",
                "Connect saved phone",
            ],
        )

    def test_restored_receiver_waits_for_phone_and_updates_track_without_reopening_audio(self):
        session = ReceiverSession(Mock(), 0.20, saved_phone=PHONE.address)
        backend = Mock(pairing_prompt=None)
        backend.connected_phone.side_effect = [None, None, PHONE, PHONE, PHONE]
        backend.phone_linked.return_value = False
        backend.track.side_effect = [("First song", "First artist"), ("Next song", ""), ("", "")]
        factory = Mock()
        clock = session_clock(session, 0.0, 0.0, 95.0, 110.0, 111.0, 112.0)

        self.assertEqual(session.listen_to_phone(backend, factory, clock).bottom, "Stopped")

        factory.assert_called_once()
        backend.close_pairing.assert_not_called()
        frames = [session.notices.get_nowait().frame for _ in range(4)]
        self.assertEqual(
            frames,
            [
                TwoLineFrame("Bluetooth audio", "Connect saved phone"),
                TwoLineFrame("First song", "First artist"),
                TwoLineFrame("Next song", "Phone"),
                TwoLineFrame("Bluetooth audio", "Phone"),
            ],
        )

    def test_restoring_waits_for_bluetooth_services_at_boot(self):
        session = ReceiverSession(Mock(), 0.14, saved_phone=PHONE.address)
        session.cancel = Mock(is_set=Mock(return_value=False), wait=Mock(return_value=False))
        backend = MagicMock()
        backend.return_value.__enter__.side_effect = [ReceiverError("Bluetooth starting"), Mock()]
        with patch.object(
            session, "listen_to_phone", return_value=TwoLineFrame("Receiver", "Ready")
        ):
            result = session.listen(backend=backend, power=Mock(return_value=Mock(success=True)))
        self.assertEqual(result.bottom, "Ready")
        self.assertEqual(backend.call_count, 2)
        self.assertEqual(backend.call_args.args[-1], PHONE.address)
        session.cancel.wait.assert_called_once_with(1)

    def test_pairing_times_out_and_never_starts_audio_without_a_phone(self):
        session = ReceiverSession(Mock(), 0.14)
        backend = MagicMock()
        endpoint = backend.return_value.__enter__.return_value
        endpoint.pairing_prompt = None
        endpoint.connected_phone.return_value = None
        endpoint.phone_linked.return_value = False
        audio = Mock()
        result = session.listen(
            backend=backend,
            audio_factory=audio,
            power=Mock(return_value=Mock(success=True)),
            clock=Mock(side_effect=[1.0, 100.0]),
        )
        endpoint.close_pairing.assert_not_called()
        backend.return_value.__exit__.assert_called_once()
        self.assertEqual(result.bottom, "Pairing timed out")
        audio.assert_not_called()

    def test_linked_phone_without_media_reports_a_separate_timeout(self):
        session = ReceiverSession(Mock(), 0.14)
        backend = Mock(pairing_prompt=None)
        backend.connected_phone.return_value = None
        backend.phone_linked.return_value = True
        audio = Mock()
        result = session.listen_to_phone(backend, audio, Mock(side_effect=[0.0, 0.0, 91.0]))

        self.assertEqual(result, TwoLineFrame("Phone linked", "Media audio unavailable"))
        self.assertEqual(session.notices.get_nowait().frame.bottom, "Pair on your phone")
        self.assertEqual(session.notices.get_nowait().frame.bottom, "Connecting media audio…")
        audio.assert_not_called()


class PairingTest(unittest.TestCase):
    def setUp(self):
        # The agent handlers don't need a real D-Bus connection in this test.
        self.agent = object.__new__(BluezReceiver)
        self.agent.adapter = ADAPTER
        self.agent.agent_sender = ":1.2"
        self.agent.devices = {PHONE.path: {DEVICE: {"Alias": PHONE.name}}}
        self.agent.selected = self.agent.connected_path = ""
        self.agent.pending = self.agent.pairing_prompt = None
        self.agent.request_number = 0
        self.agent.pairing_open = True

    def request(self, *, sender=":1.2", method="RequestConfirmation", args=(PHONE.path, 123456)):
        invocation = Mock()
        parameters = Mock()
        parameters.unpack.return_value = args
        self.agent.handle_agent(None, sender, "", "", method, parameters, invocation)
        return invocation

    def test_restore_requires_saved_bond_and_blocks_new_devices(self):
        self.agent.saved_phone = PHONE.address
        self.agent.pairing_open = False
        with self.assertRaisesRegex(ReceiverError, "no longer paired"):
            self.agent.select_saved_phone()
        self.agent.devices[PHONE.path][DEVICE]["Bonded"] = True
        self.agent.select_saved_phone()
        self.media_request(A2DP).return_value.assert_called_once_with(None)
        other = f"{ADAPTER}/dev_00_11_22_33_44_55"
        self.agent.devices[other] = {DEVICE: {"Bonded": True}}
        self.media_request(A2DP, other).return_dbus_error.assert_called_once()
        self.request().return_dbus_error.assert_called_once()

    def test_track_metadata_comes_from_the_selected_phones_addressed_player(self):
        radio = PHONE.path + "/player0"
        music = PHONE.path + "/player1"
        other = f"{ADAPTER}/dev_00_11_22_33_44_55/player0"
        devices = {
            PHONE.path: {MEDIA_CONTROL: {"Player": music}},
            radio: {MEDIA_PLAYER: {"Track": {"Title": "Old radio title"}, "Status": "paused"}},
            music: {
                MEDIA_PLAYER: {
                    "Track": {"Title": "Song\nTitle", "Artist": "Artist"},
                    "Status": "playing",
                }
            },
            other: {MEDIA_PLAYER: {"Track": {"Title": "Unrelated track"}, "Status": "playing"}},
        }
        self.assertEqual(track_for_phone(devices, PHONE.path), ("Song Title", "Artist"))
        del devices[music]
        self.assertEqual(track_for_phone(devices, PHONE.path), ("", ""))

    def test_capture_holds_both_descriptors_and_closes_them_on_exit(self):
        self.agent.bus, self.agent.gio = Mock(), Mock()
        reply, handles = self.agent.bus.call_with_unix_fd_list_sync.return_value = Mock(), Mock()
        reply.unpack.return_value = (1, 0)
        read_fd, write_fd = os.pipe()
        handles.get.side_effect = [read_fd, write_fd]
        with self.agent.open_capture(PHONE.pcm_path) as stream:
            self.assertEqual(stream, read_fd)
            os.fstat(read_fd)
            os.fstat(write_fd)
        for fd in (read_fd, write_fd):
            with self.assertRaises(OSError):
                os.fstat(fd)
        self.assertEqual(
            self.agent.bus.call_with_unix_fd_list_sync.call_args.args[:4],
            ("org.bluealsa", PHONE.pcm_path, PCM, "Open"),
        )

    def test_only_bluez_can_request_a_pair_and_approval_must_match_the_displayed_attempt(self):
        denied = self.request(sender=":9.9")
        denied.return_dbus_error.assert_called_once()
        phone = self.request()
        first = self.agent.pairing_prompt
        self.assertEqual((first.name, first.passkey), ("Phone", 123456))
        phone.return_value.assert_not_called()
        self.request(method="Cancel", args=())
        replacement = self.request(args=(PHONE.path, 678912))
        self.agent.approve(first.number)
        replacement.return_value.assert_not_called()
        self.agent.approve(self.agent.pairing_prompt.number)
        replacement.return_value.assert_called_once_with(None)
        self.assertEqual(self.agent.selected, PHONE.path)

    def test_new_pairing_is_rejected_after_window_closes(self):
        self.agent.pairing_open = False
        self.request().return_dbus_error.assert_called_once()

    def media_request(self, uuid, path=PHONE.path):
        return self.request(method="AuthorizeService", args=(path, uuid))

    def test_bluez_media_profiles_allowed_after_pairing_confirmation(self):
        self.request()
        self.agent.approve(self.agent.pairing_prompt.number)
        for uuid in (A2DP, AVRCP):
            with self.subTest(uuid=uuid):
                self.media_request(uuid).return_value.assert_called_once_with(None)
        unrelated = "0000112d-0000-1000-8000-00805f9b34fb"
        self.media_request(unrelated).return_dbus_error.assert_called_once()
        other = f"{ADAPTER}/dev_00_11_22_33_44_55"
        self.media_request(A2DP, other).return_dbus_error.assert_called_once()

    def test_saved_phone_can_reconnect_without_another_pairing_prompt(self):
        self.agent.devices[PHONE.path][DEVICE]["Bonded"] = True
        self.media_request(AVRCP).return_value.assert_called_once_with(None)
        self.assertEqual(self.agent.selected, "")
        self.media_request(A2DP).return_value.assert_called_once_with(None)
        self.assertIsNone(self.agent.pairing_prompt)
        self.assertEqual(self.agent.selected, PHONE.path)

    def test_waiting_media_request_is_granted_when_bluez_reports_the_bond(self):
        audio = self.media_request(A2DP)
        remote = self.media_request(AVRCP)
        audio.return_value.assert_not_called()
        remote.return_value.assert_not_called()
        self.assertTrue(self.agent.pairing_prompt.media)
        linked_devices = {
            ADAPTER: {ADAPTER_INTERFACE: {"Powered": True}},
            PHONE.path: {DEVICE: {"Paired": True, "Connected": True, "UUIDs": [AUDIO_SOURCE]}},
        }
        self.agent.objects = Mock(
            side_effect=lambda service, _path: linked_devices if service == BLUEZ else {}
        )
        self.assertIsNone(self.agent.connected_phone())
        self.assertTrue(self.agent.phone_linked())
        self.assertIsNone(self.agent.pairing_prompt)
        audio.return_value.assert_called_once_with(None)
        remote.return_value.assert_called_once_with(None)

    def test_pairing_passkey_supersedes_an_earlier_media_prompt(self):
        audio = self.media_request(A2DP)
        media_prompt = self.agent.pairing_prompt.number
        pairing = self.request()
        self.agent.approve(media_prompt)
        pairing.return_value.assert_not_called()
        audio.return_value.assert_not_called()
        self.assertEqual(self.agent.pairing_prompt.passkey, 123456)
        self.agent.approve(self.agent.pairing_prompt.number)
        pairing.return_value.assert_called_once_with(None)
        audio.return_value.assert_called_once_with(None)

    def test_closing_window_rejects_pending_and_new_unknown_media_requests(self):
        audio = self.media_request(A2DP)
        remote = self.media_request(AVRCP)
        self.agent.set_adapter = Mock()
        self.agent.close_pairing()
        audio.return_dbus_error.assert_called_once()
        remote.return_dbus_error.assert_called_once()
        self.assertIsNone(self.agent.pairing_prompt)
        self.media_request(A2DP).return_dbus_error.assert_called_once()


class OledReceiverTest(unittest.TestCase):
    def test_recreated_receiver_remembers_connected_phone_until_listener_stops_it(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "ABS_KIDS_PLAYER_STATE_DIR": directory,
                    "ABS_KIDS_PLAYER_STATE_PATH": "",
                },
            )
        )
        session = Mock(notices=queue.SimpleQueue(), cancel=Event())
        receiver = OledReceiver(Mock(), Mock(return_value=session))
        receiver.start(resolved(None))
        self.assertTrue(receiver.pairing)
        session.notices.put(
            ReceiverNotice(TwoLineFrame("Song", "Artist"), phone_address=PHONE.address)
        )
        receiver.poll(0.20)
        self.assertFalse(receiver.pairing)
        receiver.close()
        self.assertEqual(load_receiver_phone(), PHONE.address)

        restored_session = Mock(notices=queue.SimpleQueue(), cancel=Event())
        factory = Mock(return_value=restored_session)
        restarted = OledReceiver(Mock(), factory, saved_phone=load_receiver_phone())
        restarted.start(resolved(None), restore=True)
        self.assertFalse(restarted.pairing)
        restarted.poll(0.20)
        factory.assert_called_once_with(restarted.load_gstreamer, 0.20, saved_phone=PHONE.address)
        restarted.stop()
        restarted.poll(0.20)
        self.assertTrue(restored_session.cancel.is_set())
        self.assertEqual(load_receiver_phone(), "")

    def test_receiver_is_reached_through_the_normal_bluetooth_menu(self):
        menu = ApplianceMenu()
        menu.hold_nav(bluetooth_enabled=True)
        menu.rotate_nav(1)
        self.assertEqual(menu.click_nav()[0].type, CommandType.START_RECEIVER)
        self.assertEqual(menu.screen, Screen.BLUETOOTH_RECEIVER)
        self.assertEqual(menu.click_nav()[0].type, CommandType.RECEIVER_SELECT)
        self.assertEqual(menu.hold_nav()[0].type, CommandType.STOP_RECEIVER)

    def test_cancelling_during_book_handoff_does_not_start_pairing(self):
        factory = Mock()
        receiver = OledReceiver(Mock(), factory)
        handoff = Future()
        receiver.start(handoff)
        self.assertIsNone(receiver.poll(0.21))
        receiver.stop()
        self.assertTrue(receiver.active)
        handoff.set_result(42.5)
        self.assertTrue(receiver.poll(0.21).finished)
        self.assertTrue(receiver.saved_book)
        self.assertFalse(receiver.active)
        factory.assert_not_called()

    def test_pressing_select_approves_a_prompt_then_exits_when_pressed_again(self):
        session = Mock(notices=queue.SimpleQueue(), approvals=queue.SimpleQueue(), cancel=Event())
        receiver = OledReceiver(Mock(), Mock(return_value=session))
        receiver.start(resolved(None))
        session.notices.put(
            ReceiverNotice(TwoLineFrame("Phone", "Select to pair"), pairing_request=7)
        )
        receiver.poll(0.3)
        receiver.select()
        self.assertEqual(session.approvals.get_nowait(), 7)
        receiver.select()
        self.assertTrue(session.cancel.is_set())

    def test_stopping_phone_audio_exposes_continue_for_the_saved_book(self):
        loop = object.__new__(OledServiceLoop)
        loop.menu = ApplianceMenu()
        loop.menu.screen = Screen.BLUETOOTH_RECEIVER
        loop.receiver = Mock(saved_book=True)
        loop.receiver.poll.return_value = ReceiverNotice(
            TwoLineFrame("Bluetooth audio", "Stopped"), finished=True
        )
        loop.screen, loop.bluetooth, loop.playback = Mock(), Mock(), Mock()
        loop.config = AppConfig()
        loop.volume, loop.muted, loop.night_volume_limit = 54, False, 22
        loop.sync_output_volume = Mock()
        saved = LastPlaybackState("book-id", "The book", 124.25)
        with (
            patch("abs_kids_player.oled_service.load_player_state", return_value=saved),
            patch("abs_kids_player.oled_service.start_bluetooth_status_worker"),
        ):
            loop.poll_receiver(None, 1.0)
        loop.receiver.poll.assert_called_once_with(0.22)
        self.assertEqual(loop.menu.screen, Screen.STARTUP_RESUME)
        self.assertEqual(loop.playback.mock_calls, [])
        command = loop.menu.click_nav()[0]
        self.assertEqual(
            (command.book_id, command.resume_time), (saved.book_id, saved.current_time)
        )

    def test_web_play_cannot_take_over_but_speaker_volume_and_mute_still_work(self):
        playback = Mock()
        playback.set_volume_state.return_value = resolved(None)
        web_play, volume, mute = (
            WebPlayerCommand("play"),
            WebPlayerCommand("volume", value=14),
            WebPlayerCommand("mute"),
        )
        with patch("abs_kids_player.oled_service.save_command_result") as receipt:
            level, muted, changed, _ = handle_web_player_commands(
                playback,
                ApplianceMenu(),
                30,
                False,
                commands=[web_play, volume, mute],
                receiver_active=True,
            )
        self.assertEqual((level, muted, changed), (14, True, True))
        playback.resume.assert_not_called()
        self.assertEqual(
            [call.args for call in receipt.call_args_list],
            [
                (web_play, "rejected"),
                (volume, "applied"),
                (mute, "applied"),
            ],
        )
        self.assertEqual(
            [call.kwargs for call in playback.set_volume_state.call_args_list],
            [
                {"output": "speaker"},
                {"output": "speaker"},
            ],
        )
