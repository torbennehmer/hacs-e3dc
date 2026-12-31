# Homeassistant E3DC Integration - Git Version

[![hacs][hacs-shield]][hacs]
[![GitHub Release][releases-shield]][releases]
[![GitHub Prerelease][prereleases-shield]][releases]

![Project Maintenance][maintainer]
[![GitHub Activity][commits-shield]][commits]
[![License][license-shield]](LICENSE)

<!-- [![BuyMeCoffee][buymecoffeebadge]][buymecoffee] -->
<!-- [![Discord][discord-shield]][discord] -->
[![Community Forum][forum-shield]][forum]

This integration will interface with the E3DC Storage systems supprting the RCSP
protocol. It is based on [python-e3dc](https://github.com/fsantini/python-e3dc).
This repository delivers the latest features via HACS. You can use it for
testing until I can get the integration accepted to HA core (no timeline for
that, sorry).

If you encounter problems, please file an issue at the integrations issue
tracker. If possible, add a diagnostics dump always. This is important also for
enhancements if they target new data or information to be retrieved from the
unit to see what it has to offer. Always check that dump if you want to further
redact information in it. The MACs and the units serial number are redacted
already, but check for yourself! If you find information in the dump that you
consider private, please file a bug request so that I can update the anonymizing
code.

- [Disclaimer](#disclaimer)
- [Installation](#installation)
  - [HACS Installation](#hacs-installation)
  - [Manual Installation](#manual-installation)
- [Configuration](#configuration)
  - [RSCP configuration](#rscp-configuration)
  - [Probable causes of connection problems](#probable-causes-of-connection-problems)
    - [Password limitations](#password-limitations)
    - [Network restriction](#network-restriction)
  - [Unsupported features configuration schemes](#unsupported-features-configuration-schemes)
- [Available Entities (Monitoring)](#available-entities-monitoring)
  - [DC/DC Converter](#dcdc-converter)
  - [PV Inverter Extended](#pv-inverter-extended)
  - [Battery Extended](#battery-extended)
  - [System Info Extended](#system-info-extended)
  - [EMS Extended](#ems-extended)
  - [Wallbox Diagnostics and Per-Phase Metering](#wallbox-diagnostics-and-per-phase-metering)
  - [Wallbox RFID and Charging Sessions](#wallbox-rfid-and-charging-sessions)
- [Configuration Controls](#configuration-controls)
  - [Numbers](#numbers)
  - [Switches](#switches)
  - [Selects](#selects)

- [Actions](#actions)
  - [Set power limits](#set-power-limits)
  - [Clear current power limits](#clear-current-power-limits)
  - [Initate manual battery charging](#initate-manual-battery-charging)
  - [Set maximum wallbox charging current](#set-maximum-wallbox-charging-current)
  - [Set power mode](#set-power-mode)
- [Emergency power reserve](#emergency-power-reserve)
- [Optional Battery Pack and Module Devices](#optional-battery-pack-and-module-devices)
- [Saved error history](#saved-error-history)
- [Upstream source](#upstream-source)

## Disclaimer

This integration is provided without any warranty or support by E3DC
(unfortunately). I do not take responsibility for any problems it may cause in
all cases. Use it at your own risk.

## Installation

The recommend way to install this extension is using HACS. If you want more
control, use the manual installation method.

### HACS Installation

1. Go to *HACS -> Integrations*
1. Click the Triple-Dot menu on the top right and select *Custom Repositories*
1. Set `https://github.com/torbennehmer/hacs-e3dc.git` as repository name for
   the category *Integrations*
1. Open the repository (it will be displayed by default), select *Download* and
   confirm it
1. Restart Home Assistant
1. In the HA UI go to *Configuration -> Integrations* click "+" and search for
   "E3DC Remote Storage Control Protocol (Git)"

### Manual Installation

1. Using the tool of choice open the directory (folder) for your HA
   configuration (where you find `configuration.yaml`).
1. If you do not have a `custom_components` directory (folder) there, you need
   to create it.
1. In the `custom_components` directory (folder) create a new folder called
   `e3dc_rscp`.
1. Download *all* the files from the `custom_components/e3dc_rscp/` directory
   (folder) in this repository.
1. Place the files you downloaded in the new directory (folder) you created.
1. Restart Home Assistant
1. In the HA UI go to *Configuration -> Integrations* click "+" and search for
   "E3DC Remote Storage Control Protocol (Git)"

## Configuration

When you add the integration, you first choose the authentication type:

- **Portal-User:** Use your E3DC portal account (email address + portal password).
- **Local user:** Use the offline RSCP account on the device. The username is fixed to **local.user** and is filled in automatically by the integration.

For a manual setup, the integration asks for:

- **Hostname:** The hostname or IP address of the E3/DC system
- **Password:**
  - for **Portal-User**: your E3DC portal password
  - for **Local user**: the password configured on the device under *Main Page -> Personalize -> User profile -> Password for offline RSCP user*
- **RSCP Password:** This is the encryption key used in RSCP communications. You
  have to set it on the device under *Main Page -> Personalize -> User profile ->
  RSCP password.*

If you choose **Portal-User**, you also need:

- **Username:** Your E3DC portal user name / email address

E3DC can be auto-discovered by Home Assistant. If an instance was found, it
will be shown as discovered. You can then set it up right away. In that case no
hostname has to be provided.

Please note: the discovery flow currently uses the portal credentials flow.

Existing installations can update or switch their authentication method later
via the integration's reconfigure flow in Home Assistant.

If you have multiple E3DC instances configured as a farm, the integration will detect
the farming controller after configuring the first child of the farm and add it to the
discovered devices. It's fully configured, so you just need to add it to your HA. It
doesn't make any difference which child is configured first.

### RSCP configuration

Right now, the integration will use the default configuration provided by
pye3dc. Additional PVIs, powermeters, wallboxes or batteries not covered yet by an option
flow. You can find details about these options at the [pye3dc
readme](https://github.com/fsantini/python-e3dc#configuration). I will plan to
add options to configure this in the long run. Please file an issue if you need
changes here, as I will need ral life examples to get these things running.

### Probable causes of connection problems

Based from my current experience, there may be a various problems when
connecting to an E3DC unit. Please be aware that it is not an exthaustive list,
also different E3DC types may behave slightly differently. I'll try to collect
the information I can deduce here and - if possible - forward them to the pye3dc
base lib where sensible.

#### Password limitations

According to bug reports, the usable characters of an RSCP key seem to be
limited. A user had problems when using a dot as a key element. If you get
strange authentication problems, try to start with a simple alphanumeric ASCII
based RSCP key, this is known to work in all cases.

#### Network restriction

E3DC units seem to listen only for connections on the same TCP/IP subnet. Access
from the outside must be proxied by a host on the local net. Connections from
other IP addresses will be blocked, even if, for example, you connect through an
VPN coming from other private networks.

A temporary solution, e.g. for testing, could be a simple SSH forward. However,
if you need a permanent solution, I would recommend using a [Traefik Reverse
Proxy](https://traefik.io/traefik/) on the E3DC net to act as an intermediate.
It will allow for a more detailed security setup.

A sample setup for Traefik might look like this (without any warranty), I use
this for my VPN setup:

```yaml
# Static config
entryPoints:
  e3dc.rscp:
    # External Port reachable through Traefik
    address: "10.11.12.10:5033/tcp"

# Dynamic config
tcp:
  routers:
    e3dc.rscp:
      entrypoints:
        - e3dc.rscp
      service: e3dc.rscp
      rule: "ClientIP(`10.0.0.0/8`)"
  services:
    e3dc.rscp:
      loadbalancer:
        servers:
          # E3DC Target IP
          - address: "10.11.12.15:5033"
```

### Unsupported features configuration schemes

Currently, the following features of pye3dc are not supported:

- Web Connections

## Available Entities (Monitoring)

Optional monitoring entities are probed once at startup using RSCP capability
probes and only created when the connected E3DC model supports the feature.
New diagnostic/monitoring entities are disabled by default to keep recorder
load down.

### System Info Extended

Network configuration is read once during startup and not polled again.
Server/reboot, filesystem usage and update status are polled every 5 minutes.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Filesystem usage | % | no | Storage space used |
| Filesystem size | — | no | Total filesystem size |
| IP address | — | no | Device IP address |
| Update status | — | no | Firmware update status |
| Server online | — | no | E3DC portal connection status (binary sensor) |
| System rebooting | — | no | Whether a reboot is in progress (binary sensor) |

### DC/DC Converter

All DC/DC converter sensors are diagnostic entities and are disabled by default.
Indices are discovered from the device and polled every 60 seconds.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| DC/DC converter battery voltage | V | no | Battery-side voltage |
| DC/DC converter DC link voltage | V | no | DC link (intermediate circuit) voltage |
| DC/DC converter battery current | A | no | Battery-side current |
| DC/DC converter DC link current | A | no | DC link current |
| DC/DC converter battery power | W | no | Battery-side power |
| DC/DC converter DC link power | W | no | DC link power |

### Battery Extended

Cell voltages are polled every 60 seconds for every discovered battery pack.
All sensors are diagnostic entities and disabled by default.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Max cell voltage | V | no | Highest individual cell voltage |
| Min cell voltage | V | no | Lowest individual cell voltage |

### PV Inverter Extended

Extended inverter values are probed per discovered inverter and polled every
60 seconds; energy counters every 5 minutes. All entities are disabled by
default.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Inverter grid connected | — | no | Whether the inverter is on-grid (binary sensor) |
| Inverter apparent power L1–L3 | VA | no | Per-phase apparent power |
| Inverter AC energy L1–L3 | kWh | no | Total AC energy per phase |

The inverter shuts down at night, so "Grid connected" is `off` whenever the
inverter is inactive. An `off` value therefore does not necessarily mean a
grid outage.

### EMS Extended

EMS monitoring values are gated per capability. Used limits and extended
settings poll every 5 minutes. All new EMS entities are diagnostic and
disabled by default.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Used charge limit | W | no | Currently active charge power limit |
| Used discharge limit | W | no | Currently active discharge power limit |
| Maximum fuse power | W | no | Maximum fuse power setting (read-only) |
| Agreed connection power | W | no | Agreed active connection power (Vereinbarte Anschlusswirkleistung) |
| Emergency power delay | s | no | Delay before emergency power activates (read-only) |

`Used charge limit` and `Used discharge limit` (`EMS_USED_CHARGE_LIMIT` /
`EMS_USED_DISCHARGE_LIMIT`, signed watts) are the limits currently applied by
the EMS, not the configured user or maximum limit (`EMS_MAX_CHARGE_POWER` /
`EMS_MAX_DISCHARGE_POWER`, which the power limit actions set) and not a
battery or DC/DC converter limit. The applied limit can therefore be lower
than the configured value.

E3DC reports the used discharge limit as a negative value (for example
`-6000 W` when the maximum discharge power is 6000 W).

### Wallbox Diagnostics and Per-Phase Metering

Per-wallbox diagnostic sensors are only created when the wallbox answers the
diagnostics tags and per-phase sensors only when phase metering is supported.
Optional wallbox values poll every 60 seconds. All new wallbox entities are
disabled by default.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Diagnostic errors | — | no | Wallbox error flags |
| Diagnostic warnings | — | no | Wallbox warning flags |
| Temperature 1 | °C | no | First temperature sensor |
| Temperature 2 | °C | no | Second temperature sensor |
| Power L1 / L2 / L3 | W | no | Per-phase charging power |
| Energy L1 / L2 / L3 | kWh | no | Per-phase energy counter |
| Active phases | — | no | Active-phase bitmask (`7` = all three phases) |

### Wallbox RFID and Charging Sessions

Charge authorization settings and live charging-session data are read via RSCP
when the wallbox answers the corresponding tags. These entities are only
created for a wallbox whose capability probe succeeds, and all are disabled by
default.

| Entity | Unit | Enabled by default | Description |
|--------|------|--------------------|-------------|
| Charging card | — | no | Card/auth data of the current charging session (`WB_SESSION_AUTH_DATA`) |
| Authentication type | — | no | How the session was authorized: none, RFID, QR code or OCPP |
| Session status | — | no | Current session state (charging, waiting for authentication, finished, …) |
| Session energy | kWh | no | Energy charged in the current or last session |
| Session start | — | no | Start timestamp of the session |
| Session duration | min | no | Active charging time of the session |

Session sensors show the live session reported by the wallbox and can be empty
when no vehicle is connected. Card management and aggregated per-card charging
history remain in the E3DC portal's eMobility module and are not available over
the local RSCP interface.

## Configuration Controls

This release adds configuration entities that write settings to the E3DC.
All writes use the RSCP data type defined by the protocol and every entity waits
for the command result: failed writes raise a `HomeAssistantError` surfaced in
the UI and never optimistically show the new value before the device accepted
it. Values that are not readable from the device stay unknown until they are
written and are documented below.

### Numbers

| Entity | Range | Unit | Enabled by default | Description |
|--------|-------|------|--------------------|-------------|
| Peak shaving power limit | 0–30000 | W | yes | Maximum grid draw limit |
| Emergency power delay | 0–255 | s | yes | Backup power activation delay (`UChar8`) |
| Inverter power limit | 0–20000 | W | no | PV inverter power cap (write-only, no read-back tag) |

Maximum fuse power and connected power are **not** writable entities; they
are provided as read-only monitoring sensors (disabled by default) because
they are installer settings.

### Switches

| Switch | Enabled by default | Description |
|--------|--------------------|-------------|
| Wallbox during emergency power | wallbox present | Allow wallbox charging during backup power |
| Error buzzer | no | Audible error alarm on/off |
| Inverter silent mode | no | Suppress inverter relay clicking |
| Battery training mode | no | Battery calibration/training mode |
| Auto phase switch | no | Automatic 1/3-phase wallbox switching (per wallbox) |
| Wallbox charge authorization | no | Require an authorized RFID card before charging (per wallbox) |
| Wallbox RFID reader | no | Enable or disable the wallbox RFID reader (per wallbox) |

Switch states are read back on the slow polling interval (5 minutes) and
updated immediately after a successful write.

### Selects

Select options are translated into readable labels. Regulator mode options
are derived from the device's supported-modes bitmask when available.

| Select | Options | Description |
|--------|---------|-------------|
| Regulator mode | device-specific (0, 1, 2) | EMS regulator operating mode |
| Regulator strategy | 0, 1, 2 | EMS regulation strategy |
| Generator mode | 1 = stop/normal operation, 2 = manual start | Generator control (write-only, no read-back tag) |


## Actions

The integration currently provides these actions to initiate more complex
commands to the E3DC unit:

### Set power limits

Use the action `set_power_limits` to limit the maximum charging or discharging
rates of the battery system. Both values can be controlled individually, each
call replaces the settings made by the last. It will not allow you to change the
system defined minimum discharge rate at the moment, as I am not sure if this is
actually a sensible thing to do.

### Clear current power limits

`clear_power_limits` will drop any active power limit. It will not emit an error
if none has been set. Prefer this to use `set_power_limits` and setting the
values to the system defined maximum.

### Initate manual battery charging

The action `manual_charge` will start charging the specified amount of energy
into the battery, taking it from the grid if neccessary. The idea behind this is
to take advantage of dynamic electricity providers like Tibber. Charge your
battery when electricity is cheap even if you have no solar power available, for
example in windy winter nights/days.

**Read the following before using this functionality on your own risk:**

- Calls to this operation are rate-limited, your E3DC probaby will not accept
  more than one call every few hours. One unit reported to me had a wait time of
  two hours, apparently. The website mentions that this operation can only be
  called once a day and limits the charge amount to 3 kWh. This, again, is
  unconfirmed, so your milage may vary.
- Important from a monetary point of view: You will have losses from two AC/DC
  conversions (load and unload), as opposed to one when charging from the PV. A
  single conversion will probably cost you 10-15% in stored power. So, charging
  10 kWh from the Grid will approximate only 7-8 kWh when using it. Also, the
  wear on the battery should be considered. Following that, you'll want
  significant savings, not just a few cents.
- Check if your local laws and regulations do allow you to charge your battery
  from the grid for consuming power later in the first place.
- Check the impact on any warranty from E3DC you may have.

To stress this once more: Use this feature at your own risk.

### Set maximum wallbox charging current

The action `set_wallbox_charging_current` will set the maximum charging current
of the given Wallbox in Amps. 16A is typical for a 11kW Wallbox, 32A is typical
for a 22kW Wallbox.

**Read the following before using this functionality on your own risk:**

- If values cannot be set, this may be due to the hard limits for your fuses
  configured during the installation of the Wallbox. Only a E3DC service
  technican can and should change these limits.
- In case your fuse settings are wrong (too low) and you set the charging
  current too high, you may blow your fuse or even damage your Wallbox.
- Check your local laws and regulations whether setting the Wallbox to a higher
  charging current requires approvals from your grid operator.

### Set power mode

The action `set_power_mode` will set the power mode of the E3DC system. There are 4
different modes available:
- `normal`: Normal operation mode, the system will charge and discharge the
  battery as needed.
- `idle`: Idle mode, the system will not charge or discharge the battery.
- `charge`: Charge mode, the system will charge but will not discharge the
  battery.
- `charge from grid`: Charge from grid mode, the system will charge the battery
  from the grid but will not discharge it.
- `discharge`: Discharge mode, the system will discharge but will not charge
  the battery.

Charge and discharge modes need `power` to be set in Watts.

## Emergency power reserve

If your E3DC reports an emergency power reserve, the integration adds the number
entity *Emergency power reserve*. It shows the reserve in Wh, the same value the
E3DC displays in kWh, and changing it sets the reserve on the unit. The upper
limit is the largest reserve the E3DC accepts, which it reports itself. If it
does not, the installed battery capacity is used, or 100 kWh if that is not
plausible either. The reserve is read once per minute.

**Be aware:** if the new reserve is larger than the energy currently stored in
the battery, the E3DC charges the battery from the grid right away until the
reserve is filled.

## Optional Battery Pack and Module Devices

The integration offers an option to create devices for the battery packs and battery modules. When enabled in the integration settings, additional devices will be created for each detected battery pack and module. These devices provide detailed diagnostic information about the state and health of your E3DC battery system.
Notes:

- on some E3DCs some Names of Batteries and Serial Numbers are reported back as "TODO". This is not an error of the integration.

- The following battery pack sensors are calculated by this integration based on raw values from the E3DC energy management system:
  - **Design Energy**: Calculated as `(design capacity × design voltage) / 1000` in kWh
  - **Full Energy**: Calculated as `(full charge capacity × design voltage) / 1000` in kWh
  - **Remaining Energy**: Calculated as `(remaining capacity × module voltage) / 1000` in kWh
  - **Usable Remaining Energy**: Calculated as `(usable remaining capacity × module voltage) / 1000` in kWh
  - **State of Health**: Calculated as `(full charge capacity / design capacity) × 100` as percentage

- **Battery Module State of Health (SoH)**: The integration always calculates SoH from capacities using the formula `(full charge capacity / design capacity) × 100`. Some E3DC systems also report their own SoH value, which may differ from the calculated value. If your E3DC system provides device-reported SoH values, an additional diagnostic sensor "State of health (device-reported)" will be created for comparison and debugging purposes. This sensor is only created for battery modules where the E3DC system actually provides a SoH value. The calculated SoH is used as the primary sensor for consistency and accuracy across all E3DC systems.

- due to the various possible configurations of batteries (different E3DC devices, different amount of battery packs and modules, farming setups, etc.), not all scenarios couldn't be tested. In case your setup is not represented correctly, open an issue including a diagnostic dump.

## Saved error history

The integration exposes a diagnostic sensor **Saved error history**
(`system-saved-errors`) that reads the E3DC EH (error history) block via
`EH_REQ_GET_SAVED_ERRORS`.

| | |
|---|---|
| **State** | Number of stored history entries |
| **Update interval** | Every 5 minutes |
| **Default** | Disabled — enable it under the E3DC device entities |
| **Availability** | Only created if the E3DC answers the request |

### Attributes

| Attribute | Description |
|---|---|
| `latest_message` | Latest error text (hex prefixes like `0x40000000:` stripped) |
| `latest_time` | Local timestamp of the latest entry |
| `latest_source` | Source code of the latest entry (e.g. `E12`) |
| `messages` | List of cleaned message strings, newest first |
| `summary` | Markdown-ready multi-line summary, newest first |
| `items` | Raw list (`msg`, `code`, `time`, `source`, `type`, `cleared`) |

Active diagnostic issues (DIAG) are **not** exposed: E3DC returns
`RSCP_ERR_ACCESS_DENIED` for typical user levels.

### Lovelace example (Markdown card)

Replace the entity id with your sensor
(e.g. `sensor.<device>_saved_error_history`):

```yaml
type: markdown
title: E3DC error history
content: |
  {% set e = 'sensor.YOUR_DEVICE_saved_error_history' %}
  **{{ states(e) }} entries** · latest {{ state_attr(e, 'latest_time') }}

  {{ state_attr(e, 'summary') }}
```

A compact header card:

```yaml
type: entities
title: E3DC error history
entities:
  - entity: sensor.YOUR_DEVICE_saved_error_history
    name: Entries
    secondary_info: last-updated
  - type: attribute
    entity: sensor.YOUR_DEVICE_saved_error_history
    attribute: latest_message
    name: Latest error
  - type: attribute
    entity: sensor.YOUR_DEVICE_saved_error_history
    attribute: latest_time
    name: Time
  - type: attribute
    entity: sensor.YOUR_DEVICE_saved_error_history
    attribute: latest_source
    name: Source
```

## Upstream source

The extension is based on [Python E3DC
library](https://github.com/fsantini/python-e3dc) from @fsantini. The general
considerations mentioned in his project do apply to this integration.

***

<!--
[buymecoffee]: https://www.buymeacoffee.com/ludeeus
[buymecoffeebadge]: https://img.shields.io/badge/buy%20me%20a%20coffee-donate-yellow.svg?style=for-the-badge
-->
[commits-shield]: https://img.shields.io/github/commit-activity/y/torbennehmer/hacs-e3dc?style=for-the-badge&logo=git
[commits]: https://github.com/torbennehmer/hacs-e3dc/commits/main
<!--
[discord]: https://discord.gg/Qa5fW2R
[discord-shield]: https://img.shields.io/discord/330944238910963714.svg?style=for-the-badge
-->
[forum-shield]: https://img.shields.io/badge/Community%20Forum-Home%20Assistant-blue?style=for-the-badge&logo=homeassistant
[forum]: https://community.home-assistant.io/t/e3dc-remote-storage-control-protocol-rscp/595280
[hacs]: https://github.com/hacs/integration
[hacs-shield]: https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge&logo=homeassistantcommunitystore
[license-shield]: https://img.shields.io/github/license/torbennehmer/hacs-e3dc?style=for-the-badge&color=blue&logo=gnu
[maintainer]: https://img.shields.io/badge/Maintainer-Torben%20Nehmer-blue?style=for-the-badge&logo=github
[prereleases-shield]: https://img.shields.io/github/v/release/torbennehmer/hacs-e3dc?include_prereleases&style=for-the-badge&logo=git
[releases-shield]: https://img.shields.io/github/v/release/torbennehmer/hacs-e3dc?style=for-the-badge&logo=homeassistantcommunitystore
[releases]: https://github.com/torbennehmer/hacs-e3dc/releases
