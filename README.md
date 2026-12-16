# python-selve-new

[![PyPI version](https://badge.fury.io/py/python-selve-new.svg)](https://pypi.org/project/python-selve-new/)
[![License: GPL v2+](https://img.shields.io/badge/License-GPL%20v2%2B-blue.svg)](https://www.gnu.org/licenses/gpl-2.0)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)

Python library for interfacing with Selve devices (roller shutters, awnings, blinds) via the USB-RF Gateway. This is a complete rewrite of the original library with improved async support, comprehensive testing, and production-ready stability.

## Description

This library provides a Python interface to control Selve devices through their USB-RF Gateway. It implements the complete Selve protocol for communication with:

- **Devices**: Roller shutters, awnings, and blinds with individual or group control
- **Sensors**: Temperature, wind, and light sensors for automated control
- **Iveo Controllers**: Wall-mounted and remote controllers
- **Transmitters**: RF transmitters for integration with other systems

The library features full async/await support, automatic device discovery, event handling, and robust error recovery. It's designed for integration into home automation systems like Home Assistant.

## Features

- **Async Architecture**: Built on asyncio for non-blocking operation
- **Auto-Discovery**: Automatically finds USB-RF Gateway and configured devices
- **Device Management**: Control individual devices or groups
- **Position Control**: Precise positioning with percentage-based commands
- **Event System**: Subscribe to device state changes and sensor readings
- **Error Handling**: Robust error recovery and connection management
- **Comprehensive API**: Full coverage of Selve protocol commands
- **Type Safety**: Fully typed for better IDE support and fewer errors
- **Well Tested**: extensive unit and integration test suite

### Supported Device Types

- Roller shutters (Commeo, Iveo)
- Awnings
- Venetian blinds
- Group controls
- senSim sensors (wind, sun, temperature)
- Iveo remote controllers
- RF transmitters

## Installation

```bash
pip install python-selve-new
```

## Usage

### Basic Example

```python
import asyncio
from selve import Selve, SelveTypes

async def main():
    # Find the gateway, connect and read all known devices
    gateway = Selve(port="/dev/ttyUSB0")  # port=None searches all serial ports
    await gateway.setup(discover=True)

    for device in gateway.devices[SelveTypes.DEVICE.value].values():
        print(device.id, device.name, device.state, device.value)

    cover = gateway.getDevice(0, SelveTypes.DEVICE)
    if cover is not None:
        await gateway.moveDeviceDown(cover)
        await asyncio.sleep(5)
        await gateway.stopDevice(cover)

    # Stop all tasks and close the port
    await gateway.stopGateway()

asyncio.run(main())
```

### State Changes and Events

```python
def on_change(device):
    """Called when a device changed; None means "refresh everything"."""
    if device is not None:
        print(device.id, device.state, device.value)

def on_event(event):
    """Called for every gateway event (device, sensor, sender, log, duty cycle)."""
    print(type(event).__name__)

gateway.register_callback(on_change)
gateway.register_event_callback(on_event)
```

### Device Control Methods

Positions are percentages: 0 = open, 100 = closed.

```python
await gateway.moveDeviceUp(device)
await gateway.moveDeviceDown(device)
await gateway.stopDevice(device)
await gateway.moveDevicePos1(device)          # stored intermediate positions
await gateway.moveDevicePos2(device)
await gateway.moveDevicePos(device, 50)       # Commeo only
await gateway.moveDeviceStepUp(device, 10)    # Commeo only, degrees
await gateway.moveDeviceStepDown(device, 10)

group = gateway.getDevice(0, SelveTypes.GROUP)
await gateway.moveGroupUp(group)
await gateway.moveGroupDown(group)
await gateway.stopGroup(group)
```

### Gateway & Firmware Methods

```python
# Firmware
version = await gateway.firmwareGetVersion()  # Gateway firmware version

# Gateway parameters
await gateway.setDuty(mode)         # Set duty cycle mode
await gateway.setRF(netAddress, resetCount)  # Set RF network address and reset count
temp = await gateway.getTemperature() # Internal gateway temperature
```

## Home Assistant Integration

This library is used by the [homeassistant-selve](https://github.com/Kannix2005/homeassistant-selve) integration to provide native Selve device support in Home Assistant.

**Features in Home Assistant:**
- Automatic device discovery
- Cover entities for shutters, awnings, and blinds
- Position control with slider
- Sensor entities for environmental data
- Group control support
- Event-driven updates

To use in Home Assistant, install the custom integration:

1. Install via HACS (recommended) or manually copy the integration
2. Restart Home Assistant
3. Add the integration "Selve NG" under Settings > Devices & services and select the serial port
4. Devices appear as cover entities

See [homeassistant-selve](https://github.com/Kannix2005/homeassistant-selve) for full documentation.

## Development

### Running Tests

```bash
# Install the package and test dependencies
pip install -e .
pip install pytest pytest-asyncio pytest-cov pytest-timeout

# Run all tests
pytest

# Run unit tests only
pytest tests/unit/

# Run integration tests (requires hardware or mocks)
pytest tests/integration/ -m "not hardware"

# Run with coverage
pytest --cov=selve --cov-report=html
```

### Project Structure

```
selve/
├── __init__.py          # Main Selve class
├── device.py            # Device control
├── group.py             # Group control
├── sensor.py            # Sensor handling
├── gateway.py           # Gateway communication
├── commands/            # Protocol command implementations
└── util/                # Utilities and protocol handling

tests/
├── unit/                # Unit tests
└── integration/         # Integration tests
```

## Requirements

- Python 3.10 or higher
- serialx
- untangle

## License

This project is licensed under the GNU General Public License v2.0 or later (GPLv2+).

## Credits

- **Author**: Stefan Altheimer (me@stefan-altheimer.de)
- **Original Library**: Based on concepts from the original python-selve
- **Protocol**: Implements the Selve USB-RF Gateway protocol

## Support

- Report issues: [GitHub Issues](https://github.com/Kannix2005/python-selve-new/issues)
- Home Assistant integration: [homeassistant-selve](https://github.com/Kannix2005/homeassistant-selve)
