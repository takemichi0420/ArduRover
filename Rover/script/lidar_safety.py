#!/usr/bin/env python3
"""LiDAR monitor via MAVProxy UDP 14551 (or explicit USB --device).
HOLD control is MANUAL-only; STEERING is left to ArduRover avoidance.
Default: dry-run. --hold-test is DISARM-only.
--armed-hold-test allows manual arming AFTER starting this monitor DISARMED.

Not an independent failsafe: Pi power loss, freezing or USB loss can prevent
stopping. No ARM command, throttle override or automatic restart is sent.
"""

import argparse
import logging
import os
from pathlib import Path
import sys
import time

LOG = logging.getLogger("lidar_safety")
MANUAL, STEERING, HOLD = 0, 3, 4
CUSTOM_MODE, ARMED = 1, 128
SET_MODE, SET_INTERVAL, DISTANCE_SENSOR = 176, 511, 132


class SafetyError(RuntimeError):
    """Control must stop and the operator must investigate."""


class StartupTimeout(SafetyError):
    """No target yet; systemd may retry while the FC/MAVProxy boots."""


def acquire_instance_lock():
    """Keep Linux manual runs and the service from sharing the UDP receiver."""
    if sys.platform != "linux":
        return None
    import fcntl
    directory = Path.home() / ".cache" / "rover-lidar-safety"
    directory.mkdir(parents=True, exist_ok=True)
    handle = (directory / "monitor.lock").open("a")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise SafetyError("Another LiDAR monitor is running for this user; "
                          "stop it before starting a second monitor") from exc
    except BaseException:
        handle.close()
        raise
    return handle  # Closing releases the lock. Keep the file to avoid inode races.


