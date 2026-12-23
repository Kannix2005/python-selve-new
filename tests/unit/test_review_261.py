"""
Regression tests for 2.6.1 (second code review), run through the real
queues/workers against a fake gateway at transport level.
"""
import asyncio
import re
import time
from unittest.mock import AsyncMock, Mock

import pytest

import selve as selve_mod
from selve import Selve
from selve.commands.command import CommandDriveUp, CommandGroupMan
from selve.device import SelveDevice
from selve.group import SelveGroup
from selve.iveo import IveoDevice
from selve.sensor import SelveSensor
from selve.sender import SelveSender
from selve.senSim import SelveSenSim
from selve.util import Util
from selve.util.protocol import (
    DeviceCommandType, DeviceType, DriveCommandCommeo, MovementState, SelveTypes,
)

SPACING = 0.1
DRIVES = {0: "STOP", 1: "UP", 2: "DOWN", 4: "SAVE1", 7: "POS", 8: "STEPUP"}


def _mask(*ids):
    return f"<base64>{Util.multimask(ids)}</base64>"


class Gateway:
    """The one physical gateway behind all transports of a test."""

    def __init__(self):
        self.transport = None      # the one with a running reader
        self.transports = []
        self.port_ok = True
        self.open_delay = 0.002
        self.silent, self.fault, self.refuse = set(), set(), set()
        self.misread = {}          # method -> number of times it is not understood
        self.replied = 0.0
        self.delay = {}            # method -> seconds, or callable(ints)
        self.position = {}         # raw value per device
        self.state = {}
        self.ids = {}              # type -> ids in use
        self.names = {}            # (type, id) -> name
        self.writes = []           # (time, method, ints, xml)

    def drives(self, id=None):
        return [DRIVES[i[1]] for _, m, i, _ in self.writes
                if m == "command.device" and id in (None, i[0])]

    def sent(self, method):
        return [i for _, m, i, _ in self.writes if m == method]

    def times(self, *methods):
        return [t for t, m, _, _ in self.writes if m in methods]

    def push(self, method, body):
        self.transport.queue.put_nowait(
            f"<methodCall><methodName>selve.GW.{method}</methodName>"
            f"<array>{body}</array></methodCall>")

    def event(self, id, sub_type=1):
        self.push("event.device", f"<string>n</string><int>{id}</int><int>1</int>"
                  f"<int>0</int><int>0</int><int>0</int><int>3</int><int>{sub_type}</int>")

    def result(self, drive, ok=(), failed=()):
        self.push("command.result", f"<int>{drive}</int><int>1</int><int>1</int>"
                  f"{_mask(*ok)}{_mask(*failed)}")

    def body(self, method, ints):
        kind, _, call = method.partition(".")
        if call == "getIDs":
            return _mask(*self.ids.get(kind, ()))
        if method == "service.getState":
            return "<int>3</int>"
        if method == "service.getVersion":
            return "<string>1</string>" + "<int>1</int>" * 6
        if method == "service.ping":
            return ""
        id = ints[0] if ints else None
        name = f"<string>{self.names.get((kind, id), f'{kind}{id}')}</string>"
        if method == "device.getValues":
            raw = self.position.get(id, 0)
            return (f"{name}<int>{id}</int><int>{self.state.get(id, 1)}</int>"
                    f"<int>{raw}</int><int>{raw}</int><int>0</int><int>3</int>")
        if method == "device.getInfo":
            return f"{name}<int>{id}</int><int>99</int><int>1</int><int>1</int>"
        if method == "sensor.getInfo":
            return f"{name}<int>{id}</int><int>99</int>"
        if method == "sender.getInfo":
            return f"{name}<int>{id}</int><int>99</int><int>1</int><int>2</int>"
        if method == "senSim.getConfig":
            return f"{name}<int>{id}</int><int>1</int>"
        if method == "iveo.getConfig":
            return f"{name}<int>{id}</int><int>1</int><int>1</int>"
        if method == "group.read":
            return f"{name}<int>{id}</int>{_mask(1, 2)}"
        if method == "sensor.getValues":
            return f"<int>{id}</int>" + "".join(f"<int>{n}</int>" for n in
                                                (2, 1, 1, 3, 1, 111, 5, 6, 7, 8, 9))
        if method == "senSim.getValues":
            return f"<int>{id}</int>" + "".join(f"<int>{n}</int>" for n in
                                                (2, 1, 1, 3, 111, 5, 6, 7, 8, 9))
        if method == "sender.getValues":
            return f"<int>{id}</int><int>3</int>"
        if method == "command.groupMan":
            return "<int>1</int>" + _mask()
        return "<int>0</int>" if method in self.refuse else "<int>1</int>"

    def receive(self, payload):
        xml = payload.decode()
        method = re.search(r"<methodName>selve\.GW\.(.*?)</methodName>", xml).group(1)
        ints = [int(i) for i in re.findall(r"<int>(-?\d+)</int>", xml)]
        self.writes.append((time.monotonic(), method, ints, xml))
        if method in self.silent:
            return
        if self.misread.get(method):
            self.misread[method] -= 1
            reply = ("<fault><array><string>Syntax error!</string>"
                     "<int>8</int></array></fault>")
        elif method in self.fault:
            reply = ("<fault><array><string>Duty Cycle is Reached!</string>"
                     "<int>14</int></array></fault>")
        else:
            reply = (f"<array><string>selve.GW.{method}</string>"
                     f"{self.body(method, ints)}</array>")
        delay = self.delay.get(method, 0.001)
        delay = delay(ints) if callable(delay) else delay
        asyncio.get_running_loop().call_later(delay, self.reply, reply)

    def reply(self, reply):
        if self.transport is not None:
            self.replied = time.monotonic()
            self.transport.queue.put_nowait(f"<methodResponse>{reply}</methodResponse>")


