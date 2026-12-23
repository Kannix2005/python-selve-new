from __future__ import annotations

# Version handling
try:
    from ._version import version as __version__
except ImportError:
    # Fallback for development
    try:
        from setuptools_scm import get_version
        __version__ = get_version(root='..', relative_to=__file__)
    except:
        __version__ = "unknown"

import asyncio
import inspect
import logging
import time
from collections import deque
from itertools import chain
from typing import Callable, Optional

import serialx
import untangle

from selve.commands import param, service
from selve.commands import device
from selve.commands.device import *
from selve.commands.command import *
from selve.commands.event import *
from selve.commands.group import *
from selve.commands.iveo import *
from selve.commands.service import *
from selve.commands.param import *
from selve.commands.event import *
from selve.commands.senSim import *
from selve.commands.sensor import *
from selve.commands.sender import *
from selve.commands.firmware import *
from selve.device import SelveDevice
from selve.group import SelveGroup
from selve.iveo import IveoDevice
from selve.senSim import SelveSenSim
from selve.sender import SelveSender
from selve.sensor import SelveSensor
from selve.util import *
from selve.util import Command
from selve.util.errors import *
from selve.util.protocol import ParameterType, SelveTypes, MovementState
from selve.util.serial_transport import SerialTransport

def _comports():
    return serialx.list_serial_ports()


# Ping the gateway when no data has arrived for this long. Must be shorter
# than the serial transport's 60s idle-reconnect so a healthy but quiet link
# never gets torn down (reconnect windows would drop unsolicited events).
_KEEPALIVE_INTERVAL = 30.0

# IVEO is a one-way protocol: the motor never reports back, so a lost RF
# telegram is a silent failure. Like a physical handsender we repeat each
# telegram a few times to improve the odds it is received.
#
# The delay between repeats must exceed the gateway's RF transmission window,
# otherwise a repeat overwrites the still-in-progress telegram (the gateway
# logs "IVEO: Command overwritten") and the repeats collapse into one
# continuous burst instead of discrete retry attempts. Measured against real
# hardware: a 0.15s gap overwrites, >=0.3s is clean; 0.7s keeps a safe margin.
_IVEO_REPEAT = 3
_IVEO_REPEAT_DELAY = 0.7
# How long an IVEO shutter is assumed to travel. IVEO reports nothing back,
# so this is the only way the movement state can ever end.
_IVEO_TRAVEL_TIME = 30.0

# How long to wait for the 868 MHz duty cycle to recover before giving up on
# a send. The gateway pushes DutyCycleResponse events as airtime frees up.
_DUTY_CYCLE_WAIT = 5.0


# How long a caller waits for the reply to its command, and how long the TX loop
# holds back the next command for an outstanding reply.
_REPLY_TIMEOUT = 10.0
_TX_REPLY_WAIT = 5.0
# The same for queries nobody waits for (e.g. movement polls): one lost reply
# must not hold up the drives of other covers.
_TX_UNREAD_WAIT = 0.5

# Pause between two attempts to rebuild a dead link.
_RECOVERY_RETRY_DELAY = 30.0

# Result of a command the TX loop could not write: unlike a fault this is not
# an answer of the gateway, so the command may be repeated.
_NOT_SENT = object()
# Result of a command the gateway could not read ("Syntax error!"): it was not
# carried out, so repeating it is safe for every command.
_MISREAD = object()
_MISREAD_FAULT = "8"
_MISREAD_REPEATS = 2
# The gateway needs a moment between its reply and the next command. Measured on
# a real one: written 0-1 ms after a reply, about 1 in 50 commands was answered
# with "Syntax error!", from 2 ms on none of 160.
_RX_TX_GAP = 0.02
# Not written because the situation changed while the port was being opened:
# the TX loop has to decide again.
_CHECK_AGAIN = object()

# A STOP that cannot be written stays queued until the link is back, but not
# longer than this. By then the movement it was meant for has ended by itself,
# and it could only stop one that was started since, e.g. at the wall switch.
_STOP_MAX_AGE = 60.0
# Pause before a STOP that could not be written is tried again.
_STOP_RETRY_DELAY = 0.5

# Minimum gap between two RF drive transmissions (Commeo device/group commands,
# IVEO manual/automatic), shared across devices and protocols. Live debug log:
# drives for different covers went out ~50 ms apart and the gateway answered
# "COMMEO: Command overwritten" / "Radio line is busy" — the covers stayed put.
RF_SEND_SPACING = 1.0
_RF_DRIVE_METHODS = frozenset({
    "selve.GW.command.device", "selve.GW.command.group",
    "selve.GW.command.groupMan",
    "selve.GW.iveo.commandManual", "selve.GW.iveo.commandAutomatic",
})


def _is_rf_drive(command) -> bool:
    return getattr(command, "method_name", None) in _RF_DRIVE_METHODS


def _drive_value(command) -> int:
    # The drive is the 2nd parameter, except for groupMan (no leading id).
    index = 0 if command.method_name == "selve.GW.command.groupMan" else 1
    return command.parameters[index][1]


def _is_stop(command) -> bool:
    """True for a STOP drive command (device, group, groupMan or IVEO)."""
    return _is_rf_drive(command) and _drive_value(command) == DriveCommandCommeo.STOP.value


# Commeo "drives" that do not move the cover and so do not replace a drive.
_NO_MOVEMENT = frozenset({
    DriveCommandCommeo.SAVEPOS1.value, DriveCommandCommeo.SAVEPOS2.value,
    DriveCommandCommeo.AUTOON.value, DriveCommandCommeo.AUTOOFF.value,
})


def _moves_cover(command) -> bool:
    return (command.method_name.startswith("selve.GW.iveo.")
            or _drive_value(command) not in _NO_MOVEMENT)


# Replies whose first int is the id that was asked for (spec 4.7, 4.8, 5.6,
# 5.7, 6.4, 6.8, 6.13, 7.6, 7.7, 8.1, 11.6).
_REPLIES_WITH_ID = frozenset({
    "selve.GW.device.getInfo", "selve.GW.device.getValues",
    "selve.GW.sensor.getInfo", "selve.GW.sensor.getValues",
    "selve.GW.sender.getInfo", "selve.GW.sender.getValues",
    "selve.GW.senSim.getConfig", "selve.GW.senSim.getValues",
    "selve.GW.senSim.getTest", "selve.GW.group.read",
    "selve.GW.iveo.getConfig",
})


def _reply_id_matches(command, response) -> bool:
    """False if the response belongs to the same query for another id."""
    if getattr(command, "method_name", None) not in _REPLIES_WITH_ID:
        return True
    ints = [value for typ, value in getattr(response, "parameters", ())
            if typ is ParameterType.INT]
    return not ints or int(ints[0]) == int(command.parameters[0][1])


# Never repeated automatically when the reply is missing: the gateway may have
# executed them already. IVEO "teach" for example toggles, so a second telegram
# can unpair the motor that the first one just paired.
_NO_RESEND_METHODS = frozenset({
    "selve.GW.iveo.commandTeach", "selve.GW.iveo.commandLearn",
    "selve.GW.senSim.drive", "selve.GW.device.setFunction",
    "selve.GW.service.reset", "selve.GW.service.factoryReset",
})


# Automatic retry of Commeo drive commands the gateway reports as failed
# (e.g. "COMMEO: Radio line is busy" when several covers are driven at once).
COMMEO_RETRY_MAX = 2          # re-sends per command
COMMEO_RETRY_BASE_DELAY = 1.5  # seconds, multiplied by the attempt number
COMMEO_RETRY_STAGGER = 0.4    # seconds per position in failedIds
COMMEO_RETRY_WINDOW = 30      # seconds a result may arrive after sending
COMMEO_RETRY_SPACING = 1.0    # min. seconds between any two re-sends (all devices)

# Movement verification: the gateway may confirm a Commeo command in
# successIds although the telegram was lost on air ("COMMEO: Radio line is
# busy" log event) — the cover then never moves. After a reported success the
# library checks that the cover actually moved and re-sends otherwise.
COMMEO_VERIFY_DELAY = 4.0       # seconds after the success result
COMMEO_VERIFY_BUSY_DELAY = 1.5  # seconds after a "Radio line is busy" log event
COMMEO_VERIFY_BUSY_LOOKBACK = 10.0  # commands sent this recently are verified early
COMMEO_VERIFY_TOLERANCE = 2     # percent: "target already reached"
# Only idempotent drives with a known target are verified: re-sending a STEP
# after a missed short movement would step twice, and DRIVEPOS1/2 targets are
# stored in the motor, so "already there" cannot be told apart from "lost".
_COMMEO_VERIFIED_DRIVES = frozenset({
    DriveCommandCommeo.DRIVEUP, DriveCommandCommeo.DRIVEDOWN,
    DriveCommandCommeo.DRIVEPOS,
})


