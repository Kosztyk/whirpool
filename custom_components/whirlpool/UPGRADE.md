# Upgrading to Whirlpool Native 1.1.3

This guide covers existing installations of the custom Whirlpool integration, including 1.0.0, 1.0.1, 1.1.0, 1.1.1 and 1.1.2. For a first installation, follow the [setup instructions](https://github.com/Kosztyk/whirpool#installation).

## Before you start

- Check your Home Assistant version. The tested baseline is Core 2026.12.4. The integration uses that release's native climate temperature API and Python 3.14 syntax.
- Back up your Home Assistant configuration and Recorder database. If you run Recorder on an external database, back it up separately.
- Save your previous `/config/custom_components/whirlpool` directory **outside** `custom_components`. Note the IDs of your climate, temperature and humidity entities.

## Replace the integration

Use the same installation method you normally use.

- **HACS** — Open the repository and select **Download** or **Redownload**. Choose version 1.1.3. If it is missing, refresh the repository or use the manual instructions below.
- **Manual** — Unpack the source or install ZIP in a temporary directory. A GitHub source ZIP contains an outer project folder. Locate `custom_components/whirlpool` inside it and replace the old `whirlpool` directory with that entire folder. Leave other custom components in place.

Confirm that `/config/custom_components/whirlpool/manifest.json` shows domain `whirlpool` and version `1.1.3`. Restart Home Assistant Core once. Home Assistant manages `whirlpool-sixth-sense==2.2.0` automatically.

**Keep the existing Whirlpool entry in Settings → Devices & services.** Removing and recreating the entry can break entity associations. The domain also overrides the bundled Whirlpool Appliances integration.

## What stays the same

The account entry remains at version 1. Setup reuses the saved credentials, brand and region. Legacy entries without a brand or region default to Whirlpool and EU respectively. If Home Assistant requests reauthentication, enter the current password and select the app brand.

The appliance identifier (SAID) and these unique IDs let Home Assistant reuse the existing registry records, including user-renamed entities.

| Entity | Unique ID | Native measurement |
| --- | --- | --- |
| Climate | `<SAID>` | Climate attributes |
| Current temperature | `<SAID>-current_temperature` | °C |
| Current humidity | `<SAID>-current_humidity` | % |

These are internal identifiers. Use your existing **entity IDs** in dashboard cards and automations. Recorder continues the existing sensor series when those IDs stay the same and recording is enabled. Installing this integration does not create historical readings for a sensor you did not have before.

## Review automations before upgrading

- If an automation responds to **Off**, check the exact state. Missing data can now produce **Unknown**. An offline or stale AC remains **Unavailable**.
- In 6th Sense, manual temperature requests are blocked. To switch to Heat or Cool and set a target, use the [combined action](#set-heating-and-temperature-together). To turn off the AC in Auto, omit the temperature.
- On a model with paired Turbo and Eco settings, enabling one clears the other. The SPIW312A2WF AirConnect EMEA V1 profile blocks Eco in Fan only and 6th Sense.
- On the SPIW312A2WF, wait for the AC to report power on and Auto before requesting target humidity. The target number can remain readable while writes are blocked.

## Verify the upgrade

1. Open the Whirlpool device under **Settings → Devices & services**. Confirm that your existing climate and measurement entities still have the same IDs. Check their history across the restart.
2. Check **Connection** and **Last successful communication**. Allow time for the first successful cloud update. You can check reporting with the AC powered off.
3. Check that the controls you use are present. A fully supported AC can expose 11 entities. Some appear only after a successful refresh. Test new settings individually in the appliance app before automating them.
4. Open **Settings → System → Logs** and check Whirlpool messages from the latest startup. Earlier Cognito errors can remain visible. In the entry's downloaded diagnostics, `data.discovery.aws_status` may say `optional_identity_401` even while the AC is working. See the [diagnostic guide](https://github.com/Kosztyk/whirpool/blob/main/DIAGNOSTICS.md) for other results.

If an entity appears twice or is missing, compare the entry, device and entity IDs with your notes before editing any dashboard or deleting registry records.

## Set heating and temperature together

Replace `climate.example` with the AC entity ID. This action can turn on the AC.

```yaml
action: climate.set_temperature
target:
  entity_id: climate.example
data:
  temperature: 23
  hvac_mode: heat
```

Whirlpool Native sends the mode first, then the target. For an AC that is off, it requests power only after the Whirlpool SDK reports success for both settings. Omit `hvac_mode` to change the target without changing power.

If the mode succeeds but the temperature request fails, Home Assistant reports the failure. Starting with 1.1.2, Whirlpool Native also requests an update so you can see which settings took effect.

## Check model and connection details

Download diagnostics from the account entry's menu. Under `data.aircons[0].capabilities`, check the profile source, mode list, pairing flags and Eco restrictions. Under `data.aircons[0].target_humidity`, check `writable_now`, `limits_source` and the last request. The connection section separates login, renewal, HTTP refresh and WebSocket status. A successful cloud readback alone cannot confirm physical operation.

## Rollback

Restore the previous integration folder or redownload the previous version in HACS, then restart Core. Keep the account entry and entity registry in place. If you originally used only the bundled integration, move the custom `whirlpool` folder out of `custom_components` and restart Core.

Returning to 1.1.2 restores its previous handling of missing readings and single-setting commands. Returning to 1.1.0 also restores its AWS logging behavior. Older versions and the bundled integration may lack some of the new entities. Recheck dashboard cards and automations that use them.
