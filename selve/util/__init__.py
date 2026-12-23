import base64
import logging
from xml.sax.saxutils import escape
from selve.util.protocol import *

_LOGGER = logging.getLogger(__name__)

class Command():
    def __init__(self, method_name, parameters = []) -> None:
        self.method_name = method_name
        self.parameters = parameters

    def serializeToXML(self):
            xmlstr = "<methodCall>"
            xmlstr += "<methodName>"+self.method_name+"</methodName>"
            if (len(self.parameters) > 0):
                xmlstr += "<array>"
                for typ, val in self.parameters:
                    if typ == ParameterType.STRING:
                        val = escape(str(val))
                    xmlstr+="<{0}>{1}</{0}>".format(typ.value, val)
                xmlstr += "</array>"
            xmlstr+= "</methodCall>"
            return xmlstr.encode('utf-8')


class GatewayCommand(Command):

    def __init__(self, method_name, parameters = []):
         super().__init__("selve.GW." + method_name.value, parameters)

class CommandSingle(Command):

    def __init__(self, method_name, iveoID):
        super().__init__(method_name, [(ParameterType.INT, iveoID)])

class CommandMask(Command):

    def __init__(self, method_name, mask, command):
        super().__init__(method_name, [(ParameterType.BASE64, mask), (ParameterType.INT, command.value)])


class MethodResponse:

    def __init__(self, name, parameters):
        self.name = name
        # Several subclasses overwrite self.name with the *device* name, so
        # request/response matching needs its own untouched copy.
        self.method_name = name
        self.parameters = parameters

class CommeoDeviceEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.name = parameters[0][1] if parameters[0][1] else ""
        self.id = int(parameters[1][1])
        self.actorState = Util.toEnum(MovementState, parameters[2][1], MovementState.UNKOWN)
        self.value = Util.valueToPercentage(int(parameters[3][1]))
        self.targetValue = Util.valueToPercentage(int(parameters[4][1]))

        bArr = Util.intToBoolarray(int(parameters[5][1]))
        self.unreachable = bArr[0]
        self.overload = bArr[1]
        self.obstructed = bArr[2]
        self.alarm = bArr[3]
        self.lostSensor = bArr[4]
        self.automaticMode = bArr[5]
        self.gatewayNotLearned = bArr[6]
        self.windAlarm = bArr[7]
        self.rainAlarm = bArr[8]
        self.freezingAlarm = bArr[9]
        self.dayMode = Util.toEnum(DayMode, parameters[6][1], DayMode.UNKOWN)
        self.deviceType = Util.toEnum(DeviceType, parameters[7][1], DeviceType.UNKNOWN)

class LogEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.logCode = str(parameters[0][1])
        self.logStamp = str(parameters[1][1])
        self.logValue = str(parameters[2][1])
        self.logDescription = str(parameters[3][1])
        self.logType = Util.toEnum(LogType, parameters[4][1], LogType.INFO)

class DutyCycleResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.mode = Util.toEnum(DutyMode, parameters[0][1], None)
        self.traffic = int(parameters[1][1])

class SensorEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.id = int(parameters[0][1])
        self.windDigital = Util.toEnum(windDigital, parameters[1][1], windDigital.NONE)
        self.rainDigital = Util.toEnum(rainDigital, parameters[2][1], rainDigital.NONE)
        self.tempDigital = Util.toEnum(tempDigital, parameters[3][1], tempDigital.NONE)
        self.lightDigital = Util.toEnum(lightDigital, parameters[4][1], lightDigital.NONE)
        self.sensorState = Util.toEnum(SensorState, parameters[5][1], SensorState.INVALID)
        self.tempAnalog = int(parameters[6][1])
        self.windAnalog = int(parameters[7][1])
        self.sun1Analog = int(parameters[8][1])
        self.dayLightAnalog = int(parameters[9][1])
        self.sun2Analog = int(parameters[10][1])
        self.sun3Analog = int(parameters[11][1])

class SenderEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.senderName = str(parameters[0][1])
        self.id = int(parameters[1][1])
        self.event = Util.toEnum(senderEvents, parameters[2][1], senderEvents.UNKNOWN)

class ErrorResponse:
    def __init__(self, message, code):
        self.message = message
        self.code = code


