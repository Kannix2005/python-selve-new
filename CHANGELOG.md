# Changelog

All notable changes to this project will be documented in this file.

## [2.6.1] - unreleased

Result of a second code review. Every fix below has a regression test that failed before; they run against a simulated gateway.

### Fixed - STOP and drives
- **STOP overtakes everything that is waiting.** Drives wait for an RF slot because they are sent at least 1 s apart. A STOP queued up behind them: with six covers driven at once it went out up to 6 s late. It now takes the next slot; the 1 s gap stays.
- **A drive that was replaced while it waited is no longer sent.** When the last of six covers was stopped right away, its "UP" still went out seconds later and the cover started moving until the STOP behind it followed. If only some members of a waiting group command were stopped (or driven elsewhere) meanwhile, the remaining ones get the command via `command.groupMan`.
- **After a write error every command is checked again right before it is written.** Reopening the port can take 5 s and more. A drive that was replaced or stopped meanwhile, or whose caller had already been told that it failed, was still sent; now it is not, and a waiting STOP goes first.
- **A STOP that cannot be written stays queued and is sent as soon as the link is back**, also if it was requested while the port could not be opened. If the write failed twice, the STOP was lost. The caller still gets `False` after 10 s (or the error of the port). A STOP that could not be sent for 60 s is dropped with a warning: by then the movement it was meant for has ended by itself, and it could only stop one that was started since, e.g. at the wall switch. `stopGateway()` discards waiting STOPs as well.
- A drive that cannot be written is reported as failed once the second attempt has failed, not only after the reply timeout.
- The automatic repeat of a failed STOP no longer cancels a newer drive.
- A drive whose caller gave up or was cancelled is no longer sent later because of a "Radio line is busy" log event.
- An IVEO STOP is sent even while the duty cycle counts as blocked. It waited up to 5 s and was then dropped.
- A STOP that failed on air is sent again even if the result of the previous drive arrives late. That result ended the tracking of the STOP.
- The movement check no longer takes an unanswered value query for "did not move" and re-sends the drive.
- Unanswered queries of the movement polling no longer pile up in front of other commands.

### Fixed - results and state
- **Refused commands are reported.** `moveDevice*`, `stopDevice`, `deviceSavePos1/2`, `moveGroup*`, `stopGroup`, `setEvents` and `resetGateway` return `True` (accepted), `False` (refused, fault or no answer) or `None` (not sent, a newer command for the same cover replaced it). They returned `None` in every case, and the cover was shown as moving. The Commeo drives therefore wait for the gateway's reply now.
- Gateway faults are logged as a warning with text and code, e.g. "Duty Cycle is Reached! (code 14)". They were only visible at debug level, if at all.
- A fault is an answer: the command is not sent a second time. Only a missing reply is repeated, and a command the gateway could not read ("Syntax error!"), which it did not carry out.
- Commands follow a reply after 20 ms instead of immediately. On a real gateway about 1 in 50 commands written within 1 ms was answered with "Syntax error!".
- **Replies are matched by id as well**, and the reply or fault of a command nobody waits for no longer ends up at the next one. A cover could show the name and position of another cover, and a successful `iveoTeach` could be reported as failed.
- Covers no longer stay "opening"/"closing" when the command result arrives after the movement has ended, which affected mainly members of a group.
- Device events no longer overwrite `device_type`, only `device_sub_type`. Home Assistant builds the unique id from it.
- `commandResult()` and `iveoCommandResult()` no longer apply an old result again.
- `updateSensorValuesAsync()`, `updateSenderValuesAsync()` and `updateSenSimValuesAsync()` have an effect: the replies were dropped.
- `updateAllDevices()` no longer aborts when one device does not answer.
- An event callback that raises or unregisters itself no longer keeps the others from being called.