@pytest.fixture
def gateway(monkeypatch):
    gateway = Gateway()

    class FakeTransport:
        def __init__(self, port=None, logger=None):
            self.queue = None
            self.is_open = False
            gateway.transports.append(self)

        async def ensure_open(self):
            if self.is_open and gateway.port_ok:
                return
            await asyncio.sleep(gateway.open_delay)
            if not gateway.port_ok:
                raise OSError(5, "no such port")
            self.is_open = True

        async def start_reader(self, queue):
            await self.ensure_open()
            self.queue = queue
            gateway.transport = self

        async def stop_reader(self):
            await asyncio.sleep(0.002)
            if gateway.transport is self:
                gateway.transport = None

        async def shutdown(self):
            await self.stop_reader()
            self.is_open = False

        async def write(self, payload):
            if not self.is_open:
                await self.ensure_open()
            if not gateway.port_ok:
                self.is_open = False
                raise OSError(5, "I/O error")
            gateway.receive(payload)

    monkeypatch.setattr(selve_mod, "SerialTransport", FakeTransport)
    monkeypatch.setattr(selve_mod, "_comports", lambda: [])
    monkeypatch.setattr(selve_mod, "RF_SEND_SPACING", SPACING)
    monkeypatch.setattr(selve_mod, "_RX_TX_GAP", 0.001, raising=False)
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 0.4)
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 0.2)
    monkeypatch.setattr(selve_mod, "_RECOVERY_RETRY_DELAY", 0.05, raising=False)
    monkeypatch.setattr(selve_mod, "COMMEO_RETRY_BASE_DELAY", 0.02)
    monkeypatch.setattr(selve_mod, "COMMEO_RETRY_SPACING", 0.0)
    return gateway


@pytest.fixture
async def gw(gateway):
    s = Selve(port="/dev/a", discover=False, logger=Mock())
    s.iveoRepeatDelay = 0.01
    await s.startWorker()
    yield s
    await s.stopGateway()


def _commeo(s, id=3, value=50):
    dev = SelveDevice(id, SelveTypes.DEVICE, DeviceType.SHUTTER)
    dev.value, dev.state = value, MovementState.STOPPED_OFF
    s.devices["device"][id] = dev
    return dev


def _group(s, *members, id=1):
    group = SelveGroup(id)
    group.mask = Util.multimask(members)
    s.devices["group"][id] = group
    return group


def _warnings(s):
    return [c.args[0] % c.args[1:] for c in s._LOGGER.warning.call_args_list]


async def _until(condition, timeout=2.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        await asyncio.sleep(0.005)


MANUAL = DeviceCommandType.MANUAL


# --- STOP -------------------------------------------------------------------

async def test_stop_overtakes_the_drives_of_other_covers(gw, gateway):
    covers = [_commeo(gw, i) for i in range(1, 8)]
    ups = [asyncio.create_task(gw.moveDeviceUp(c)) for c in covers]
    await asyncio.sleep(SPACING * 0.5)
    start = time.monotonic()
    assert await gw.stopDevice(covers[0]) is True
    assert time.monotonic() - start < 2 * SPACING
    assert await asyncio.gather(*ups) == [True] * 7
    times = gateway.times("command.device")
    assert len(times) == 8
    assert all(b - a >= SPACING - 0.02 for a, b in zip(times, times[1:]))


async def test_waiting_drive_is_not_sent_after_the_stop(gw, gateway):
    covers = [_commeo(gw, i) for i in range(1, 5)]
    ups = [asyncio.create_task(gw.moveDeviceUp(c)) for c in covers]
    await asyncio.sleep(SPACING * 0.5)
    assert await gw.stopDevice(covers[3]) is True
    assert await asyncio.gather(*ups) == [True, True, True, None]
    assert gateway.drives(4) == ["STOP"]
    # The replaced drive does not claim a movement either.
    assert covers[3].state is MovementState.STOPPED_OFF


async def test_newer_drive_replaces_a_waiting_one(gw, gateway):
    other, cover = _commeo(gw, 1), _commeo(gw, 2)
    await gw.moveDeviceUp(other)
    up = asyncio.create_task(gw.moveDeviceUp(cover))
    await asyncio.sleep(0.01)
    assert await gw.moveDeviceDown(cover) is True
    assert await up is None
    assert gateway.drives(2) == ["DOWN"]


async def test_stop_overtakes_a_drive_already_in_the_tx_queue(gw, gateway):
    """Drive handed to the TX loop, held there by the write-time guard."""
    _commeo(gw, 1), _commeo(gw, 2)
    gw._rf_last_write = time.monotonic()
    for id in (1, 2):
        await gw.txQ.put((CommandDriveUp(id, MANUAL), None))
    await asyncio.sleep(SPACING * 0.3)
    start = time.monotonic()
    await gw.stopDevice(gw.devices["device"][2])
    assert time.monotonic() - start < SPACING * 1.5
    assert gateway.drives()[0] == "STOP"


async def test_group_drive_spares_a_member_that_was_stopped(gw, gateway):
    group = _group(gw, 3, 4)
    await gw.moveDeviceUp(_commeo(gw, 1))
    up = asyncio.create_task(gw.moveGroupUp(group))
    await asyncio.sleep(0.01)
    await gw.stopDevice(_commeo(gw, 3))
    assert await up is True
    assert gateway.sent("command.group") == []
    (_, _, ints, xml), = [w for w in gateway.writes if w[1] == "command.groupMan"]
    assert ints == [1, 1, 0]  # UP, MANUAL, no parameter
    assert _mask(4) in xml


async def test_group_drive_is_dropped_if_all_members_were_stopped(gw, gateway):
    group = _group(gw, 3, 4)
    await gw.moveDeviceUp(_commeo(gw, 1))
    up = asyncio.create_task(gw.moveGroupUp(group))
    await asyncio.sleep(0.01)
    await asyncio.gather(gw.stopDevice(_commeo(gw, 3)), gw.stopDevice(_commeo(gw, 4)))
    assert await up is None
    assert not gateway.sent("command.group") and not gateway.sent("command.groupMan")


async def test_saving_a_position_does_not_replace_a_waiting_drive(gw, gateway):
    cover = _commeo(gw, 2)
    await gw.moveDeviceUp(_commeo(gw, 1))
    up = asyncio.create_task(gw.moveDeviceUp(cover))
    await asyncio.sleep(0.01)
    assert await gw.deviceSavePos1(cover) is True
    assert await up is True
    assert gateway.drives(2) == ["UP", "SAVE1"]


async def test_stop_does_not_wait_for_the_reply_of_a_drive(gw, gateway, monkeypatch):
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 5.0)
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 0.6)
    gateway.silent = {"command.device"}
    a, b = _commeo(gw, 1), _commeo(gw, 2)
    up = asyncio.create_task(gw.moveDeviceUp(a))
    await _until(lambda: gateway.drives(1) == ["UP"])
    start = time.monotonic()
    stop = asyncio.create_task(gw.stopDevice(b))
    await _until(lambda: gateway.drives(2) == ["STOP"])
    assert time.monotonic() - start < SPACING + 0.15
    assert await asyncio.gather(up, stop) == [False, False]


