from selve.util import *


class ParamSetForward(GatewayCommand):
    def __init__(self, on: bool):
        super().__init__(CommeoParamCommand.SETFORWARD, [(ParameterType.INT, 1 if on else 0)])


class ParamGetForward(GatewayCommand):
    def __init__(self):
        super().__init__(CommeoParamCommand.GETFORWARD)


class ParamSetEvent(GatewayCommand):
    def __init__(self, EventDevice: bool, EventSensor: bool, EventSender: bool, Logging: bool, EventDuty: bool):
        super().__init__(CommeoParamCommand.SETEVENT,
                         [(ParameterType.INT, 1 if EventDevice else 0), (ParameterType.INT, 1 if EventSensor else 0),
                          (ParameterType.INT, 1 if EventSender else 0), (ParameterType.INT, 1 if Logging else 0),
                          (ParameterType.INT, 1 if EventDuty else 0)])


class ParamGetEvent(GatewayCommand):
    def __init__(self):
        super().__init__(CommeoParamCommand.GETEVENT)


class ParamGetDuty(GatewayCommand):
    def __init__(self):
        super().__init__(CommeoParamCommand.GETDUTY)


class ParamGetRf(GatewayCommand):
    def __init__(self):
        super().__init__(CommeoParamCommand.GETRF)


class ParamSetForwardResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.executed = Util.toBool(parameters[0][1])


class ParamGetForwardResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.forwarding = Util.toEnum(Forwarding, parameters[0][1], None)


class ParamSetEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.executed = Util.toBool(parameters[0][1])


class ParamGetEventResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.eventDevice = Util.toBool(parameters[0][1])
        self.eventSensor = Util.toBool(parameters[1][1])
        self.eventSender = Util.toBool(parameters[2][1])
        self.eventLogging = Util.toBool(parameters[3][1])
        self.eventDuty = Util.toBool(parameters[4][1])


class ParamGetDutyResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.dutyMode = Util.toEnum(DutyMode, parameters[0][1], None)
        self.rfTraffic = int(parameters[1][1])


class ParamGetRfResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.netAddress = int(parameters[0][1])
        self.resetCount = int(parameters[1][1])
        self.rfBaseId = int(parameters[2][1])
        self.sensorNetAddress = int(parameters[3][1])
        self.rfSensorId = int(parameters[4][1])
        self.iveoResetCount = int(parameters[5][1])
        self.rfIveoId = int(parameters[6][1])


class ParamSetDuty(GatewayCommand):
    def __init__(self, mode: int):
        super().__init__(CommeoParamCommand.SETDUTY, [(ParameterType.INT, mode)])


class ParamSetDutyResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.executed = Util.toBool(parameters[0][1])


class ParamSetRf(GatewayCommand):
    def __init__(self, netAddress: int, resetCount: int):
        super().__init__(CommeoParamCommand.SETRF, [(ParameterType.INT, netAddress), (ParameterType.INT, resetCount)])


class ParamSetRfResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.executed = Util.toBool(parameters[0][1])


class ParamGetTemperature(GatewayCommand):
    def __init__(self):
        super().__init__(CommeoParamCommand.GETTEMPERATURE)


class ParamGetTemperatureResponse(MethodResponse):
    def __init__(self, name, parameters):
        super().__init__(name, parameters)
        self.temperature = int(parameters[0][1])
