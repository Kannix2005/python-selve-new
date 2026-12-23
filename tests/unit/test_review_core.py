"""
Regression tests for the connection and drive core, run through the real
queues/workers against a fake gateway at transport level.
"""
import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import selve as selve_mod
from selve import Selve
from selve.commands.command import CommandDriveStepUp
from selve.commands.service import ServicePing
from selve.device import SelveDevice
from selve.group import SelveGroup
from selve.iveo import IveoDevice
from selve.util import Util
from selve.util.errors import CommunicationError
from selve.util.protocol import (
    CommunicationType, DeviceCommandType, DeviceType, DriveCommandIveo,
    MovementState, SelveTypes,
)

EMPTY_MASK = "<base64>AAAAAAAAAAA=</base64>"
REPLIES = {
    "service.ping": "",
    "service.getState": "<int>3</int>",
    "service.getVersion": "<string>1</string>" + "<int>1</int>" * 6,
    "device.scanResult": f"<int>1</int><int>0</int>{EMPTY_MASK}",
    **{f"{k}.getIDs": EMPTY_MASK
       for k in ("device", "group", "sensor", "sender", "senSim", "iveo")},
}
DRIVES = {0: "STOP", 1: "UP", 2: "DOWN", 7: "POS", 8: "STEPUP", 9: "STEPDOWN"}


class FakeTransport:
    """Answers like the gateway; methods in *silent*/*fault* do not/with a fault."""
    instances = []
    silent = set()
    fault = set()
    gateway_ports = None  # None: a gateway answers on every port

    def __init__(self, port=None, logger=None):
        self.port = port
        self.writes = []
        self.queue = None
        self.reader_running = False
        self.closed = False
        FakeTransport.instances.append(self)

    async def ensure_open(self):
        pass

    async def start_reader(self, queue):
        self.queue = queue
        self.reader_running = True

    async def stop_reader(self):
        self.reader_running = False

    async def shutdown(self):
        self.reader_running = False
        self.closed = True

    async def write(self, payload):
        xml = payload.decode()
        method = re.search(r"<methodName>selve\.GW\.(.*?)</methodName>", xml).group(1)
        ints = [int(i) for i in re.findall(r"<int>(-?\d+)</int>", xml)]
        self.writes.append((method, ints))
        if method in self.silent:
            return
        if self.gateway_ports is not None and self.port not in self.gateway_ports:
            return
        if method in self.fault:
            body = "<fault><array><string>err</string><int>6</int></array></fault>"
        else:
            body = (f"<array><string>selve.GW.{method}</string>"
                    f"{REPLIES.get(method, '<int>1</int>')}</array>")
        self.queue.put_nowait(f"<methodResponse>{body}</methodResponse>")


@pytest.fixture(autouse=True)
def fake_gateway(monkeypatch):
    monkeypatch.setattr(FakeTransport, "instances", [])
    monkeypatch.setattr(FakeTransport, "silent", set())
    monkeypatch.setattr(FakeTransport, "fault", set())
    monkeypatch.setattr(FakeTransport, "gateway_ports", None)
    monkeypatch.setattr(selve_mod, "SerialTransport", FakeTransport)
    monkeypatch.setattr(selve_mod, "RF_SEND_SPACING", 0.05)
    monkeypatch.setattr(selve_mod, "_RX_TX_GAP", 0)
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 0.4)
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 0.2)


@pytest.fixture
async def gw():
    s = Selve(port="/dev/a", discover=False, logger=Mock())
    s.iveoRepeatDelay = 0.05
    yield s
    await s.stopGateway()


def _drives(method="command.device"):
    """Drive names sent on air for *method*, in order."""
    index = 0 if method == "iveo.commandManual" else 1
    return [DRIVES[ints[index]] for t in FakeTransport.instances
            for m, ints in t.writes if m == method]


def _commeo(s, id=3):
    dev = SelveDevice(id, SelveTypes.DEVICE, DeviceType.SHUTTER)
    dev.communicationType = CommunicationType.COMMEO
    dev.value = 50
    s.addOrUpdateDevice(dev, SelveTypes.DEVICE)
    return dev


def _iveo(s, id=3):
    dev = IveoDevice(id, device_sub_type=DeviceType.SHUTTER)
    s.addOrUpdateDevice(dev, SelveTypes.IVEO)
    return dev


def _group(id=1):
    group = SelveGroup(id)
    group.mask = Util.multimask([3])
    return group


# --- unwanted movement ------------------------------------------------------