### Fixed - connection
- **The library reconnects after a longer outage.** The rebuild was tried once, about two minutes after the port had disappeared. If it was not back by then, nothing ever tried again. It is now repeated every 30 s until it works or `stopGateway()` is called.
- After such an outage, or a failed write, the events are switched on again and the values are read again.
- After a short outage the port was reopened without a reader: commands went out, all replies were lost.
- A command arriving while the connection is being rebuilt no longer starts workers on the old queues or opens the port twice.
- Drives that wait for their RF slot during `stopGateway()` are no longer sent after a later `setup()`.
- The movement polling survives a port that is gone for a moment. It ended with an error and the cover stayed "opening".
- `stopGateway()` releases callers whose command is still queued, instead of leaving them waiting for up to 10 s.
- If the gateway does not switch its events on after discovery, a warning is logged.
- A truncated message no longer destroys the complete one behind it; closing the port cannot leak a handle that is being opened at the same time.

### Fixed - protocol
- Sensors and sensor simulations get their name from the gateway.
- `findFreeId()` also returns the highest id (e.g. 63 for actuators).
- Unknown enum values are `None` in the remaining responses instead of dropping the whole response (command results, scan and teach state, LED, forwarding, duty cycle, device and gateway state).
- Ids outside of 0 to 63 raise `ValueError`. -1 addressed actuator 63.

### Added
- `loadDevice(id, type)` reads a single entry from the gateway, e.g. after teaching or `groupWrite()`, without a full discovery.

### Changed
- `deviceDelete`, `groupDelete`, `sensorDelete`, `senderDelete`, `iveoFactoryReset` and `senSimFactory` remove the entry from `devices` when they succeed and call the callbacks with `None`. The same applies when `iveoSetType()` deactivates a channel and when a sender reports that it was unpaired at the sender itself (`DELETE` event).
- Unnamed entries have the name `""` instead of `"None"`.

## [2.6.0] - 2026-12-17

Result of a full code review, checked against the official Selve XML specification 2.0.2. Every fix below has a regression test.

### Fixed - unwanted movement
- **A group no longer starts moving again after STOP.** A group command without a positive reply was blindly sent a second time, even if a STOP had been sent in between. Drive commands are now only repeated while no newer drive command was requested for any of the covers involved.
- **IVEO covers no longer start again after STOP.** Each IVEO telegram is repeated three times because the protocol is one-way; a STOP during the first two seconds was followed by the remaining "UP"/"DOWN" repeats. A newer command for the same actor now ends the repeats of the older one, and the older one no longer overwrites the cover's state.
- **A cover stopped by an obstacle or a wall switch is not driven again.** The movement check from 2.5.20 only looked at the last reported state, so a cover that stopped within about 1 % counted as "never moved" and was re-sent up to twice. Any reported movement in the right direction now counts for good, and nothing is re-sent while the motor reports an obstacle, overload or a weather/glass alarm.
- **IVEO ids are rejected by commands that only exist for Commeo** (`moveDevicePos`, `moveDeviceStepUp`/`Down`, `deviceSavePos1`/`2`): they were sent to the Commeo device with the same number, i.e. a different cover. They raise `ValueError` now.
- **STOP no longer waits up to 5 s** behind another command the gateway has not answered.
- `iveoTeach`, `iveoLearn`, `senSimDrive`, `deviceSetFunction` and the gateway resets are never repeated automatically. IVEO teach toggles: a second telegram can unpair the motor that the first one just paired.
- A command whose caller already timed out is no longer sent late (and then again by the caller). A STOP is always sent.

### Fixed - connection
- `stopGateway()` cancels all background tasks (movement polling, re-sends, movement checks, IVEO timers, recovery) and the workers cannot be restarted by a late command. Previously an unloaded instance could reopen the port and keep sending. Waiting callers get `False` immediately. `setup()`, `discover()` and `check_port()` make the instance usable again.
- Recovery only switches to another serial port if a Selve gateway answers there. It used to take the first port that could be opened, for example a Zigbee stick.
- If the gateway does not answer during discovery, `setup()` closes the port, switches the gateway's events back on and raises `CommunicationError`, instead of scanning the other ports while a second reader keeps running on the first one. A gateway that is still starting up also raises instead of returning an empty device list.
- The serial reader survives a failed reopen after an idle timeout.
- A restarted movement poll or IVEO timer can be stopped again; the cancelled predecessor removed its successor's entry.
- Cancelling `stopWorker()`/`stop_reader()` is no longer swallowed.

