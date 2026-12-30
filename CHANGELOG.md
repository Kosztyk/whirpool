# Changelog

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