class Selve:
    """Implementation of the serial communication to the Selve Gateway"""

    def __init__(self, port=None, discover=True, develop=False, logger=None, loop=None):
        # Gateway state
        # callback -> whether it accepts the changed device as argument
        self._callbacks: dict = {}
        self._eventCallbacks = set()
        self.lastLogEvent = None
        self.state = None
        self.loop = loop

        # Data from Duty Cycle Event
        self.utilization = 0
        self.sendingBlocked = DutyMode.NOT_BLOCKED

        # Known devices
        self.devices: dict = {
            SelveTypes.DEVICE.value: {},
            SelveTypes.IVEO.value: {},
            SelveTypes.GROUP.value: {},
            SelveTypes.SENSIM.value: {},
            SelveTypes.SENSOR.value: {},
            SelveTypes.SENDER.value: {}
        }

        # Flags for enabling reader and writer in the worker thread
        self._pauseWorker = asyncio.Event()
        self._stopThread = asyncio.Event()

        # The worker thread
        self.workerTask = None
        self._tx_task = None
        self._dispatch_task = None

        # Transport
        self._transport: Optional[SerialTransport] = None

        # Port where the Selve gateway was found
        self._port = port
        self._serial = None

        # Write lock to safely write to the gateway
        self._writeLock = asyncio.Lock()
        self._readLock = asyncio.Lock()

        # Trasmit and Recieve Queue init
        self.txQ = None
        self.rxQ = None
        self._pending_futures = deque()
        self._event_queue = None

        # Keepalive: ping the gateway when the link has been idle so the
        # serial reader's idle-reconnect only fires on a truly dead port.
        self._keepalive_task = None
        self._keepalive_interval = _KEEPALIVE_INTERVAL
        self._last_rx = 0.0
        # Dead-link escalation: after this many consecutive unanswered pings
        # the keepalive triggers a full worker+transport rebuild.
        self._keepalive_max_failures = 3
        self._ping_failures = 0
        self._recover_task = None
        self._recovering = False
        self._closing = False
        # Serializes everything that rebuilds transport/queues/workers
        # (setup, discover, recovery) — without it a reload landing inside a
        # running recovery reintroduces the very race these guards prevent.
        self._connLock = asyncio.Lock()
        # Held while workers, queues and transport are started or replaced, so
        # a command arriving meanwhile does not start workers on old queues.
        self._startLock = asyncio.Lock()
        # False once the keepalive declared the link dead, True again as soon
        # as any data arrives. Transitions notify callbacks so consumers can
        # re-evaluate availability — nothing else would ever ask.
        self._link_ok = True
        self._link_up = asyncio.Event()  # mirrors _link_ok for the recovery
        self._resync_task = None
        self._resync_due = False  # a write failed, the gateway was unreachable

        # Active movement polling tasks keyed by device id
        self._movement_tasks: dict = {}

        # Last Commeo drive command per device id, kept until the gateway
        # reports its result: {id: {"command", "attempts", "sent_at"}}
        self._commeo_pending: dict = {}
        self._commeo_retry_tasks: set = set()
        # Pending movement verifications: {id: (task, due monotonic time)}
        self._commeo_verify_tasks: dict = {}
        # Monotonic time of the latest scheduled re-send, used to space
        # re-sends of different devices so they do not collide on air again.
        self._commeo_retry_slot = 0.0
        # RF send pacing: slot reserved by the latest caller (keeps drives out
        # of the TX queue until their turn, so other traffic is not held up)
        # and time of the latest RF write (guard in the TX loop). The lock
        # lets the callers wait for their slot in the order they came.
        self._rf_turn = asyncio.Lock()
        self._rf_slot = 0.0
        self._rf_last_write = 0.0
        # Latest RF drive command per actor; drives are numbered in the order
        # they were requested. An unanswered drive is only repeated, and a
        # waiting one only sent, while nothing newer (e.g. a STOP) was
        # requested for its actors.
        self._latest_drive: dict = {}
        self._drive_no = 0
        # STOPs to be sent, ahead of everything in the TX queue. They survive a
        # replaced queue. The event is set while there are any, so the TX loop
        # does not sit out a reply timeout or the RF gap of another drive.
        self._stops: deque = deque()
        self._stop_queued = asyncio.Event()
        # (command, future) that a STOP overtook in the TX loop
        self._tx_held = None
        # Future of the command being written
        self._tx_future = None
        # Counts stopGateway() calls: callers waiting since before must not
        # send anything after a later setup().
        self._session = 0
        # Latest command number per IVEO actor; repeats of older ones end.
        self._iveo_seq: dict = {}

        # IVEO has no return channel: the gateway only confirms that it sent
        # the telegram, never that the shutter stopped. Without a timer the
        # movement state would stay UP_ON/DOWN_ON forever.
        self._iveo_travel_tasks: dict = {}

        #Options
        self.reversedStopPosition = 0
        # IVEO reliability: how often a one-way telegram is repeated, and the
        # gap between repeats (must exceed the gateway's RF send window — see
        # _IVEO_REPEAT_DELAY). Tunable via updateOptions().
        self.iveoRepeat = _IVEO_REPEAT
        self.iveoRepeatDelay = _IVEO_REPEAT_DELAY
        self.iveoTravelTime = _IVEO_TRAVEL_TIME

        #Logger
        self._LOGGER: logging.Logger = logger or logging.getLogger(__name__)


    # Legacy worker was removed in favor of dedicated TX/RX tasks.
    async def _worker(self):
        # Kept for backward compatibility in tests/mocks.
        return True

    async def _build_transport(self, port: str):
        if self._transport is not None:
            # Dropping the reference alone leaves the old reader running: two
            # readers on one tty steal bytes from each other.
            await self._teardown_transport()
        self._transport = SerialTransport(port=port, logger=self._LOGGER)
        await self._transport.ensure_open()
        self._serial = None

    async def _teardown_transport(self):
        if self._transport:
            await self._transport.shutdown()
        self._transport = None
        self._serial = None

    async def _probe_port(self, port: str, fromConfigFlow: bool = False) -> bool:
        """Attempt to connect and verify a Selve gateway on the given port."""
        try:
            async with self._startLock:
                await self._build_transport(port)
            ok = await self.pingGateway(fromConfigFlow=fromConfigFlow)
            if ok:
                try:
                    ver = await self.getVersionG()
                    if hasattr(ver, "name") and ver.name == "selve.GW." + str(CommeoServiceCommand.GETVERSION.value):
                        self._port = port
                        async with self._startLock:
                            await self.stopWorker()
                        return True
                except Exception as e:
                    self._LOGGER.debug(f"Probe getVersion failed on {port}: {e}")
        except Exception as e:
            self._LOGGER.debug(f"Probe failed on {port}: {e}")

        await self._shut_down_link()
        return False

    async def _shut_down_link(self):
        async with self._startLock:
            await self.stopWorker()
            await self._teardown_transport()


    def list_ports(self):
        return _comports()

    async def check_port(self, port):
        if port is not None:
            async with self._connLock:
                self._closing = False
                return await self._probe_port(port, fromConfigFlow=True)
        return False


    async def setup(self, discover=False, fromConfigFlow=False):
        async with self._connLock:
            return await self._setup_unlocked(discover, fromConfigFlow)

    async def _setup_unlocked(self, discover=False, fromConfigFlow=False):
        self._LOGGER.info("Setup")
        self._closing = False

        # Never swap the queues under a running worker: a dispatch task still
        # awaiting the old rxQ instance would hang on it forever while the
        # reader feeds the new queue — the frozen-state failure mode.
        async with self._startLock:
            if any(t is not None and not t.done()
                   for t in (self._tx_task, self._dispatch_task, self._keepalive_task)):
                await self.stopWorker()

            self.rxQ = asyncio.Queue()
            self.txQ = asyncio.Queue()


        if self._port is not None:
            try:
                if await self._probe_port(self._port, fromConfigFlow=fromConfigFlow):
                    if not fromConfigFlow:
                        await self._start_after_probe(discover)
                    return
            except CommunicationError:
                # The gateway is on this port but did not answer everything.
                # Scanning the other ports would not help.
                raise
            except (OSError, IOError) as e:
                self._LOGGER.debug("Configured port not valid! " + str(e))
            except Exception as e:
                self._LOGGER.error("Unknown exception: " + str(e))


        loop = asyncio.get_running_loop()
        available_ports = await loop.run_in_executor(None, _comports)
        
        self._LOGGER.debug("available comports: " + str(available_ports))

        if len(available_ports) == 0:
            self._LOGGER.error("No available comports!")
            raise PortError

        for p in available_ports:
            try:
                if await self._probe_port(p.device, fromConfigFlow=fromConfigFlow):
                    if not fromConfigFlow:
                        await self._start_after_probe(discover)
                    return
            except CommunicationError:
                raise
            except Exception as e:
                self._LOGGER.error("Error at com port: " + str(e))
        else:
            self._LOGGER.error("No gateway on comports found!")
            raise PortError

    async def _start_after_probe(self, discover: bool) -> None:
        """Start normal operation on the port the gateway was found on."""
        if discover:
            self._LOGGER.info("Discovering devices")
            try:
                await self._discover_unlocked()
            except Exception:
                await self._shut_down_link()
                raise
        await self.startWorker()

    async def _transport_answers_ping(self, timeout: float = 3.0) -> bool:
        """Check that a Selve gateway is behind the current transport.

        Talks to the transport directly: recover() runs inside the TX task, so
        the normal command path is not available here.
        """
        ping = ServicePing()
        answers: asyncio.Queue = asyncio.Queue()
        await self._transport.start_reader(answers)
        await self._transport.write(ping.serializeToXML())
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                msg = await asyncio.wait_for(answers.get(), timeout=left)
            except asyncio.TimeoutError:
                break
            if ping.method_name in str(msg):
                return True
        return False

    async def recover(self):
        self._LOGGER.info("(Selve Worker): " + "Recover serial connection")
        self._LOGGER.debug("(Selve Worker): " + "Waiting 5 seconds before trying...")
        await asyncio.sleep(5)
        self._LOGGER.debug("(Selve Worker): " + "Recovering")

        # Tear down the broken transport, then rebuild it directly without calling
        # _probe_port / stopWorker, which would kill the running TX/dispatch tasks.
        await self._teardown_transport()

        if self._port is not None:
            try:
                await self._build_transport(self._port)
                if self.rxQ is not None and self._transport is not None:
                    await self._transport.start_reader(self.rxQ)
                self._LOGGER.info("(Selve Worker): Recovery successful on " + str(self._port))
                return
            except (OSError, IOError) as e:
                self._LOGGER.debug("(Selve Worker): " + "Configured port not valid, maybe it has changed, trying other ports... " + str(e))
            except Exception as e:
                self._LOGGER.error("(Selve Worker): " + "Unknown exception: " + str(e))

        loop = asyncio.get_running_loop()
        available_ports = await loop.run_in_executor(None, _comports)

        self._LOGGER.debug("(Selve Worker): " + "available comports: " + str(available_ports))

        if len(available_ports) == 0:
            self._LOGGER.error("(Selve Worker): " + "No available comports!")
            return False

        for p in available_ports:
            try:
                await self._build_transport(p.device)
                # Any other USB stick opens just as well, so ask first.
                if not await self._transport_answers_ping():
                    self._LOGGER.debug("(Selve Worker): no Selve gateway on %s", p.device)
                    continue
                self._port = p.device
                if self.rxQ is not None:
                    await self._transport.start_reader(self.rxQ)
                self._LOGGER.info("(Selve Worker): Recovery successful on " + str(p.device))
                return
            except Exception as e:
                self._LOGGER.error("(Selve Worker): " + "Error at com port: " + str(e))
        else:
            await self._teardown_transport()
            self._LOGGER.error("(Selve Worker): " + "No gateway on comports found!")
            raise PortError


    @property
    def connected(self) -> bool:
        """True while the worker pipeline and transport are up.

        Integrations can bind entity availability to this — a dead gateway
        that still shows "available" entities masks the failure for hours.
        Reports False during an ongoing recovery.
        """
        if self._recovering or not self._link_ok:
            return False
        workers = (self._tx_task, self._dispatch_task)
        return (self._transport is not None
                and all(t is not None and not t.done() for t in workers))

    def _set_link_ok(self, value: bool) -> None:
        """Update link health and push the change to registered callbacks."""
        if self._link_ok == value:
            return
        self._link_ok = value
        if value:
            self._link_up.set()
        else:
            self._link_up.clear()
        self._LOGGER.info("(Selve): link %s", "restored" if value else "lost")
        # device=None -> "something global changed, refresh everything"
        self._fire_callbacks(None)

    async def startWorker(self):
        if self._closing:
            return  # stopGateway() was called: never reopen the port
        # All three workers must be alive for the early-return: checking only
        # the TX task let a dead dispatch task go unnoticed forever — TX kept
        # "working" while no response was ever processed again (frozen states).
        workers = (self._tx_task, self._dispatch_task, self._keepalive_task)
        if all(t is not None and not t.done() for t in workers):
            return  # already running
        async with self._startLock:
            await self._start_worker_unlocked()

    async def _start_worker_unlocked(self):
        if self._closing:
            return
        self._LOGGER.debug("Starting worker")
        self._pauseWorker.clear()
        self._stopThread.clear()

        if self.txQ is None or not isinstance(self.txQ, asyncio.Queue):
            self.txQ = asyncio.Queue()
        if self.rxQ is None or not isinstance(self.rxQ, asyncio.Queue):
            self.rxQ = asyncio.Queue()
        if self._event_queue is None or not isinstance(self._event_queue, asyncio.Queue):
            self._event_queue = asyncio.Queue()

        # Ensure transport and reader task are running
        if self._transport is None and self._port is not None:
            await self._build_transport(self._port)
        if self._transport is not None:
            await self._transport.start_reader(self.rxQ)

        if self._tx_task is None or self._tx_task.done():
            if self._stops:
                self._stop_queued.set()
            else:
                self._stop_queued.clear()
            self._tx_task = asyncio.create_task(self._tx_loop())

        if self._dispatch_task is None or self._dispatch_task.done():
            self._dispatch_task = asyncio.create_task(self._dispatch_loop())

        if self._keepalive_task is None or self._keepalive_task.done():
            self._last_rx = time.monotonic()
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

        # Maintain legacy attribute name for compatibility
        self.workerTask = self._tx_task


    async def _tx_loop(self):
        self._LOGGER.debug("(Selve TX): loop started")
        while not self._stopThread.is_set():
            command = future = None
            from_queue = sent = stop = False
            try:
                if self._stops:
                    command, future = self._stops.popleft()
                elif self._tx_held is not None:
                    command, future = self._tx_held
                    self._tx_held = None
                else:
                    item = await self.txQ.get()
                    from_queue = True
                    if item is None:
                        continue  # wake-up call for a STOP
                    # Allow legacy queue usage with bare Command
                    if isinstance(item, tuple) and len(item) == 2:
                        command, future = item
                    else:
                        command = item
                if not self._stops:
                    self._stop_queued.clear()

                rf = _is_rf_drive(command)
                stop = rf and _is_stop(command)
                if rf:
                    # Write-time guard: commands may have queued up behind a
                    # slow response and would otherwise go out back to back.
                    wait = self._rf_last_write + RF_SEND_SPACING - time.monotonic()
                    if wait > 0:
                        if stop:
                            await asyncio.sleep(wait)
                        elif await self._stop_within(wait):
                            # The STOP gets this slot, the drive the next one.
                            self._tx_held = (command, future)
                            continue
                if future is not None and future.done():
                    # The caller gave up while this was queued and has
                    # reported a failure (or sent it again) already. A STOP
                    # still goes out: late is harmless, lost is not.
                    if not stop:
                        continue
                    if time.monotonic() - getattr(command, "requested", time.monotonic()) > _STOP_MAX_AGE:
                        self._LOGGER.warning(
                            "STOP could not be sent for %.0fs, dropped", _STOP_MAX_AGE)
                        continue
                    future = None
                if rf:
                    command = self._still_wanted(command)
                    if command is None:
                        self._LOGGER.debug("(Selve TX): drive replaced by a newer one, not sent")
                        if future is not None:
                            future.set_result(None)
                        continue
                unread = future is None
                if unread:
                    # The reply (or fault) must meet its own command, not the
                    # next one that somebody waits for.
                    loop = asyncio.get_running_loop()
                    future = loop.create_future()
                    loop.call_later(_REPLY_TIMEOUT, self._expire_unread, future)
                # Remember which command this future waits for: matching
                # responses by position alone silently mis-assigns every
                # later response once a single one is lost or late.
                self._pending_futures.append((future, command))
                self._tx_future = future
                outcome = await self._sendCommandToGateway(command)
                if outcome is _CHECK_AGAIN:
                    self._discard_pending_future(future)
                    self._tx_held = (command, None if unread and not future.done() else future)
                    continue
                if outcome is _NOT_SENT:
                    self._discard_pending_future(future)
                    if stop:
                        self._stops.appendleft((command, future))
                        self._stop_queued.set()
                        stop, future = False, None  # back in the queue
                        await asyncio.sleep(_STOP_RETRY_DELAY)
                    elif not future.done():
                        future.set_result(_NOT_SENT)
                    continue
                sent = True
                if rf:
                    self._rf_last_write = time.monotonic()

                # Pace transmissions by the response instead of a fixed
                # delay: the gateway answers in order, so the next command
                # may go out as soon as this one's response has arrived.
                # A timeout keeps a lost response from stalling the queue.
                await self._wait_for_reply(
                    future, min(_TX_UNREAD_WAIT, _TX_REPLY_WAIT) if unread else _TX_REPLY_WAIT
                )
            except asyncio.CancelledError:
                if stop and not sent:
                    self._stops.appendleft((command, future))  # for the next TX loop
                elif future is not None and not sent and not future.done():
                    future.set_result(_NOT_SENT)
                break
            except Exception as e:
                self._LOGGER.error("(Selve TX): error %s", str(e))
                if future is not None:
                    self._discard_pending_future(future)
                    if not future.done():
                        future.set_result(_NOT_SENT)
            finally:
                if from_queue:
                    try:
                        self.txQ.task_done()
                    except Exception:
                        pass


    async def _stop_within(self, delay: float) -> bool:
        """Sleep for *delay* seconds, but return True as soon as a STOP waits."""
        try:
            await asyncio.wait_for(self._stop_queued.wait(), timeout=delay)
            return True
        except asyncio.TimeoutError:
            return False

    def _expire_unread(self, future) -> None:
        if not future.done():
            future.set_result(False)
            self._discard_pending_future(future)

    async def _wait_for_reply(self, future, timeout: float) -> None:
        """Wait for a reply, but not while a STOP is waiting to be sent."""
        stop = asyncio.ensure_future(self._stop_queued.wait())
        try:
            await asyncio.wait({future, stop}, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        if not future.done():
            await asyncio.sleep(0.05)  # do not flood the gateway

    async def _keepalive_loop(self):
        """Ping the gateway when the link has been idle.

        The serial reader reconnects after 60s without data, but an idle link
        is normal for a gateway with no traffic. The ping response keeps the
        link verifiably alive, so the reader's idle-reconnect (which drops
        unsolicited events during its close/reopen window) only fires when
        the port is actually dead.
        """
        self._LOGGER.debug("(Selve keepalive): loop started")
        while not self._stopThread.is_set():
            try:
                await asyncio.sleep(self._keepalive_interval)
                if self._stopThread.is_set():
                    break
                if time.monotonic() - self._last_rx < self._keepalive_interval:
                    self._ping_failures = 0
                    continue
                resp = await self._executeCommandSyncWithResponse(ServicePing())
                if resp is False:
                    # Timeout: the gateway (or our own dispatch pipeline) did
                    # not answer. A hung dispatch task is not "done", so the
                    # startWorker health check cannot see it — the ping is the
                    # only signal that RX is dead. Escalate instead of
                    # discarding the result.
                    self._ping_failures += 1
                    self._LOGGER.warning(
                        "(Selve keepalive): ping unanswered (%d/%d)",
                        self._ping_failures, self._keepalive_max_failures,
                    )
                    if self._ping_failures >= self._keepalive_max_failures:
                        self._ping_failures = 0
                        if self._recovering:
                            continue  # the running recovery keeps trying
                        self._LOGGER.error(
                            "(Selve keepalive): link dead — triggering worker/transport recovery"
                        )
                        # Tell consumers now: entities should show unavailable
                        # while we rebuild, not a stale state.
                        self._set_link_ok(False)
                        # Own task: stopWorker() cancels this keepalive task,
                        # so recovery must not run inside it.
                        self._recover_task = asyncio.create_task(self._recover_from_hang())
                        return
                else:
                    self._ping_failures = 0
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._LOGGER.debug("(Selve keepalive): error %s", e)

    async def _recover_from_hang(self):
        """Rebuild workers and transport after the keepalive declared the link
        dead, and keep trying until it works or the instance is closed.

        Nothing else would: consumers skip unavailable entities, so no command
        that could wake the library up arrives any more.
        """
        if self._recovering or self._closing:
            return
        self._recovering = True
        self._set_link_ok(False)
        restored = False
        try:
            while not self._closing and not restored:
                try:
                    restored = await self._rebuild_link()
                except Exception as e:
                    self._LOGGER.error("(Selve recovery): failed: %s", e)
                if not restored:
                    # Data arriving meanwhile (a command may have reopened the
                    # port) ends the recovery as well.
                    try:
                        await asyncio.wait_for(self._link_up.wait(), _RECOVERY_RETRY_DELAY)
                        restored = True
                    except asyncio.TimeoutError:
                        pass
            if restored:
                self._LOGGER.info("(Selve recovery): gateway responding again")
                self._set_link_ok(True)
        finally:
            self._recovering = False
            self._fire_callbacks(None)  # recovery finished: refresh availability
        if restored:
            self._start_resync()

    async def _rebuild_link(self) -> bool:
        """One attempt to rebuild workers and transport; True if the gateway answers.

        Fresh queues are essential: a hung dispatch task may still await the
        old rxQ instance; the new dispatch task must read the queue the
        reader actually feeds.
        """
        async with self._connLock, self._startLock:
            self._LOGGER.warning("(Selve recovery): rebuilding workers and transport")
            await self.stopWorker()
            await self._teardown_transport()
            if self._closing:
                return False
            self.rxQ = asyncio.Queue()
            self.txQ = asyncio.Queue()
            self._pending_futures.clear()
            await self._start_worker_unlocked()
        # Ping outside the lock: it goes through the freshly started
        # workers and must not block a concurrent setup/reload.
        if await self._executeCommandSyncWithResponse(ServicePing()) is not False:
            return True
        self._LOGGER.error(
            "(Selve recovery): gateway still not responding after rebuild, "
            "next attempt in %.0fs", _RECOVERY_RETRY_DELAY,
        )
        return False

    def _start_resync(self) -> None:
        self._resync_due = False
        if self._resync_task is None or self._resync_task.done():
            self._resync_task = asyncio.create_task(self._resync())

    async def _resync(self) -> None:
        """Catch up after an outage: events on again, current values."""
        try:
            await self._enable_events()
            await self.updateAllDevices()
        except Exception as e:
            self._LOGGER.warning("(Selve recovery): could not read the current values: %s", e)

    async def _enable_events(self) -> None:
        if not await self.setEvents(1, 1, 1, 1, 1):
            self._LOGGER.warning(
                "The gateway did not switch its events on: changes will not be reported"
            )

    async def _dispatch_loop(self):
        self._LOGGER.debug("(Selve RX): dispatcher started")
        while not self._stopThread.is_set():
            try:
                msg = await self.rxQ.get()
            except asyncio.CancelledError:
                break
            self._last_rx = time.monotonic()
            if not self._link_ok:
                self._set_link_ok(True)  # data flowing again

            try:
                resp = await self.processResponse(msg)
                if isinstance(resp, ErrorResponse):
                    # A fault is the gateway's reply to a command: resolve the
                    # waiting future with False right away instead of letting
                    # the caller run into its 10s timeout.
                    command = next((c for f, c in self._pending_futures if not f.done()), None)
                    misread = str(resp.message).strip() == _MISREAD_FAULT
                    if misread and command is not None and _is_rf_drive(command):
                        self._rf_last_write -= RF_SEND_SPACING  # nothing went on air
                    log = self._LOGGER.info if misread else self._LOGGER.warning
                    log(
                        "Gateway refused %s: %s (code %s)",
                        getattr(command, "method_name", None) or "a command",
                        resp.error_type, resp.message,
                    )
                    if not self._resolve_next_future(_MISREAD if misread else False):
                        self._LOGGER.debug("(Selve RX): error response without pending future -> %s", resp)
                elif resp not in (False, True, None):
                    if not self._resolve_next_future(
                        resp, getattr(resp, "method_name", None)
                    ):
                        self._LOGGER.debug("(Selve RX): response without pending future -> %s", resp)
                self.rxQ.task_done()
            except Exception as e:
                self._LOGGER.error("(Selve RX): error %s", str(e))
                try:
                    self.rxQ.task_done()
                except Exception:
                    pass


    def _resolve_next_future(self, result, method_name=None):
        """Resolve the pending future waiting for *method_name*.

        Without a name (gateway faults carry none) the oldest pending future
        is used. With one, only a future that actually asked for this method
        (and this id, if the response carries one) is resolved — a late or
        unsolicited response is dropped instead of being handed to the next
        unrelated caller.
        """
        # Drop futures nobody waits for any more (timed out / cancelled).
        while self._pending_futures and self._pending_futures[0][0].done():
            self._pending_futures.popleft()

        if not self._pending_futures:
            return False

        if method_name is None:
            fut, _ = self._pending_futures.popleft()
            fut.set_result(result)
            return True

        for idx, (fut, command) in enumerate(self._pending_futures):
            if fut.done():
                continue
            expected = getattr(command, "method_name", command)
            if expected is None or (expected == method_name
                                    and _reply_id_matches(command, result)):
                del self._pending_futures[idx]
                if idx:
                    self._LOGGER.debug(
                        "(Selve RX): response %s matched out of order (skipped %d)",
                        method_name, idx,
                    )
                fut.set_result(result)
                return True
        return False

    @staticmethod
    def _executed(response) -> bool:
        """The gateway's ``executed`` flag, or False when there is no reply.

        ``executeCommandSyncWithResponse`` returns ``False`` instead of a
        response object on a timeout or a gateway fault; reading
        ``.executed`` from that crashed every command method (#50).
        """
        return bool(getattr(response, "executed", False))

    def _discard_pending_future(self, future):
        """Remove a future from the pending queue (caller gave up on it)."""
        for idx, (fut, _) in enumerate(self._pending_futures):
            if fut is future:
                del self._pending_futures[idx]
                return

    async def stopWorker(self):
        self._LOGGER.debug("Stopping worker")
        self._pauseWorker.set()
        self._stopThread.set()
        tasks = [self._tx_task, self._dispatch_task, self._keepalive_task]
        for task in tasks:
            if task is None:
                continue
            task.cancel()
            # wait() never raises the task's own exception, so a cancellation
            # of the caller is not mistaken for that of the worker.
            await asyncio.wait({task}, timeout=5)
        self.workerTask = None
        self._tx_task = None
        self._dispatch_task = None
        self._keepalive_task = None
        if self._closing:
            # Nobody will answer any more: release the waiting callers now.
            queued = [*self._stops, self._tx_held]
            while self.txQ is not None and not self.txQ.empty():
                queued.append(self.txQ.get_nowait())
            self._stops.clear()
            self._tx_held = None
            waiting = [fut for fut, _ in self._pending_futures]
            waiting += [item[1] for item in queued if isinstance(item, tuple)]
            for fut in waiting:
                if fut is not None and not fut.done():
                    fut.set_result(False)
        self._pending_futures.clear()
        if self._transport:
            await self._transport.stop_reader()
        if self._event_queue is not None:
            while not self._event_queue.empty():
                try:
                    self._event_queue.get_nowait()
                    self._event_queue.task_done()
                except Exception:
                    break


    async def stopGateway(self):
        # wait for the rx/tx thread to end, these need to be gathered to
        # collect all the exceptions
        self._LOGGER.debug("Preparing for termination")
        self._closing = True  # keeps a pending keepalive recovery from resurrecting the workers
        self._session += 1
        await self._cancel_background_tasks()
        # close the serial port, do the cleanup
        await self._shut_down_link()
        return True


    async def _cancel_background_tasks(self) -> None:
        """Cancel everything that could still send commands or rebuild the link."""
        self._commeo_pending.clear()
        tasks = {
            *self._movement_tasks.values(),
            *self._iveo_travel_tasks.values(),
            *self._commeo_retry_tasks,
            *(task for task, _ in self._commeo_verify_tasks.values()),
        }
        tasks |= {t for t in (self._recover_task, self._resync_task) if t is not None}
        tasks = {t for t in tasks if not t.done() and t is not asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)
        self._movement_tasks.clear()
        self._iveo_travel_tasks.clear()
        self._commeo_verify_tasks.clear()

    def register_callback(self, callback: Callable) -> None:
        """Register callback, called when a device changes state.

        The callback may optionally accept the changed device as its single
        positional argument; parameterless callbacks keep working and are
        invoked without arguments.
        """
        accepts_device = True
        try:
            inspect.signature(callback).bind(None)
        except TypeError:
            accepts_device = False
        except ValueError:
            # Builtins without introspectable signature: assume no args
            accepts_device = False
        self._callbacks[callback] = accepts_device

    def remove_callback(self, callback: Callable) -> None:
        """Remove previously registered callback."""
        self._callbacks.pop(callback, None)

    def _fire_callbacks(self, device=None) -> None:
        """Notify registered callbacks, passing the changed device if known."""
        for callback, accepts_device in list(self._callbacks.items()):
            try:
                if accepts_device:
                    callback(device)
                else:
                    callback()
            except Exception:
                self._LOGGER.exception("Error in update callback")

    def _fire_event_callbacks(self, response) -> None:
        # A copy: a callback may unregister itself.
        for callback in list(self._eventCallbacks):
            try:
                callback(response)
            except Exception:
                self._LOGGER.exception("Error in event callback")

    def register_event_callback(self, callback: Callable[[], None]) -> None:
        """Register callback, called when other events take place."""
        self._eventCallbacks.add(callback)

    def remove_event_callback(self, callback: Callable[[], None]) -> None:
        """Remove previously registered callback."""
        self._eventCallbacks.discard(callback)


    async def events(self):
        """Async iterator over gateway events (device/sensor/sender/log/duty)."""
        await self.startWorker()
        while True:
            evt = await self._event_queue.get()
            self._event_queue.task_done()
            yield evt


    def updateOptions(self, reversedStopPosition = 0, iveoRepeat = None,
                      iveoRepeatDelay = None, iveoTravelTime = None):
        self.reversedStopPosition = reversedStopPosition
        if iveoRepeat is not None:
            self.iveoRepeat = iveoRepeat
        if iveoRepeatDelay is not None:
            self.iveoRepeatDelay = iveoRepeatDelay
        if iveoTravelTime is not None:
            self.iveoTravelTime = iveoTravelTime


    async def _sendCommandToGateway(self, command: Command):
        """Write a command, after a write error once more on a reopened port.

        Returns _NOT_SENT if it could not be written and _CHECK_AGAIN if it
        may be outdated: opening the port can take many seconds.
        """
        commandstr = command.serializeToXML()
        self._LOGGER.debug('Gateway writing: %s', commandstr)
        for last_try in (False, True):
            try:
                if self._transport is None:
                    if self._port is None:
                        raise PortError("No serial port configured")
                    await self._build_transport(self._port)

                # The port may have been closed meanwhile: write() alone would
                # reopen it, but nobody would read the replies.
                await self._transport.start_reader(self.rxQ)
                gap = self._last_rx + _RX_TX_GAP - time.monotonic()
                if gap > 0:
                    await asyncio.sleep(gap)
                # No await between this check and the write.
                if self._outdated(command):
                    return _CHECK_AGAIN
                await self._transport.write(commandstr)
                if self._resync_due:
                    self._start_resync()
                return None

            except (OSError, IOError) as se:
                self._resync_due = True
                error = se
                if last_try:
                    break
                self._LOGGER.info('Serial error, trying to reconnect once... %s', se)
                try:
                    await self.recover()
                except Exception as e:
                    error = e
                    break

            except Exception as e:
                error = e
                break
        self._LOGGER.error("error communicating: %s ; command not sent", error)
        return _NOT_SENT

    def _outdated(self, command) -> bool:
        """Whether the TX loop has to look at a command again before the write:
        a STOP goes first, the caller gave up, or a newer drive replaced it."""
        if _is_stop(command):
            return False
        return (bool(self._stops)
                or (self._tx_future is not None and self._tx_future.done())
                or (_is_rf_drive(command) and self._still_wanted(command) is not command))

    async def processResponse(self, xmlstr):
        """Processes an XML String into a response object. Returns False if something went wrong or the gateway returned an error."""
        # check which command was received
        # do something with the data
        # return the ready to eat response

        # The selve device sometimes answers a badformed header. This is a patch
        xmlstr = str(xmlstr)
        if '<?xml version="1.0"? encoding="UTF-8">' in xmlstr:
            xmlstr = xmlstr.replace('<?xml version="1.0"? encoding="UTF-8">', '<?xml version="1.0" encoding="UTF-8"?>')
        try:
            res = untangle.parse(xmlstr)
        except Exception as e:
            self._LOGGER.error("Error in XML: %s : %s", e, xmlstr)
            return False
        try:
            if not hasattr(res, 'methodResponse') and not hasattr(res, 'methodCall'):
                self._LOGGER.error("Bad response format")
                return None
            if hasattr(res, 'methodResponse'):
                if hasattr(res.methodResponse, 'fault'):
                    return self.create_error(res)
                else:
                    response = self.create_response(res)
            else:
                response = self.create_response_call(res)
        except Exception as e:
            self._LOGGER.error("Error in response creation: " + str(e) + " : " + xmlstr)
            return False
        try:
            # if it's a MethodResponse, it has not been sent by the gateway itself, so we can safely return it
            # otherwise it's an event, and we have to process it accordingly
            if isinstance(response, CommeoDeviceEventResponse) \
                    or isinstance(response, SensorEventResponse) \
                    or isinstance(response, SenderEventResponse) \
                    or isinstance(response, LogEventResponse) \
                    or isinstance(response, DutyCycleResponse):
                await self.processEventResponse(response)
                return True
            if isinstance(response, CommandResultResponse)\
                    or isinstance(response, IveoResultResponse):
                # Only the event reports something new; the reply to a query
                # repeats an old result.
                if hasattr(res, 'methodCall'):
                    self._handleCommandResult(response)
            if isinstance(response, DeviceGetValuesResponse):
                self.updateCommeoDeviceValuesFromResponse(int(response.parameters[1][1]), response)
            if isinstance(response, (SensorGetValuesResponse, SenSimGetValuesResponse)):
                type = (SelveTypes.SENSOR if isinstance(response, SensorGetValuesResponse)
                        else SelveTypes.SENSIM)
                device = self.getDevice(int(response.parameters[0][1]), type)
                if device is not None:
                    self._apply_sensor_values(device, response)
                    self.addOrUpdateDevice(device, type)
            if isinstance(response, SenderGetValuesResponse):
                device = self.getDevice(int(response.parameters[0][1]), SelveTypes.SENDER)
                if device is not None:
                    device.lastEvent = response.lastEvent
                    self.addOrUpdateDevice(device, SelveTypes.SENDER)
            if isinstance(response, SenderTeachResultResponse) \
                or isinstance(response, SensorTeachResultResponse)\
                or isinstance(response, DeviceScanResultResponse):
                await self.processTeachResponse(response)
                # Pushed by the gateway (methodCall) or the reply to our own
                # query (methodResponse)? Only the latter has a waiting caller.
                return response if hasattr(res, 'methodResponse') else True

            return response


        except Exception as e:
            self._LOGGER.error("Error in response processing: %s : %s", e, xmlstr)
            return False

    def create_error(self, obj):
        if hasattr(obj, "methodResponse"):
            return ErrorResponse(obj.methodResponse.fault.array.string.cdata, obj.methodResponse.fault.array.int.cdata)
        else:
            return False

    def create_response(self, obj):
        if hasattr(obj, "methodResponse"):
            array = obj.methodResponse.array
            return self._create_response(array)
        else:
            raise CommunicationError()

    def create_response_call(self, obj):
        if hasattr(obj, "methodCall"):
            array = obj.methodCall.array
            return self._create_response(array, obj.methodCall.methodName)
        else:
            raise CommunicationError()

    def _create_response(self, array, methodName = ""):
        str_params = []
        if hasattr(array, "string"):
            if methodName == "":
                methodName = list(array.string)[0].cdata
                str_params_tmp = list(array.string)[1:]
            else:
                str_params_tmp = list(array.string)[0:]
            str_params = [(ParameterType.STRING, v.cdata) for v in str_params_tmp]
        int_params = []
        if hasattr(array, str(ParameterType.INT.value)):
            int_params = [(ParameterType.INT, v.cdata) for v in list(array.int)]
        b64_params = []
        if hasattr(array, str(ParameterType.BASE64.value)):
            b64_params = [(ParameterType.BASE64, v.cdata) for v in list(array.base64)]
        paramslist = [str_params, int_params, b64_params]
        flat_params_list = list(chain.from_iterable(paramslist))

        ##Service
        if methodName == "selve.GW." + str(CommeoServiceCommand.PING.value):
            return ServicePingResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.GETSTATE.value):
            return ServiceGetStateResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.GETVERSION.value):
            return ServiceGetVersionResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.RESET.value):
            return ServiceResetResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.FACTORYRESET.value):
            return ServiceFactoryResetResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.SETLED.value):
            return ServiceSetLedResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoServiceCommand.GETLED.value):
            return ServiceGetLedResponse(methodName, flat_params_list)

        ##Param
        if methodName == "selve.GW." + str(CommeoParamCommand.SETFORWARD.value):
            return ParamSetForwardResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.GETFORWARD.value):
            return ParamGetForwardResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.SETEVENT.value):
            return ParamSetEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.GETEVENT.value):
            return ParamGetEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.SETDUTY.value):
            return ParamSetDutyResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.GETDUTY.value):
            return ParamGetDutyResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.SETRF.value):
            return ParamSetRfResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.GETRF.value):
            return ParamGetRfResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoParamCommand.GETTEMPERATURE.value):
            return ParamGetTemperatureResponse(methodName, flat_params_list)

        ##Device
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SCANSTART.value):
            return DeviceScanStartResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SCANSTOP.value):
            return DeviceScanStopResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SCANRESULT.value):
            return DeviceScanResultResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SAVE.value):
            return DeviceSaveResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.GETIDS.value):
            return DeviceGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.GETINFO.value):
            return DeviceGetInfoResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.GETVALUES.value):
            return DeviceGetValuesResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SETFUNCTION.value):
            return DeviceSetFunctionResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SETLABEL.value):
            return DeviceSetLabelResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.SETTYPE.value):
            return DeviceSetTypeResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.DELETE.value):
            return DeviceDeleteResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoDeviceCommand.WRITEMANUAL.value):
            return DeviceWriteManualResponse(methodName, flat_params_list)

        ##Sensor
        if methodName == "selve.GW." + str(CommeoSensorCommand.TEACHSTART.value):
            return SensorTeachStartResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.TEACHSTOP.value):
            return SensorTeachStopResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.TEACHRESULT.value):
            return SensorTeachResultResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.GETIDS.value):
            return SensorGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.GETINFO.value):
            return SensorGetInfoResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.GETVALUES.value):
            return SensorGetValuesResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.SETLABEL.value):
            return SensorSetLabelResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.DELETE.value):
            return SensorDeleteResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSensorCommand.WRITEMANUAL.value):
            return SensorWriteManualResponse(methodName, flat_params_list)

        ##SenSim
        if methodName == "selve.GW." + str(CommeoSenSimCommand.STORE.value):
            return SenSimStoreResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.DELETE.value):
            return SenSimDeleteResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.GETCONFIG.value):
            return SenSimGetConfigResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.SETCONFIG.value):
            return SenSimSetConfigResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.SETLABEL.value):
            return SenSimSetLabelResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.SETVALUES.value):
            return SenSimSetValuesResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.GETVALUES.value):
            return SenSimGetValuesResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.GETIDS.value):
            return SenSimGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.FACTORY.value):
            return SenSimFactoryResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.DRIVE.value):
            return SenSimDriveResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.SETTEST.value):
            return SenSimSetTestResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenSimCommand.GETTEST.value):
            return SenSimGetTestResponse(methodName, flat_params_list)

        ##Sender
        if methodName == "selve.GW." + str(CommeoSenderCommand.TEACHSTART.value):
            return SenderTeachStartResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.TEACHSTOP.value):
            return SenderTeachStopResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.TEACHRESULT.value):
            return SenderTeachResultResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.GETIDS.value):
            return SenderGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.GETINFO.value):
            return SenderGetInfoResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.GETVALUES.value):
            return SenderGetValuesResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.SETLABEL.value):
            return SenderSetLabelResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.DELETE.value):
            return SenderDeleteResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoSenderCommand.WRITEMANUAL.value):
            return SenderWriteManualResponse(methodName, flat_params_list)

        ##Group
        if methodName == "selve.GW." + str(CommeoGroupCommand.READ.value):
            return GroupReadResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoGroupCommand.WRITE.value):
            return GroupWriteResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoGroupCommand.GETIDS.value):
            return GroupGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoGroupCommand.DELETE.value):
            return GroupDeleteResponse(methodName, flat_params_list)

        ##Command
        if methodName == "selve.GW." + str(CommeoCommandCommand.DEVICE.value):
            return CommandDeviceResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoCommandCommand.GROUP.value):
            return CommandGroupResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoCommandCommand.GROUPMAN.value):
            return CommandGroupManResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoCommandCommand.RESULT.value):
            return CommandResultResponse(methodName, flat_params_list)

        ##Iveo
        if methodName == "selve.GW." + str(IveoCommand.FACTORY.value):
            return IveoFactoryResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.SETCONFIG.value):
            return IveoSetConfigResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.GETCONFIG.value):
            return IveoGetConfigResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.GETIDS.value):
            return IveoGetIdsResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.SETREPEATER.value):
            return IveoSetRepeaterResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.GETREPEATER.value):
            return IveoGetRepeaterResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.SETLABEL.value):
            return IveoSetLabelResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.TEACH.value):
            return IveoTeachResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.LEARN.value):
            return IveoLearnResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.MANUAL.value):
            return IveoManualResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.AUTOMATIC.value):
            return IveoAutomaticResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(IveoCommand.RESULT.value):
            return IveoResultResponse(methodName, flat_params_list)

        ##Firmware
        if methodName == "selve.GW." + str(CommeoFirmwareCommand.GETVERSION.value):
            return FirmwareGetVersionResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoFirmwareCommand.UPDATE.value):
            return FirmwareUpdateResponse(methodName, flat_params_list)

        ##Events
        if methodName == "selve.GW." + str(CommeoEventCommand.DEVICE.value):
            return CommeoDeviceEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoEventCommand.SENSOR.value):
            return SensorEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoEventCommand.SENDER.value):
            return SenderEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoEventCommand.LOG.value):
            return LogEventResponse(methodName, flat_params_list)
        if methodName == "selve.GW." + str(CommeoEventCommand.DUTYCYCLE.value):
            return DutyCycleResponse(methodName, flat_params_list)

        # Any other response (unknown)
        return MethodResponse(methodName, flat_params_list)

    def _register_drive(self, command) -> None:
        """Number an RF drive and note it as the latest one of its actors."""
        if not _is_rf_drive(command):
            return
        self._drive_no += 1
        command.drive_no = self._drive_no
        command.requested = time.monotonic()
        if _moves_cover(command):
            for target in self._drive_targets(command):
                self._latest_drive[target] = command

    def _replaced_targets(self, command) -> set:
        """The actors of an RF drive that have been given a newer one."""
        number = getattr(command, "drive_no", None)
        if number is None:
            return set()
        return {t for t in self._drive_targets(command)
                if getattr(self._latest_drive.get(t), "drive_no", 0) > number}

    def _still_wanted(self, command):
        """What is left to be sent of a waiting RF drive.

        The command itself, or None if newer commands replaced it for all its
        covers. If they did for some members of a group, the others get it via
        groupMan: the group command would start a cover that was just stopped.
        A STOP is always sent.
        """
        if _is_stop(command) or not (replaced := self._replaced_targets(command)):
            return command
        left = [i for kind, i in self._drive_targets(command) - replaced if kind == "commeo"]
        if not left or any(kind == "group" for kind, _ in replaced):
            return None
        values = [value for _, value in command.parameters]
        if command.method_name == "selve.GW.command.group":
            _, drive, type, param = values
        else:
            drive, type, _, param = values
        rest = CommandGroupMan(DriveCommandCommeo(drive), DeviceCommandType(type), left, param)
        rest.drive_no = command.drive_no
        return rest

    async def _await_rf_slot(self, command) -> bool:
        """Hold an RF drive command back until RF_SEND_SPACING after the
        previous one, first come, first served; non-RF commands pass straight
        through. False if a newer command replaced it while it was waiting. A
        STOP does not wait here, it takes the next slot (see _exchange)."""
        if not _is_rf_drive(command):
            return True
        session = self._session
        async with self._rf_turn:
            while not self._closed_since(session):
                if self._still_wanted(command) is None:
                    self._LOGGER.debug("RF spacing: %s replaced by a newer drive, not sent",
                                       command.method_name)
                    return False
                wait = self._rf_slot + RF_SEND_SPACING - time.monotonic()
                if wait <= 0:
                    self._rf_slot = time.monotonic()
                    break
                self._LOGGER.debug("RF spacing: holding %s for %.2fs",
                                   command.method_name, wait)
                # Waiting STOPs may have moved the slot far back: look again
                # now and then whether the drive is still wanted.
                await asyncio.sleep(min(wait, RF_SEND_SPACING))
        return True

    async def _enqueue(self, command, future) -> None:
        if _is_stop(command):
            self._stops.append((command, future))
            self._stop_queued.set()
            if self.txQ is not None:
                await self.txQ.put(None)  # wake the TX loop up
        else:
            await self.txQ.put((command, future))

    def _may_resend(self, command) -> bool:
        """Whether a command without a (positive) reply may be sent again."""
        if getattr(command, "method_name", None) in _NO_RESEND_METHODS:
            return False
        # A drive must not be repeated after a newer one, above all not after
        # a STOP: the cover would start moving again.
        return not _is_rf_drive(command) or all(
            self._latest_drive.get(target) is command
            for target in self._drive_targets(command)
        )

    def _drive_targets(self, command) -> set:
        """Every actor an RF drive command addresses, plus the group itself."""
        method = command.method_name
        values = [value for _, value in command.parameters]
        if method == "selve.GW.command.device":
            return {("commeo", int(values[0]))}
        if method == "selve.GW.command.group":
            targets = {("group", int(values[0]))}
            group = self.getDevice(int(values[0]), SelveTypes.GROUP)
            try:
                members = Util.b64_mask_to_list(group.mask)
            except Exception:
                members = []  # unknown group or unreadable mask: still send
            return targets | {("commeo", i) for i in members}
        if method == "selve.GW.command.groupMan":
            return {("commeo", i) for i in Util.b64_mask_to_list(values[2])}
        return {("iveo", i) for i in Util.b64_mask_to_list(values[0])}

    async def executeCommand(self, command: Command):
        """Send a command once.

        RF drives wait for the gateway's answer: True = accepted, False =
        refused, fault or no answer, None = not sent because a newer command
        for the same cover replaced it. Everything else is fire-and-forget.
        """
        if _is_rf_drive(command):
            self._register_drive(command)
            return self._drive_result((await self._exchange(command))[1])
        await self.startWorker()
        if self._closing:
            return
        await self._enqueue(command, None)


    async def executeCommandSyncWithResponse(self, command: Command, fromConfigFlow=False):
        self._register_drive(command)
        answered, resp = await self._exchange(command)
        # A fault is an answer: the gateway would only refuse it again.
        if not answered and self._may_resend(command):
            _, resp = await self._exchange(command)
        return resp


    async def executeCommandSyncWithResponsefromWorker(self, command: Command):
        return await self.executeCommandSyncWithResponse(command)

    async def _executeCommandSyncWithResponse(self, command: Command):
        self._register_drive(command)
        return (await self._exchange(command))[1]

    async def _exchange(self, command: Command):
        """Send a command and wait for the reply.

        Returns (answered, response). The response is False for a fault or
        without an answer and None if a newer drive replaced the command.
        A command the gateway could not read is sent again.
        """
        for _ in range(1 + _MISREAD_REPEATS):
            answered, resp = await self._exchange_once(command)
            if resp is not _MISREAD:
                return answered, resp
        self._LOGGER.warning("Gateway could not read %s", command.method_name)
        return True, False

    async def _exchange_once(self, command: Command):
        if self._closing:
            return True, False
        session = self._session
        loop = self.loop or asyncio.get_running_loop()
        future = loop.create_future()
        if _is_stop(command):
            # Goes out as soon as the RF gap allows; the drives waiting for
            # their slot move back by one.
            self._rf_slot = max(time.monotonic(), self._rf_slot + RF_SEND_SPACING)
            # Queued first: it is kept even if the port cannot be opened now.
            await self._enqueue(command, future)
            try:
                await self.startWorker()
            except BaseException:
                future.cancel()
                raise
        else:
            await self.startWorker()
            if not await self._await_rf_slot(command):
                return True, None
            if self._closed_since(session):
                return True, False
            await self._enqueue(command, future)

        try:
            resp = await asyncio.wait_for(future, timeout=_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            if not future.done():
                future.cancel()
            # Leaving it queued would let a late response be handed to an
            # unrelated caller further down the line.
            self._discard_pending_future(future)
            return False, False
        return (False, False) if resp is _NOT_SENT else (True, resp)

    def _closed_since(self, session: int) -> bool:
        return self._closing or session != self._session

    def _drive_result(self, response) -> bool | None:
        """True = accepted, False = refused or no answer, None = replaced."""
        return None if response is None else self._executed(response)



    async def discover(self):
        async with self._connLock:
            self._closing = False
            return await self._discover_unlocked()

    async def _query(self, command: Command):
        """Send a query whose answer is indispensable."""
        response = await self.executeCommandSyncWithResponse(command)
        if response is False or response is None:
            raise CommunicationError(f"No answer to {command.method_name}")
        return response

    async def _discover_unlocked(self):

        async with self._startLock:
            await self.stopWorker()
            # Rebuild transport for a clean connection (avoids stale StreamReader state
            # left over from _probe_port, which explains why USB-replug was needed).
            await self._teardown_transport()
            # Flush any stale messages left in the receive queue from the probe phase
            # (unsolicited gateway events or responses the cancelled dispatch task never
            # consumed).  If we don't do this, the dispatch loop matches those old
            # messages against the new discover() command futures, resolving them with
            # the wrong response object and causing silent discover failures.
            self.rxQ = asyncio.Queue()
            # txQ too: a command queued just before discover() would otherwise be
            # injected into the middle of the discovery sequence.
            self.txQ = asyncio.Queue()
            self._pending_futures.clear()
        await self.setEvents(0,0,0,0,0)
        try:
            if not await self.gatewayReady():
                raise CommunicationError("Gateway is not ready")
            iveoIds: IveoGetIdsResponse = await self._query(IveoGetIds())
            deviceIds: DeviceGetIdsResponse = await self._query(DeviceGetIds())
            groupIds: GroupGetIdsResponse = await self._query(GroupGetIds())
            sensorIds: SensorGetIdsResponse = await self._query(SensorGetIds())
            senderIds: SenderGetIdsResponse = await self._query(SenderGetIds())
            senSimIds: SenSimGetIdsResponse = await self._query(SenSimGetIds())

            for type, response in (
                (SelveTypes.IVEO, iveoIds), (SelveTypes.DEVICE, deviceIds),
                (SelveTypes.GROUP, groupIds), (SelveTypes.SENSOR, sensorIds),
                (SelveTypes.SENDER, senderIds), (SelveTypes.SENSIM, senSimIds),
            ):
                for i in response.ids:
                    self.addOrUpdateDevice(await self._read_entry(i, type), type)
        except BaseException:
            # Events were switched off above. Switch them back on even if we
            # give up, otherwise the gateway stays silent.
            await self._executeCommandSyncWithResponse(ParamSetEvent(1, 1, 1, 1, 1))
            raise

        await self._enable_events()
        await self.startWorker()
        self.list_devices()

    async def _read_entry(self, id: int, type: SelveTypes):
        """Read one entry from the gateway; CommunicationError without an answer."""
        if type is SelveTypes.IVEO:
            config: IveoGetConfigResponse = await self._query(IveoGetConfig(id))
            device = IveoDevice(id, device_sub_type=config.deviceType)
            device.name = config.name
            device.activity = config.activity
            known = self.getDevice(id, type)
            if known is not None:
                # One-way protocol: only this library knows the position.
                device.state, device.value = known.state, known.value
                device.targetValue = known.targetValue

        elif type is SelveTypes.DEVICE:
            config: DeviceGetInfoResponse = await self._query(DeviceGetInfo(id))
            device = SelveDevice(id, device_type=SelveTypes.DEVICE, device_sub_type=config.deviceType)
            device.name = config.name
            device.rfAdress = config.rfAddress
            device.infoState = config.state
            config: DeviceGetValuesResponse = await self._query(DeviceGetValues(id))
            device.state = config.movementState

            # None = gateway reported "position unknown" (0x8000): leave it
            # unknown instead of inventing a definite position at startup.
            if config.value is None:
                device.value = None
            elif self.reversedStopPosition == 0:
                device.value = config.value
            else:
                device.value = 100 - config.value

            if config.targetValue is None:
                device.targetValue = None
            elif self.reversedStopPosition == 0:
                device.targetValue = config.targetValue
            else:
                device.targetValue = 100 - config.targetValue

            device.unreachable = config.unreachable
            device.overload = config.overload
            device.obstructed = config.obstructed
            device.alarm = config.alarm
            device.lostSensor = config.lostSensor
            device.automaticMode = config.automaticMode
            device.gatewayNotLearned = config.gatewayNotLearned
            device.windAlarm = config.windAlarm
            device.rainAlarm = config.rainAlarm
            device.freezingAlarm = config.freezingAlarm
            device.dayMode = config.dayMode

        elif type is SelveTypes.GROUP:
            config: GroupReadResponse = await self._query(GroupRead(id))
            device = SelveGroup(id)
            device.name = config.groupName
            device.mask = config.mask

        elif type is SelveTypes.SENSOR:
            config: SensorGetInfoResponse = await self._query(SensorGetInfo(id))
            device = SelveSensor(id)
            device.name = config.name
            device.rfAdress = config.rfAddress
            self._apply_sensor_values(device, await self._query(SensorGetValues(id)))

        elif type is SelveTypes.SENDER:
            config: SenderGetInfoResponse = await self._query(SenderGetInfo(id))
            device = SelveSender(id)
            device.name = config.name
            device.rfAdress = config.rfAddress
            device.channel = config.rfChannel
            device.resetCount = config.rfResetCount

        else:  # SENSIM
            config: SenSimGetConfigResponse = await self._query(SenSimGetConfig(id))
            device = SelveSenSim(id)
            device.name = config.name
            device.activity = config.activity
            self._apply_sensor_values(device, await self._query(SenSimGetValues(id)))

        return device

    async def loadDevice(self, id: int, type: SelveTypes):
        """Read one entry from the gateway and store it like discovery does.

        For entries that were added or changed after discover(). Returns the
        entry, or None if the gateway does not know it or does not answer.
        """
        try:
            ids = await self._query({
                SelveTypes.DEVICE: DeviceGetIds, SelveTypes.IVEO: IveoGetIds,
                SelveTypes.GROUP: GroupGetIds, SelveTypes.SENSOR: SensorGetIds,
                SelveTypes.SENDER: SenderGetIds, SelveTypes.SENSIM: SenSimGetIds,
            }[type]())
            if id not in ids.ids:
                return None
            device = await self._read_entry(id, type)
        except (CommunicationError, PortError, OSError) as e:
            self._LOGGER.warning("Could not read %s %s: %s", type.value, id, e)
            return None
        self.addOrUpdateDevice(device, type)
        return device

    def _forget_entry(self, id: int, type: SelveTypes) -> None:
        """Drop an entry the gateway has deleted, and everything still planned
        for it: the id may be given to another actor."""
        if type is SelveTypes.DEVICE:
            self._stop_movement_polling(id)
            self._cancel_commeo_pending(id)
        elif type is SelveTypes.IVEO:
            self._next_iveo_seq(id)
            self._stop_iveo_travel_timer(id)
        self.devices[type.value].pop(id, None)
        self._fire_callbacks(None)

    @staticmethod
    def _apply_sensor_values(device, response) -> None:
        """Copy the values of a sensor event or getValues reply."""
        for name in ("windDigital", "rainDigital", "tempDigital", "lightDigital",
                     "sensorState", "tempAnalog", "windAnalog", "sun1Analog",
                     "dayLightAnalog", "sun2Analog", "sun3Analog"):
            setattr(device, name, getattr(response, name))


    async def updateAllDevices(self):
        for device in list(self.devices[SelveTypes.DEVICE.value].values()):
            await self.updateCommeoDeviceValues(device.id)
        for sensor in list(self.devices[SelveTypes.SENSOR.value].values()):
            await self.updateSensorValuesAsync(sensor.id)
        for senSim in list(self.devices[SelveTypes.SENSIM.value].values()):
            await self.updateSenSimValuesAsync(senSim.id)
        for sender in list(self.devices[SelveTypes.SENDER.value].values()):
            await self.updateSenderValuesAsync(sender.id)



    def addOrUpdateDevice(self, device, type: SelveTypes):
        self.devices[type.value][device.id] = device
        # add in gateway

        # if there is a callback for updates, call it
        self._fire_callbacks(device)

    def getDevice(self, id: int, type: SelveTypes) -> SelveDevice | SelveSensor | SelveSender | SelveGroup | SelveSenSim | None:
        if id in self.devices[type.value]:
            return self.devices[type.value][id]
        return None


    def deleteDevice(self, id, type: SelveTypes):
        # delete in GW
        self.devices[type.value].pop(id)

    def is_id_registered(self, id, type: SelveTypes):
        return id in self.devices[type.value]

    def findFreeId(self, type: SelveTypes):
        i = 0
        boundary = 1
        if type is SelveTypes.SENDER:
            boundary = 62
        if type is SelveTypes.SENSOR:
            boundary = 7
        if type is SelveTypes.DEVICE:
            boundary = 63
        if type is SelveTypes.GROUP:
            boundary = 31
        if type is SelveTypes.IVEO:
            boundary = 63
        if type is SelveTypes.SENSIM:
            boundary = 7

        while i <= boundary:  # the boundary is the highest valid id
            if not self.is_id_registered(i, type):
                return i
            i = i + 1

    async def processTeachResponse(self, response):
        if isinstance(response, SenderTeachResultResponse):
            if response.senderId == -1:
                self._LOGGER.info("No Senders found yet...")
            else:
                self._LOGGER.info("Sender found: " + str(response.name) + " - " + str(response.senderId))
            self._LOGGER.info("Time left for teaching: " + str(response.timeLeft) + "s")
            self._LOGGER.debug("Current teaching state: " + str(getattr(response.teachState, 'name', None)))
            self._LOGGER.info("Last event: " + str(response.senderEvent.name))

        if isinstance(response, SensorTeachResultResponse):
            if response.foundId == -1:
                self._LOGGER.info("No Senders found yet...")
            else:
                self._LOGGER.info("Sensor found: " + str(response.foundId))
            self._LOGGER.info("Time left for teaching: " + str(response.timeLeft) + "s")
            self._LOGGER.debug("Current teaching state: " + str(getattr(response.teachState, 'name', None)))

        if isinstance(response, DeviceScanResultResponse):
            if response.noNewDevices <= 0:
                self._LOGGER.info("No Senders found yet...")
            else:
                self._LOGGER.info("Devices found: " + str(response.foundIds))
            self._LOGGER.debug("Current teaching state: " + str(getattr(response.scanState, 'name', None)))


        self._fire_event_callbacks(response)

        if self._event_queue is not None:
            await self._event_queue.put(response)


    async def processEventResponse(self, response):
        if isinstance(response, CommeoDeviceEventResponse):
            # This is a commeo device response, Iveo does not generate events because it is a one way communication protocol
            if self.is_id_registered(response.id, SelveTypes.DEVICE):
                device: SelveDevice = self.devices[SelveTypes.DEVICE.value][response.id]
            else:
                device = SelveDevice(response.id, SelveTypes.DEVICE, response.deviceType)
                device.name = response.name
                device.communicationType = CommunicationType.COMMEO
                self._LOGGER.error("Id not found, creating")

            device.state = response.actorState

            # None = gateway reported "position unknown" (0x8000): keep the
            # last known value instead of overwriting it with a phantom.
            if response.value is not None:
                if self.reversedStopPosition == 0:
                    device.value = response.value
                else:
                    device.value = 100 - response.value

            if response.targetValue is not None:
                if self.reversedStopPosition == 0:
                    device.targetValue = response.targetValue
                else:
                    device.targetValue = 100 - response.targetValue

            device.unreachable = response.unreachable
            device.overload = response.overload
            device.obstructed = response.obstructed
            device.alarm = response.alarm
            device.lostSensor = response.lostSensor
            device.automaticMode = response.automaticMode
            device.gatewayNotLearned = response.gatewayNotLearned
            device.windAlarm = response.windAlarm
            device.rainAlarm = response.rainAlarm
            device.freezingAlarm = response.freezingAlarm
            device.dayMode = response.dayMode
            device.device_sub_type = response.deviceType

            self.addOrUpdateDevice(device, SelveTypes.DEVICE)
            self._note_commeo_feedback(device.id, device)
            if device.state == MovementState.STOPPED_OFF:
                self._stop_movement_polling(device.id)

        if isinstance(response, SensorEventResponse):
            if self.is_id_registered(response.id, SelveTypes.SENSOR):
                sensor: SelveSensor = self.devices[SelveTypes.SENSOR.value][response.id]
            else:
                sensor = SelveSensor(response.id)
                self._LOGGER.error("Id not found, creating")

            self._apply_sensor_values(sensor, response)
            self.addOrUpdateDevice(sensor, SelveTypes.SENSOR)

        if isinstance(response, SenderEventResponse) and response.event is senderEvents.DELETE:
            # Unpaired at the sender itself (spec 7.1.2): the gateway has
            # already dropped it.
            self._forget_entry(response.id, SelveTypes.SENDER)
        elif isinstance(response, SenderEventResponse):
            if self.is_id_registered(response.id, SelveTypes.SENDER):
                sender: SelveSender = self.getDevice(response.id, SelveTypes.SENDER)
            else:
                sender = SelveSender(response.id)
                self._LOGGER.info("Id not found, creating")

            sender.lastEvent = response.event
            sender.name = response.senderName
            self.addOrUpdateDevice(sender, SelveTypes.SENDER)

        if isinstance(response, LogEventResponse):
            self.lastLogEvent = response
            # The gateway's own diagnostics, not faults of this library —
            # logged one level lower than the gateway rates them. "Command
            # overwritten" only means a newer command replaced a pending one
            # (normal operation); at any level it flooded the HA log (#48).
            level, label = {
                LogType.INFO: (logging.DEBUG, "Info"),
                LogType.WARNING: (logging.INFO, "Warning"),
                LogType.ERROR: (logging.WARNING, "Error"),
            }.get(response.logType, (logging.INFO, "Info"))
            if "overwritten" in response.logDescription.lower():
                level = logging.DEBUG
            self._LOGGER.log(
                level, "Gateway Log %s: %s - %s - %s - %s", label,
                response.logCode, response.logStamp, response.logValue,
                response.logDescription,
            )
            if "radio line is busy" in str(response.logDescription).lower():
                self._on_commeo_radio_busy()

        if isinstance(response, DutyCycleResponse):
            self.sendingBlocked = response.mode
            self.utilization = response.traffic
            

        self._fire_event_callbacks(response)


    def _handleCommandResult(self, response):
        if isinstance(response, IveoResultResponse):
            for id in response.executedIds:
                dev = self.getDevice(id, SelveTypes.IVEO)
                if dev is None:
                    continue
                if response.command is DriveCommandIveo.DOWN:
                    dev.state = MovementState.DOWN_ON
                    self._start_iveo_travel_timer(id)
                elif response.command is DriveCommandIveo.UP:
                    dev.state = MovementState.UP_ON
                    self._start_iveo_travel_timer(id)
                elif response.command is DriveCommandIveo.STOP:
                    dev.state = MovementState.STOPPED_OFF
                    self._stop_iveo_travel_timer(id)
                self.addOrUpdateDevice(dev, SelveTypes.IVEO)

        elif isinstance(response, CommandResultResponse):
            for position, id in enumerate(response.successIds):
                self._on_commeo_success(id, response.command, position)
                dev = self.getDevice(id, SelveTypes.DEVICE)
                if dev is None:
                    continue
                dev.unreachable = False
                if response.command is DriveCommandCommeo.DRIVEDOWN:
                    dev.state = MovementState.DOWN_ON
                elif response.command is DriveCommandCommeo.DRIVEUP:
                    dev.state = MovementState.UP_ON
                elif response.command is DriveCommandCommeo.STOP:
                    dev.state = MovementState.STOPPED_OFF
                elif response.command is DriveCommandCommeo.STEPDOWN:
                    dev.state = MovementState.DOWN_ON
                elif response.command is DriveCommandCommeo.STEPUP:
                    dev.state = MovementState.UP_ON
                self.addOrUpdateDevice(dev, SelveTypes.DEVICE)
                if (dev.state in (MovementState.UP_ON, MovementState.DOWN_ON)
                        and id not in self._movement_tasks):
                    # Members of a group are not polled, and a cover that does
                    # not move reports no change: the state would stay.
                    self._start_movement_polling(id)
            for position, id in enumerate(response.failedIds):
                self._cancel_commeo_verify(id)
                self._schedule_commeo_retry(id, position)
                dev = self.getDevice(id, SelveTypes.DEVICE)
                if dev is None:
                    continue
                dev.unreachable = True
                self.addOrUpdateDevice(dev, SelveTypes.DEVICE)


    ### Service

    async def pingGateway(self, fromConfigFlow=False):
        cmd = ServicePing()
        methodResponse = await self.executeCommandSyncWithResponse(cmd, fromConfigFlow=fromConfigFlow)
        try:
            if hasattr(methodResponse, "name"):
                if methodResponse.name == "selve.GW.service.ping":
                    self._LOGGER.debug("Ping back")
                    return True
        except:
            self._LOGGER.debug("Error in ping")
        self._LOGGER.debug("No ping")
        return False

    async def pingGatewayFromWorker(self, fromConfigFlow=False):
        cmd = ServicePing()
        methodResponse = await self.executeCommandSyncWithResponsefromWorker(cmd)
        try:
            if hasattr(methodResponse, "name"):
                if methodResponse.name == "selve.GW.service.ping":
                    self._LOGGER.debug("Ping back")
                    return True
        except:
            self._LOGGER.debug("Error in ping")
        self._LOGGER.debug("No ping")
        return False


    async def gatewayState(self):
        cmd = ServiceGetState()
        try:
            methodResponse = await self.executeCommandSyncWithResponse(cmd)
        except GatewayError:
            self._LOGGER.error(str(GatewayError))
            methodResponse = None

        if hasattr(methodResponse, "name"):
            if methodResponse.name == "selve.GW." + str(CommeoServiceCommand.GETSTATE.value):
                if hasattr(methodResponse, "parameters"):
                    status = Util.toEnum(ServiceState, methodResponse.parameters[0][1], None)
                    self._LOGGER.debug(f'Gateway state: {status}')
                    self.state = status
                    return status
        return None

    async def gatewayReady(self):
        state = await self.gatewayState()
        return state is ServiceState.READY

    async def getVersionG(self):
        cmd = ServiceGetVersion()
        methodResponse = await self.executeCommandSyncWithResponse(cmd)
        return methodResponse

    async def getGatewayFirmwareVersion(self):
        command = await self.getVersionG()
        if hasattr(command, "version"):
            return command.version
        else:
            return False

    async def getGatewaySerial(self):
        command = await self.getVersionG()
        if hasattr(command, "serial"):
            return command.serial
        else:
            return False

    async def getGatewaySpec(self):
        command = await self.getVersionG()
        if hasattr(command, "spec"):
            return command.spec
        else:
            return False

    def list_devices(self):
        """[summary]
        Log the list of registered devices
        """
        for id, val in self.devices.items():
            for ida, device in val.items():
                self._LOGGER.info(str(device))

    async def resetGateway(self):
        command = ServiceReset()
        response: ServiceResetResponse = await self.executeCommandSyncWithResponse(command)
        executed = self._executed(response)
        if not executed:
            self._LOGGER.warning("Gateway did not accept the reset")

        # time.sleep(2)

        start_time = time.time()
        while await self.gatewayState() != ServiceState.READY:
            if time.time() - start_time >= 30:
                self._LOGGER.warning("Gateway is not ready 30s after the reset")
                return executed
            await asyncio.sleep(0.1)
        if executed:
            self._LOGGER.info("Gateway reset")
        return executed

    async def factoryResetGateway(self):
        command = ServiceFactoryReset()
        response: ServiceFactoryResetResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response) is not True:
            self._LOGGER.info("Error: Gateway could not be reset or loads too long")

        start_time = time.time()
        while await self.gatewayState() != ServiceState.READY:
            if time.time() - start_time >= 60:
                self._LOGGER.info("Error: Gateway could not be reset or loads too long")
                break
            await asyncio.sleep(0.1)
        self._LOGGER.info("Gateway factory reset")
        return self._executed(response)

    async def setLED(self, state: bool):
        command = ServiceSetLed(state)
        response: ServiceSetLedResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def getLED(self):
        command = ServiceGetLed()
        response: ServiceGetLedResponse = await self.executeCommandSyncWithResponse(command)
        return response

    ### Param
    async def setForward(self, state: bool):
        command = ParamSetForward(state)
        response: ParamSetForwardResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def getForward(self):
        command = ParamGetForward()
        response: ParamGetForwardResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def setEvents(self, eventDevice = False, eventSensor = False, eventSender = False, eventLogging = False, eventDuty = False):
        command = ParamSetEvent(eventDevice, eventSensor, eventSender, eventLogging, eventDuty)
        response: ParamSetEventResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)


    async def getEvents(self):
        command = ParamGetEvent()
        response: ParamGetEventResponse = await self.executeCommandSyncWithResponse(command)
        return response


    async def getDuty(self):
        command = ParamGetDuty()
        response: ParamGetDutyResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def getRF(self):
        command = ParamGetRf()
        response: ParamGetRfResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def setDuty(self, mode: int):
        command = ParamSetDuty(mode)
        response: ParamSetDutyResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def setRF(self, netAddress: int, resetCount: int):
        command = ParamSetRf(netAddress, resetCount)
        response: ParamSetRfResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def getTemperature(self):
        command = ParamGetTemperature()
        response: ParamGetTemperatureResponse = await self.executeCommandSyncWithResponse(command)
        return response



    ##Device functions
    async def scanStart(self):
        command = DeviceScanStart()
        response: DeviceScanStartResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def scanStop(self):
        command = DeviceScanStop()
        response: DeviceScanStopResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def scanResult(self):
        """ manually polls the scan state, but the states are being reported automatically by the gateway itself"""
        command = DeviceScanResult()
        response: DeviceScanResultResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def deviceSave(self, id: int):
        command = DeviceSave(id)
        response: DeviceSaveResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def deviceGetIds(self):
        command = DeviceGetIds()
        response: DeviceGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def deviceGetInfo(self, id: int):
        command = DeviceGetInfo(id)
        response: DeviceGetInfoResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def deviceGetValues(self, id: int):
        command = DeviceGetValues(id)
        response: DeviceGetValuesResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def deviceSetFunction(self, id: int, function: DeviceFunctions):
        command = DeviceSetFunction(id, function)
        response: DeviceSetFunctionResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def deviceSetLabel(self, id: int, label: str):
        command = DeviceSetLabel(id, label)
        response: DeviceSetLabelResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def deviceSetType(self, id: int, type: DeviceType):
        command = DeviceSetType(id, type)
        response: DeviceSetTypeResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def deviceDelete(self, id: int):
        command = DeviceDelete(id)
        response: DeviceDeleteResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.DEVICE)
        return self._executed(response)

    async def deviceWriteManual(self, id: int, address: int, name: str, config: DeviceType):
        command = DeviceWriteManual(id, address, name, config)
        response: DeviceWriteManualResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def deviceSavePos1(self, device: SelveDevice, type=DeviceCommandType.MANUAL):
        """Save current position as Position 1 for the device."""
        self._require_commeo(device)
        result = await self.executeCommand(CommandSavePos1(device.id, type))
        await self.updateCommeoDeviceValuesAsync(device.id)
        return result

    async def deviceSavePos2(self, device: SelveDevice, type=DeviceCommandType.MANUAL):
        """Save current position as Position 2 for the device."""
        self._require_commeo(device)
        result = await self.executeCommand(CommandSavePos2(device.id, type))
        await self.updateCommeoDeviceValuesAsync(device.id)
        return result

    async def commandResult(self):
        """Query the result of the last command execution."""
        command = CommandResult()
        response: CommandResultResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def updateCommeoDeviceValues(self, id: int):
        # The dispatcher applies the values, to the id the reply carries.
        await self.executeCommandSyncWithResponse(DeviceGetValues(id))

    async def updateCommeoDeviceValuesAsync(self, id: int):
        await self.executeCommand(DeviceGetValues(id))

    def updateCommeoDeviceValuesFromResponse(self, id: int, response: DeviceGetValuesResponse):
        dev = self.getDevice(id, SelveTypes.DEVICE)
        if dev is None:
            # Values for a device we don't know (yet). Raising here would
            # abort response processing and strand the waiting future.
            self._LOGGER.debug("Values for unknown device id %s — ignored", id)
            return
        dev.name = response.name if response.name else ""
        dev.state = response.movementState if response.movementState else MovementState.UNKOWN.value
        # None = "position unknown" sentinel (0x8000): keep last known value.
        if response.value is not None:
            if self.reversedStopPosition == 0:
                dev.value = response.value
            else:
                dev.value = 100 - response.value

        if response.targetValue is not None:
            if self.reversedStopPosition == 0:
                dev.targetValue = response.targetValue
            else:
                dev.targetValue = 100 - response.targetValue

        dev.unreachable = response.unreachable
        dev.overload = response.overload if response.overload else False
        dev.obstructed = response.obstructed if response.obstructed else False
        dev.alarm = response.alarm if response.alarm else False
        dev.lostSensor = response.lostSensor if response.lostSensor else False
        dev.automaticMode = response.automaticMode if response.automaticMode else False
        dev.gatewayNotLearned = response.gatewayNotLearned if response.gatewayNotLearned else False
        dev.windAlarm = response.windAlarm if response.windAlarm else False
        dev.rainAlarm = response.rainAlarm if response.rainAlarm else False
        dev.freezingAlarm = response.freezingAlarm if response.freezingAlarm else False
        dev.dayMode = response.dayMode if response.dayMode else False
        self.addOrUpdateDevice(dev, SelveTypes.DEVICE)
        self._note_commeo_feedback(id, dev)
        if dev is not None and dev.state == MovementState.STOPPED_OFF:
            self._stop_movement_polling(id)

    def setDeviceValue(self, id: int, value: int | None, type: SelveTypes):
        dev = self.getDevice(id, type)
        # None means "position unknown" and must not be inverted.
        if value is None or self.reversedStopPosition == 0:
            dev.value = value
        else:
            dev.value = 100 - value

        self.addOrUpdateDevice(dev, type)

    def setDeviceTargetValue(self, id: int, value: int | None, type: SelveTypes):
        dev = self.getDevice(id, type)
        if value is None or self.reversedStopPosition == 0:
            dev.targetValue = value
        else:
            dev.targetValue = 100 - value
        self.addOrUpdateDevice(dev, type)

    def setDeviceState(self, id: int, state: MovementState, type: SelveTypes):
        dev = self.getDevice(id, type)
        dev.state = state
        self.addOrUpdateDevice(dev, type)

    # --- Commeo command tracking: retry on failure, verify movement on success

    def _commeo_raw_position(self, dev) -> int | None:
        """Position in gateway terms (0 = fully open/up, 100 = fully closed/down).

        ``dev.value`` is stored inverted when ``reversedStopPosition`` is set;
        commands (DRIVEUP/DRIVEDOWN/DRIVEPOS) always use the gateway's scale.
        """
        value = getattr(dev, "value", None) if dev is not None else None
        if value is None:
            return None
        return value if self.reversedStopPosition == 0 else 100 - value

    @staticmethod
    def _commeo_drive_and_target(command):
        """(DriveCommandCommeo, target in gateway percent or None) of a command."""
        try:
            drive = DriveCommandCommeo(int(command.parameters[1][1]))
        except Exception:
            return None, None
        if drive in (DriveCommandCommeo.DRIVEUP, DriveCommandCommeo.STEPUP):
            return drive, 0
        if drive in (DriveCommandCommeo.DRIVEDOWN, DriveCommandCommeo.STEPDOWN):
            return drive, 100
        if drive is DriveCommandCommeo.DRIVEPOS:
            try:
                return drive, Util.valueToPercentage(int(command.parameters[3][1]))
            except Exception:
                return drive, None
        return drive, None  # STOP, DRIVEPOS1/2 (saved positions are unknown)

    def _track_commeo_command(self, device_id: int, command) -> None:
        """Remember the last Commeo command so it can be re-sent if the gateway
        reports it failed, or if the cover did not move after a reported success."""
        self._cancel_commeo_verify(device_id)
        drive, target = self._commeo_drive_and_target(command)
        now = time.monotonic()
        self._commeo_pending[device_id] = {
            "command": command,
            "drive": drive,
            "target": target,
            "start": self._commeo_raw_position(self.getDevice(device_id, SelveTypes.DEVICE)),
            "attempts": 0,
            "sent_at": now,
            "last_sent": now,
            "moved": False,       # gateway reported movement toward the target
            "retry_pending": False,
        }

    def _cancel_commeo_pending(self, device_id: int) -> None:
        """Forget a device's pending command (superseded, e.g. by a group command)."""
        self._cancel_commeo_verify(device_id)
        self._commeo_pending.pop(device_id, None)

    def _cancel_commeo_pending_for_group(self, group) -> None:
        """A group command supersedes pending single-device commands of its
        members; a later re-send of those would undo it."""
        try:
            ids = Util.b64bytes_to_bitobject(group.mask)
        except Exception:
            return  # unreadable mask: the group command itself reports it
        for key, value in ids.items():
            if value:
                self._cancel_commeo_pending(key)

    def _cancel_commeo_verify(self, device_id: int) -> None:
        item = self._commeo_verify_tasks.pop(device_id, None)
        if item is not None and not item[0].done():
            item[0].cancel()

    def _note_commeo_feedback(self, device_id: int, dev) -> None:
        """Record gateway-sourced values (device event / DeviceGetValues) for a
        pending verification. Only these count as evidence of movement — the
        optimistic UP_ON/DOWN_ON set by the library itself must not."""
        entry = self._commeo_pending.get(device_id)
        if entry is None or entry["drive"] not in _COMMEO_VERIFIED_DRIVES:
            return
        # Sticky: a cover that started and was then stopped (obstacle, wall
        # switch) has received the command and must not be driven again.
        if (self._commeo_expected_state(entry) is getattr(dev, "state", None)
                or self._commeo_progress(entry, self._commeo_raw_position(dev))
                >= COMMEO_VERIFY_TOLERANCE):
            entry["moved"] = True

    @staticmethod
    def _commeo_direction(entry) -> int:
        """+1 if the target is further closed (raw value grows, DOWN_ON),
        -1 if it is further open (UP_ON), 0 if unknown/already there."""
        start, target = entry["start"], entry["target"]
        if start is None or target is None or target == start:
            return 0
        return 1 if target > start else -1

    def _commeo_expected_state(self, entry):
        """Movement state the gateway reports while the command is executed.
        False (matches no state) if the direction is unknown."""
        return {1: MovementState.DOWN_ON, -1: MovementState.UP_ON}.get(
            self._commeo_direction(entry), False)

    def _commeo_blocked(self, device_id: int) -> bool:
        """The motor itself refuses or aborted the drive: never push again."""
        dev = self.getDevice(device_id, SelveTypes.DEVICE)
        return any(
            getattr(dev, flag, False) is True
            for flag in ("obstructed", "overload", "alarm",
                         "windAlarm", "rainAlarm", "freezingAlarm")
        )

    def _commeo_progress(self, entry, current) -> int:
        """Percent travelled from the start position toward the target
        (negative = away from it). Gateway jitter of 1 % does not count."""
        direction = self._commeo_direction(entry)
        if direction == 0 or current is None:
            return 0
        return (current - entry["start"]) * direction

    def _on_commeo_success(self, device_id: int, result_command, position: int) -> None:
        entry = self._commeo_pending.get(device_id)
        if entry is None:
            return
        if result_command is not entry["drive"]:
            return  # late result of an earlier command — not ours
        if entry["drive"] not in _COMMEO_VERIFIED_DRIVES:
            self._commeo_pending.pop(device_id, None)  # STOP etc.: done
            return
        self._schedule_commeo_verify(
            device_id, COMMEO_VERIFY_DELAY + COMMEO_RETRY_STAGGER * position
        )

    def _on_commeo_radio_busy(self) -> None:
        """The gateway lost a telegram on air. It does not say for which device,
        so verify every recently sent drive command early (not a blind re-send)."""
        now = time.monotonic()
        recent = [
            id for id, entry in self._commeo_pending.items()
            if entry["drive"] in _COMMEO_VERIFIED_DRIVES
            and now - entry["last_sent"] <= COMMEO_VERIFY_BUSY_LOOKBACK
        ]
        if recent:
            self._LOGGER.debug(
                "Commeo radio line busy — verifying movement of devices %s", recent
            )
        for id in recent:
            self._schedule_commeo_verify(id, COMMEO_VERIFY_BUSY_DELAY)

    def _schedule_commeo_verify(self, device_id: int, delay: float) -> None:
        """(Re)schedule the movement check; an earlier pending check wins."""
        entry = self._commeo_pending.get(device_id)
        if entry is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running event loop (unit tests, etc.)
        due = time.monotonic() + delay
        item = self._commeo_verify_tasks.get(device_id)
        if item is not None and not item[0].done():
            if item[1] <= due:
                return
            item[0].cancel()
        task = loop.create_task(self._commeo_verify(device_id, entry["command"], delay))
        self._commeo_verify_tasks[device_id] = (task, due)

        def _done(t, device_id=device_id):
            item = self._commeo_verify_tasks.get(device_id)
            if item is not None and item[0] is t:
                self._commeo_verify_tasks.pop(device_id, None)
        task.add_done_callback(_done)

    async def _commeo_verify(self, device_id: int, command, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            entry = self._commeo_pending.get(device_id)
            if entry is None or entry["command"] is not command:
                return
            if entry["retry_pending"]:
                return  # a re-send is already on its way
            answer = None
            if not entry["moved"]:
                # Fresh values from the gateway; the response is applied via
                # updateCommeoDeviceValuesFromResponse -> _note_commeo_feedback.
                try:
                    answer = await self.deviceGetValues(device_id)
                except Exception:
                    answer = False
                    self._LOGGER.debug("Values query for device %s failed", device_id, exc_info=True)
            if self._commeo_pending.get(device_id) is not entry or entry["retry_pending"]:
                return  # superseded while waiting for the values
            outcome = self._commeo_verify_outcome(device_id, entry)
            if outcome == "stuck" and answer is False:
                outcome = "unknown"  # no answer does not mean no movement
            if outcome == "stuck":
                self._schedule_commeo_retry(
                    device_id, 0, reason="did not move after a reported success"
                )
            else:
                self._LOGGER.debug("Commeo device %s verified: %s", device_id, outcome)
                self._commeo_pending.pop(device_id, None)
        except asyncio.CancelledError:
            pass
        except Exception:
            self._LOGGER.exception("Movement check for Commeo device %s failed", device_id)
            entry = self._commeo_pending.get(device_id)
            if entry is not None and entry["command"] is command:
                self._commeo_pending.pop(device_id, None)

    def _commeo_verify_outcome(self, device_id: int, entry) -> str:
        if entry["moved"]:
            return "moved"
        if self._commeo_blocked(device_id):
            return "blocked"
        current = self._commeo_raw_position(self.getDevice(device_id, SelveTypes.DEVICE))
        if current is None or entry["start"] is None:
            return "unknown"  # no reliable position: do not re-send blindly
        if entry["target"] is not None and abs(current - entry["target"]) <= COMMEO_VERIFY_TOLERANCE:
            return "target reached"
        return "stuck"

    def _schedule_commeo_retry(self, device_id: int, position: int,
                               reason: str = "failed (gateway reported)") -> None:
        """Re-send a Commeo command after a backoff, if still allowed."""
        entry = self._commeo_pending.get(device_id)
        if entry is None:
            return
        if entry.get("retry_pending"):
            return  # one re-send at a time
        if entry.get("moved") or self._commeo_blocked(device_id):
            self._commeo_pending.pop(device_id, None)
            return
        if time.monotonic() - entry["sent_at"] > COMMEO_RETRY_WINDOW:
            self._commeo_pending.pop(device_id, None)
            return
        if entry["attempts"] >= COMMEO_RETRY_MAX:
            self._LOGGER.warning(
                "Commeo command for device %s %s, giving up after %d retries",
                device_id, reason, COMMEO_RETRY_MAX,
            )
            self._commeo_pending.pop(device_id, None)
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no running event loop (unit tests, etc.)
        entry["attempts"] += 1
        entry["retry_pending"] = True
        attempt = entry["attempts"]
        self._LOGGER.info(
            "Commeo command for device %s %s, retry %d/%d",
            device_id, reason, attempt, COMMEO_RETRY_MAX,
        )
        now = time.monotonic()
        send_at = max(
            now + COMMEO_RETRY_BASE_DELAY * attempt + COMMEO_RETRY_STAGGER * position,
            self._commeo_retry_slot + COMMEO_RETRY_SPACING,
        )
        self._commeo_retry_slot = send_at
        task = loop.create_task(
            self._commeo_retry(device_id, entry["command"], send_at - now)
        )
        self._commeo_retry_tasks.add(task)
        task.add_done_callback(self._commeo_retry_tasks.discard)

    async def _commeo_retry(self, device_id: int, command, delay: float) -> None:
        await asyncio.sleep(delay)
        entry = self._commeo_pending.get(device_id)
        if entry is None or entry["command"] is not command:
            return  # superseded by a newer command or already succeeded
        if not await self._await_duty_cycle():
            self._LOGGER.warning(
                "Commeo retry for device %s dropped: duty cycle still blocked", device_id
            )
            if self._commeo_pending.get(device_id) is entry:
                self._commeo_pending.pop(device_id, None)
            return
        if self._commeo_pending.get(device_id) is not entry:
            return  # superseded while waiting for airtime
        if entry["moved"] or self._commeo_blocked(device_id):
            self._commeo_pending.pop(device_id, None)
            return  # it did start (or must not) while we were waiting
        if self._replaced_targets(command):
            self._commeo_pending.pop(device_id, None)
            return  # by a drive sent directly via executeCommand()
        entry["retry_pending"] = False
        entry["last_sent"] = time.monotonic()
        try:
            result = await self.executeCommand(command)
        except Exception:
            self._LOGGER.exception("Retry of Commeo command for device %s failed", device_id)
            self._forget_unsent(device_id, command)
            return
        if result is False:
            self._LOGGER.warning("Retry of Commeo command for device %s was not accepted", device_id)
        if not result:
            self._forget_unsent(device_id, command)
            return
        self._start_movement_polling(device_id)

    def _start_movement_polling(self, device_id: int) -> None:
        """Start a background task that polls device values every 0.5 s during movement."""
        self._stop_movement_polling(device_id)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no running event loop (unit tests, etc.)
        task = asyncio.create_task(self._movement_poll_loop(device_id))
        self._movement_tasks[device_id] = task

    def _start_iveo_travel_timer(self, device_id: int) -> None:
        """Clear an IVEO movement state once the shutter has had time to travel.

        IVEO is one-way: the gateway acknowledges that it transmitted, never
        that the motor stopped, and there is no polling for it either. Without
        this timer the movement state set from that acknowledgement stays for
        good — covers were left showing "opening" until the next command.
        """
        self._stop_iveo_travel_timer(device_id)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # no running event loop (unit tests, etc.)
        self._iveo_travel_tasks[device_id] = asyncio.create_task(
            self._iveo_travel_loop(device_id)
        )

    def _stop_iveo_travel_timer(self, device_id: int) -> None:
        task = self._iveo_travel_tasks.pop(device_id, None)
        if task and not task.done():
            task.cancel()

    async def _iveo_travel_loop(self, device_id: int) -> None:
        me = asyncio.current_task()
        try:
            await asyncio.sleep(self.iveoTravelTime)
            dev = self.getDevice(device_id, SelveTypes.IVEO)
            if dev is not None and dev.state in (MovementState.UP_ON, MovementState.DOWN_ON):
                dev.state = MovementState.STOPPED_OFF
                self.addOrUpdateDevice(dev, SelveTypes.IVEO)
        except asyncio.CancelledError:
            pass
        finally:
            # A cancelled timer must not remove its successor's entry.
            if self._iveo_travel_tasks.get(device_id) is me:
                self._iveo_travel_tasks.pop(device_id, None)

    def _stop_movement_polling(self, device_id: int) -> None:
        """Cancel movement polling task for a device if one is active."""
        task = self._movement_tasks.pop(device_id, None)
        if task and not task.done():
            task.cancel()

    async def _movement_poll_loop(self, device_id: int, interval: float = 0.5, timeout: float = 60.0) -> None:
        """Poll DeviceGetValues every *interval* seconds until movement stops or timeout."""
        me = asyncio.current_task()
        elapsed = 0.0
        try:
            while not self._closing and elapsed < timeout:
                await asyncio.sleep(interval)
                elapsed += interval
                if self.getDevice(device_id, SelveTypes.DEVICE) is None:
                    break
                # A gateway that does not answer must not pile up queries, and
                # the recovery reads all values when it is done.
                if self._recovering or (
                        self.txQ is not None and self.txQ.qsize() > len(self._movement_tasks)):
                    continue
                try:
                    await self.updateCommeoDeviceValuesAsync(device_id)
                except Exception as e:
                    # Port gone: go on, or the state would stay "opening".
                    self._LOGGER.debug("Movement poll of device %s failed: %s", device_id, e)
            if elapsed >= timeout:
                # No stop confirmation arrived: don't let the optimistic
                # UP_ON/DOWN_ON stand forever (it froze HA covers in
                # "opening" for hours) — be honest and mark it unknown.
                dev = self.getDevice(device_id, SelveTypes.DEVICE)
                if dev is not None and dev.state in (MovementState.UP_ON, MovementState.DOWN_ON):
                    self._LOGGER.warning(
                        "Device %s: no movement-stop confirmation within %.0fs — "
                        "marking movement state unknown", device_id, timeout,
                    )
                    dev.state = MovementState.UNKOWN
                    self.addOrUpdateDevice(dev, SelveTypes.DEVICE)
        except asyncio.CancelledError:
            pass
        finally:
            # A cancelled poll must not remove its successor's entry, the new
            # one could not be stopped any more.
            if self._movement_tasks.get(device_id) is me:
                self._movement_tasks.pop(device_id, None)

    async def _await_duty_cycle(self, timeout: float = _DUTY_CYCLE_WAIT) -> bool:
        """Wait until the gateway reports the RF duty cycle is no longer blocked.

        The 868 MHz band has a ~1% airtime limit; once exhausted the gateway
        silently drops further telegrams. The gateway pushes DutyCycleResponse
        events as the budget recovers, which keep ``self.sendingBlocked``
        current. Returns True if sending is allowed, False if still blocked
        after *timeout* seconds.
        """
        if self.sendingBlocked != DutyMode.BLOCKED:
            return True
        self._LOGGER.warning(
            "Duty cycle blocked (utilization %s) — waiting up to %.0fs before sending",
            self.utilization, timeout,
        )
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            await asyncio.sleep(0.25)
            if self.sendingBlocked != DutyMode.BLOCKED:
                return True
        return False

    def _next_iveo_seq(self, actor_id: int) -> int:
        self._iveo_seq[actor_id] = self._iveo_seq.get(actor_id, 0) + 1
        return self._iveo_seq[actor_id]

    async def _send_iveo_command(self, actor_id: int, command: DriveCommandIveo) -> bool | None:
        """Send an IVEO manual drive command reliably.

        IVEO is one-way — the motor never acknowledges — so a single lost
        telegram is a silent failure. We repeat the telegram like a physical
        handsender and use the gateway's ``executed`` flag (the only feedback
        available) to detect when the gateway itself could not transmit, e.g.
        because the duty cycle is exhausted. Returns True if the gateway
        confirmed at least one transmission, None if a newer command for the
        same actor took over: the remaining repeats are dropped then, because
        an "UP" repeated after a "STOP" starts the shutter again.
        """
        seq = self._next_iveo_seq(actor_id)
        session = self._session
        confirmed = False
        repeats = max(1, self.iveoRepeat)
        for attempt in range(repeats):
            # A STOP never waits: the shutter is moving, and the gateway itself
            # knows best whether it may still transmit.
            if command is not DriveCommandIveo.STOP and not await self._await_duty_cycle():
                self._LOGGER.warning(
                    "IVEO actor %s: duty cycle still blocked, skipping remaining sends",
                    actor_id,
                )
                break
            if self._closed_since(session):
                break
            if self._iveo_seq[actor_id] != seq:
                return None
            resp = await self._executeCommandSyncWithResponse(IveoManual(actor_id, command))
            if getattr(resp, "executed", False):
                confirmed = True
            if self._closed_since(session):
                break
            if attempt < repeats - 1:
                await asyncio.sleep(self.iveoRepeatDelay)
        if self._iveo_seq[actor_id] != seq:
            return None
        if not confirmed:
            self._LOGGER.warning(
                "IVEO actor %s command %s: gateway did not confirm transmission "
                "(one-way protocol — shutter may not have moved)",
                actor_id, getattr(command, "name", command),
            )
        return confirmed

    async def _drive_iveo(self, actor_id: int, command: DriveCommandIveo,
                          state: MovementState, position: int) -> bool | None:
        self.setDeviceState(actor_id, state, SelveTypes.IVEO)
        confirmed = await self._send_iveo_command(actor_id, command)
        if confirmed is None:
            return None  # superseded: the newer command owns the state now
        # Only claim the new position when the gateway confirmed at least
        # one transmission — otherwise HA shows a move that never happened.
        if confirmed:
            self.setDeviceValue(actor_id, position, SelveTypes.IVEO)
            self.setDeviceTargetValue(actor_id, position, SelveTypes.IVEO)
            # Shutter is travelling now; the timer ends the movement state
            # because IVEO never reports that it stopped.
            self._start_iveo_travel_timer(actor_id)
        else:
            # Nothing went out, so nothing is moving.
            self.setDeviceState(actor_id, MovementState.STOPPED_OFF, SelveTypes.IVEO)
        return confirmed

    async def _drive_commeo(self, device, cmd, state: MovementState | None = None) -> bool | None:
        """Send a drive; see executeCommand() for the result."""
        self._track_commeo_command(device.id, cmd)
        result = False
        try:
            result = await self.executeCommand(cmd)
        finally:
            if not result:  # also if the caller was cancelled
                self._forget_unsent(device.id, cmd)
        if not result or self._still_wanted(cmd) is None:
            return result  # not moving, or the newer command owns the state now
        if state is not None:
            device.state = state
            self.addOrUpdateDevice(device, SelveTypes.DEVICE)
        self._start_movement_polling(device.id)
        return result

    def _forget_unsent(self, device_id: int, cmd) -> None:
        """The caller learns of the failure: no re-send behind their back."""
        entry = self._commeo_pending.get(device_id)
        if entry is not None and entry["command"] is cmd:
            self._cancel_commeo_pending(device_id)

    @staticmethod
    def _require_commeo(device) -> None:
        """IVEO actors have their own id space: sending a Commeo command with
        an IVEO id would reach a different shutter."""
        if device.communicationType is CommunicationType.IVEO:
            raise ValueError("This command is not supported by IVEO devices")

    async def moveDeviceUp(self, device: SelveDevice | IveoDevice, type=DeviceCommandType.MANUAL):
        if device.communicationType is CommunicationType.COMMEO:
            return await self._drive_commeo(device, CommandDriveUp(device.id, type), MovementState.UP_ON)
        else:
            return await self._drive_iveo(device.id, DriveCommandIveo.UP, MovementState.UP_ON, 0)

    async def moveDeviceDown(self, device: SelveDevice | IveoDevice, type=DeviceCommandType.MANUAL):
        if device.communicationType is CommunicationType.COMMEO:
            return await self._drive_commeo(device, CommandDriveDown(device.id, type), MovementState.DOWN_ON)
        else:
            return await self._drive_iveo(device.id, DriveCommandIveo.DOWN, MovementState.DOWN_ON, 100)

    async def moveDevicePos1(self, device: SelveDevice | IveoDevice, type=DeviceCommandType.MANUAL):
        if device.communicationType is CommunicationType.COMMEO:
            return await self._drive_commeo(device, CommandDrivePos1(device.id, type))
        else:
            return await self._drive_iveo(device.id, DriveCommandIveo.POS1, MovementState.UP_ON, 66)

    async def moveDevicePos2(self, device: SelveDevice | IveoDevice, type=DeviceCommandType.MANUAL):
        if device.communicationType is CommunicationType.COMMEO:
            return await self._drive_commeo(device, CommandDrivePos2(device.id, type))
        else:
            return await self._drive_iveo(device.id, DriveCommandIveo.POS2, MovementState.DOWN_ON, 33)

    async def moveDevicePos(self, device: SelveDevice, pos: int = 0, type=DeviceCommandType.MANUAL):
        self._require_commeo(device)
        cmd = CommandDrivePos(device.id, type, param=Util.percentageToValue(pos))
        return await self._drive_commeo(device, cmd)

    async def moveDeviceStepUp(self, device: SelveDevice, degrees: int = 0, type=DeviceCommandType.MANUAL):
        self._require_commeo(device)
        cmd = CommandDriveStepUp(device.id, type, param=int(degrees))
        return await self._drive_commeo(device, cmd, MovementState.UP_ON)

    async def moveDeviceStepDown(self, device: SelveDevice, degrees: int = 0, type=DeviceCommandType.MANUAL):
        self._require_commeo(device)
        cmd = CommandDriveStepDown(device.id, type, param=int(degrees))
        return await self._drive_commeo(device, cmd, MovementState.DOWN_ON)

    async def stopDevice(self, device: SelveDevice | IveoDevice, type=DeviceCommandType.MANUAL):
        if device.communicationType is CommunicationType.COMMEO:
            self._stop_movement_polling(device.id)
            cmd = CommandStop(device.id, type)
            self._track_commeo_command(device.id, cmd)
            result = await self.executeCommand(cmd)
            if result is False:
                self._forget_unsent(device.id, cmd)
                self._start_movement_polling(device.id)  # may still be moving
            else:
                await self.updateCommeoDeviceValuesAsync(device.id)
            return result
        else:
            self._stop_iveo_travel_timer(device.id)
            confirmed = await self._send_iveo_command(device.id, DriveCommandIveo.STOP)
            if confirmed is None:
                return None  # superseded: the newer command owns the state now
            self.setDeviceState(device.id, MovementState.STOPPED_OFF, SelveTypes.IVEO)
            if confirmed:
                # IVEO gives no position feedback: after a stop the position
                # is genuinely unknown rather than "half open".
                self.setDeviceValue(device.id, None, SelveTypes.IVEO)
                self.setDeviceTargetValue(device.id, None, SelveTypes.IVEO)
            return confirmed


    ## Group
    async def groupRead(self, id: int):
        command = GroupRead(id)
        response: GroupReadResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def groupWrite(self, id: int, actorIds: dict, name: str):
        command = GroupWrite(id, actorIds, name)
        response: GroupWriteResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def groupGetIds(self):
        command = GroupGetIds()
        response: GroupGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def groupDelete(self, id: int):
        command = GroupDelete(id)
        response: GroupDeleteResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.GROUP)
        return self._executed(response)

    async def moveGroupUp(self, group: SelveGroup, type=DeviceCommandType.MANUAL):
        return await self._drive_group(group, CommandDriveUpGroup(group.id, type))

    async def moveGroupDown(self, group: SelveGroup, type=DeviceCommandType.MANUAL):
        return await self._drive_group(group, CommandDriveDownGroup(group.id, type))

    async def stopGroup(self, group: SelveGroup, type=DeviceCommandType.MANUAL):
        return await self._drive_group(group, CommandStopGroup(group.id, type))

    async def _drive_group(self, group: SelveGroup, cmd) -> bool | None:
        self._cancel_commeo_pending_for_group(group)
        response = await self.executeCommandSyncWithResponse(cmd)
        ids = Util.b64bytes_to_bitobject(group.mask)
        for key, value in ids.items():
            if value:
                await self.updateCommeoDeviceValuesAsync(key)
        return self._drive_result(response)


    ### Iveo
    async def iveoSetRepeater(self, repeaterInstalled: int):
        """
            Sets the repeater level. \n
            repeaterInstalled: int can be \n
            0 = no repeater installed\n
            1 = repeater installed for 1-time forwarding\n
            2 = multiple repeaters installed for 2-time forwarding
        """
        command = IveoSetRepeater(repeaterInstalled)
        response: IveoSetRepeaterResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoGetRepeater(self):
        """
            Gets the repeater level. \n
            response.repeaterState: int can be \n
            0 = no repeater installed\n
            1 = repeater installed for 1-time forwarding\n
            2 = multiple repeaters installed for 2-time forwarding
        """
        command = IveoGetRepeater()
        response: IveoGetRepeaterResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def iveoSetLabel(self, id: int, label: str):
        command = IveoSetLabel(id, label)
        response: IveoSetLabelResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoSetType(self, id: int, activity: int, type: DeviceType):
        """
        Sets the device configuration. \n
        id: Iveo device id
        activity: 0 = channel deactivated, 1 = channel active
        type: DeviceType

        """
        command = IveoSetConfig(id, activity, type)
        response: IveoSetConfigResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response) and not activity:
            self._forget_entry(id, SelveTypes.IVEO)  # no longer available (spec 11.5)
        return self._executed(response)

    async def iveoGetType(self, id: int):
        """
        Gets the device configuration.

        Params:
        id: Iveo device id

        Response:
        name: Name of device
        activity: 0 = channel deactivated, 1 = channel active
        type: DeviceType

        """
        command = IveoGetConfig(id)
        response: IveoGetConfigResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def iveoGetIds(self):
        command = IveoGetIds()
        response: IveoGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def iveoFactoryReset(self, id: int):
        command = IveoFactory(id)
        response: IveoFactoryResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.IVEO)
        return self._executed(response)

    async def iveoTeach(self, id: int):
        command = IveoTeach(id)
        response: IveoTeachResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoLearn(self, id: int):
        command = IveoLearn(id)
        response: IveoLearnResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoCommandManual(self, actorId: int, command: DriveCommandIveo):
        self._next_iveo_seq(actorId)  # ends repeats of an older command
        command = IveoManual(actorId, command)
        response: IveoManualResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoCommandAutomatic(self, actorId: int, command: DriveCommandIveo):
        self._next_iveo_seq(actorId)  # ends repeats of an older command
        command = IveoAutomatic(actorId, command)
        response: IveoAutomaticResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def iveoCommandResult(self):
        """Query the result of the last iveo command execution."""
        command = IveoResult()
        response: IveoResultResponse = await self.executeCommandSyncWithResponse(command)
        return response



    ### Sensor
    async def sensorTeachStart(self):
        command = SensorTechStart()
        response: SensorTeachStartResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def sensorTeachStop(self):
        command = SensorTeachStop()
        response: SensorTeachStopResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def sensorTeachResult(self):
        """ manually polls the teach result state, but the states are being reported automatically by the gateway itself"""
        command = SensorTeachResult()
        response: SensorTeachResultResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def sensorGetIds(self):
        command = SensorGetIds()
        response: SensorGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def sensorGetInfo(self, id: int):
        command = SensorGetInfo(id)
        response: SensorGetInfoResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def sensorGetValues(self, id: int):
        command = SensorGetValues(id)
        response: SensorGetValuesResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def sensorSetLabel(self, id: int, label: str):
        command = SensorSetLabel(id, label)
        response: SensorSetLabelResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def sensorDelete(self, id: int):
        command = SensorDelete(id)
        response: SensorDeleteResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.SENSOR)
        return self._executed(response)

    async def sensorWriteManual(self, id: int, address: int, name: str):
        command = SensorWriteManual(id, address, name)
        response: SensorWriteManualResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def updateSensorValuesAsync(self, id: int):
        await self.executeCommand(SensorGetValues(id))



    ### SenSim
    async def senSimGetIds(self):
        command = SenSimGetIds()
        response: SenSimGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senSimGetConfig(self, id: int):
        command = SenSimGetConfig(id)
        response: SenSimGetConfigResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senSimSetConfig(self, id: int, activity: bool):
        command = SenSimSetConfig(id, activity)
        response: SenSimSetConfigResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimGetValues(self, id: int):
        command = SenSimGetValues(id)
        response: SenSimGetValuesResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senSimSetValues(self, id: int, windDigital: int, rainDigital: int, tempDigital: int, lightDigital: int,
                              tempAnalog: int, windAnalog: int, sun1Analog: int, dayLightAnalog: int,
                              sun2Analog: int, sun3Analog: int):
        command = SenSimSetValues(id, windDigital, rainDigital, tempDigital, lightDigital,
                                  tempAnalog, windAnalog, sun1Analog, dayLightAnalog,
                                  sun2Analog, sun3Analog)
        response: SenSimSetValuesResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimSetLabel(self, id: int, label: str):
        command = SenSimSetLabel(id, label)
        response: SenSimSetLabelResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimDrive(self, id: int, driveCommand: SenSimCommandType):
        command = SenSimDrive(id, driveCommand)
        response: SenSimDriveResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimStore(self, id: int, actorId: int):
        command = SenSimStore(id, actorId)
        response: SenSimStoreResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimDelete(self, id: int, actorId: int):
        command = SenSimDelete(id, actorId)
        response: SenSimDeleteResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senSimFactory(self, id: int):
        command = SenSimFactory(id)
        response: SenSimFactoryResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.SENSIM)
        return self._executed(response)

    async def senSimGetTest(self, id: int):
        command = SenSimGetTest(id)
        response: SenSimGetTestResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senSimSetTest(self, id: int, testMode: int):
        command = SenSimSetTest(id, testMode)
        response: SenSimSetTestResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def updateSenSimValuesAsync(self, id: int):
        await self.executeCommand(SenSimGetValues(id))


    ### Firmware
    async def firmwareGetVersion(self):
        command = FirmwareGetVersion()
        response: FirmwareGetVersionResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def firmwareUpdate(self):
        command = FirmwareUpdate()
        response: FirmwareUpdateResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    ### Sender
    async def senderTeachStart(self):
        command = SenderTeachStart()
        response: SenderTeachStartResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senderTeachStop(self):
        command = SenderTeachStop()
        response: SenderTeachStopResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senderTeachResult(self):
        """ manually polls the teach result state, but the states are being reported automatically by the gateway itself"""
        command = SenderTeachResult()
        response: SenderTeachResultResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senderGetIds(self):
        command = SenderGetIds()
        response: SenderGetIdsResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senderGetInfo(self, id: int):
        command = SenderGetInfo(id)
        response: SenderGetInfoResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senderGetValues(self, id: int):
        command = SenderGetValues(id)
        response: SenderGetValuesResponse = await self.executeCommandSyncWithResponse(command)
        return response

    async def senderSetLabel(self, id: int, label: str):
        command = SenderSetLabel(id, label)
        response: SenderSetLabelResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)

    async def senderDelete(self, id: int):
        command = SenderDelete(id)
        response: SenderDeleteResponse = await self.executeCommandSyncWithResponse(command)
        if self._executed(response):
            self._forget_entry(id, SelveTypes.SENDER)
        return self._executed(response)

    async def senderWriteManual(self, id: int, address: int, channel: int, resetCount: int, name: str):
        command = SenderWriteManual(id, address, channel, resetCount, name)
        response: SenderWriteManualResponse = await self.executeCommandSyncWithResponse(command)
        return self._executed(response)




    async def updateSenderValuesAsync(self, id: int):
        await self.executeCommand(SenderGetValues(id))