async def test_stop_survives_a_rebuild_of_the_link(gw, gateway):
    gw._rf_last_write = time.monotonic()  # the STOP has to wait for the RF gap
    stop = asyncio.create_task(gw.stopDevice(_commeo(gw)))
    await asyncio.sleep(0.02)
    await gw._recover_from_hang()
    assert await stop is True
    assert gateway.drives() == ["STOP"]


async def test_event_loop_is_not_blocked_by_waiting_drives(gw, gateway):
    gateway.silent = {"command.device"}
    drives = [asyncio.create_task(gw.moveDeviceUp(_commeo(gw, i))) for i in range(3)]
    longest, last = 0.0, time.monotonic()
    while not all(d.done() for d in drives):
        await asyncio.sleep(0.005)
        longest, last = max(longest, time.monotonic() - last), time.monotonic()
    assert longest < 0.1


async def test_failed_stop_is_resent_despite_a_late_result_of_the_drive(gw, gateway):
    cover = _commeo(gw)
    await gw.moveDeviceUp(cover)
    stop = asyncio.create_task(gw.stopDevice(cover))
    await asyncio.sleep(0.01)
    gateway.result(1, ok=[3])      # of the UP, the STOP waits for the RF gap
    assert await stop is True
    gateway.result(0, failed=[3])
    await _until(lambda: gateway.drives() == ["UP", "STOP", "STOP"])


# --- write errors and a port that is gone -------------------------------------