class Monitor:
    """Pure state machine; monotonic seconds and MAVLink messages are injected."""

    def __init__(self, system, component, started, hold_test=False,
                 timeout=0.5, heartbeat_timeout=3.0, armed_hold_test=False):
        self.system, self.component = system, component
        self.started = started
        if hold_test and armed_hold_test:
            raise ValueError("Choose one HOLD test mode")
        self.hold_test = hold_test
        self.armed_hold_test = armed_hold_test
        self.control_enabled = hold_test or armed_hold_test
        self.timeout, self.heartbeat_timeout = timeout, heartbeat_timeout
        self.mode = None
        self.armed = None
        self.last_heartbeat = None
        self.last_distance = None
        self.distance_fault = None
        self.latched = False
        self.attempts = 0
        self.last_send = None
        self.confirmed = False
        self.last_status = None

    def receive(self, msg, now):
        if (msg.get_srcSystem(), msg.get_srcComponent()) != (self.system, self.component):
            return
        kind = msg.get_type()
        if kind == "HEARTBEAT":
            if msg.autopilot != 3 or msg.type != 10:
                raise SafetyError("Target is no longer an ArduPilot ground rover")
            if not msg.base_mode & CUSTOM_MODE:
                raise SafetyError("Target heartbeat lacks custom-mode flag")
            if (self.armed_hold_test and self.last_heartbeat is None
                    and msg.base_mode & ARMED):
                raise SafetyError("Start armed HOLD test DISARMED; arm manually later")
            self.last_heartbeat = now
            previous_mode = self.mode
            self.mode = msg.custom_mode
            self.armed = bool(msg.base_mode & ARMED)
            if self.hold_test and self.armed:
                raise SafetyError("ARM detected: DISARM-only test terminated")
            if self.mode == STEERING:
                if previous_mode != STEERING:
                    # An external mode choice ends our stop cycle, including
                    # pending retries. Preserve distance data for MANUAL return.
                    self.reset_stop_cycle()
                    LOG.info("STEERING: Python HOLD control inactive; "
                             "obstacle avoidance is handled by ArduRover")
            elif self.attempts and self.mode == HOLD:
                if not self.confirmed:
                    LOG.warning("HOLD confirmed by target HEARTBEAT")
                self.confirmed = True
            elif self.confirmed:
                if self.armed_hold_test and self.mode == MANUAL:
                    # The FC reports the mode, not who requested it. A return to
                    # a monitored mode starts a new stop cycle; never change mode
                    # back ourselves or discard the latest distance/receive time.
                    self.reset_stop_cycle()
                    LOG.warning("Monitoring resumed after HOLD -> mode %d; "
                                "checking current sensor state", self.mode)
                else:
                    raise SafetyError("HOLD was overridden; test terminated, inspect vehicle")
            if previous_mode == STEERING and self.mode == MANUAL:
                LOG.info("Monitoring resumed after STEERING -> MANUAL; "
                         "checking current sensor state")
        elif kind == "DISTANCE_SENSOR" and msg.id == 10 and msg.orientation == 0:
            self.last_distance = now
            lo, hi, distance = msg.min_distance, msg.max_distance, msg.current_distance
            quality = getattr(msg, "signal_quality", 0)
            # Unknown quality (0) and covariance (255) are not invalid readings.
            if (not 0 < lo < hi < 65535 or not lo <= distance <= hi
                    or quality == 1 or not 0 <= quality <= 100):
                self.distance_fault = "invalid_distance"
            elif distance <= 100:
                self.distance_fault = "obstacle"
            else:
                self.distance_fault = None

    def reset_stop_cycle(self):
        self.latched = False
        self.confirmed = False
        self.attempts = 0
        self.last_send = None

    def tick(self, now, send_hold):
        if self.last_heartbeat is None:
            return
        if now - self.last_heartbeat >= self.heartbeat_timeout:
            raise SafetyError("Target HEARTBEAT lost; stopping cannot be guaranteed")
        reference = self.last_distance if self.last_distance is not None else self.started
        fault = ("distance_timeout" if now - reference >= self.timeout
                 else self.distance_fault)
        if self.mode == MANUAL and fault:
            self.latched = True
        status = (self.mode, self.armed, fault, self.latched)
        if status != self.last_status:
            LOG.info("mode=%s armed=%s fault=%s stop_latched=%s%s",
                     self.mode, self.armed, fault or "none", self.latched,
                     " [DRY-RUN: no mode command]" if not self.control_enabled else "")
            self.last_status = status
        if (not self.control_enabled or not self.latched or self.confirmed
                or self.mode == HOLD):
            return
        if self.mode != MANUAL:
            if self.attempts:
                raise SafetyError("Mode left MANUAL before HOLD confirmation")
            return
        if not self.armed_hold_test and self.armed is not False:
            raise SafetyError("DISARM not confirmed")
        # Three attempts per stop cycle, spaced by two seconds. A confirmed HOLD
        # -> MANUAL in armed-test, or an external move to STEERING, ends a cycle.
        # Never reset on distance clear, DISARM or repeated MANUAL heartbeats.
        if self.last_send is not None and now - self.last_send < 2.0:
            return
        if self.attempts >= 3:
            raise SafetyError("HOLD unconfirmed after 3 attempts; inspect vehicle")
        send_hold(self.attempts)
        self.attempts += 1
        self.last_send = now
        LOG.warning("HOLD requested (%d/3); awaiting target HEARTBEAT", self.attempts)


def is_target_heartbeat(msg, target_system=None):
    return (msg.get_type() == "HEARTBEAT" and msg.autopilot == 3
            and msg.type == 10 and msg.get_srcComponent() == 1
            and 1 <= msg.get_srcSystem() <= 255
            and (target_system is None or msg.get_srcSystem() == target_system))


def wait_for_target(connection, target_system, clock=time.monotonic):
    deadline = clock() + 10.0
    while clock() < deadline:
        msg = connection.recv_match(blocking=True, timeout=0.1)
        if msg is not None and is_target_heartbeat(msg, target_system):
            return msg
    raise StartupTimeout("No matching ArduPilot ground-rover HEARTBEAT within 10s")


