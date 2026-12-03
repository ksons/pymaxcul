"""Tests for the duty-cycle (1 % rule) savings: firmware auto-ack, no acks for
broadcasts, and superseding of stale SetTemperature messages."""
import unittest

from maxcul._communication import MaxConnection
from maxcul._io import CulIoThread
from maxcul._messages import (
    AckMessage,
    MoritzMessage,
    SetTemperatureMessage,
)

CUBE = 0x123456
THERMOSTAT = 0x03AEE7
CONTACT = 0x0C2806


class FakeComThread(CulIoThread):
    """CulIoThread without a serial port; records written lines."""

    def __init__(self, *args, **kwargs):
        super().__init__("/dev/null", 38400, *args, **kwargs)
        self.written = []
        self._remaining_budget = 9000

    def is_alive(self):
        return True

    def _writeline(self, command):
        self.written.append(command)

    def pending(self):
        return list(self._send_queue)


def make_connection():
    conn = MaxConnection(sender_id=CUBE, paired_devices=[THERMOSTAT, CONTACT])
    conn.com_thread = FakeComThread(
        sent_callback=conn._sent_callback, auto_ack_address=CUBE)
    return conn


def decode(raw):
    # raw frames as logged by the CUL, including the trailing RSSI byte
    return MoritzMessage.decode_message(raw[:-2])


class TestAutoAck(unittest.TestCase):

    def test_auto_ack_address_written_on_init(self):
        com = FakeComThread(auto_ack_address=CUBE)
        com._cul_version = None
        com._readline = lambda: "V 1.29.1 a-culfw Build: 0 (2026-08-24) CUL868 (F-Band: 868MHz)"
        import maxcul._io as io_module
        sleep = io_module.time.sleep
        io_module.time.sleep = lambda _: None
        try:
            self.assertTrue(com._initialize_serial_device())
        finally:
            io_module.time.sleep = sleep
        self.assertIn("Za123456", com.written)

    def test_no_auto_ack_without_address(self):
        com = FakeComThread()
        com._readline = lambda: "V 1.29.1"
        import maxcul._io as io_module
        sleep = io_module.time.sleep
        io_module.time.sleep = lambda _: None
        try:
            com._initialize_serial_device()
        finally:
            io_module.time.sleep = sleep
        self.assertFalse([c for c in com.written if c.startswith("Za")])


class TestAcks(unittest.TestCase):

    def test_shutter_contact_to_us_is_left_to_firmware(self):
        conn = make_connection()
        # Balkontür Küche "closed", addressed to 123456
        conn._handle_message(decode("Z0B0506300C2806123456001008"), 0)
        self.assertEqual(conn.com_thread.pending(), [])

    def test_thermostat_broadcast_is_not_acked(self):
        conn = make_connection()
        # periodic ThermostatState of Küche, receiver 000000
        conn._handle_message(
            decode("Z0F00046003AEE70000000019002400E617"), 0)
        self.assertEqual(conn.com_thread.pending(), [])

    def test_shutter_contact_broadcast_is_not_acked(self):
        conn = make_connection()
        conn._handle_message(decode("Z0B0500300C2806000000000011"), 0)
        self.assertEqual(conn.com_thread.pending(), [])

    def test_thermostat_state_to_us_is_still_acked(self):
        conn = make_connection()
        # same ThermostatState, but addressed to us: firmware does not ack 0x60
        conn._handle_message(
            decode("Z0F00046003AEE71234560019002400E617"), 0)
        pending = conn.com_thread.pending()
        self.assertEqual(len(pending), 1)
        self.assertIsInstance(pending[0], AckMessage)