class Util():
    @classmethod
    def singlemask(self, id):
        #Obtains a base64 encoded to modify just one index
        mask =  64 * [0]
        mask[self._mask_position(id)] = 1
        bitstring = "".join(str(x) for x in mask)
        return base64.b64encode(self.bitstring_to_bytes(bitstring)).decode('utf8')

    @classmethod
    def multimask(self, ids):
        mask = 64 * [0]
        if isinstance(ids, dict):
            # {id: flag}: only ids whose flag is truthy are part of the mask
            ids = [k for k, v in ids.items() if v]
        for id in ids:
            mask[self._mask_position(id)] = 1
        bitstring = "".join(str(x) for x in mask)
        return base64.b64encode(self.bitstring_to_bytes(bitstring)).decode('utf8')

    @classmethod
    def _mask_position(self, id):
        id = int(id)
        if not 0 <= id <= 63:
            # -1 would silently address actor 63
            raise ValueError("Id %d is outside of 0 to 63" % id)
        return (id // 8) * 8 + 7 - (id % 8)

    @classmethod
    def bitstring_to_bytes(self, s):
        return int(s, 2).to_bytes(len(s) // 8, byteorder='big')

    @classmethod
    def b64bytes_to_bitlist(self, b):
        byts = base64.b64decode(b)
        return [bool(int(value)) for value in list(''.join([bin(by).lstrip('0b').zfill(8)[::-1] for by in byts]))]

    @classmethod
    def b64bytes_to_bitobject(self, b):
        byts = base64.b64decode(b)
        out = {}
        for i in range(len(byts)*8):
            out[i] = self.access_bit(byts,i)
        return out

    @classmethod
    def access_bit(self, data, num):
        base = int(num // 8)
        shift = int(num % 8)
        return (data[base] >> shift) & 0x1


    @classmethod
    def b64_mask_to_list(self, b):
        return self.true_in_list(self.b64bytes_to_bitlist(b))


    @classmethod
    def true_in_list(self, l):
        return [i for i,v in enumerate(l) if v]

    @classmethod
    def toBool(self, value):
        """Interpret a gateway response parameter as a boolean.

        Response parameters arrive as raw strings from the XML parser, so a
        plain bool() call returns True for the string "0" as well — every
        "did it work?" check in this library silently always said yes.
        """
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("", "0", "false", "no"):
                return False
            if v in ("1", "true", "yes"):
                return True
            try:
                return int(v) != 0
            except ValueError:
                return True  # non-empty, non-numeric: treat as set
        return bool(value)

    # Gateway sentinel for "position unknown" (spec: value 0x8000). Naively
    # converted it lands on exactly 50% and overwrites a correct position
    # with a phantom value; callers must treat None as "keep previous value".
    UNKNOWN_POSITION_RAW = 0x8000

    @classmethod
    def valueToPercentage(self, value):
        raw = int(value)
        if raw == self.UNKNOWN_POSITION_RAW:
            return None
        return round((raw / 65535)*100)
    @classmethod
    def valueToDegrees(self, value):
        return int((int(value) / 65535)*360)

    @classmethod
    def percentageToValue(self, perc):
        raw = round((65535/100)*(int(perc)))
        # 0x8000 means "unknown" on the wire, never emit it as a real position
        return self.UNKNOWN_POSITION_RAW - 1 if raw == self.UNKNOWN_POSITION_RAW else raw
    @classmethod
    def degreesToValue(self, perc):
        return int((65535/360)*(int(perc)))

    @classmethod
    def toEnum(self, enum_class, raw, default):
        """Convert a raw response value to an enum member.

        Newer firmware may report values this library does not know yet;
        raising there would drop the whole response, so fall back to default.
        """
        try:
            return enum_class(int(raw))
        except (ValueError, TypeError):
            _LOGGER.debug("Unknown %s value %r, using %s", enum_class.__name__, raw, default)
            return default

    # Spec 1.2: strings must not contain these; names are at most 23 bytes UTF-8
    LABEL_FORBIDDEN_CHARS = "&<>\"'"
    LABEL_MAX_BYTES = 23

    @classmethod
    def checkLabel(self, name):
        """Return name if it is a valid gateway label, else raise ValueError."""
        name = str(name)
        bad = [c for c in self.LABEL_FORBIDDEN_CHARS if c in name]
        if bad:
            raise ValueError("Label %r contains characters the gateway does not allow: %s"
                             % (name, " ".join(bad)))
        if len(name.encode("utf-8")) > self.LABEL_MAX_BYTES:
            raise ValueError("Label %r is longer than %d bytes in UTF-8"
                             % (name, self.LABEL_MAX_BYTES))
        return name

    @classmethod
    def intToBoolarray(self, value):
        return [bool(value & (1<<n)) for n in range(10)]

from enum import Enum

class CommeoServiceCommand(Enum):
    PING = "service.ping"
    GETSTATE = "service.getState"
    GETVERSION = "service.getVersion"
    RESET = "service.reset"
    FACTORYRESET = "service.factoryReset"
    SETLED = "service.setLED"
    GETLED = "service.getLED"

class CommeoParamCommand(Enum):
    SETFORWARD = "param.setForward"
    GETFORWARD = "param.getForward"
    SETEVENT = "param.setEvent"
    GETEVENT = "param.getEvent"
    SETDUTY = "param.setDuty"
    GETDUTY = "param.getDuty"
    SETRF = "param.setRF"
    GETRF = "param.getRF"
    GETTEMPERATURE = "param.getTemperature"

class CommeoDeviceCommand(Enum):
    SCANSTART = "device.scanStart"
    SCANSTOP = "device.scanStop"
    SCANRESULT = "device.scanResult"
    SAVE = "device.save"
    GETIDS = "device.getIDs"
    GETINFO = "device.getInfo"
    GETVALUES = "device.getValues"
    SETFUNCTION = "device.setFunction"
    SETLABEL = "device.setLabel"
    SETTYPE = "device.setType"
    DELETE = "device.delete"
    WRITEMANUAL = "device.writeManual"

class CommeoSensorCommand(Enum):
    TEACHSTART = "sensor.teachStart"
    TEACHSTOP = "sensor.teachStop"
    TEACHRESULT = "sensor.teachResult"
    GETIDS = "sensor.getIDs"
    GETINFO = "sensor.getInfo"
    GETVALUES = "sensor.getValues"
    SETLABEL = "sensor.setLabel"
    DELETE = "sensor.delete"
    WRITEMANUAL = "sensor.writeManual"

class CommeoSenSimCommand(Enum):
    STORE = "senSim.store"
    DELETE = "senSim.delete"
    GETCONFIG = "senSim.getConfig"
    SETCONFIG = "senSim.setConfig"
    SETLABEL = "senSim.setLabel"
    SETVALUES = "senSim.setValues"
    GETVALUES = "senSim.getValues"
    GETIDS = "senSim.getIDs"
    FACTORY = "senSim.factory"
    DRIVE = "senSim.drive"
    SETTEST = "senSim.setTest"
    GETTEST = "senSim.getTest"

class CommeoSenderCommand(Enum):
    TEACHSTART = "sender.teachStart"
    TEACHSTOP = "sender.teachStop"
    TEACHRESULT = "sender.teachResult"
    GETIDS = "sender.getIDs"
    GETINFO = "sender.getInfo"
    GETVALUES = "sender.getValues"
    SETLABEL = "sender.setLabel"
    DELETE = "sender.delete"
    WRITEMANUAL = "sender.writeManual"

class CommeoGroupCommand(Enum):
    READ = "group.read"
    WRITE = "group.write"
    GETIDS = "group.getIDs"
    DELETE = "group.delete"

class CommeoCommandCommand(Enum):
    DEVICE = "command.device"
    GROUP = "command.group"
    GROUPMAN = "command.groupMan"
    RESULT = "command.result"

class CommeoEventCommand(Enum):
    DEVICE = "event.device"
    SENSOR = "event.sensor"
    SENDER = "event.sender"
    LOG = "event.log"
    DUTYCYCLE = "event.dutyCycle"

class IveoCommand(Enum):
    FACTORY = "iveo.factory"
    SETCONFIG = "iveo.setConfig"
    GETCONFIG = "iveo.getConfig"
    GETIDS = "iveo.getIDs"
    SETREPEATER = "iveo.setRepeater"
    GETREPEATER = "iveo.getRepeater"
    SETLABEL = "iveo.setLabel"
    TEACH = "iveo.commandTeach"
    LEARN = "iveo.commandLearn"
    MANUAL = "iveo.commandManual"
    AUTOMATIC = "iveo.commandAutomatic"
    RESULT = "iveo.commandResult"


class CommeoFirmwareCommand(Enum):
    UPDATE = "firmware.update"
    GETVERSION = "firmware.getVersion"


class CommandType(Enum):
    def __getattr__(self, item):
        if item != '_value_':
            return getattr(self.value, item).value
        raise AttributeError
    SERVICE = CommeoServiceCommand
    PARAM = CommeoParamCommand
    DEVICE = CommeoDeviceCommand
    SENSOR = CommeoSensorCommand
    SENSIM = CommeoSenSimCommand
    SENDER = CommeoSenderCommand
    GROUP = CommeoGroupCommand
    COMMAND = CommeoCommandCommand
    EVENT = CommeoEventCommand
    IVEO = IveoCommand
    FIRMWARE = CommeoFirmwareCommand

### Responses

class ResponseTypes(Enum):
    COMMANDRESULT = "selve.gw.command.result"