@pytest.mark.parametrize("reply", ["silent", "fault"])
async def test_group_drive_is_not_repeated_after_stop(gw, reply):
    setattr(FakeTransport, reply, {"command.group"})
    group = _group()
    down = asyncio.create_task(gw.moveGroupDown(group))
    await asyncio.sleep(0)
    stop = asyncio.create_task(gw.stopGroup(group))
    await asyncio.gather(down, stop)
    sent = _drives("command.group")
    assert sent.count("DOWN") == 1
    assert sent[-1] == "STOP"


async def test_group_drive_without_reply_is_repeated_if_nothing_newer(gw):
    FakeTransport.silent = {"command.group"}
    await gw.moveGroupDown(_group())
    assert _drives("command.group") == ["DOWN", "DOWN"]


async def test_iveo_stop_ends_repeats_of_the_drive(gw):
    dev = _iveo(gw)
    up = asyncio.create_task(gw.moveDeviceUp(dev))
    await asyncio.sleep(0.07)
    await asyncio.gather(up, gw.stopDevice(dev))
    sent = _drives("iveo.commandManual")
    assert "UP" in sent
    assert sent[sent.index("STOP"):] == ["STOP"] * 3
    # The superseded drive must not overwrite the result of the STOP either.
    assert dev.state is MovementState.STOPPED_OFF
    assert dev.value is None
    assert not gw._iveo_travel_tasks


async def test_iveo_drive_alone_is_still_sent_three_times(gw):
    dev = _iveo(gw)
    await gw.moveDeviceDown(dev)
    assert _drives("iveo.commandManual") == ["DOWN"] * 3
    assert dev.value == 100


async def test_iveo_repeats_of_other_actors_continue(gw):
    a, b = _iveo(gw, 1), _iveo(gw, 2)
    await asyncio.gather(gw.moveDeviceUp(a), gw.moveDeviceDown(b))
    sent = _drives("iveo.commandManual")
    assert sent.count("UP") == 3 and sent.count("DOWN") == 3


@pytest.mark.parametrize("call", [
    lambda s, d: s.moveDevicePos(d, 50),
    lambda s, d: s.moveDeviceStepUp(d, 10),
    lambda s, d: s.moveDeviceStepDown(d, 10),
    lambda s, d: s.deviceSavePos1(d),
    lambda s, d: s.deviceSavePos2(d),
])
async def test_commeo_only_commands_reject_iveo(gw, call):
    with pytest.raises(ValueError):
        await call(gw, _iveo(gw))
    assert not FakeTransport.instances


def _report(s, dev, state, value, **flags):
    dev.state, dev.value = state, value
    for name, flag in flags.items():
        setattr(dev, name, flag)
    s._note_commeo_feedback(dev.id, dev)


async def test_cover_stopped_right_after_starting_is_not_driven_again(gw):
    dev = _commeo(gw)
    await gw.moveDeviceDown(dev)
    entry = gw._commeo_pending[dev.id]
    _report(gw, dev, MovementState.DOWN_ON, 50)
    _report(gw, dev, MovementState.STOPPED_OFF, 51)  # wall switch
    assert gw._commeo_verify_outcome(dev.id, entry) == "moved"


@pytest.mark.parametrize("flag", ["obstructed", "overload", "windAlarm"])
async def test_blocked_cover_is_not_driven_again(gw, flag):
    dev = _commeo(gw)
    await gw.moveDeviceDown(dev)
    entry = gw._commeo_pending[dev.id]
    _report(gw, dev, MovementState.STOPPED_OFF, 50, **{flag: True})
    assert gw._commeo_verify_outcome(dev.id, entry) == "blocked"
    gw._schedule_commeo_retry(dev.id, 0)
    assert not gw._commeo_retry_tasks
    assert dev.id not in gw._commeo_pending


async def test_lost_command_still_counts_as_stuck(gw):
    dev = _commeo(gw)
    await gw.moveDeviceDown(dev)
    entry = gw._commeo_pending[dev.id]
    _report(gw, dev, MovementState.STOPPED_OFF, 50)
    assert gw._commeo_verify_outcome(dev.id, entry) == "stuck"


async def test_stop_does_not_wait_for_an_unanswered_command(gw, monkeypatch):
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 5.0)
    FakeTransport.silent = {"device.getInfo"}
    dev = _commeo(gw)
    query = asyncio.create_task(gw.deviceGetInfo(3))
    await asyncio.sleep(0.02)
    start = time.monotonic()
    await gw.stopDevice(dev)
    while not _drives():
        assert time.monotonic() - start < 0.3
        await asyncio.sleep(0.005)
    await query


async def test_step_parameter_is_the_angle_in_degrees(gw):
    """Spec 9.1.2: 1 = 1 degree ... 360 = 360 degrees."""
    await gw.moveDeviceStepUp(_commeo(gw), 10)
    await asyncio.sleep(0.05)
    sent = [i for t in FakeTransport.instances for m, i in t.writes if m == "command.device"]
    assert sent == [[3, 8, 1, 10]]


