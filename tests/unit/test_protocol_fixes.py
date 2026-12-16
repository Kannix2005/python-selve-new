"""Protocol conformance tests (spec: selve XML interface, USB-RF gateway)."""
import pytest

from selve.util import Util
from selve.util.protocol import *
from selve.commands.sender import *
from selve.commands.senSim import *
from selve.commands.param import *
from selve.commands.iveo import *
from selve.commands.device import *
from selve.commands.sensor import *
from selve.commands.group import *
from selve.commands.command import *
from selve.commands.event import *
from selve.util import (CommeoDeviceEventResponse, LogEventResponse,
                        SensorEventResponse, SenderEventResponse)


def P(*vals):
    """Build a parameter list as the parser hands it over."""
    return [(ParameterType.STRING if isinstance(v, str) else ParameterType.INT, v) for v in vals]


def xml(cmd):
    return cmd.serializeToXML().decode()


def test_sender_teach_result_indices():
    # spec: int state, int timeLeft, int senderId, string name, int event
    # regrouped by the parser: [name, state, timeLeft, id, event]
    r = SenderTeachResultResponse("selve.GW.sender.teachResult", P("Remote", 2, 120, 5, 7))
    assert r.name == "Remote"
    assert r.teachState == TeachState.END_SUCCESS
    assert r.timeLeft == 120
    assert r.senderId == 5
    assert r.senderEvent == senderEvents.SAVEPOS2


def test_sensim_drive_sends_enum_value_and_plain_int():
    assert "<int>5</int>" in xml(SenSimDrive(1, SenSimCommandType.POSITION_2))
    assert "<int>2</int></array>" in xml(SenSimDrive(1, 2))


def test_param_set_event_sends_ints():
    x = xml(ParamSetEvent(True, False, True, False, True))
    assert "True" not in x and "False" not in x
    assert x.count("<int>1</int>") == 3 and x.count("<int>0</int>") == 2


def test_iveo_activity_bool_handling():
    assert Util.toBool(IveoGetConfigResponse("n", P("name", 1, 0, 2)).activity) is False
    assert IveoGetConfigResponse("n", P("name", 1, 1, 2)).activity is True
    x = xml(IveoSetConfig(1, True, DeviceType.SHUTTER))
    assert "True" not in x and "<int>1</int><int>1</int>" in x
    assert "<int>0</int>" in xml(IveoSetConfig(1, False, DeviceType.SHUTTER))
    assert "True" not in xml(SenSimSetTest(1, True))
    assert xml(SenSimSetTest(1, False)).count("<int>0</int>") == 1


def test_percentage_round_trip_all_values():
    for p in range(101):
        raw = Util.percentageToValue(p)
        assert raw != Util.UNKNOWN_POSITION_RAW
        assert 0 <= raw <= 65535
        assert Util.valueToPercentage(raw) == p
    assert Util.percentageToValue(0) == 0
    assert Util.percentageToValue(100) == 65535
    assert Util.valueToPercentage(0x8000) is None


@pytest.mark.parametrize("bad", ["a&b", "a<b", "a>b", 'a"b', "a'b"])
def test_label_forbidden_chars(bad):
    with pytest.raises(ValueError):
        Util.checkLabel(bad)


def test_label_length_is_bytes():
    assert Util.checkLabel("x" * 23) == "x" * 23
    with pytest.raises(ValueError, match="23"):
        Util.checkLabel("x" * 24)
    with pytest.raises(ValueError):
        Util.checkLabel("ä" * 12)  # 24 bytes in UTF-8
    assert Util.checkLabel("ä" * 11) == "ä" * 11


LABEL_CTORS = [
    lambda n: DeviceSetLabel(1, n),
    lambda n: DeviceWriteManual(1, 0xA00000, n, DeviceType.SHUTTER),
    lambda n: SensorSetLabel(1, n),
    lambda n: SensorWriteManual(1, 0xD80000, n),
    lambda n: SenSimSetLabel(1, n),
    lambda n: SenderSetLabel(1, n),
    lambda n: SenderWriteManual(1, 0x800000, 0, 0, n),
    lambda n: GroupWrite(1, [1], n),
    lambda n: IveoSetLabel(1, n),
]


@pytest.mark.parametrize("ctor", LABEL_CTORS)
def test_every_label_command_validates(ctor):
    ctor("ok name")
    with pytest.raises(ValueError):
        ctor("a&b")
    with pytest.raises(ValueError):
        ctor("x" * 24)


def test_serialize_escapes_strings():
    cmd = Command("selve.GW.x", [(ParameterType.STRING, "a&b<c>")])
    assert b"<string>a&amp;b&lt;c&gt;</string>" in cmd.serializeToXML()


def test_unknown_enum_values_do_not_raise():
    # DeviceGetInfo / DeviceGetValues
    DeviceGetInfoResponse("n", P("name", 1, 5, 99, 1))
    r = DeviceGetValuesResponse("n", P("name", 1, 77, 100, 100, 0, 77))
    assert r.movementState == MovementState.UNKOWN and r.dayMode == DayMode.UNKOWN
    ev = CommeoDeviceEventResponse("n", P("name", 1, 3, 100, 100, 0, 77, 99))
    assert ev.deviceType == DeviceType.UNKNOWN and ev.dayMode == DayMode.UNKOWN
    assert LogEventResponse("n", P("c", "s", "v", "d", 9)).logType == LogType.INFO
    se = SensorEventResponse("n", P(1, 9, 9, 9, 9, 9, 0, 0, 0, 0, 0, 0))
    assert se.windDigital == windDigital.NONE and se.sensorState == SensorState.INVALID
    assert SenderEventResponse("n", P("s", 1, 99)).event == senderEvents.UNKNOWN
    assert SenderGetValuesResponse("n", P(1, 99)).lastEvent == senderEvents.UNKNOWN
    assert SenderTeachResultResponse("n", P("x", 0, 0, -1, 99)).senderEvent == senderEvents.UNKNOWN
    assert SensorGetValuesResponse("n", P(1, 9, 9, 9, 9, 9, 0, 0, 0, 0, 0, 0)).lightDigital == lightDigital.NONE
    assert SenSimGetValuesResponse("n", P(1, 9, 9, 9, 9, 0, 0, 0, 0, 0, 0)).tempDigital == tempDigital.NONE
    assert IveoGetConfigResponse("n", P("name", 1, 1, 99)).deviceType == DeviceType.UNKNOWN


def test_to_enum_helper():
    assert Util.toEnum(DeviceType, "3", DeviceType.UNKNOWN) == DeviceType.AWNING
    assert Util.toEnum(DeviceType, 999, DeviceType.UNKNOWN) == DeviceType.UNKNOWN
    assert Util.toEnum(DeviceType, "x", DeviceType.UNKNOWN) == DeviceType.UNKNOWN


def test_multimask_dict_respects_false():
    assert Util.multimask({2: False}) == Util.multimask([])
    assert Util.multimask({0: True, 2: False, 3: True}) == Util.multimask([0, 3])
    assert Util.multimask([1, 4]) == Util.multimask({1: True, 4: True})
    assert Util.multimask({1: 1, 2: 0}) == Util.multimask([1])


def test_command_result_failed_ids():
    mask = Util.multimask([1])
    r = CommandResultResponse("n", [(ParameterType.INT, 1), (ParameterType.INT, 1), (ParameterType.INT, 0),
                                    (ParameterType.BASE64, mask), (ParameterType.BASE64, Util.multimask([2, 3]))])
    assert r.successIds == [1]
    assert r.failedIds == [2, 3]
