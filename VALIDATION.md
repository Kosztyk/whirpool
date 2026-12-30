# Validation for Whirlpool Native 1.1.1

## Live verification

A read-only check on 30 December 2026 covered one EU Whirlpool SPIW312A2WF air conditioner after an upgrade from 1.1.0 to 1.1.1 on Home Assistant Core 2026.12.4.

- The existing account loaded with all 11 AC entities available under their previous entity IDs.
- The communication sensor recorded 20 updates in about 42 minutes. The largest gap between observed updates was five minutes.
- Both measurement sensors retained their history. Recorder produced consecutive five-minute statistics across the restart.
- The diagnostics file showed `optional_identity_401`. The two earlier Cognito error messages predated the restart. Neither error recurred during the check.
- The existing dashboard configurations still referenced the original entities. The AC remained off throughout the check.

**Limits** — The live check covered discovery, reporting and history. It did not exercise physical commands, force a cloud outage, test a real AWS-only device or verify other appliance models. Optional control availability is based on the cloud settings reported for each model.

## Automated tests

**82 tests and 11 subtests passed** on CPython 3.14.11, Home Assistant Core 2026.12.4 and `whirlpool-sixth-sense` 2.2.0. The suite uses Home Assistant and the Whirlpool library with simulated network responses and synthetic appliance data.

| Test area | What was verified |
| --- | --- |
| Optional AWS identity | The original double log was reproduced with an EU AC and a shared endpoint 404. On 1.1.1, setup and reload each made one identity request, preserved 11 usable entities with stable IDs and reported the optional 401 only in debug logging and diagnostics. |
| Primary authentication | Home Assistant started a reauthentication flow for rejected credentials (401) and a locked account (423). Empty access tokens were rejected even with a future expiry. |
| AWS error isolation | Tested two simultaneous accounts, missing registered devices, previously discovered AWS devices, US accounts, unusable snapshots, redirected responses, later AWS credentials, 403, 500, timeout, cancellation and successful AWS discovery. |
| Home Assistant setup | Custom integration loads under the original domain and config-entry version. Three pre-existing entity registry records and their device association survive setup, reload and unload. |
| Statistics | The temporary SQLite Recorder retains both sensor metadata IDs and units. New hourly means of 24°C and 50% are appended to the same series as prior values of 19.5°C and 47%. All readings are synthetic. |
| Control coverage | All five switches use the expected SDK payloads. Both target humidity paths share bounds and step validation. Combined HVAC mode and temperature writes stop on rejection. |
| Discovery | Owned and shared API variants, malformed responses, HTTP 404, duplicate devices, optional endpoint outages, authentication and retry paths. |
| Availability | Delayed initial data, newly supported features, missing and read-only attributes, offline and stale reports, recovery, confirmation read coalescing, cleanup and task cancellation. |
| Diagnostics | Sensitive synthetic values excluded from the custom export. English and Romanian translations use the same keys. |

Ruff lint and formatting checks passed. The five deprecation warnings during the suite came from Home Assistant's HTTP server and the `backoff` dependency. The standard Home Assistant loader warning is expected when a custom integration overrides Core.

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