async def test_restarted_poll_can_still_be_stopped(gw):
    gw._start_movement_polling(3)
    await asyncio.sleep(0)
    gw._start_movement_polling(3)
    await asyncio.sleep(0.01)
    task = gw._movement_tasks[3]
    gw._stop_movement_polling(3)
    await asyncio.sleep(0)
    assert task.done()


# --- connection -------------------------------------------------------------

async def test_nothing_is_sent_after_stop_gateway(gw):
    dev = _commeo(gw)
    await gw.moveDeviceDown(dev)
    gw._schedule_commeo_retry(dev.id, 0)
    gw._start_iveo_travel_timer(1)
    tasks = [*gw._movement_tasks.values(), *gw._commeo_retry_tasks,
             *gw._iveo_travel_tasks.values()]
    assert len(tasks) == 3
    await gw.stopGateway()
    assert all(t.done() for t in tasks)
    await gw.moveDeviceUp(dev)
    assert await gw.deviceGetInfo(3) is False
    assert gw._tx_task is None
    assert len(FakeTransport.instances) == 1
    assert FakeTransport.instances[0].closed


async def test_setup_works_again_after_stop_gateway(gw):
    await gw.stopGateway()
    await gw.setup(discover=True)
    assert gw.connected


async def test_stop_gateway_releases_waiting_callers(gw, monkeypatch):
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 10)
    FakeTransport.silent = {"device.getInfo"}
    query = asyncio.create_task(gw.deviceGetInfo(3))
    await asyncio.sleep(0.05)
    await gw.stopGateway()
    assert await asyncio.wait_for(query, 1) is False


async def test_cancelled_stop_worker_stays_cancelled(gw):
    await gw.startWorker()

    async def stubborn():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
    gw._tx_task.cancel()
    gw._tx_task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    stop = asyncio.create_task(gw.stopWorker())
    await asyncio.sleep(0.02)
    stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop


async def test_failed_discovery_reports_cleans_up_and_restores_events(gw, monkeypatch):
    scan = Mock(return_value=[SimpleNamespace(device="/dev/zigbee")])
    monkeypatch.setattr(selve_mod, "_comports", scan)
    FakeTransport.fault = {"device.getIDs"}
    with pytest.raises(CommunicationError):
        await gw.setup(discover=True)
    scan.assert_not_called()
    assert all(t.closed and not t.reader_running for t in FakeTransport.instances)
    events = [i for t in FakeTransport.instances for m, i in t.writes if m == "param.setEvent"]
    assert events[-1] == [1, 1, 1, 1, 1]


async def test_gateway_still_starting_up_is_an_error_not_an_empty_list(gw, monkeypatch):
    monkeypatch.setitem(REPLIES, "service.getState", "<int>2</int>")
    with pytest.raises(CommunicationError):
        await gw.setup(discover=True)


async def test_rebuilding_the_transport_closes_the_old_one(gw):
    await gw._build_transport("/dev/a")
    await gw._build_transport("/dev/b")
    assert FakeTransport.instances[0].closed


async def test_recover_only_accepts_a_port_with_a_gateway(gw, monkeypatch):
    real_open = FakeTransport.ensure_open

    async def ensure_open(self):
        if self.port == "/dev/a":
            raise OSError("gone")
        await real_open(self)
    monkeypatch.setattr(FakeTransport, "ensure_open", ensure_open)
    monkeypatch.setattr(FakeTransport, "gateway_ports", {"/dev/selve"})
    monkeypatch.setattr(selve_mod, "_comports", lambda: [
        SimpleNamespace(device="/dev/zigbee"), SimpleNamespace(device="/dev/selve")])
    monkeypatch.setattr(selve_mod.asyncio, "sleep", AsyncMock())
    gw.rxQ = asyncio.Queue()
    answers = gw._transport_answers_ping
    gw._transport_answers_ping = lambda: answers(timeout=0.05)
    await gw.recover()
    assert gw._port == "/dev/selve"
    assert gw._transport.queue is gw.rxQ
    assert [t.closed for t in FakeTransport.instances] == [True, True, False]


async def test_abandoned_command_is_not_sent_late(gw):
    FakeTransport.silent = {"device.getInfo"}
    dev = _commeo(gw)
    slow = [asyncio.create_task(gw._executeCommandSyncWithResponse(
        selve_mod.DeviceGetInfo(i))) for i in range(3)]
    await asyncio.sleep(0)
    step = CommandDriveStepUp(dev.id, DeviceCommandType.MANUAL, 5)
    assert await gw._executeCommandSyncWithResponse(step) is False
    await asyncio.gather(*slow)
    await asyncio.sleep(0.3)
    assert _drives() == []