def run(connection, args, clock=time.monotonic):
    hb = wait_for_target(connection, args.target_system, clock)
    system, component = hb.get_srcSystem(), hb.get_srcComponent()
    LOG.info("Target confirmed: system=%d component=%d ArduPilot ground rover",
             system, component)
    started = clock()
    monitor = Monitor(system, component, started, args.hold_test,
                      args.timeout_ms / 1000.0,
                      armed_hold_test=args.armed_hold_test)
    monitor.receive(hb, started)  # Both control tests must start DISARMED.
    if args.armed_hold_test:
        LOG.warning("ARMED HOLD TEST active: manual ARM allowed; "
                    "HOLD commands enabled in MANUAL only; "
                    "Ctrl+C does NOT stop motors or DISARM")

    def command(number, confirmation, *params):
        connection.mav.command_long_send(system, component, number, confirmation, *params)

    # This telemetry request is also sent in dry-run; no FC parameters are written.
    command(SET_INTERVAL, 0, DISTANCE_SENSOR, 100000, 0, 0, 0, 0, 0)
    LOG.info("Requested DISTANCE_SENSOR at 10Hz (sensor 10, forward)")
    interval_ack_seen = False
    interval_ack_warned = False
    mode_ack = None
    while True:
        # No type filter: tick deadlines even while unrelated messages arrive.
        msg = connection.recv_match(blocking=True, timeout=0.05)
        now = clock()
        if msg is not None:
            monitor.receive(msg, now)
            if ((msg.get_srcSystem(), msg.get_srcComponent()) == (system, component)
                    and msg.get_type() == "COMMAND_ACK"):
                if msg.command == SET_INTERVAL and not interval_ack_seen:
                    interval_ack_seen = True
                    LOG.info("Message interval ACK result=%d", msg.result)
                    if msg.result != 0:
                        LOG.warning("10Hz request not accepted; actual stream may differ")
                elif msg.command == SET_MODE and monitor.attempts and msg.result != mode_ack:
                    mode_ack = msg.result
                    LOG.info("Mode ACK result=%d; only HEARTBEAT confirms HOLD", msg.result)
        if not interval_ack_seen and not interval_ack_warned and now - started >= 3.0:
            LOG.warning("No message interval ACK; actual stream must be checked")
            interval_ack_warned = True
        monitor.tick(now, lambda attempt: command(SET_MODE, attempt, CUSTOM_MODE,
                                                  HOLD, 0, 0, 0, 0, 0))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="default; no mode commands")
    modes.add_argument("--hold-test", action="store_true", help="DISARM-only HOLD test")
    modes.add_argument("--armed-hold-test", action="store_true",
                       help="wheels-raised test; start DISARMED, then manual ARM allowed")
    parser.add_argument("--device", default="udpin:127.0.0.1:14551",
                        help="MAVLink endpoint (default: udpin:127.0.0.1:14551); "
                             "use /dev/ttyACM0 for exclusive direct USB")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--target-system", type=int, help="optional expected FC system ID")
    parser.add_argument("--timeout-ms", type=int, default=500)
    args = parser.parse_args(argv)
    if args.timeout_ms < 100 or args.baud <= 0:
        parser.error("timeout-ms must be >=100 and baud must be positive")
    if args.target_system is not None and not 1 <= args.target_system <= 255:
        parser.error("target-system must be in 1..255")
    return args


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOG.warning("Pi power loss/freeze or USB loss can prevent stopping; no automatic restart")
    LOG.info("MAVLink endpoint: %s", args.device)
    # Set before importing pymavlink; keep unit tests dependency-free.
    os.environ["MAVLINK20"] = "1"
    connection = None
    instance_lock = None
    try:
        instance_lock = acquire_instance_lock()
        from pymavlink import mavutil
        connection = mavutil.mavlink_connection(
            args.device, baud=args.baud, source_system=255, source_component=191,
            dialect="ardupilotmega", autoreconnect=False)
        run(connection, args)
    except KeyboardInterrupt:
        LOG.warning("Monitor stopped by operator; no HOLD, DISARM or mode restore sent")
        return 0
    except StartupTimeout as exc:
        LOG.warning("Startup waiting: %s; no HOLD command sent", exc)
        return 75  # The service retries ONLY this startup condition.
    except SafetyError as exc:
        LOG.error("Monitor stopped: %s. Operator inspection required; "
                  "stopping cannot be guaranteed.", exc)
        return 2
    except Exception as exc:
        LOG.error("Monitor stopped: %s. Stopping cannot be guaranteed.", exc)
        return 1
    finally:
        try:
            if connection is not None:
                connection.close()
        finally:
            if instance_lock is not None:
                instance_lock.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
