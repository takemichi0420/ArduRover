"""Offline tests: python -B -m unittest discover -s Rover/script -v."""

import sys
import contextlib
import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import lidar_safety as safety


def message(kind, system=1, component=1, **fields):
    return SimpleNamespace(get_type=lambda: kind, get_srcSystem=lambda: system,
                           get_srcComponent=lambda: component, **fields)


def heartbeat(mode=0, armed=False, **kwargs):
    return message("HEARTBEAT", autopilot=3, type=10, custom_mode=mode,
                   base_mode=1 | (128 if armed else 0), **kwargs)


def distance(value=200, **kwargs):
    fields = dict(id=10, orientation=0, min_distance=20, max_distance=800,
                  current_distance=value, signal_quality=0)
    fields.update(kwargs)
    return message("DISTANCE_SENSOR", **fields)


class OfflineMonitorTests(unittest.TestCase):
    def setUp(self):
        # Mocked MAVLink tests must not contend with a real Pi service's lock.
        lock_patch = patch.object(safety, "acquire_instance_lock", return_value=None)
        lock_patch.start()
        self.addCleanup(lock_patch.stop)


class MonitorTests(OfflineMonitorTests):
    def test_connection_defaults_to_lidar_udp_and_allows_direct_usb(self):
        for argv, endpoint in (([], "udpin:127.0.0.1:14551"),
                               (["--device", "/dev/ttyACM0"], "/dev/ttyACM0")):
            with self.subTest(endpoint=endpoint):
                connection = Mock()
                mavutil = Mock()
                mavutil.mavlink_connection.return_value = connection
                with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
                    with patch.object(safety, "run", side_effect=KeyboardInterrupt()):
                        self.assertEqual(safety.main(argv), 0)
                mavutil.mavlink_connection.assert_called_once_with(
                    endpoint, baud=115200, source_system=255, source_component=191,
                    dialect="ardupilotmega", autoreconnect=False)
                connection.close.assert_called_once()

    def make_monitor(self, mode=0, hold=True, armed=False):
        monitor = safety.Monitor(1, 1, 0, hold_test=hold)
        monitor.receive(heartbeat(mode, armed), 0)
        return monitor

    def test_threshold_and_modes(self):
        for mode in (0, 3, 4, 6, 10, 15):
            for value in (58, 100, 101, 800):
                with self.subTest(mode=mode, value=value):
                    monitor = self.make_monitor(mode)
                    send = Mock()
                    monitor.receive(distance(value), 0.1)
                    monitor.tick(0.1, send)
                    self.assertEqual(send.call_count, int(mode == 0 and value <= 100))

    def test_default_dry_run_never_sends_even_when_armed(self):
        self.assertFalse(safety.parse_args([]).hold_test)
        monitor = self.make_monitor(hold=False, armed=True)
        send = Mock()
        monitor.receive(distance(58), 0.1)
        monitor.tick(0.1, send)
        self.assertTrue(monitor.latched)
        send.assert_not_called()

    def test_timeout_before_first_reading_and_after_reading(self):
        for received in (False, True):
            monitor = self.make_monitor()
            if received:
                monitor.receive(distance(), 0)
            send = Mock()
            monitor.tick(0.499, send)
            send.assert_not_called()
            monitor.tick(0.5, send)
            send.assert_called_once()

    def test_wrong_source_sensor_and_orientation_do_not_refresh(self):
        monitor = self.make_monitor()
        for msg in (distance(system=2), distance(component=2),
                    distance(id=11), distance(orientation=1)):
            monitor.receive(msg, 0.4)
        self.assertIsNone(monitor.last_distance)
        send = Mock()
        monitor.tick(0.5, send)
        send.assert_called_once()

    def test_invalid_readings_stop_immediately(self):
        for fields in (dict(current_distance=0), dict(current_distance=19),
                       dict(current_distance=801), dict(current_distance=65535),
                       dict(min_distance=0), dict(min_distance=900),
                       dict(max_distance=0), dict(signal_quality=1),
                       dict(signal_quality=101)):
            with self.subTest(fields=fields):
                monitor = self.make_monitor()
                monitor.receive(distance(**fields), 0.1)
                send = Mock()
                monitor.tick(0.1, send)
                self.assertEqual(monitor.distance_fault, "invalid_distance")
                send.assert_called_once()

    def test_unknown_quality_and_covariance_are_usable(self):
        monitor = self.make_monitor()
        monitor.receive(distance(signal_quality=0, covariance=255), 0.1)
        send = Mock()
        monitor.tick(0.1, send)
        send.assert_not_called()

    def test_retries_bounded_and_latch_survives_clear(self):
        monitor = self.make_monitor()
        send = Mock()
        monitor.receive(distance(58), 0)
        for i in range(60):
            now = i / 10
            monitor.receive(heartbeat(), now)
            if i:
                monitor.receive(distance(200), now)
            monitor.tick(now, send)
        self.assertEqual([call.args for call in send.call_args_list], [(0,), (1,), (2,)])
        monitor.receive(heartbeat(), 6)
        with self.assertRaisesRegex(safety.SafetyError, "3 attempts"):
            monitor.tick(6, send)
        self.assertEqual(send.call_count, 3)

    def test_hold_confirmation_and_no_restart(self):
        monitor = self.make_monitor()
        send = Mock()
        monitor.receive(distance(58), 0)
        monitor.tick(0, send)
        monitor.receive(heartbeat(4, system=2), 0.1)
        self.assertFalse(monitor.confirmed)
        monitor.receive(message("COMMAND_ACK", command=176, result=0), 0.2)
        self.assertFalse(monitor.confirmed)
        monitor.receive(heartbeat(4), 1)
        self.assertTrue(monitor.confirmed)
        for now in range(2, 20):
            monitor.receive(heartbeat(4), now)
            monitor.receive(distance(200), now)
            monitor.tick(now, send)
        send.assert_called_once()
        self.assertTrue(monitor.latched)
        with self.assertRaisesRegex(safety.SafetyError, "overridden"):
            monitor.receive(heartbeat(0), 20)

    def test_arm_and_heartbeat_loss_interlocks(self):
        with self.assertRaisesRegex(safety.SafetyError, "ARM"):
            self.make_monitor(armed=True)
        monitor = self.make_monitor()
        with self.assertRaisesRegex(safety.SafetyError, "ARM"):
            monitor.receive(heartbeat(armed=True), 1)
        monitor = self.make_monitor()
        monitor.receive(heartbeat(system=2), 2.9)
        with self.assertRaisesRegex(safety.SafetyError, "HEARTBEAT lost"):
            monitor.tick(3, Mock())

    def test_fc_identity(self):
        self.assertTrue(safety.is_target_heartbeat(heartbeat()))
        self.assertFalse(safety.is_target_heartbeat(heartbeat(), 2))
        self.assertFalse(safety.is_target_heartbeat(heartbeat(component=42)))
        hb = heartbeat()
        hb.type = 6  # GCS
        self.assertFalse(safety.is_target_heartbeat(hb))

    def test_runtime_wire_commands(self):
        connection = Mock()
        connection.recv_match.side_effect = [heartbeat(), distance(58), heartbeat(4),
                                            distance(200), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            safety.run(connection, safety.parse_args(["--hold-test"]), clock=lambda: 0)
        calls = connection.mav.command_long_send.call_args_list
        self.assertEqual([c.args for c in calls], [
            (1, 1, 511, 0, 132, 100000, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0)])

    def test_runtime_dry_run_only_requests_telemetry(self):
        connection = Mock()
        connection.recv_match.side_effect = [heartbeat(armed=True), distance(58),
                                            KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            safety.run(connection, safety.parse_args([]), clock=lambda: 0)
        self.assertEqual(connection.mav.command_long_send.call_count, 1)
        self.assertEqual(connection.mav.command_long_send.call_args.args[2], 511)

    def test_close_on_interrupt_and_usb_failure(self):
        for error, result in ((KeyboardInterrupt(), 0), (OSError("USB disconnected"), 1)):
            connection = Mock()
            mavutil = Mock()
            mavutil.mavlink_connection.return_value = connection
            with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
                with patch.object(safety, "run", side_effect=error):
                    self.assertEqual(safety.main([]), result)
            connection.close.assert_called_once()


class ArmedHoldTests(OfflineMonitorTests):
    def monitor(self, mode=0):
        monitor = safety.Monitor(1, 1, 0, armed_hold_test=True)
        monitor.receive(heartbeat(mode), 0)
        monitor.receive(heartbeat(mode, armed=True), 0.1)
        return monitor

    def test_modes_explicit_and_mutually_exclusive(self):
        self.assertFalse(safety.parse_args([]).armed_hold_test)
        self.assertTrue(safety.parse_args(["--armed-hold-test"]).armed_hold_test)
        for option in ("--dry-run", "--hold-test"):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    safety.parse_args(["--armed-hold-test", option])
        with self.assertRaises(ValueError):
            safety.Monitor(1, 1, 0, hold_test=True, armed_hold_test=True)

    def test_armed_start_rejected_without_sending(self):
        connection = Mock()
        connection.recv_match.return_value = heartbeat(armed=True)
        with self.assertRaisesRegex(safety.SafetyError, "Start.*DISARMED"):
            safety.run(connection, safety.parse_args(["--armed-hold-test"]),
                       clock=lambda: 0)
        connection.mav.command_long_send.assert_not_called()

    def test_obstacle_invalid_and_timeout_while_armed(self):
        for mode in (0,):
            for sample in (distance(58), distance(100), distance(0), None):
                with self.subTest(mode=mode, sample=sample):
                    monitor = self.monitor(mode)
                    monitor.receive(distance(101), 0.1)
                    send = Mock()
                    monitor.tick(0.1, send)
                    send.assert_not_called()
                    if sample is not None:
                        monitor.receive(sample, 0.2)
                    monitor.tick(0.7 if sample is None else 0.2, send)
                    send.assert_called_once_with(0)

    def test_disarmed_fault_also_requests_hold(self):
        monitor = safety.Monitor(1, 1, 0, armed_hold_test=True)
        monitor.receive(heartbeat(), 0)
        monitor.receive(distance(58), 0.1)
        send = Mock()
        monitor.tick(0.1, send)
        send.assert_called_once_with(0)

    def test_other_modes_and_sources(self):
        for mode in (3, 4, 6, 10, 15):
            monitor = self.monitor(mode)
            monitor.receive(distance(58), 0.2)
            send = Mock()
            monitor.tick(0.2, send)
            send.assert_not_called()
        monitor = self.monitor()
        monitor.receive(distance(200), 0.1)
        for msg in (distance(58, system=2), distance(58, component=2),
                    distance(58, id=11), distance(58, orientation=1)):
            monitor.receive(msg, 0.2)
        send = Mock()
        monitor.tick(0.2, send)
        send.assert_not_called()

    def test_runtime_only_sends_interval_and_hold(self):
        connection = Mock()
        connection.recv_match.side_effect = [
            heartbeat(), distance(200), heartbeat(armed=True), distance(58),
            message("COMMAND_ACK", command=176, result=0),
            heartbeat(4, armed=True), distance(200), heartbeat(4),
            KeyboardInterrupt(),
        ]
        with self.assertRaises(KeyboardInterrupt):
            safety.run(connection, safety.parse_args(["--armed-hold-test"]),
                       clock=lambda: 0)
        self.assertEqual([c.args for c in connection.mav.command_long_send.call_args_list], [
            (1, 1, 511, 0, 132, 100000, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0)])

    def test_retry_budget_survives_disarm_and_clear(self):
        monitor = self.monitor()
        monitor.receive(distance(58), 0.1)
        send = Mock()
        monitor.tick(0.1, send)
        for now, armed in ((1, False), (2.2, True), (3, False), (4.3, True)):
            monitor.receive(heartbeat(armed=armed), now)
            monitor.receive(distance(200), now)
            monitor.tick(now, send)
        self.assertEqual([c.args for c in send.call_args_list], [(0,), (1,), (2,)])
        monitor.receive(heartbeat(armed=True), 6.4)
        with self.assertRaisesRegex(safety.SafetyError, "3 attempts"):
            monitor.tick(6.4, send)
        self.assertEqual(send.call_count, 3)

    def test_confirmation_and_no_restart(self):
        monitor = self.monitor()
        monitor.receive(distance(58), 0.1)
        send = Mock()
        monitor.tick(0.1, send)
        monitor.receive(message("COMMAND_ACK", command=176, result=0), 0.2)
        monitor.receive(heartbeat(4, armed=True, system=2), 0.3)
        self.assertFalse(monitor.confirmed)
        monitor.receive(heartbeat(4, armed=True), 0.4)
        self.assertTrue(monitor.confirmed)
        for now in range(1, 10):
            monitor.receive(heartbeat(4, armed=True), now)
            monitor.receive(distance(200), now)
            monitor.tick(now, send)
        send.assert_called_once()
        self.assertTrue(monitor.latched)
        monitor.receive(distance(200), 9.9)
        monitor.receive(heartbeat(armed=True), 10)
        monitor.tick(10, send)
        self.assertFalse(monitor.confirmed)
        self.assertFalse(monitor.latched)
        send.assert_called_once()

    def test_repeated_hold_resume_cycles_stop_again(self):
        for mode in (0,):
            monitor = self.monitor(mode)
            send = Mock()
            for cycle in range(4):
                now = cycle * 2 + 0.2
                monitor.receive(heartbeat(mode, armed=True), now)
                monitor.receive(distance(58), now)
                monitor.tick(now, send)
                self.assertEqual(send.call_count, cycle + 1)
                monitor.receive(heartbeat(4, armed=True), now + 0.1)
                monitor.receive(distance(200), now + 0.2)
                monitor.tick(now + 0.2, send)
                self.assertTrue(monitor.latched)
                self.assertTrue(monitor.confirmed)
                monitor.receive(heartbeat(mode, armed=True), now + 0.3)
                monitor.tick(now + 0.3, send)
                self.assertFalse(monitor.latched)
                self.assertEqual(monitor.attempts, 0)
                self.assertEqual(send.call_count, cycle + 1)
            self.assertEqual([c.args for c in send.call_args_list], [(0,)] * 4)

    def test_resume_rechecks_obstacle_invalid_and_stale_data_immediately(self):
        for sample in (distance(58), distance(0), None):
            monitor = self.monitor()
            send = Mock()
            monitor.receive(distance(58), 0.2)
            monitor.tick(0.2, send)
            monitor.receive(heartbeat(4, armed=True), 0.3)
            if sample is not None:
                monitor.receive(sample, 1.0)
            monitor.receive(heartbeat(armed=True), 1.1)
            monitor.tick(1.1, send)
            self.assertEqual(send.call_count, 2)
            self.assertTrue(monitor.latched)
            monitor.tick(1.2, send)
            self.assertEqual(send.call_count, 2)

    def test_manual_heartbeat_without_hold_confirmation_does_not_reset(self):
        monitor = self.monitor()
        send = Mock()
        monitor.receive(distance(58), 0.2)
        monitor.tick(0.2, send)
        monitor.receive(message("COMMAND_ACK", command=176, result=0), 0.3)
        monitor.receive(heartbeat(4, armed=True, system=2), 0.4)
        for now in (0.5, 1.0):
            monitor.receive(heartbeat(armed=True), now)
            monitor.receive(distance(200), now)
            monitor.tick(now, send)
        self.assertTrue(monitor.latched)
        self.assertFalse(monitor.confirmed)
        self.assertEqual(monitor.attempts, 1)
        send.assert_called_once()

    def test_unmonitored_override_still_terminates(self):
        for mode in (6, 10, 15):
            monitor = self.monitor()
            monitor.receive(distance(58), 0.2)
            monitor.tick(0.2, Mock())
            monitor.receive(heartbeat(4, armed=True), 0.3)
            with self.assertRaisesRegex(safety.SafetyError, "overridden"):
                monitor.receive(heartbeat(mode, armed=True), 0.4)

    def test_runtime_two_cycles_only_send_hold_not_manual_or_arm(self):
        connection = Mock()
        connection.recv_match.side_effect = [
            heartbeat(), heartbeat(armed=True), distance(58),
            heartbeat(4, armed=True), distance(200), heartbeat(armed=True),
            distance(58), heartbeat(4, armed=True), KeyboardInterrupt(),
        ]
        with self.assertRaises(KeyboardInterrupt):
            safety.run(connection, safety.parse_args(["--armed-hold-test"]),
                       clock=lambda: 0)
        self.assertEqual([c.args for c in connection.mav.command_long_send.call_args_list], [
            (1, 1, 511, 0, 132, 100000, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0)])

    def test_heartbeat_loss_blocks_commands(self):
        monitor = self.monitor()
        send = Mock()
        with self.assertRaisesRegex(safety.SafetyError, "HEARTBEAT lost"):
            monitor.tick(3.2, send)
        send.assert_not_called()

    def test_close_on_interrupt_and_usb_failure_in_armed_mode(self):
        for error, result in ((KeyboardInterrupt(), 0), (OSError("USB disconnected"), 1)):
            connection = Mock()
            mavutil = Mock()
            mavutil.mavlink_connection.return_value = connection
            with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
                with patch.object(safety, "run", side_effect=error):
                    self.assertEqual(safety.main(["--armed-hold-test"]), result)
            connection.close.assert_called_once()
            connection.mav.command_long_send.assert_not_called()


class SteeringExclusionTests(unittest.TestCase):
    def monitor(self, option, mode=0):
        monitor = safety.Monitor(1, 1, 0, **option)
        monitor.receive(heartbeat(mode), 0)
        if option.get("armed_hold_test"):
            monitor.receive(heartbeat(mode, armed=True), 0.01)
        return monitor

    def test_steering_never_latches_or_sends_for_any_distance_fault(self):
        for option in ({}, {"hold_test": True}, {"armed_hold_test": True}):
            for sample in (distance(58), distance(100), distance(0), None):
                with self.subTest(option=option, sample=sample):
                    monitor = self.monitor(option, mode=3)
                    send = Mock()
                    if sample is not None:
                        monitor.receive(sample, 0.1)
                    monitor.tick(0.6 if sample is None else 0.1, send)
                    self.assertFalse(monitor.latched)
                    send.assert_not_called()

    def test_pending_or_confirmed_hold_can_yield_to_steering(self):
        for option in ({}, {"hold_test": True}, {"armed_hold_test": True}):
            for confirmed in (False, True):
                with self.subTest(option=option, confirmed=confirmed):
                    monitor = self.monitor(option)
                    send = Mock()
                    monitor.receive(distance(58), 0.1)
                    monitor.tick(0.1, send)
                    if confirmed:
                        monitor.receive(heartbeat(4, monitor.armed), 0.2)
                    original_calls = send.call_count
                    monitor.receive(heartbeat(3, monitor.armed), 0.3)
                    for now in (0.4, 2.5, 4.6):
                        monitor.receive(heartbeat(3, monitor.armed), now)
                        monitor.tick(now, send)
                    self.assertFalse(monitor.latched)
                    self.assertFalse(monitor.confirmed)
                    self.assertEqual(monitor.attempts, 0)
                    self.assertIsNone(monitor.last_send)
                    self.assertEqual(send.call_count, original_calls)
                    self.assertEqual(monitor.last_distance, 0.1)

    def test_return_from_steering_checks_current_data_without_grace(self):
        for option in ({}, {"hold_test": True}, {"armed_hold_test": True}):
            for sample in (distance(58), distance(0), distance(200), None):
                with self.subTest(option=option, sample=sample):
                    monitor = self.monitor(option, mode=3)
                    send = Mock()
                    monitor.receive(distance(200), 0.1)
                    if sample is not None:
                        monitor.receive(sample, 1.0)
                    monitor.receive(heartbeat(0, monitor.armed), 1.1)
                    monitor.tick(1.1, send)
                    faulty = sample is None or sample.current_distance <= 100
                    self.assertEqual(monitor.latched, faulty)
                    self.assertEqual(send.call_count, int(bool(option) and faulty))

    def test_foreign_steering_heartbeat_cannot_cancel_pending_hold(self):
        monitor = self.monitor({"armed_hold_test": True})
        send = Mock()
        monitor.receive(distance(58), 0.1)
        monitor.tick(0.1, send)
        for msg in (heartbeat(3, True, system=2), heartbeat(3, True, component=2)):
            monitor.receive(msg, 0.2)
        monitor.receive(heartbeat(0, True), 2.2)
        monitor.tick(2.2, send)
        self.assertEqual([c.args for c in send.call_args_list], [(0,), (1,)])

    def test_manual_steering_manual_discards_old_latch_when_clear(self):
        monitor = self.monitor({"armed_hold_test": True})
        send = Mock()
        monitor.receive(distance(58), 0.1)
        monitor.tick(0.1, send)
        monitor.receive(heartbeat(3, True), 0.2)
        monitor.receive(distance(200), 0.3)
        monitor.receive(heartbeat(0, True), 0.4)
        monitor.tick(0.4, send)
        self.assertFalse(monitor.latched)
        send.assert_called_once()

    def test_runtime_hold_steering_manual_only_sends_hold_in_manual(self):
        connection = Mock()
        connection.recv_match.side_effect = [
            heartbeat(), heartbeat(0, True), distance(58), heartbeat(4, True),
            heartbeat(3, True), distance(58), distance(0), distance(200),
            heartbeat(0, True), distance(58), heartbeat(4, True), KeyboardInterrupt(),
        ]
        with self.assertRaises(KeyboardInterrupt):
            safety.run(connection, safety.parse_args(["--armed-hold-test"]),
                       clock=lambda: 0)
        self.assertEqual([c.args for c in connection.mav.command_long_send.call_args_list], [
            (1, 1, 511, 0, 132, 100000, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0),
            (1, 1, 176, 0, 1, 4, 0, 0, 0, 0, 0)])


class AutostartTests(unittest.TestCase):
    def test_missing_initial_heartbeat_has_retryable_exit_code(self):
        connection = Mock()
        connection.recv_match.return_value = None
        clock = iter((0, 0, 11)).__next__
        with self.assertRaises(safety.StartupTimeout):
            safety.wait_for_target(connection, None, clock)
        connection.mav.command_long_send.assert_not_called()

    def test_exit_codes_and_cleanup_for_service(self):
        cases = (
            (safety.StartupTimeout("FC starting"), 75),
            (safety.SafetyError("HOLD unconfirmed after 3 attempts"), 2),
            (safety.SafetyError("Target HEARTBEAT lost"), 2),
            (OSError("USB disconnected"), 1),
            (KeyboardInterrupt(), 0),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__, expected=expected):
                connection, lock, mavutil = Mock(), Mock(), Mock()
                mavutil.mavlink_connection.return_value = connection
                with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
                    with patch.object(safety, "acquire_instance_lock", return_value=lock):
                        with patch.object(safety, "run", side_effect=error):
                            self.assertEqual(safety.main(["--armed-hold-test"]), expected)
                connection.close.assert_called_once()
                lock.close.assert_called_once()
                connection.mav.command_long_send.assert_not_called()

    def test_armed_start_is_fatal_and_does_not_retry_or_send_commands(self):
        connection, mavutil = Mock(), Mock()
        connection.recv_match.return_value = heartbeat(armed=True)
        mavutil.mavlink_connection.return_value = connection
        with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
            with patch.object(safety, "acquire_instance_lock", return_value=None):
                self.assertEqual(safety.main(["--armed-hold-test"]), 2)
        connection.mav.command_long_send.assert_not_called()
        connection.close.assert_called_once()

    def test_duplicate_instance_fails_before_opening_mavlink(self):
        mavutil = Mock()
        with patch.dict(sys.modules, {"pymavlink": SimpleNamespace(mavutil=mavutil)}):
            with patch.object(safety, "acquire_instance_lock",
                              side_effect=safety.SafetyError("Another LiDAR monitor")):
                self.assertEqual(safety.main([]), 2)
        mavutil.mavlink_connection.assert_not_called()

    def test_linux_lock_is_nonblocking_and_closes_on_conflict(self):
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=Mock())
                handle = Mock()
                if conflict:
                    fcntl.flock.side_effect = BlockingIOError()
                with patch.object(safety.sys, "platform", "linux"):
                    with patch.object(safety, "Path") as paths:
                        directory = paths.home.return_value.__truediv__.return_value.__truediv__.return_value
                        directory.__truediv__.return_value.open.return_value = handle
                        with patch.dict(sys.modules, {"fcntl": fcntl}):
                            if conflict:
                                with self.assertRaisesRegex(safety.SafetyError, "Another"):
                                    safety.acquire_instance_lock()
                                handle.close.assert_called_once()
                            else:
                                self.assertIs(safety.acquire_instance_lock(), handle)
                                handle.close.assert_not_called()
                fcntl.flock.assert_called_once_with(handle.fileno.return_value, 6)

    def test_service_uses_control_mode_and_retries_only_startup_timeout(self):
        from configparser import ConfigParser
        from pathlib import Path
        config = ConfigParser(interpolation=None)
        config.read(Path(__file__).with_name("lidar-safety.service"), encoding="utf-8")
        service = config["Service"]
        self.assertEqual(service["User"], "pi")
        self.assertIn("/home/pi/mavenv/bin/python", service["ExecStart"])
        self.assertIn("--armed-hold-test", service["ExecStart"])
        self.assertIn("udpin:127.0.0.1:14551", service["ExecStart"])
        self.assertNotIn("--dry-run", service["ExecStart"])
        self.assertEqual(service["Restart"], "no")
        self.assertEqual(service["RestartForceExitStatus"], "75")
        self.assertEqual(service["RestartSec"], "5s")
        self.assertEqual(service["KillSignal"], "SIGINT")
        self.assertEqual(config["Install"]["WantedBy"], "multi-user.target")
        self.assertEqual(config["Unit"]["Requires"], "mavproxy.service")


if __name__ == "__main__":
    unittest.main()