async def test_teach_and_scan_results_reach_the_caller(gw):
    result = await gw.scanResult()
    assert result.scanState.name == "RUN"
    assert len([1 for t in FakeTransport.instances for m, _ in t.writes
                if m == "device.scanResult"]) == 1


async def test_iveo_teach_is_never_repeated(gw):
    """A second teach telegram would unpair the motor again."""
    FakeTransport.silent = {"iveo.commandTeach"}
    assert await gw.iveoTeach(1) is False
    assert len([1 for t in FakeTransport.instances for m, _ in t.writes
                if m == "iveo.commandTeach"]) == 1


async def test_reader_survives_a_failing_reopen(monkeypatch):
    from selve.util import serial_transport
    monkeypatch.setattr(serial_transport, "_IDLE_TIMEOUT", 0.01)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(serial_transport.asyncio, "sleep",
                        lambda delay: real_sleep(min(delay, 0.01)))
    transport = serial_transport.SerialTransport("/dev/a", logger=Mock())
    opens = []

    async def ensure_open():
        opens.append(1)
        if len(opens) == 3:
            raise OSError("gone")
        transport._reader = asyncio.StreamReader()
    transport.ensure_open = ensure_open
    await transport.start_reader(asyncio.Queue())
    await real_sleep(0.2)
    assert len(opens) > 4
    assert not transport._reader_task.done()
    await transport.stop_reader()


# --- findings of the acceptance review ----------------------------------------

async def test_stop_is_sent_even_if_its_caller_gave_up(gw):
    """A late STOP is harmless, a lost one is not."""
    real_send = gw._sendCommandToGateway

    async def slow_send(command):
        if command.method_name == "selve.GW.device.getInfo":
            await asyncio.sleep(1)  # e.g. recover() inside the TX loop
        await real_send(command)
    gw._sendCommandToGateway = slow_send
    other = _commeo(gw, 5)
    query = asyncio.create_task(gw._executeCommandSyncWithResponse(selve_mod.DeviceGetInfo(1)))
    await asyncio.sleep(0.01)
    stop = asyncio.create_task(gw.stopGroup(_group()))
    await asyncio.sleep(0.06)
    await gw.moveDeviceUp(other)
    await asyncio.gather(query, stop)
    await asyncio.sleep(0.5)
    assert "STOP" in _drives("command.group")


async def test_second_stop_does_not_wait_either(gw, monkeypatch):
    monkeypatch.setattr(selve_mod, "_TX_REPLY_WAIT", 5.0)
    monkeypatch.setattr(selve_mod, "_REPLY_TIMEOUT", 2.0)
    FakeTransport.silent = {"device.getInfo"}
    queries = [asyncio.create_task(gw._executeCommandSyncWithResponse(selve_mod.DeviceGetInfo(1)))]
    await asyncio.sleep(0.02)
    for id in (3, 4):
        await gw._enqueue(selve_mod.CommandStop(id, DeviceCommandType.MANUAL), None)
        queries.append(asyncio.create_task(
            gw._executeCommandSyncWithResponse(selve_mod.DeviceGetInfo(id))))
        await asyncio.sleep(0)
    await asyncio.sleep(0.5)
    assert _drives() == ["STOP", "STOP"]
    await asyncio.gather(*queries)


async def test_drive_of_another_cover_does_not_suppress_the_group_repeat(gw):
    FakeTransport.silent = {"command.group"}
    group = _group()  # member: 3
    gw.addOrUpdateDevice(group, SelveTypes.GROUP)
    down = asyncio.create_task(gw.moveGroupDown(group))
    await asyncio.sleep(0)
    await gw.moveDeviceUp(_commeo(gw, 5))
    await down
    assert _drives("command.group") == ["DOWN", "DOWN"]


async def test_stop_of_a_member_suppresses_the_group_repeat(gw):
    FakeTransport.silent = {"command.group"}
    group = _group()
    gw.addOrUpdateDevice(group, SelveTypes.GROUP)
    down = asyncio.create_task(gw.moveGroupDown(group))
    await asyncio.sleep(0.1)
    await gw.stopDevice(_commeo(gw, 3))
    await down
    assert _drives("command.group") == ["DOWN"]


async def test_unreadable_group_mask_does_not_prevent_the_stop(gw):
    group = _group()
    group.mask = "!!notb64"
    gw.addOrUpdateDevice(group, SelveTypes.GROUP)
    assert (await gw.executeCommandSyncWithResponse(
        selve_mod.CommandStopGroup(group.id, DeviceCommandType.MANUAL))).executed
    assert _drives("command.group") == ["STOP"]
