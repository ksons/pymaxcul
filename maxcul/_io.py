""" This module implements the low level logic of talking to the serial CUL device"""
import queue
from collections import deque
import threading
import time
import logging
from serial import Serial, SerialException

from ._telnet import TelnetSerial, TelnetException

LOGGER = logging.getLogger(__name__)

MAX_QUEUED_COMMANDS = 10
READLINE_TIMEOUT = 0.0

COMMAND_REQUEST_BUDGET = 'X'

MIN_REQUIRED_BUDGET = 1500
COMMAND_CHARACTER_WEIGHT = 30


class CulIoThread(threading.Thread):
    """Low-level serial communication thread base"""

    # pylint: disable=too-many-instance-attributes
    def __init__(self, device_path, baudrate, sent_callback=None,
                 auto_ack_address=None):
        super().__init__()
        self.read_queue = queue.Queue()
        self._send_queue = deque([], MAX_QUEUED_COMMANDS)
        self._send_queue_lock = threading.Lock()
        # Address the CUL firmware acknowledges on our behalf (culfw "Za").
        # The firmware answers ShutterContactState, SetTemperature and
        # PushButtonState addressed to it within ~20 ms and without the 1 s
        # wake-up preamble -- in time for the sender and at ~9 instead of
        # ~109 credits of the 1 % duty cycle.
        self._auto_ack_address = auto_ack_address
        self._device_path = device_path
        self._baudrate = baudrate
        self._stop_requested = threading.Event()
        self._cul_version = None
        self._com_port = None
        self._remaining_budget = 0
        self._sent_callback = sent_callback
        self._waiting_for_budget = False

    @property
    def cul_version(self):
        """Returns the version reported from the CUL stick"""
        return self._cul_version

    @property
    def has_send_budget(self):
        """Ask CUL if we have enough budget of the 1 percent rule left"""
        return self._remaining_budget >= MIN_REQUIRED_BUDGET

    def enqueue_command(self, command):
        """Pushes a new command to be sent to the CUL stick onto the queue"""
        with self._send_queue_lock:
            if len(self._send_queue) == self._send_queue.maxlen:
                LOGGER.warning(
                    "Send queue full (%d), dropping oldest pending command %s",
                    self._send_queue.maxlen, self._send_queue[-1])
            self._send_queue.appendleft(command)

    def discard_pending(self, predicate):
        """Removes all not yet sent commands matching predicate.

        Returns the removed commands."""
        with self._send_queue_lock:
            removed = [cmd for cmd in self._send_queue if predicate(cmd)]
            if removed:
                kept = [cmd for cmd in self._send_queue if not predicate(cmd)]
                self._send_queue.clear()
                self._send_queue.extend(kept)
        return removed

    def stop(self, timeout=None):
        """Stops the loop of this thread and waits for it to exit"""
        self._stop_requested.set()
        self.join(timeout)

    def run(self):
        self._init_cul()
        while not self._stop_requested.is_set():
            self._loop()

    def _loop(self):
        now = int(time.monotonic())

        self._receive_messages()

        if self._remaining_budget < MIN_REQUIRED_BUDGET:
            if not self._waiting_for_budget:
                LOGGER.debug("Unable to send messages, budget to low.")
            self._writeline(COMMAND_REQUEST_BUDGET)
            self._waiting_for_budget = True
            time.sleep(1)
        else:
            self._waiting_for_budget = False
            self._send_pending_message()

        if now % (24*60*60) == 0: # every 24h reopen serial device
            LOGGER.debug("Reopening serial device")
            self._reopen_serial_device()
            self._last_serial_reopen = time.monotonic()

        time.sleep(0.2)

    def _receive_messages(self):
        while self._receive_message():
            next

    def _receive_message(self):
        # Process pending received messages (if any)
        line = self._readline()
        if line is not None:
            if line.startswith("21"):
                self._remaining_budget = int(line[3:].strip()) * 10 or 1
                LOGGER.debug(
                    "Got pending budget: %sms", self._remaining_budget)
            elif line.startswith("ZERR"):
                LOGGER.warning(
                    "Received error message from CUL stick: '%s'",
                    line
                )
            elif line.startswith("Z"):
                LOGGER.debug(
                    "Received new moritz message: %s", line)
                self.read_queue.put(line)
            else:
                LOGGER.debug("Got unhandled response from CUL: '%s'", line)
        return line is not None

    def _send_pending_message(self):
        try:
            with self._send_queue_lock:
                pending_message = self._send_queue.pop()
        except IndexError:
            return
        try:
            command = pending_message.encode_message()
            if self._remaining_budget > len(command) * COMMAND_CHARACTER_WEIGHT:
                self._writeline(command)
                if self._sent_callback:
                    self._sent_callback(pending_message)
                if command.startswith("Zs"):
                    self._remaining_budget -= COMMAND_CHARACTER_WEIGHT * len(command)
            else:
                with self._send_queue_lock:
                    self._send_queue.append(pending_message)
                self._writeline(COMMAND_REQUEST_BUDGET)
        except Exception as err:
            LOGGER.error(
                "Exception <%s> was raised while encoding message %s. Please consider reporting this as a bug.",
                err,
                pending_message)

    def _init_cul(self):
        if not self._open_serial_device():
            self._stop_requested.set()
            return

        if self._com_port is None:
            LOGGER.error("No version from CUL, cannot communicate")
            self._stop_requested.set()

    def _open_serial_device(self):
        if self._device_path.startswith("telnet://"):
            return self._open_telnet_connection()
        else:
            return self._open_serial_port()

    def _open_serial_port(self):
        try:
            self._com_port = Serial(
                self._device_path,
                self._baudrate,
                timeout=READLINE_TIMEOUT)
        except SerialException as err:
            LOGGER.error("Unable to open serial device <%s>", err)
            return False

        return self._initialize_serial_device()

    def _open_telnet_connection(self):
        try:
            self._com_port = TelnetSerial(
                self._device_path,
                timeout=0.5
            )
        except TelnetException as err:
            LOGGER.error("Unable to open telnet connection <%s>", err)
            return False

        return self._initialize_serial_device()

    def _initialize_serial_device(self):
        # was required for my nanoCUL
        time.sleep(2)
        # get CUL FW version
        for _ in range(10):
            self._writeline("V")
            time.sleep(1)
            self._cul_version = self._readline() or None
            if self._cul_version is not None:
                LOGGER.debug("CUL reported version %s", self._cul_version)
                break
            else:
                LOGGER.info("No version from CUL reported?")
        if self._cul_version is None:
            self._com_port.close()
            self._com_port = None
            return False
        # enable reporting of message strength
        self._writeline("X21")
        time.sleep(0.3)
        # receive Moritz messages
        self._writeline("Zr")
        time.sleep(0.3)
        # disable FHT mode by setting station to 0000
        self._writeline("T01")
        time.sleep(0.3)
        # let the firmware acknowledge messages addressed to us
        if self._auto_ack_address:
            self._writeline("Za%06X" % int(self._auto_ack_address))
            time.sleep(0.3)
        # request first budget
        self._writeline(COMMAND_REQUEST_BUDGET)
        time.sleep(0.3)
        return True

    def _reopen_serial_device(self):
        if self._com_port:
            try:
                self._com_port.close()
            except Exception:
                pass
            self._com_port = None
        self._remaining_budget = 0

        for timeout in [5, 10, 20, 40, 80, 160]:
            if self._open_serial_device():
                return True
            time.sleep(timeout)
        return False

    def _writeline(self, command):
        """Sends given command to CUL. Invalidates has_send_budget if command starts with Zs"""
        if not command == COMMAND_REQUEST_BUDGET:
            LOGGER.debug("Writing command %s", command)
        try:
            self._com_port.write((command + "\r\n").encode())
        except (SerialException, TelnetException) as err:
            LOGGER.error(
                "Error writing to serial device <%s>. Try reopening it.", err)
            if self._reopen_serial_device():
                self._writeline(command)
            else:
                LOGGER.error("Unable to reopen serial device, quitting")
                self._stop_requested.set()

    def _readline(self):
        try:
            line = self._com_port.readline()
            line = line.decode('utf-8').strip()
            if line:
                return line
            return None
        except (SerialException, TelnetException) as err:
            LOGGER.error(
                "Error reading from serial device <%s>. Try reopening it.", err)
            if self._reopen_serial_device():
                self._readline()
            else:
                LOGGER.error("Unable to reopen serial device, quitting")
                self._stop_requested.set()
