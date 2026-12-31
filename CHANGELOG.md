# Changelog

## [1.1.3](https://github.com/Kosztyk/whirpool/releases/tag/v1.1.3) — 31 December 2026

### Added

- Look up AC model capabilities once per setup or reload. Combine the model's modes, fan speeds, swing and optional controls with live permissions. Keep discovery available when the profile cannot be downloaded. Use built-in defaults only for the matching SPIW312A2WF and AirConnect EMEA V1 profile.
- Report login, token renewal, HTTP refresh and WebSocket failures separately, including reconnect counts, recovery times and keepalive status. Include the capability source, paired commands, restricted Eco modes and humidity readback in diagnostics.
- Add English and Romanian explanations for commands blocked by 6th Sense and Eco mode restrictions.

### Changed

- On compatible models, enabling Turbo clears Eco in the same request and enabling Eco clears Turbo. Disabling either changes just its own setting. Reject a required pair if the companion setting cannot be written.
- On the SPIW312A2WF AirConnect EMEA V1 profile, block Eco in Fan only and 6th Sense. If a restricted model has no reliable mode reading, wait for confirmation before enabling Eco.
- Hide the manual temperature target in 6th Sense. Block Auto with a target and incompatible setpoint changes while Auto is selected or pending. A combined Heat or Cool action can still leave Auto and set a temperature.
- Require confirmed power and 6th Sense for target humidity writes on the SPIW312A2WF. Keep the existing target number readable when a valid value is reported. The climate control and number share validation and a follow-up read.

### Fixed

- Preserve unknown power, fan, swing, display and switch readings. Keep explicit Off distinct from missing data. Retain known switch identities across reloads, clear explicit nulls and preserve unrelated values in partial updates.
- Recover omitted settings from later push events without granting write permission on the strength of a push alone. Respect explicit read-only metadata, including incomplete profiles.
- Stop subsequent actions after a refused or timed-out AC command, even when Whirlpool returns HTTP 200. A rejected setting cannot trigger the final power-on. Previously accepted steps still receive a follow-up read.

### Upgrade and validation

- Keep the existing Whirlpool entry, entity IDs and SDK 2.2.0. Review automations that send a temperature in Auto, enable Eco or set target humidity outside 6th Sense.
- All 207 tests and 11 subtests passed on Home Assistant Core 2026.12.4 and 2027.1.0.dev0. A live upgrade preserved all 11 AC entity IDs on one SPIW312A2WF. The paired Turbo/Eco commands were tested with simulated responses.

[Upgrade and rollback](custom_components/whirlpool/UPGRADE.md) · [Validation](VALIDATION.md) · [Compare changes](https://github.com/Kosztyk/whirpool/compare/v1.1.2...v1.1.3)

## 1.1.2 — 30 December 2026

- Refresh the AC state when a combined `climate.set_temperature` action succeeds only in part. For example, if the mode succeeds and the target fails, Home Assistant reports the failure and requests the latest settings.
- Keep the mode and target together when commands arrive close together. A temperature-only request leaves the power state unchanged.
- Add 13 regression tests, including Home Assistant actions for heating to 23 °C from both off and cooling. The tests simulate appliance responses.
- Keep the existing account entry, entity IDs, sensor history and Whirlpool SDK version.

[Combined action example](README.md#set-heating-and-temperature-together) · [Upgrade guide](custom_components/whirlpool/UPGRADE.md) · [Validation](VALIDATION.md)

## 1.1.1 — 30 December 2026

- Handle an optional AWS Cognito identity denial on working EU accounts without logging the same 401 twice. The outcome remains visible in [diagnostics](DIAGNOSTICS.md#aws-identity-and-login).
- Keep errors visible when AWS access may be required, including accounts with previously discovered AWS devices. Remember a successful AWS inventory containing devices across restarts.
- Preserve reauthentication for rejected primary credentials, locked accounts and missing access tokens during setup.
- Retain the 1.1.0 AC controls, entity IDs, sensor units, statistics and refresh intervals.

[Upgrade instructions and rollback](custom_components/whirlpool/UPGRADE.md) · [Test results and limitations](VALIDATION.md)

## 1.1.0 — 30 December 2026

- Rebuilt the custom integration on the Home Assistant Core 2026.12.4 Whirlpool component with `whirlpool-sixth-sense==2.2.0` and native climate temperature properties.
- Kept the climate entity and independent temperature and humidity measurement sensors. Added connection and last communication diagnostics.
- Added 6th Sense, Turbo, Eco, Quiet, display and humidity controls when supported. Report rejected commands and read the cloud state after successful requests.
- Added discovery for both owned appliance lists, duplicate handling, shared endpoint 404 handling and periodic HTTP refreshes. Mark AC data stale after 12 minutes.
- Added English and Romanian translations.

## [1.0.0](https://github.com/Kosztyk/whirpool/releases/tag/V1.0.0) — 14 March 2025

Added independent AC temperature and humidity sensors to the Whirlpool integration. The [original screenshots](https://github.com/Kosztyk/whirpool/blob/4262c83f2a566db3b2232f6fa3e34a2b6c936fa5/README.md) show that version. See the [current dashboard examples](README.md#dashboard-examples) for updated YAML.