@pytest.fixture
def short_recover(monkeypatch):
    """recover() waits 0.1 s instead of 5 s before it reopens the port."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(selve_mod.asyncio, "sleep",
                        lambda t, *a: real_sleep(0.1 if t == 5 else t, *a))


async def _drive_during_write_error(gw, gateway, drive, stop):
    gateway.port_ok = False
    drive = asyncio.create_task(drive)
    await asyncio.sleep(0.04)       # recover() is waiting
    gateway.port_ok = True
    stop = asyncio.create_task(stop)
    return await asyncio.gather(drive, stop)


async def test_drive_is_not_sent_after_a_stop_during_recover(gw, gateway, short_recover):
    cover = _commeo(gw)
    assert await _drive_during_write_error(
        gw, gateway, gw.moveDeviceUp(cover), gw.stopDevice(cover)) == [None, True]
    assert gateway.drives() == ["STOP"]


async def test_group_drive_is_reduced_after_recover(gw, gateway, short_recover):
    group = _group(gw, 3, 4)
    assert await _drive_during_write_error(
        gw, gateway, gw.moveGroupUp(group), gw.stopDevice(_commeo(gw, 3))) == [True, True]
    assert gateway.sent("command.group") == []
    order = [(m, xml) for _, m, _, xml in gateway.writes if m.startswith("command.")]
    assert [m for m, _ in order] == ["command.device", "command.groupMan"]
    assert _mask(4) in order[1][1]


async def test_waiting_stop_goes_before_a_query_after_recover(gw, gateway, short_recover):
    await _drive_during_write_error(gw, gateway, gw.getLED(), gw.stopDevice(_commeo(gw)))
    methods = [m for _, m, _, _ in gateway.writes]
    assert methods.index("command.device") < methods.index("service.getLED")


async def test_drive_is_not_sent_after_its_caller_gave_up(gw, gateway, short_recover):
    gateway.port_ok = False
    up = asyncio.create_task(gw.moveDeviceUp(_commeo(gw)))
    await asyncio.sleep(0.02)
    gateway.port_ok, gateway.open_delay = True, 0.5   # reply timeout: 0.4
    assert await up is False
    await asyncio.sleep(0.5)
    assert gateway.drives() == []


async def test_unwritten_drive_is_reported_at_once(gw, gateway, short_recover, monkeypatch):
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 10)
    gateway.port_ok = False
    start = time.monotonic()
    assert await gw.moveDeviceUp(_commeo(gw)) is False
    assert time.monotonic() - start < 1
    assert not gw._pending_futures


async def test_stops_stay_queued_until_the_link_is_back(gw, gateway, short_recover, monkeypatch):
    monkeypatch.setattr(selve_mod, "_STOP_RETRY_DELAY", 0.01, raising=False)
    gateway.port_ok = False
    stops = [gw.stopDevice(_commeo(gw, i)) for i in (1, 2, 3)]
    assert await asyncio.gather(*stops) == [False] * 3
    await asyncio.sleep(0.3)
    gateway.port_ok = True
    await _until(lambda: len(gateway.drives()) == 3)
    await asyncio.sleep(0.2)
    assert [i[:2] for i in gateway.sent("command.device")] == [[1, 0], [2, 0], [3, 0]]


async def test_very_old_stop_is_dropped(gw, gateway, short_recover, monkeypatch):
    monkeypatch.setattr(selve_mod, "_STOP_RETRY_DELAY", 0.01, raising=False)
    monkeypatch.setattr(selve_mod, "_STOP_MAX_AGE", 0.6, raising=False)
    gateway.port_ok = False
    assert await gw.stopDevice(_commeo(gw)) is False
    await _until(lambda: any("dropped" in w for w in _warnings(gw)))
    gateway.port_ok = True
    assert await gw.pingGateway() is True
    assert gateway.drives() == []


async def test_stop_requested_without_a_port_is_sent_later(gw, gateway):
    cover = _commeo(gw)
    await gw._shut_down_link()
    gateway.port_ok = False
    with pytest.raises(OSError):
        await gw.stopDevice(cover)
    gateway.port_ok = True
    await gw.startWorker()
    await _until(lambda: gateway.drives() == ["STOP"])


async def test_retry_of_a_failed_stop_does_not_cancel_a_newer_drive(gw, gateway):
    await gw.stopDevice(_commeo(gw))
    gateway.result(0, failed=[3])
    await _until(lambda: gw._commeo_retry_tasks)
    down = CommandGroupMan(DriveCommandCommeo.DRIVEDOWN, MANUAL, [3])
    assert await gw.executeCommand(down) is True
    await _until(lambda: not gw._commeo_retry_tasks)
    await asyncio.sleep(2 * SPACING)
    assert gateway.drives() == ["STOP"] and gateway.sent("command.groupMan")


@pytest.mark.parametrize("how", ["cancelled", "port gone"])
async def test_unsent_drive_is_not_sent_by_a_busy_event(gw, gateway, monkeypatch, how):
    monkeypatch.setattr(selve_mod, "COMMEO_VERIFY_BUSY_DELAY", 0.01)
    cover = _commeo(gw)
    if how == "cancelled":
        await gw.moveDeviceUp(_commeo(gw, 1))
        gw._stop_movement_polling(1)
        down = asyncio.create_task(gw.moveDeviceDown(cover))
        await asyncio.sleep(0.02)
        down.cancel()
        with pytest.raises(asyncio.CancelledError):
            await down
    else:
        await gw._shut_down_link()
        gateway.port_ok = False
        with pytest.raises(OSError):
            await gw.moveDeviceDown(cover)
        gateway.port_ok = True
        await gw.startWorker()
    assert 3 not in gw._commeo_pending
    gateway.push("event.log", "<string>1</string><string>1</string><string>x</string>"
                 "<string>COMMEO: Radio line is busy</string><int>1</int>")
    await asyncio.sleep(0.4)
    assert gateway.drives(3) == []


async def test_waiting_drives_do_not_survive_stop_gateway(gw, gateway):
    ups = [asyncio.create_task(gw.moveDeviceUp(_commeo(gw, i))) for i in range(1, 5)]
    iveo = gw.devices["iveo"][1] = IveoDevice(1)
    ups.append(asyncio.create_task(gw.moveDeviceUp(iveo)))
    await asyncio.sleep(SPACING * 0.3)
    await gw.stopGateway()
    await gw.setup(discover=False)
    assert await asyncio.gather(*ups) == [True] + [False] * 4
    await asyncio.sleep(3 * SPACING)
    assert gateway.drives() == ["UP"] and not gateway.sent("iveo.commandManual")


async def test_poll_survives_a_missing_port(gw, gateway):
    cover = _commeo(gw)
    cover.state = MovementState.UP_ON
    await gw._shut_down_link()
    gateway.port_ok = False
    await gw._movement_poll_loop(3, interval=0.01, timeout=0.05)
    assert cover.state is MovementState.UNKOWN


async def test_command_while_the_probe_stops_its_workers(gw, gateway):
    await gw.stopGateway()
    get_version, started = gw.getVersionG, []

    async def version():
        answer = await get_version()
        tx = gw._tx_task

        async def command():
            await asyncio.wait({tx})    # the probe is stopping its workers
            await gw.updateCommeoDeviceValues(3)
        started.append(asyncio.create_task(command()))
        return answer
    gw.getVersionG = version
    await gw.setup()
    await asyncio.gather(*started)
    loops = [t for t in asyncio.all_tasks() if "_tx_loop" in repr(t.get_coro())]
    assert len(loops) == 1


# --- results and faults -----------------------------------------------------

CALLS = {
    "up": lambda s, d, g: s.moveDeviceUp(d), "down": lambda s, d, g: s.moveDeviceDown(d),
    "pos1": lambda s, d, g: s.moveDevicePos1(d), "pos2": lambda s, d, g: s.moveDevicePos2(d),
    "pos": lambda s, d, g: s.moveDevicePos(d, 30), "stepup": lambda s, d, g: s.moveDeviceStepUp(d, 5),
    "stepdown": lambda s, d, g: s.moveDeviceStepDown(d, 5), "stop": lambda s, d, g: s.stopDevice(d),
    "save1": lambda s, d, g: s.deviceSavePos1(d), "save2": lambda s, d, g: s.deviceSavePos2(d),
    "group up": lambda s, d, g: s.moveGroupUp(g), "group down": lambda s, d, g: s.moveGroupDown(g),
    "group stop": lambda s, d, g: s.stopGroup(g), "events": lambda s, d, g: s.setEvents(1, 1, 1, 1, 1),
    "reset": lambda s, d, g: s.resetGateway(),
}
METHODS = {"command.device", "command.group", "param.setEvent", "service.reset"}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
@pytest.mark.parametrize("answer,expected", [
    ("accepted", True), ("refuse", False), ("fault", False), ("silent", False)])
async def test_commands_return_what_the_gateway_answered(gw, gateway, call, answer, expected):
    if answer != "accepted":
        setattr(gateway, answer, METHODS)
    assert await call(gw, _commeo(gw), _group(gw, 3)) is expected


@pytest.mark.parametrize("refuse", ["up", "stop"])
async def test_iveo_drives_return_the_result(gw, gateway, refuse):
    dev = IveoDevice(4)
    gw.devices["iveo"][4] = dev
    call = {"up": gw.moveDeviceUp, "stop": gw.stopDevice}[refuse]
    assert await call(dev) is True
    gateway.refuse = {"iveo.commandManual"}
    assert await call(dev) is False


async def test_refused_drive_claims_no_movement_and_is_not_resent(gw, gateway):
    gateway.refuse = {"command.device"}
    cover = _commeo(gw)
    await gw.moveDeviceUp(cover)
    assert cover.state is MovementState.STOPPED_OFF
    assert not gw._commeo_pending and not gw._movement_tasks


async def test_cover_is_still_polled_after_a_refused_stop(gw, gateway):
    gateway.refuse = {"command.device"}
    await gw.stopDevice(_commeo(gw))
    assert 3 in gw._movement_tasks


async def test_fault_is_logged_with_code_and_text(gw, gateway):
    gateway.fault = {"command.device"}
    await gw.moveDeviceUp(_commeo(gw))
    assert _warnings(gw) == [
        "Gateway refused selve.GW.command.device: Duty Cycle is Reached! (code 14)"]


async def test_fault_is_an_answer_and_not_repeated(gw, gateway):
    gateway.fault = {"command.group", "service.getLED"}
    await gw.stopGroup(_group(gw))
    await gw.getLED()
    assert len(gateway.sent("command.group")) == 1
    assert len(gateway.sent("service.getLED")) == 1


async def test_fault_meets_the_command_it_belongs_to(gw, gateway):
    gateway.fault = {"device.getValues"}
    gateway.delay = {"device.getValues": 0.08, "iveo.commandTeach": 0.15}
    await gw.updateCommeoDeviceValuesAsync(3)
    assert await gw.iveoTeach(0) is True


async def test_values_of_one_cover_are_not_written_to_another(gw, gateway):
    a, b = _commeo(gw, 1), _commeo(gw, 2)
    gateway.position = {1: 65535, 2: 0}
    gateway.delay = {"device.getValues": 0.08}
    seen = []
    gw.register_callback(lambda dev: seen.append((dev.id, dev.name, dev.value)))
    await gw.updateCommeoDeviceValuesAsync(1)
    await gw.updateCommeoDeviceValues(2)
    assert (2, "device1", 100) not in seen
    assert (a.name, a.value, b.name, b.value) == ("device1", 100, "device2", 0)


async def test_late_reply_does_not_shift_the_following_ones(gw, gateway):
    late = iter([0.45])
    gateway.delay = {"device.getValues": lambda ints: next(late, 0.1)}
    names = [(await gw.deviceGetValues(i)).name for i in range(1, 5)]
    assert names == ["device1", "device2", "device3", "device4"]


async def test_values_without_an_answer_do_not_raise(gw, gateway):
    gateway.silent = {"device.getValues"}
    _commeo(gw)
    await gw.updateCommeoDeviceValues(3)


async def test_poll_does_not_pile_up_queries(gw, gateway):
    gateway.silent = {"device.getValues"}
    for i in range(3):
        _commeo(gw, i)
        gw._movement_tasks[i] = asyncio.create_task(gw._movement_poll_loop(i, interval=0.01))
    await asyncio.sleep(0.5)
    assert gw.txQ.qsize() <= 5


# --- state ------------------------------------------------------------------

@pytest.mark.parametrize("drive", [1, 2, 8, 9])
async def test_result_after_the_movement_ended_does_not_stick(gw, gateway, drive):
    cover = _commeo(gw)
    gateway.result(drive, ok=[3])
    await _until(lambda: cover.state in (MovementState.UP_ON, MovementState.DOWN_ON))
    await _until(lambda: cover.state is MovementState.STOPPED_OFF)


async def test_queried_result_is_not_applied_again(gw):
    cover = _commeo(gw)
    await gw.processResponse(
        "<methodResponse><array><string>selve.GW.command.result</string><int>1</int>"
        f"<int>1</int><int>1</int>{_mask(3)}{_mask()}</array></methodResponse>")
    assert cover.state is MovementState.STOPPED_OFF


async def test_event_keeps_the_device_type(gw, gateway):
    cover = _commeo(gw)
    gateway.event(3, sub_type=DeviceType.AWNING.value)
    await _until(lambda: cover.device_sub_type is DeviceType.AWNING)
    assert cover.device_type is SelveTypes.DEVICE


async def test_unanswered_movement_check_does_not_resend(gw, gateway, monkeypatch):
    monkeypatch.setattr(selve_mod, "COMMEO_VERIFY_DELAY", 0.05)
    await gw.moveDeviceUp(_commeo(gw))
    gw._stop_movement_polling(3)
    gateway.silent = {"device.getValues"}
    gateway.result(1, ok=[3])
    await _until(lambda: gw._commeo_verify_tasks)
    gw._stop_movement_polling(3)
    await _until(lambda: not gw._commeo_verify_tasks and not gw._commeo_retry_tasks)
    assert gateway.drives() == ["UP"]


async def test_event_callbacks_do_not_disturb_each_other(gw, gateway):
    got = []

    def once(response):
        got.append("once")
        gw.remove_event_callback(once)

    def broken(response):
        raise RuntimeError("boom")
    for callback in (once, broken, lambda r: got.append("a"), lambda r: got.append("b")):
        gw.register_event_callback(callback)
    gateway.event(3)
    await _until(lambda: len(got) == 3)
    assert sorted(got) == ["a", "b", "once"]


@pytest.mark.parametrize("kind,cls", [
    ("sensor", SelveSensor), ("senSim", SelveSenSim), ("sender", SelveSender)])
async def test_queried_values_are_applied(gw, kind, cls):
    device = gw.devices[kind][2] = cls(2)
    seen = []
    gw.register_callback(seen.append)
    await {"sensor": gw.updateSensorValuesAsync, "senSim": gw.updateSenSimValuesAsync,
           "sender": gw.updateSenderValuesAsync}[kind](2)
    await _until(lambda: seen == [device])
    if kind == "sender":
        assert device.lastEvent.name == "STOP"
    else:
        assert (device.tempAnalog, device.windDigital.name) == (111, "ALARM")


# --- connection -------------------------------------------------------------

async def test_recovery_retries_until_the_port_is_back(gw, gateway):
    cover = _commeo(gw)
    gateway.port_ok = False
    gw._recover_task = asyncio.create_task(gw._recover_from_hang())
    await asyncio.sleep(0.2)
    assert not gw.connected
    gateway.position[3] = 65535     # moved during the outage
    gateway.port_ok = True
    await _until(lambda: gw.connected)
    # events on again, current values
    await _until(lambda: cover.value == 100)
    assert gateway.sent("param.setEvent")[-1] == [1, 1, 1, 1, 1]


async def test_recovery_retries_while_the_gateway_is_silent(gw, gateway):
    gateway.silent = {"service.ping"}
    gw._recover_task = asyncio.create_task(gw._recover_from_hang())
    await _until(lambda: len(gateway.sent("service.ping")) >= 2, timeout=3)
    gateway.silent = set()
    await _until(lambda: gw.connected)


async def test_recovery_ends_with_stop_gateway(gw, gateway):
    gateway.port_ok = False
    task = gw._recover_task = asyncio.create_task(gw._recover_from_hang())
    await asyncio.sleep(0.1)
    await gw.stopGateway()
    assert task.done()
    opened = len(gateway.transports)
    await asyncio.sleep(0.2)
    assert len(gateway.transports) == opened


async def test_command_revives_the_link_between_two_attempts(gw, gateway, monkeypatch):
    monkeypatch.setattr(selve_mod, "_RECOVERY_RETRY_DELAY", 60)
    gateway.port_ok = False
    gw._recover_task = asyncio.create_task(gw._recover_from_hang())
    await asyncio.sleep(0.05)
    gateway.port_ok = True
    assert await gw.stopDevice(_commeo(gw)) is True
    await _until(lambda: gw.connected)


async def test_keepalive_does_not_start_a_second_recovery(gw):
    gw._keepalive_interval = 0.01
    gw._keepalive_max_failures = 1
    gw._recovering = True
    gw._recover_task = running = Mock(done=lambda: True)
    gw._executeCommandSyncWithResponse = AsyncMock(return_value=False)
    gw._last_rx = 0
    task = asyncio.create_task(gw._keepalive_loop())
    await asyncio.sleep(0.05)
    assert gw._recover_task is running
    gw._recovering = False
    task.cancel()


async def test_replies_are_read_after_a_short_outage(gw, gateway, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(selve_mod.asyncio, "sleep", lambda t: real_sleep(min(t, 0.02)))
    cover = _commeo(gw)
    gateway.port_ok = False
    assert await gw.pingGateway() is False
    gateway.port_ok = True
    assert await gw.pingGateway() is True
    await _until(lambda: gateway.sent("param.setEvent") and cover.name == "device3")


@pytest.mark.parametrize("rebuild", ["_recover_from_hang", "discover"])
@pytest.mark.parametrize("offset", [0, 0.003, 0.006, 0.009, 0.012])
async def test_command_during_a_rebuild(gw, gateway, rebuild, offset):
    _commeo(gw)
    task = asyncio.create_task(getattr(gw, rebuild)())
    await asyncio.sleep(offset)
    await gw.updateCommeoDeviceValuesAsync(3)
    await task
    assert await gw.pingGateway() is True
    assert sum(t.is_open for t in gateway.transports) == 1


async def test_stop_gateway_releases_queued_callers(gw, gateway, monkeypatch):
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 10)
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 5)
    gateway.silent = {"service.ping"}
    calls = [asyncio.create_task(gw.pingGateway()), asyncio.create_task(gw.getVersionG()),
             *(asyncio.create_task(gw.moveDeviceUp(_commeo(gw, i))) for i in range(3))]
    await asyncio.sleep(0.02)
    await gw.stopGateway()
    assert await asyncio.wait_for(asyncio.gather(*calls), 1) == [False] * 5


async def test_refused_events_are_reported_after_discovery(gw, gateway):
    gateway.refuse = {"param.setEvent"}
    await gw.discover()
    assert any("events" in w for w in _warnings(gw))


async def test_failed_reset_is_not_logged_as_done(gw, gateway):
    gateway.refuse = {"service.reset"}
    assert await gw.resetGateway() is False
    assert not any("Gateway reset" == c.args[0] for c in gw._LOGGER.info.call_args_list)


# --- entries ----------------------------------------------------------------

TYPES = {"device": SelveTypes.DEVICE, "iveo": SelveTypes.IVEO, "group": SelveTypes.GROUP,
         "sensor": SelveTypes.SENSOR, "sender": SelveTypes.SENDER, "senSim": SelveTypes.SENSIM}


@pytest.mark.parametrize("kind", TYPES)
async def test_load_device_equals_discovery(gw, gateway, kind):
    gateway.ids = {kind: [2]}
    await gw.discover()
    discovered = gw.devices[kind].pop(2)
    seen = []
    gw.register_callback(seen.append)
    loaded = await gw.loadDevice(2, TYPES[kind])
    assert gw.devices[kind] == {2: loaded}
    assert vars(loaded) == vars(discovered)
    assert loaded.name == f"{kind}2"
    assert seen == [loaded]
    assert await gw.loadDevice(5, TYPES[kind]) is None


@pytest.mark.parametrize("trouble", ["silent", "fault", "port"])
async def test_load_device_returns_none_without_an_answer(gw, gateway, trouble):
    gateway.ids = {"device": [2]}
    if trouble == "port":
        await gw._shut_down_link()
        gateway.port_ok = False
    else:
        setattr(gateway, trouble, {"device.getInfo"})
    assert await gw.loadDevice(2, SelveTypes.DEVICE) is None
    assert not gw.devices["device"]


async def test_reloading_an_iveo_cover_keeps_its_position(gw, gateway):
    gateway.ids = {"iveo": [2]}
    (await gw.loadDevice(2, SelveTypes.IVEO)).value = 100
    assert (await gw.loadDevice(2, SelveTypes.IVEO)).value == 100


@pytest.mark.parametrize("kind", TYPES)
async def test_unnamed_entries_have_an_empty_name(gw, gateway, kind):
    gateway.ids = {kind: [2]}
    gateway.names = {(kind, 2): ""}
    await gw.discover()
    assert gw.devices[kind][2].name == ""
    if kind == "device":
        await gw.updateCommeoDeviceValues(2)
        assert gw.devices[kind][2].name == ""
        assert (await gw.deviceGetInfo(2)).name == ""


DELETES = {"device": ("deviceDelete", "device.delete"), "group": ("groupDelete", "group.delete"),
           "sensor": ("sensorDelete", "sensor.delete"), "sender": ("senderDelete", "sender.delete"),
           "iveo": ("iveoFactoryReset", "iveo.factory"), "senSim": ("senSimFactory", "senSim.factory")}


@pytest.mark.parametrize("kind", DELETES)
async def test_deleted_entries_are_removed(gw, gateway, kind):
    call, method = DELETES[kind]
    gw.devices[kind][2] = Mock(id=2)
    seen = []
    gw.register_callback(seen.append)
    gateway.refuse = {method}
    assert await getattr(gw, call)(2) is False
    assert 2 in gw.devices[kind] and not seen
    gateway.refuse = set()
    assert await getattr(gw, call)(2) is True
    assert 2 not in gw.devices[kind]
    assert seen == [None]


async def test_sensim_delete_only_unpairs_an_actor(gw):
    gw.devices["senSim"][2] = Mock(id=2)
    assert await gw.senSimDelete(2, 1) is True
    assert 2 in gw.devices["senSim"]


async def test_deactivated_iveo_channel_is_removed(gw, gateway):
    gw.devices["iveo"][2] = Mock(id=2)
    seen = []
    gw.register_callback(seen.append)
    assert await gw.iveoSetType(2, 1, DeviceType.SHUTTER) is True
    gateway.refuse = {"iveo.setConfig"}
    assert await gw.iveoSetType(2, 0, DeviceType.SHUTTER) is False
    assert 2 in gw.devices["iveo"] and not seen
    gateway.refuse = set()
    assert await gw.iveoSetType(2, 0, DeviceType.SHUTTER) is True
    assert 2 not in gw.devices["iveo"] and seen == [None]


@pytest.mark.parametrize("known", [True, False])
async def test_sender_that_unpaired_itself_is_removed(gw, gateway, known):
    if known:
        gw.devices["sender"][2] = SelveSender(2)
    seen, events = [], []
    gw.register_callback(seen.append)
    gw.register_event_callback(lambda r: events.append((r.event.name, 2 in gw.devices["sender"])))
    gateway.push("event.sender", "<string>n</string><int>2</int><int>13</int>")
    await _until(lambda: events)
    assert events == [("DELETE", False)] and seen == [None]


async def test_nothing_planned_for_a_deleted_cover_is_sent(gw, gateway):
    await gw.moveDeviceUp(_commeo(gw))
    gateway.result(1, failed=[3])
    await _until(lambda: gw._commeo_retry_tasks)
    await gw.deviceDelete(3)
    await _until(lambda: not gw._commeo_retry_tasks)
    assert gateway.drives() == ["UP"] and not gw._movement_tasks


@pytest.mark.parametrize("type,highest", [
    (SelveTypes.DEVICE, 63), (SelveTypes.IVEO, 63), (SelveTypes.GROUP, 31),
    (SelveTypes.SENDER, 62), (SelveTypes.SENSOR, 7), (SelveTypes.SENSIM, 7)])
def test_highest_id_can_be_used(type, highest):
    s = Selve(port=None, discover=False, logger=Mock())
    s.devices[type.value] = dict.fromkeys(range(highest))
    assert s.findFreeId(type) == highest
    s.devices[type.value][highest] = None
    assert s.findFreeId(type) is None


# --- protocol ---------------------------------------------------------------

@pytest.mark.parametrize("method,body,attribute", [
    ("command.result", f"<int>99</int><int>1</int><int>1</int>{_mask(3)}{_mask()}", "command"),
    ("command.result", f"<int>1</int><int>99</int><int>1</int>{_mask(3)}{_mask()}", "commandType"),
    ("iveo.commandResult", f"<int>99</int>{_mask(3)}<int>1</int>", "command"),
    ("iveo.commandResult", f"<int>1</int>{_mask(3)}<int>99</int>", "state"),
    ("param.getForward", "<int>99</int>", "forwarding"),
    ("param.getDuty", "<int>99</int><int>5</int>", "dutyMode"),
    ("service.getLED", "<int>99</int>", "ledmode"),
    ("device.scanResult", f"<int>99</int><int>1</int>{_mask(3)}", "scanState"),
    ("device.getInfo", "<int>3</int><int>9</int><string>n</string><int>1</int><int>99</int>", "state"),
    ("sensor.teachResult", "<int>99</int><int>5</int><int>1</int>", "teachState"),
    ("sender.teachResult",
     "<string>n</string><int>99</int><int>5</int><int>1</int><int>1</int>", "teachState"),
])
async def test_unknown_enum_value_does_not_drop_the_response(gw, method, body, attribute):
    response = await gw.processResponse(
        f"<methodResponse><array><string>selve.GW.{method}</string>{body}</array></methodResponse>")
    assert getattr(response, attribute) is None


async def test_unknown_duty_mode_does_not_drop_the_event(gw, gateway):
    gateway.push("event.dutyCycle", "<int>99</int><int>42</int>")
    await _until(lambda: gw.utilization == 42)


async def test_unknown_gateway_state_does_not_raise(gw, monkeypatch):
    monkeypatch.setattr(Gateway, "body", lambda self, method, ints: "<int>99</int>")
    assert await gw.gatewayState() is None


@pytest.mark.parametrize("id", [-1, 64])
def test_ids_outside_the_mask_are_rejected(id):
    with pytest.raises(ValueError):
        Util.singlemask(id)
    with pytest.raises(ValueError):
        Util.multimask([1, id])


# --- commands the gateway could not read (seen on real hardware) -------------

RX_TX_GAP = getattr(selve_mod, "_RX_TX_GAP", 0)


async def test_a_command_does_not_follow_a_reply_immediately(gw, gateway, monkeypatch):
    # Written 0-1 ms after a reply, about 1 in 50 commands was a "Syntax error!".
    monkeypatch.setattr(selve_mod, "_RX_TX_GAP", RX_TX_GAP)  # the real one
    gaps = []
    receive = gateway.receive

    def measure(payload):
        gaps.append(time.monotonic() - gateway.replied)
        receive(payload)
    gateway.receive = measure
    await asyncio.gather(*(gw.deviceGetValues(i) for i in range(8)))
    assert len(gaps) == 8
    assert min(gaps) >= 0.015


async def test_a_stop_the_gateway_could_not_read_is_sent_again_at_once(gw, gateway):
    cover = _commeo(gw)
    assert await gw.moveDeviceUp(cover) is True
    gateway.misread["command.device"] = 1
    start = time.monotonic()
    assert await gw.stopDevice(cover) is True
    assert gateway.drives() == ["UP", "STOP", "STOP"]
    first, again = gateway.times("command.device")[1:]
    assert again - first < 0.8 * SPACING  # nothing went on air: no RF gap
    assert time.monotonic() - start < 2.5 * SPACING


@pytest.mark.parametrize("command", ["teach", "query"])
async def test_every_command_the_gateway_could_not_read_is_repeated(gw, gateway, command):
    if command == "teach":  # never repeated otherwise, but this one was not carried out
        gateway.misread["iveo.commandTeach"] = 1
        assert await gw.iveoTeach(3) is True
        assert len(gateway.sent("iveo.commandTeach")) == 2
    else:
        gateway.misread["device.getValues"] = 2
        assert (await gw.deviceGetValues(3)).name == "device3"


async def test_an_unreadable_drive_is_not_repeated_after_a_stop(gw, gateway):
    cover = _commeo(gw)
    gateway.misread["command.device"] = 1
    gateway.delay["command.device"] = 0.03
    up = asyncio.create_task(gw.moveDeviceUp(cover))
    await _until(gateway.drives)
    assert await gw.stopDevice(cover) is True
    assert await up is None
    assert gateway.drives() == ["UP", "STOP"]


async def test_a_command_that_stays_unreadable_is_refused(gw, gateway):
    gateway.misread["command.device"] = 99
    assert await gw.stopDevice(_commeo(gw)) is False
    assert gateway.drives() == ["STOP"] * 3


# --- transport --------------------------------------------------------------

def test_truncated_message_does_not_destroy_the_next_one():
    from selve.util.serial_transport import _extract_messages
    good = b"<methodResponse><array><string>x</string></array></methodResponse>"
    for broken in (b"<methodRespo<array>", b"<methodResponse><array><stri", b"</array>"):
        assert _extract_messages(broken + good + b"<meth") == ([good.decode()], b"<meth")


async def test_close_does_not_drop_a_reopened_port(monkeypatch):
    from selve.util import serial_transport
    writers = []

    class Writer:
        closed = False

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            await asyncio.sleep(0.02)

    async def open_port(**kwargs):
        writers.append(Writer())
        return object(), writers[-1]
    monkeypatch.setattr(serial_transport.serialx, "open_serial_connection", open_port)
    transport = serial_transport.SerialTransport("/dev/a", logger=Mock())
    await transport.ensure_open()
    close = asyncio.create_task(transport.close())
    await asyncio.sleep(0.005)
    await transport.ensure_open()
    await close
    assert transport.is_open
    assert [w.closed for w in writers] == [True, False]