### Fixed - protocol
- **Step commands use the angle in degrees** (spec 9.1.2: 1 = 1 degree). 10 degrees was sent as 1820.
- `senderTeachResult`: time left, sender id and event were read from the wrong fields.
- `scanResult`, `sensorTeachResult` and `senderTeachResult` return the result. They always ran into a 20 s timeout and returned `False`.
- `setEvents` with bools and `senSimDrive` sent text (`True`, `SenSimCommandType.DRIVEUP`) instead of numbers.
- Positions are rounded instead of truncated; most percentages came back 1 % too low.
- Labels are checked against the specification (max. 23 bytes UTF-8, none of `& < > " '`) and raise `ValueError`. Such labels produced invalid XML.
- Unknown enum values from newer firmware fall back to unknown instead of dropping the whole response.
- `groupWrite` with a dict ignores ids whose value is `False`; `iveoGetType().activity` is a real bool.

### Changed
- `list_ports()` uses serialx. It needed pyserial, which was never declared as a dependency, and silently returned nothing without it.
- Removed the unused dependencies requests, pybase64, nest_asyncio and aioconsole, and the redundant `setup.py`.
- Requires Python 3.10 or newer; CI also runs on 3.14. Publishing requires a real version tag, not just a ref starting with "v".

## [2.5.20] - 2026-10-13

### Fixed
- **RF drive commands are no longer sent back to back.** The live debug log showed the root cause of the lost commands: drive commands for different covers went out only ~50 ms apart (e.g. 13:55:00.537 / .592 / .651 / .704), and the gateway answered "COMMEO: Command overwritten" and "Radio line is busy" — the covers in between never moved. RF drive commands (Commeo `command.device`, `command.group`/`groupMan`, IVEO `commandManual`/`commandAutomatic`, including automatic re-sends) now keep at least `RF_SEND_SPACING` = 1.0 s between them, shared across devices and both protocols (an IVEO telegram right after a Commeo one collided as well). Callers wait for a first-come-first-served slot before their command enters the TX queue, so nothing is dropped, order is kept and other traffic (value queries, keepalive) is not held up; a write-time guard in the TX loop keeps the gap even when commands queued up behind a slow response. A morning burst of 5 covers now takes ~4–5 s; IVEO repeats are at least 1.0 s apart instead of 0.7 s.
- **Commeo covers that the gateway confirms but that never move are now re-sent.** At sunrise, with 5–6 covers driven within a few seconds, the gateway listed a device in `successIds` of `command.result` and, separately, logged "COMMEO: Radio line is busy (01)!" — the telegram was lost on air and the cover stayed put (HA showed "opening" → "open" within a second, position unchanged). The 2.5.19 retry only reacts to `failedIds`, so it never fired. After a reported success, idempotent drive commands with a known target (DRIVEUP/DRIVEDOWN/DRIVEPOS) now stay tracked with the start position; ~4 s later (`COMMEO_VERIFY_DELAY`) the device values are queried and the command is re-sent through the existing retry path (max. 2 retries, 30 s window, duty-cycle wait) unless the cover has moved toward the target. Movement is direction-aware: the position must have changed by at least 2 % (`COMMEO_VERIFY_TOLERANCE`) toward the target, or the gateway must report UP_ON/DOWN_ON in the expected direction — in the live test the gateway reported 80 instead of 81 for a cover that never moved, which a plain "position changed" check mistook for movement. Only gateway-sourced values count — the optimistic UP_ON/DOWN_ON the library sets itself does not. STEPUP/STEPDOWN are never re-sent (a missed short movement would step twice), nor are DRIVEPOS1/2 (the stored target is unknown, so "already there" cannot be told apart from "lost"). No re-send when the target is already reached (e.g. DRIVEUP on a fully open cover, DRIVEPOS within ±2 %) or the position is unknown.
- A "Radio line is busy" log event does not name the device, so it now triggers this check early (1.5 s) for every drive command sent within the last 10 s — still verifying non-movement first instead of re-sending blindly.
- Re-sends of different devices are spaced at least 1 s apart (`COMMEO_RETRY_SPACING`), so several stuck covers do not collide on air again. A newer command for the device (including STOP) or a group command containing it cancels pending checks and re-sends; a late result of an earlier, different command no longer confirms the current one. A pending retry also waits for the duty cycle before sending. An unexpected error during a movement check is logged and drops the entry instead of leaving a stale one behind.

