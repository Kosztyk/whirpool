# Validation for Whirlpool Native 1.1.3

## Live upgrade from 1.1.2

A read-only check after the upgrade on Home Assistant Core 2026.12.4 confirmed that an EU SPIW312A2WF retained all 11 original entity IDs. Recorder showed readings under those IDs on both sides of the restart. The account signed in, the AC profile loaded, the WebSocket delivered updates and the first scheduled five-minute HTTP refresh succeeded. No Whirlpool runtime errors appeared during the check.

The optional AWS identity check returned `optional_identity_401`. The primary connection stayed healthy. The diagnostics reported both paired command flags, the Fan only and 6th Sense Eco restrictions, and a readable humidity target with writes locked while the AC was off. No physical commands were issued during the upgrade check.

## Hardware evidence and limits

A separate test on the previous build showed remote humidity adjustments reaching both Home Assistant targets in 6th Sense. The operator also confirmed 50% and 55% on an independent readout. These observations concern the setpoint on one unit. The full range, physical increments and long-term room regulation remain unverified.

The new Turbo and Eco payloads, rejection paths, temperature safeguards and reconnection behavior were exercised with simulated responses. A live profile match confirms which rules apply. It cannot establish that the AC accepts a particular command. Other models, physical AWS-only devices and deliberate network outages remain untested.

## Offline results

The tests run against real Home Assistant and Whirlpool SDK classes. Accounts, connections, responses and event payloads are simulated. No live cloud account is needed to reproduce them. See [Reproduce the checks](#reproduce-the-checks) for the setup commands.

| Runtime | Result |
| --- | --- |
| Python 3.14.11, Home Assistant 2026.12.4, whirlpool-sixth-sense 2.2.0 | 207 tests and 11 subtests passed |
| Home Assistant 2027.1.0.dev0 with the same SDK | 207 tests and 11 subtests passed |
| Ruff | Lint and formatting checks passed |
| ZIP integrity | CRC, file inventory, Python syntax, manifest, translation keys and placeholders checked |

The development build is a compatibility check for one source snapshot. It does not establish support for all future releases. The runs produced dependency deprecation warnings. Test warnings came from the Home Assistant HTTP server and backoff, with an additional cryptography deprecation warning in the development environment.

## Regression coverage

| Area | Verification |
| --- | --- |
| Upgrade | Real Home Assistant setup, reload, unload, retention of the original IDs and device association, 11 entities on a fully featured simulated AC and preserved Recorder temperature and humidity statistics in temporary SQLite storage |
| Missing readings | Power, fan and swing distinguish zero, missing and malformed data. Online switches with a missing reading show unknown. Offline and stale states show unavailable. Explicit null events clear old values. Partial events preserve unrelated settings. |
| Recovery | A push after a missing snapshot can restore an existing switch reading. An unconfirmed setting cannot authorize a direct or paired write. A subsequent complete snapshot restores eligible controls. |
| Model metadata | Exact model and data model matching, partial permissions, read-only declarations, enum mapping, capability lookup failure, malformed Eco rules, unsupported modes, speeds and swing |
| Paired controls | One request enables Turbo and clears Eco, or enables Eco and clears Turbo on the matching profile. Disabling writes only the selected flag. Unavailable peers and disallowed Eco modes stop the request. |
| 6th Sense | Selected and pending automatic mode protect the temperature target. A standalone Off is allowed. A deliberate manual mode with a target can leave Auto. |
| Combined actions | Heat and 23 °C produce mode code 3 and target code 230 in order. Startup is last if needed. Partial success schedules readback. Explicit failures in HTTP 200 responses stop the remaining AC steps without replay. Non-AC requests keep their SDK handling. |
| Humidity | The SPIW312A2WF needs confirmed power and 6th Sense. Both service paths, manual and pending modes, invalid data, read-only settings, allowed values and a remote sequence were exercised. Tests keep measured and target percentages separate. Confirmation can match, differ or fail. |
| Connectivity | Optional EU identity 401, primary denial and reauthentication, account lock, later successful renewal, account isolation, HTTP refresh failures and recovery, WebSocket retry and clean shutdown |
| Privacy | Diagnostics exclude credentials, appliance IDs, names and raw payloads. The release contains no private Home Assistant configuration or live logs. |

An additional offline replay used the public SPIW312A2WF and AirConnect EMEA V1 SDK fixtures. Both downloaded-profile parsing and exact-model fallback matched the expected paired commands, mode restrictions and temperature safeguards. The public fixtures are separate from the synthetic suite and are not redistributed.

## Reproduce the checks

Use Python 3.14 in a separate development environment. From the repository root on Linux or macOS, run the following commands.

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-test.txt
python -m pytest -q
ruff check .
ruff format --check .
```

The tests use a temporary SQLite Recorder database. They require no real account, credentials or hardware.

## Maintenance notes

The adapter in [appliances_manager.py](custom_components/whirlpool/appliances_manager.py) uses internal interfaces in SDK 2.2.0. Before changing the pin, retest primary login, the first Cognito lookup, discovery for both account types, HTTP updates, keepalive cleanup and unload. Review the [diagnostic status meanings](DIAGNOSTICS.md) if the SDK changes how it reports authentication failures.

## Previous releases

### Live verification of 1.1.2

After an upgrade from 1.1.1 on Home Assistant Core 2026.12.4, all 11 AC entities remained available with their existing IDs. Communication continued, and Recorder showed consecutive five-minute statistics for temperature and humidity across the restart. No Whirlpool-specific errors appeared during the post-startup check.

The check was read-only. The command tests below used simulated appliance responses. A successful SDK response alone does not confirm that physical hardware applied a setting.

### Earlier verification of 1.1.1

A read-only check on 30 December 2026 covered one EU Whirlpool SPIW312A2WF air conditioner after an upgrade from 1.1.0 to 1.1.1 on Home Assistant Core 2026.12.4.

- The existing account loaded with all 11 AC entities available under their previous entity IDs.
- The communication sensor recorded 20 updates in about 42 minutes. The largest gap between observed updates was five minutes.
- Both measurement sensors retained their history. Recorder produced consecutive five-minute statistics across the restart.
- The diagnostics file showed `optional_identity_401`. The two earlier Cognito error messages predated the restart. Neither error recurred during the check.
- The existing dashboard configurations still referenced the original entities. The AC remained off throughout the check.

**Limits** — The live check covered discovery, reporting and history. It did not exercise physical commands, force a cloud outage, test a real AWS-only device or verify other appliance models. Optional control availability is based on the cloud settings reported for each model.