class TestSupersede(unittest.TestCase):

    def test_newer_target_replaces_unsent_older_one(self):
        conn = make_connection()
        conn.set_temperature(THERMOSTAT, 18.0, "manual")
        conn.set_temperature(THERMOSTAT, 22.5, "manual")
        pending = conn.com_thread.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].desired_temperature, 22.5)
        self.assertEqual(len(conn._outstanding_acks), 1)

    def test_newer_target_stops_retries_of_older_one(self):
        conn = make_connection()
        conn.set_temperature(THERMOSTAT, 18.0, "manual")
        conn.com_thread._send_pending_message()  # sent, awaiting ack
        conn.set_temperature(THERMOSTAT, 21.0, "manual")
        targets = [m.desired_temperature
                   for (_, _, m) in conn._outstanding_acks.values()]
        self.assertEqual(targets, [21.0])

    def test_other_devices_are_not_affected(self):
        conn = make_connection()
        conn.set_temperature(THERMOSTAT, 18.0, "manual")
        conn.set_temperature(0x089C1B, 21.0, "manual")
        self.assertEqual(len(conn.com_thread.pending()), 2)

    def test_full_queue_drops_oldest(self):
        com = FakeComThread()
        for i in range(com._send_queue.maxlen + 1):
            com.enqueue_command(SetTemperatureMessage(
                counter=i, sender_id=CUBE, receiver_id=i + 1,
                desired_temperature=20.0, mode="manual"))
        with self.assertLogs("maxcul._io", level="WARNING"):
            com.enqueue_command(SetTemperatureMessage(
                counter=99, sender_id=CUBE, receiver_id=99,
                desired_temperature=20.0, mode="manual"))


class TestCounter(unittest.TestCase):

    def test_counter_stays_one_byte(self):
        conn = make_connection()
        counters = [conn._next_counter() for _ in range(600)]
        self.assertEqual(min(counters), 1)
        self.assertEqual(max(counters), 255)
        msg = SetTemperatureMessage(
            counter=conn._next_counter(), sender_id=CUBE,
            receiver_id=THERMOSTAT, desired_temperature=21.0, mode="manual")
        # Zs + length(2) + counter(2) + flag(2) + type(2) + 3 ids + group + payload
        self.assertEqual(len(msg.encode_message()), len("Zs0B0A004012345603AEE7006A"))


class TestAckBookkeeping(unittest.TestCase):

    def test_sent_before_registered_still_starts_retry_timer(self):
        conn = make_connection()
        com = conn.com_thread
        original_enqueue = com.enqueue_command

        def enqueue_and_send_immediately(cmd):
            # IO thread wins the race: sends right away
            original_enqueue(cmd)
            com._send_pending_message()
        com.enqueue_command = enqueue_and_send_immediately
        conn.set_temperature(THERMOSTAT, 21.0, "manual")
        (when, attempt, _), = conn._outstanding_acks.values()
        self.assertIsNotNone(when)
        self.assertEqual(attempt, 1)

    def test_superseded_entry_vanishing_during_resend_is_harmless(self):
        conn = make_connection()
        conn.set_temperature(THERMOSTAT, 18.0, "manual")
        conn.com_thread._send_pending_message()
        counter = next(iter(conn._outstanding_acks))
        conn._outstanding_acks[counter] = (0, 1, conn._outstanding_acks[counter][2])
        original_send = conn._send_message

        def send_and_supersede(msg):
            # a newer target arrives while the resend is being queued
            conn._outstanding_acks.pop(counter, None)
            return original_send(msg)
        conn._send_message = send_and_supersede
        conn._resend_message()  # must not raise

    def test_stale_sent_callback_does_not_revive_superseded_message(self):
        conn = make_connection()
        conn.set_temperature(THERMOSTAT, 18.0, "manual")
        old = conn.com_thread.pending()[0]
        conn.set_temperature(THERMOSTAT, 21.0, "manual")
        conn._sent_callback(old)
        targets = [m.desired_temperature
                   for (_, _, m) in conn._outstanding_acks.values()]
        self.assertEqual(targets, [21.0])


if __name__ == "__main__":
    unittest.main()
