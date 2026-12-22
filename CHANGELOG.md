# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Changed

- Clarify VoIP Stack 2026.12 call offers and alert wording in the SIP example.
  Document how to verify immediate answers and unanswered calls (#1).

## [0.1.18] - 2026-11-20

### Added

- Discover optional ISAPI capabilities and expose supported door contact, relay
  circuit, secure door module, battery, and terminal health readings. Report raw
  battery voltage in diagnostics when the firmware provides it.
- Record accepted door-open commands and correlate them with a physical opening
  reported by the door contact.
- Add diagnostic request timings, stream heartbeats, and disconnection intervals.
  Add a paginated access history action for investigating gaps and reviewing
  authentication counts by result and method.
- Expose ISAPI call status and terminal SIP and VoIP registration states. Add an
  action for reporting SIP call stages and a VoIP Stack automation example that
  alerts when the doorbell rings without a matching call.

### Changed

- Include denied and timed-out attempts in the last authentication result. The
  last user and access timestamp still refer to the most recent authorized access.

## [0.1.17] - 2026-10-08

### Added

- Add a tamper binary sensor that aggregates physical tamper and camera obstruction,
  remains active until every alarm source is restored, and exposes active sources.
  Its state is unknown before the first tamper event and unavailable without the
  event stream. Add a sensor-based notification example.

## [0.1.16] - 2026-10-08

### Added

- Classify active/inactive ISAPI `tamperdetection` and `shelteralarm` events as
  camera tamper alarms and restoration, preserving their original metadata.
- Add Home Assistant automation examples for physical tamper, camera obstruction,
  and sustained ISAPI disconnection covering possible cable or power loss.

## [0.1.15] - 2026-09-14

### Added

- Expand the documented Hikvision ACS event catalog to 260 major/minor code pairs
  across alarms, exceptions, operations, and access events. Device-specific custom
  event ranges remain exposed as raw codes because their meaning is firmware-defined.

## [0.1.14] - 2026-09-13

### Fixed

- Use a fresh HTTP Digest handshake for each call-status request, matching the
  working `curl --digest` behavior and avoiding stale authentication nonces on
  affected Hikvision firmware.
- Keep retrying the ISAPI event stream after a runtime authentication rejection
  instead of leaving it permanently offline until the next reload.

## [0.1.13] - 2026-09-13

### Changed

- Move the call-status polling interval into the initial setup and reconfigure
  forms so connection settings and polling can be managed together. Existing
  intervals saved by 0.1.12 remain supported.

### Fixed

- Bound background-worker shutdown to five seconds and tolerate resource cleanup
  errors so a stalled ISAPI request cannot prevent unloading or deleting the
  integration.
- Keep the call-status worker alive after an unexpected polling exception and
  expose `internal_error` while it retries.
- Keep entities available when call-status polling confirms the terminal is
  reachable, even if the continuous event stream is disconnected.

## [0.1.12] - 2026-09-13

### Added

- Add a reloading options flow to configure the call-status polling interval
  between 1 and 60 seconds, defaulting to 2 seconds.
- Expose the active interval and a safe polling error code on the doorbell entity
  and in integration diagnostics.

### Fixed

- Show the doorbell as off while its first call-status request is starting instead
  of briefly marking it unavailable. A persistent unavailable state now identifies
  an actual polling failure.

## [0.1.11] - 2026-09-13

### Changed

- Detect the doorbell with local two-second polling of the ISAPI `callStatus`
  endpoint, using only `idle`/`ring` transitions so repeated responses do not
  emit duplicate events.
- Keep the HACS integration self-contained: port 8000, native HCNetSDK libraries,
  MQTT, and a separate Home Assistant App are no longer required.

### Removed

- Retire the optional HCNetSDK bridge App and its container image workflow after
  confirming `idle` → `ring` → `idle` on the DS-K1T344MX-E1 firmware V4.13.0.

## [0.1.10] - 2026-09-12

### Changed

- Package architecture-specific HCNetSDK runtimes inside prebuilt AMD64 and
  AArch64 add-on images, removing the manual `/share/hikvision_sdk` setup.
- Publish a multi-architecture SDK bridge image to GHCR for each project release.

## [0.1.9] - 2026-09-12

### Added

- Optional isolated Home Assistant add-on that logs in through HCNetSDK port 8000,
  arms a persistent alarm channel, and forwards intercom callbacks without polling.
- `Campainha tocando` binary sensor driven by SDK button/call events, with explicit
  call-state clearing and a local 45-second safety timeout.
- Diagnostic SDK bridge connection sensor and raw SDK command metadata for
  previously unknown intercom callbacks.

## [0.1.8] - 2026-09-11

### Added

- Classify the observed Hikvision events `2/39` (network disconnected), `2/1031`
  (network restored), `2/1040` (secure door control unit online), and `3/112`
  (remote login) instead of exposing them as unknown access events.

## [0.1.7] - 2026-09-09

### Added

- Structured Home Assistant logs for setup, event-stream lifecycle, every decoded
  ISAPI payload, event classification, ignored multipart parts, and door actions.
  Debug payloads redact personal and network identifiers and never include JPEGs;
  unclassified access and ISAPI events are warnings in the default log.

## [0.1.6] - 2026-09-09

### Added

- Executable `bump_version.sh` release workflow with patch/minor/major or explicit
  versions, a dry-run preview, validation, version commit, atomic branch/tag push,
  and GitHub Release publication using the unreleased changelog notes.

### Changed

- Show unknown events with their raw ISAPI type or access-control major/minor
  codes in parentheses in both the event entity and last-event sensor. Labels
  use the Home Assistant server language when the integration is loaded.
- Expose the stable classification as `event_code` on both entities. Automations
  matching the previous unknown `event_type` or sensor state must use this
  attribute; known event types are unchanged.

### Fixed

- Install missing release-test dependencies automatically, including in virtual
  environments created without `pip` when `uv` is available.
- Ignore ISAPI `videoloss` notifications with an `inactive` state, which are
  stream heartbeats, so they do not overwrite the latest access event or flood
  its history with unknown events. Active video-loss alerts remain available.
- Preserve pending access pictures when a heartbeat arrives before the image.

## [0.1.4] - 2026-09-08

### Added

- Classification for documented access denial, authentication failure, physical
  door, exit-button, input fault, duress, and tamper events.
- Doorbell detection from both documented access-control codes `5/37` (doorbell)
  and `5/51` (call center).
- Doorbell detection from documented `changedCallStatus` events whose call status
  changes to `ring`, for video-intercom firmwares.

### Fixed

- Accept hexadecimal `majorEventType` and `subEventType` strings in addition to
  the documented decimal representation.
- Include `unknown_isapi_event` in the last-event sensor options instead of letting
  Home Assistant render that valid diagnostic state as unknown.
- Redact caller, employee, and card identifiers from nested diagnostic event data.

## [0.1.3] - 2026-09-07

### Added

- Diagnostic `unknown_isapi_event` events for non-heartbeat ISAPI payloads not yet
  classified by the integration, including their event type and event-specific data.

### Fixed

- Parse JSON alert parts even when a Hikvision firmware labels them as `text/json`.
- Preserve nested fields from non-access-control XML alerts so device-specific
  intercom button payloads can be identified without guessing.

## [0.1.2] - 2026-09-07

### Added

- Official access-control doorbell event `majorEventType: 5`, `subEventType: 37`.
- Dedicated last-visitor camera for automations and notifications.
- Visitor snapshot fallback through `/Streaming/channels/101/picture` when the
  doorbell event does not include a JPEG attachment.

### Fixed

- Delay the doorbell event until its attached image or snapshot fallback is ready,
  allowing notification automations to use the current visitor picture.
- Suppress repeated notifications for the same doorbell event serial number or
  timestamp.

## [0.1.1] - 2026-09-02

### Added

- XML `EventNotificationAlert` support in addition to JSON event payloads.
- Door-control capability discovery before exposing the remote-open button.
- Documented card, PIN, fingerprint, and combined successful authentication events.

### Fixed

- Validate ISAPI `ResponseStatus` bodies so application-level errors are not treated
  as successful door commands.
- Keep the visible `Picture` attachment as the latest access image and ignore the
  separate thermal JPEG.
- Ignore unrelated JPEG stream parts that are not attached to an access event.
- Point HACS and Home Assistant metadata to the actual GitHub repository.

## [0.1.0] - 2026-09-02

### Added

- Initial HACS-compatible release.
- UI configuration, reconfiguration, and reauthentication flows.
- Local HTTPS/ISAPI event stream with HTTP Digest authentication.
- Remote door button, native event entity, access sensors, relay state, connection
  state, and latest-access JPEG camera.
- Automatic `alertStream` reconnection and clean client shutdown.
- English and Brazilian Portuguese translations.
- HACS, hassfest, and Python test workflows.

### Security

- Diagnostics redact host, username, password, user name, and employee ID.
- Only event mappings confirmed by the supplied DS-K1T344 observations are
  classified.

[0.1.4]: https://github.com/Titosoft/hikvision-access-control/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/Titosoft/hikvision-access-control/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/Titosoft/hikvision-access-control/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Titosoft/hikvision-access-control/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Titosoft/hikvision-access-control/releases/tag/v0.1.0