## [2.5.19] - 2026-10-09

### Fixed
- **Commeo drive commands that the gateway reports as failed are now re-sent automatically.** When several covers were driven at the same moment, the gateway logged "COMMEO: Radio line is busy (01)" and one cover never moved. Devices the gateway reports in `failedIds` of the `command.result` event were only marked unreachable, so their command was silently lost. The last Commeo drive command per device is now remembered; on a failed result it is re-sent up to 2 times (backoff 1.5 s x attempt plus 0.4 s stagger per failed device so they do not collide again), only within 30 s of sending. A success result, or a newer command for the same device, drops the pending entry. IVEO (one-way) is untouched.

## [2.5.18] - 2026-10-04

### Fixed
- **Command methods no longer crash when the gateway does not answer** (homeassistant-selve#50): `executeCommandSyncWithResponse()` returns `False` on a timeout or a gateway fault, but 44 command methods read `response.executed` from it unconditionally — `iveoTeach`, `iveoLearn`, `iveoCommandManual` and many COMMEO/service commands died with `AttributeError: 'bool' object has no attribute 'executed'`, which in Home Assistant aborted the whole IVEO pairing flow. They now return `False` ("not executed"). A bare `True` is deliberately not passed through as success: it is no confirmation from the gateway.
- **Gateway log events no longer flood the log** (homeassistant-selve#48): the gateway's own diagnostics were logged at the gateway's level, so every "COMMEO: Command overwritten" (a newer command replacing a pending one — normal operation) landed in the HA log as warning/error, thousands of times. Gateway events are now logged one level lower (info→debug, warning→info, error→warning) and "Command overwritten" always at debug. The events themselves are unchanged (`lastLogEvent`).

## [2.5.17] - 2026-07-30

### Fixed
- **IVEO covers no longer hang in "opening"/"closing" forever.** The gateway's send acknowledgement set the movement state, but IVEO is one-way: it never reports that the motor stopped, and movement polling only exists for COMMEO. Nothing ever cleared that state, so after every drive the cover kept claiming to move until the next command — for a shutter driven twice a day that meant it looked stuck for hours. A travel timer (`iveoTravelTime`, default 30s, tunable via `updateOptions()`) now ends the movement state, and it is restarted by late or unsolicited `IveoResultResponse` messages so those cannot strand it either.
- A drive command no longer reports `STOPPED_OFF` the instant the telegram went out — the shutter is still travelling at that point. The state stays "moving" until the travel timer expires; if the gateway confirmed nothing, it settles immediately because nothing is moving.
- `stopDevice()` cancels a running travel timer instead of letting it override the stop.

## [2.5.16] - 2026-07-26

### Fixed
- **Every "did it work?" check was broken**: response parameters arrive as raw strings, and `bool("0")` is `True` in Python — so `executed` and friends were always `True`, no matter what the gateway answered (55 call sites across all command modules). They now go through `Util.toBool()`. This also gives 2.5.15's IVEO confirmation gating its teeth: it could previously only detect a timeout, never a gateway that refused to transmit.
- **Responses could be handed to the wrong caller**: futures were matched to responses purely by arrival order, so one late (post-timeout) or dropped response shifted every following assignment by one — devices silently showed other devices' values. Responses are now matched by method name, a timed-out request removes its own future, and an unmatched response is dropped instead of resolving an unrelated one.
- `updateCommeoDeviceValuesFromResponse()` no longer raises on values for an unknown device id (the exception aborted response processing and stranded the waiting caller).
- `discover()` now also resets `txQ` — a command queued just before discovery was injected into the middle of the discovery sequence.
- `SerialTransport.ensure_open()` is guarded by a lock: reader (idle/error reconnect) and writer could open the port twice and leak a handle.
- The device discovery loop no longer turns an unknown position into a definite 0 — the 2.5.15 sentinel handling was missing here.
- `stopDevice()` for IVEO now respects the send confirmation and reports the position as unknown instead of inventing "50%".

### Added
- Everything that rebuilds transport, queues or workers (`setup`, `discover`, `check_port`, keepalive recovery) is serialized by one lock. A reload landing inside a running recovery could otherwise reintroduce exactly the race 2.5.15 fixed.
- Link-state changes are pushed to registered callbacks. `connected` alone was not enough: consumers only re-evaluate on a callback, so a dead gateway never reached Home Assistant unless a device happened to report in. `connected` now also turns `False` once the keepalive declares the link dead (detection takes up to ~90s) and `True` again as soon as data flows.

## [2.5.15] - 2026-07-26

### Fixed
- **Gateway hang no longer freezes everything forever** (the 2026-07-25 incident: 12+ hours of covers stuck in "opening" while commands vanished silently):
  - `startWorker()` health-checked only the TX task. A dead **dispatch task** (the one that processes every gateway response) was never noticed and never restarted — TX kept "working", nothing ever came back. All three workers are checked now.
  - `setup()` replaced `rxQ`/`txQ` while workers were running; a dispatch task still awaiting the old queue instance hung on it forever. Workers are stopped before the queues are swapped.
  - The idle **keepalive ping discarded its result** — even hours of unanswered pings triggered nothing. Three consecutive failures now escalate into a full worker+transport rebuild with fresh queues (and back off while the library is shutting down).
  - Movement polling gave up **silently** after its 60s budget, leaving the optimistic `UP_ON`/`DOWN_ON` standing forever. On timeout it now logs a warning and marks the movement state `UNKOWN`.
- **Phantom 50% positions**: the gateway's `0x8000` "position unknown" sentinel converted to exactly 50 and overwrote correct, newer positions (visible after stops and late poll responses). `Util.valueToPercentage()` returns `None` for the sentinel and consumers keep the last known value.
- **IVEO positions are only claimed when confirmed**: drive commands updated value/targetValue even when the gateway never acknowledged a single transmission (shutter never moved, library said it did). The position now only updates when `_send_iveo_command()` reports a confirmed send.

### Added
- `Selve.connected` property — True while transport and worker pipeline are up (False during recovery), so integrations can bind entity availability to the real gateway state.

## [2.5.14] - 2026-06-17

### Added
- **IVEO reliability**: IVEO is a one-way protocol — the motor never acknowledges, so a single lost RF telegram is a silent failure (shutter stays put while HA shows it moved). Drive commands for IVEO devices now:
  - **repeat the telegram** like a physical handsender (`iveoRepeat`, default 3, spaced by `iveoRepeatDelay`=0.7s; both tunable via `updateOptions()`). The spacing is deliberately wider than the gateway's RF send window — a too-tight repeat overwrites the still-in-progress telegram (gateway logs "IVEO: Command overwritten") and collapses the retries into one burst instead of discrete attempts; verified against hardware that 0.15s overwrites and ≥0.3s is clean,
  - **evaluate the gateway's `executed` acknowledgement** (previously discarded by the fire-and-forget path) and log a warning when the gateway could not transmit, and
  - **guard against the 868 MHz duty cycle**: before each send the worker waits up to 5s for `sendingBlocked` to clear instead of firing into an exhausted duty cycle that the gateway would silently drop. `sendingBlocked`/`utilization` were tracked but never checked before.

  COMMEO drive commands are unchanged — COMMEO has a return channel (`CommandResultResponse` + movement polling) that already surfaces failures.

## [2.5.13] - 2026-06-12

### Added
- **Idle keepalive**: when no data has arrived for 30s, the worker now sends a `ServicePing` to the gateway. The serial reader's 60s idle-reconnect previously tore down a perfectly healthy but quiet link every minute (logging a WARNING each time and silently dropping unsolicited gateway events — e.g. covers moved via physical remote — during the ~1s close/reopen window). With the keepalive the idle-reconnect only fires when the port is actually dead, which is what it was meant for.

## [2.5.12] - 2026-06-12

### Changed
- **Response-paced command transmission**: the TX loop now waits for the previous command's response (with a 5s safety timeout) instead of sleeping a fixed 100ms after every serial write. Command round-trips drop from ~130ms to gateway speed (~30-40ms); full device discovery is roughly 3x faster. Verified against live gateway hardware.
- **Device-aware update callbacks**: `register_callback` callbacks may now accept the changed device as a single positional argument, so consumers can update only the affected entity. Parameterless callbacks keep working unchanged. Callbacks are now fired only when a device actually changed (from `addOrUpdateDevice`), no longer after every gateway response, and a failing callback no longer breaks the dispatch of the remaining ones.
- Hot-path logging now uses lazy `%s` formatting; the malformed-XML-header workaround only runs when the broken header is actually present.

### Fixed
- **Gateway error responses stalled callers for 10s**: a fault reply from the gateway never resolved the pending command future, so `executeCommandSyncWithResponse` always ran into its full 10s timeout (and another 10s on retry). Error responses now resolve the waiting future with `False` immediately.
- `updateAllDevices()` crashed with `AttributeError`: it iterated dict keys (ints) instead of device objects.
- `processTeachResponse` was called without `await`, so teach/scan result processing (including the event callback and event queue delivery) never actually ran.
- Sender events were stored into the sensor device registry (`SelveTypes.SENSOR` instead of `SelveTypes.SENDER`), overwriting sensors that shared the same id.

## [2.5.0] - 2026-02-11

### Added
- **Firmware commands**: `FirmwareGetVersion`, `FirmwareUpdate` with response classes for gateway firmware management.
- **Parameter commands**: `ParamSetDuty`, `ParamSetRf`, `ParamGetTemperature` with response classes for duty cycle, RF configuration, and temperature readout.
- **Command result**: `CommandResult` command class for retrieving pending command results.
- **Enums**: `CommeoFirmwareCommand` enum, `FIRMWARE` entry in `CommandType`, `SETDUTY`/`SETRF`/`GETTEMPERATURE` in `CommeoParamCommand`.
- **Controller methods**: `firmwareGetVersion()`, `firmwareUpdate()`, `setDuty()`, `setRF()`, `getTemperature()`, `deviceSavePos1()`, `deviceSavePos2()`, `commandResult()`, `iveoSetConfig()`, `iveoGetConfig()`.

### Fixed
- **Group name discovery bug**: During `setup(discover=True)`, groups now correctly use `config.groupName` instead of `config.name` (which returned the XML-RPC method name `selve.GW.group.read` instead of the actual group name).
- **`iveoTeach()` / `iveoFactoryReset()`**: Now correctly accept `id` parameter (was missing, causing TypeError).

### Changed
- `GroupReadResponse` attribute renamed from `name` to `groupName` to avoid collision with the inherited `MethodResponse.name` (XML method name).

## [2.4.0] - 2025-01-15

### Added
- senSim device support (simulated sensors)
- Sender teach/write/delete services
- Sensor teach/write/delete services
- Comprehensive device management (scan, save, delete, write manual)
- Group management (read, write, delete, move commands)
- IVEO teach/learn/repeater services
- Gateway parameter services (events, forwarding, LED, duty, RF)

## [2.3.6] - Previous releases

See git history for earlier changes.
