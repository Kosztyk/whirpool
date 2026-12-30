# Whirlpool Native

Whirlpool Native adds separate **temperature and humidity sensors** to Home Assistant so you can graph both readings, track long-term statistics and use them in automations. On compatible air conditioners it also exposes 6th Sense, Turbo, Eco, Quiet, the display and a humidity target.

[Install or upgrade](#installation) · [AC entities](#air-conditioner-entities) · [Dashboard examples](#dashboard-examples) · [Troubleshooting](DIAGNOSTICS.md) · [Changelog](CHANGELOG.md) · [Validation](VALIDATION.md)

**Version 1.1.2** · Tested with Home Assistant Core **2026.12.4** · Requires a Whirlpool cloud account and internet access

> [!IMPORTANT]
> This custom integration uses the same `whirlpool` domain as the built-in Whirlpool Appliances integration. It replaces the built-in implementation while installed. **Keep your existing account entry** when upgrading to preserve entity associations and history.

## Installation

Before upgrading, back up your configuration and Recorder database. Follow the [upgrade and rollback guide](custom_components/whirlpool/UPGRADE.md) if you already use Whirlpool.

### HACS custom repository

1. Open **HACS → ⋮ → Custom repositories**. Add `https://github.com/Kosztyk/whirpool` with type **Integration**.
2. Open **Whirlpool Native** and choose **Download** or **Redownload**. An older listing may say **Whirlpool Appliances**.
3. Choose version **1.1.2**. If it is missing, refresh the repository or use the manual instructions below.
4. Restart Home Assistant.

See the HACS guides for [custom repositories](https://www.hacs.xyz/docs/faq/custom_repositories/) and [version selection](https://www.hacs.xyz/docs/use/repositories/dashboard/).

### Manual installation

1. Download `whirlpool-native-v1.1.2-install.zip` from the [v1.1.2 release](https://github.com/Kosztyk/whirpool/releases/tag/v1.1.2) and extract it in a temporary directory.
2. Inside the extracted project, copy only `custom_components/whirlpool` into your Home Assistant configuration. Replace the old integration folder if present.
3. Verify that `/config/custom_components/whirlpool/manifest.json` contains `"version": "1.1.2"`. Restart Home Assistant.

The repository is spelled **whirpool**. The Home Assistant folder and domain are spelled **whirlpool**.

### Connect your account

- **Existing account** — Go to **Settings → Devices & services** and open the existing Whirlpool entry. Check that the AC and your original sensor IDs are present. No second sign-in is needed unless Home Assistant requests one.
- **New account** — Go to **Settings → Devices & services → Add integration → Whirlpool Native**. Use the username or email and password from your appliance app. Choose the account's registration region and the brand of the app you use.

| Region | App brands configured in the library |
| --- | --- |
| EU | Whirlpool, KitchenAid, Consul |
| US | Whirlpool, KitchenAid, Consul, Maytag |

Device support varies by model and account. Air conditioners must be discoverable through Whirlpool's HTTP API. The integration also includes Core-derived platforms for washers, dryers, ovens and refrigerators. See [validation coverage](VALIDATION.md) for what has been tested.

## Air conditioner entities

A fully supported AC exposes 11 entities. The first five provide climate control, measurements and diagnostics. The remaining six depend on settings reported by the appliance.

| Entity | What it does |
| --- | --- |
| Climate | Power, Cool, Heat, Fan only, fan speed, horizontal swing and a temperature target of 16–30 °C in 1 °C steps. Auto appears with 6th Sense. |
| Current temperature | Independent temperature measurement for history and statistics. |
| Current humidity | Independent relative humidity measurement in percent. |
| Connection | Shows whether the AC is online and the integration has fresh data. An AC can be off and connected. |
| Last successful communication | Shows when Home Assistant last received valid cloud data, including an offline report. |
| 6th Sense | Switches automatic mode on or returns to a known manual mode. Choosing **Auto** on the climate entity can also turn on the AC. |
| Turbo | Toggles Turbo mode. |
| Eco | Toggles energy-saving mode. |
| Quiet | Toggles quiet operation. |
| Display | Switches the appliance display on or off. |
| Target humidity | Sets the same value as `climate.set_humidity`. A humidity reading alone does not enable this control. |

Check the appliance app after trying a new control. A successful request means the SDK reported success. Check the next update for the state reported by the appliance. For missing controls, see [how capabilities are detected](DIAGNOSTICS.md#missing-controls).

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

## Dashboard examples

Open the AC device page and copy the entity IDs for **Current temperature** and **Current humidity**. Replace both sample IDs below. Paste one example into a dashboard card's YAML editor.

### Built-in entities card

```yaml
type: entities
title: Living room AC
show_header_toggle: false
entities:
  - entity: sensor.living_air_conditioner_current_temperature
    name: Temperature
  - entity: sensor.living_air_conditioner_current_humidity
    name: Humidity
```

### Mushroom template card

This optional example requires [Mushroom](https://github.com/piitaya/lovelace-mushroom). It uses the units configured in Home Assistant and shows a dash for a missing reading. Tapping the card opens the temperature sensor’s details.

```yaml
type: custom:mushroom-template-card
entity: sensor.living_air_conditioner_current_temperature
primary: Living room AC
secondary: >-
  {% set temp = 'sensor.living_air_conditioner_current_temperature' %}
  {% set humidity = 'sensor.living_air_conditioner_current_humidity' %}
  {{ states(temp, with_unit=True) if has_value(temp) else '—' }} ·
  {{ states(humidity, with_unit=True) if has_value(humidity) else '—' }}
icon: mdi:air-conditioner
tap_action:
  action: more-info
```

## AWS identity checks since 1.1.1

Some EU accounts receive an HTTP 401 during an optional AWS identity check even when their AC is working. Version 1.1.1 records this specific case as `optional_identity_401` in diagnostics and at debug level. It avoids two error messages for the same response. A rejected primary login still prompts for reauthentication during setup.

See [diagnostics and troubleshooting](DIAGNOSTICS.md) for the exact conditions, connection timing and reporting instructions. For problems with this custom integration, [open an issue here](https://github.com/Kosztyk/whirpool/issues).

## Credits and licensing

Whirlpool Native is an independent custom integration based on [Home Assistant Core 2026.12.4](https://github.com/home-assistant/core/tree/2026.12.4/homeassistant/components/whirlpool). Home Assistant installs [whirlpool-sixth-sense 2.2.0](https://github.com/abmantis/whirlpool-sixth-sense/tree/2.2.0) automatically.

See the [Apache 2.0 license](LICENSE.md) and [attribution notice](custom_components/whirlpool/NOTICE) for the Core-derived integration. The [original MIT notice](LICENSE.txt) is retained for the earlier repository contributions.
