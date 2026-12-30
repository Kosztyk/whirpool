# Whirlpool Native diagnostics and troubleshooting

In **Settings → Devices & services**, open Whirlpool Native. Use the account entry's three-dot menu to select **Download diagnostics**. The fields below are inside the JSON file's `data` object. Check **Settings → System → Logs** for events after the most recent restart or reload.

## Quick checks

| Symptom | Check first |
| --- | --- |
| AC shows **Off** and **Connection** is on | Normal for a connected appliance in standby. |
| Measurements or controls show **Unavailable** | Check `aircons[].online_reported`, `connected`, `stale` and `last_communication_utc`. Compare with the appliance app. |
| An appliance is missing | Compare the owned and shared counts with the app, then check `discovery.aws_status` below. Confirm the account, brand and region. |
| A switch or humidity target is missing | Check `aircons[].controls` after a successful refresh. The model may only expose a reading. |
| Home Assistant asks you to sign in again | Check the account in the app. Unlock it if necessary and reauthenticate the existing entry with the password and app brand. |
| Home Assistant warns about a custom Whirlpool integration | The standard loader warning is expected because this installation overrides Core. Review any separate setup, authentication and communication errors. |

## AWS identity and login

The primary Whirlpool login and the AWS IoT identity request are separate. After the HTTP manager connects, the integration attempts AWS discovery during setup and reload. An AWS refusal can coexist with a working HTTP appliance.

| `discovery.aws_status` | Meaning and next step |
| --- | --- |
| `optional_identity_401` | The first AWS identity request was denied. If every expected appliance is present, no action is needed. This is recorded at debug level. |
| `identity_401` | AWS access may be required. The integration logs an error. Check for missing devices, particularly devices previously discovered through AWS. |
| `connected` | The AWS manager connected. Check the actual appliance list to verify discovery. |
| `failed` | Another AWS failure occurred. Check the SDK messages in the current logs. |
| `not_attempted` | Setup has not reached AWS discovery. Check the primary login and HTTP discovery first. |

Since 1.1.1, Whirlpool Native treats the first Cognito identity 401 as optional only when **all** of the following hold.

- The account is in the EU region and the primary access token is present and valid.
- Owned appliance discovery succeeded with a nonempty inventory.
- At least one supported HTTP appliance supplied a valid online or offline status.
- The supported HTTP inventory accounts for every Whirlpool device registered to this entry.
- No earlier successful AWS discovery has recorded devices for this account.

A successful AWS inventory containing devices sets `aws_devices_seen` on the entry. This flag stores no device identifiers and survives restarts. It records observations from version 1.1.1 onward. A failed lookup cannot reveal a new AWS-only appliance that Home Assistant has never seen.

Setup still requests reauthentication for rejected primary credentials, a locked account or an invalid access token. A lockout during periodic refresh stops that task and logs an error. Unlock the account in the app before reloading the entry. Later AWS credential failures keep the library's standard handling.

## Appliance discovery

`discovery.owned_status` and `discovery.shared_status` describe the two HTTP inventories. The counts reflect the individual responses before the integration removes duplicates. When the same appliance appears twice, its owner record takes priority.

- `available` means the request returned appliances. `empty` means it returned a valid empty list.
- `endpoint_unavailable` means the shared endpoint returned HTTP 404. Owned devices can continue working. If you expected a shared device, verify sharing in the app.
- `error` means a request or its response failed validation. An empty shared list cannot compensate for a failed owned request. Home Assistant retries setup in that case.
- `not_requested` means the request has not run.

## Connection and freshness

The integration listens for push updates. It also waits five minutes between rounds of HTTP refreshes and checks appliances in sequence, with up to 30 seconds per appliance.

**Last successful communication** records when Home Assistant received valid cloud data. It starts as unknown and can advance when the cloud reports an offline appliance. It does not indicate the age of every individual measurement.

An explicit offline report takes effect immediately. After 12 minutes without valid data, the AC is marked stale, **Connection** turns off and normal controls and measurements become unavailable. A fresh online report restores them.

## Missing controls

Check `aircons[].controls` for `available`, `missing` or `invalid_or_read_only`. The last status can indicate an unrecognized value, read-only access or an incompatible set of allowed values. Discovery sends no control commands. A control can appear after a later refresh and become unavailable if the setting disappears.

| Control | Whirlpool setting | Behavior |
| --- | --- | --- |
| 6th Sense | `Cavity_OpSetMode` | Mode 4 is automatic. If the cloud omits allowed modes, support is inferred from a recognized mode and the SDK mapping. |
| Turbo | `Cavity_OpSetTurboMode` | On or off |
| Eco | `Sys_OpSetEcoModeEnabled` | On or off |
| Quiet | `Sys_OpSetQuietModeEnabled` | On or off |
| Display | `Sys_DisplaySetBrightness` | Level 4 for on and level 0 for off |
| Target humidity | `Sys_OpSetTargetHumidity` | Uses the reported bounds and step. Defaults to 30–99% in steps of 1% when limits are absent. |

The **6th Sense** switch changes mode without a separate power command. Turning it off requests the last observed manual mode for this session or a known current manual mode. If neither is available, choose a manual climate mode directly. Selecting **Auto** on the climate entity may power on the unit.

The **Target humidity** number and `climate.set_humidity` share the same validation. Check `humidity_range_and_step` for minimum, maximum and step. A missing, zero, invalid or read-only target disables humidity control.

## Commands and support

When the Whirlpool SDK reports a failure, Whirlpool Native stops the remaining steps and reports the failure to Home Assistant. Earlier changes can still take effect. For example, heating may be active even if the temperature request failed.

If the SDK reported success for any step, Whirlpool Native schedules a state update after three seconds, including after a partial failure. Rapid changes share the final read. The integration adds no write retries. Check the reported settings in Home Assistant and the appliance app.

`failed_commands_since_setup` counts failed AC requests during the current session. A zero count alone cannot verify physical operation.

When [reporting an issue](https://github.com/Kosztyk/whirpool/issues), include both software versions, model, region, relevant diagnostic statuses and the time of the failure. Review the [diagnostics file](https://www.home-assistant.io/integrations/diagnostics/) before sharing. Remove account details, credentials, tokens and device identifiers. Avoid posting raw SDK debug logs.
