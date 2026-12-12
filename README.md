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
- [Available Entities](#available-entities)
  - [Plant Sensors](#plant-sensors)
  - [DC/DC Converter](#dcdc-converter)
  - [PV Inverter Extended](#pv-inverter-extended)
  - [Battery Extended](#battery-extended)
  - [System Info Extended](#system-info-extended)
  - [Wallbox Diagnostics](#wallbox-diagnostics)
  - [System Controls (Buttons)](#system-controls-buttons)
- [Actions](#actions)
  - [Set power limits](#set-power-limits)
  - [Clear current power limits](#clear-current-power-limits)
  - [Initate manual battery charging](#initate-manual-battery-charging)
  - [Set maximum wallbox charging current](#set-maximum-wallbox-charging-current)
  - [Set power mode](#set-power-mode)
- [Optional Battery Pack and Module Devices](#optional-battery-pack-and-module-devices)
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

## Available Entities

The integration exposes a comprehensive set of entities for monitoring
and controlling your E3DC system. The following tables list all entities
grouped by category. Diagnostic entities are disabled by default and must
be enabled manually.

**Device-dependent features:** Optional features (DC/DC converter,
regulator mode, generator, peak shaving, emergency-power reserve/delay,
fuse/connected power) are detected at startup. Entities are only created
when the connected E3DC model actually reports the corresponding data —
unsupported features are skipped entirely, so no unavailable entities
appear and no timeouts are caused during polling.

### Plant Sensors

The core power-flow sensors providing an overview of solar production,
house consumption, battery state, grid exchange and self-sufficiency metrics.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Solar production | sensor | W | Current PV production |
| House consumption | sensor | W | Current house load |
| Battery charge / discharge | sensor | W | Battery charging / discharging power |
| Grid consumption / production | sensor | W | Grid import / export |
| State of charge (SOC) | sensor | % | Battery state of charge |
| Autarky | sensor | % | Self-sufficiency ratio |
| Self consumption | sensor | % | Share of solar used locally |
| Wallbox consumption | sensor | W | Wallbox power draw (if present) |
| Emergency power status | sensor | enum | Active / not active / not available |
| Power mode | sensor | enum | Idle / Charging / Discharging |

Per-phase power, voltage, current, frequency and energy sensors are
also provided for the grid, inverter and house consumption.

Long-term statistics (autarky, self-consumption, energy totals) are
available for day, month and year time spans via dedicated `db-day`,
`db-month` and `db-year` sensors.

### DC/DC Converter

DC-DC converter metrics providing detailed insight into the internal
power conversion between battery and DC link. All sensors are diagnostic.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| DC/DC converter state | sensor | — | Current state (e.g. `IDLE`) |
| DC/DC converter substate | sensor | — | Detailed substate (disabled by default) |
| DC/DC converter battery voltage | sensor | V | Battery-side voltage |
| DC/DC converter DC link voltage | sensor | V | DC link (intermediate circuit) voltage |
| DC/DC converter battery current | sensor | A | Battery-side current |
| DC/DC converter DC link current | sensor | A | DC link current |
| DC/DC converter battery power | sensor | W | Battery-side power |
| DC/DC converter DC link power | sensor | W | DC link power |

### PV Inverter Extended

Additional inverter data beyond the standard power-flow metrics.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Inverter grid connected | binary_sensor | — | Whether the inverter is on-grid |
| Inverter last error | sensor | — | Last inverter error message |
| Inverter apparent power L1–L3 | sensor | VA | Per-phase apparent power (disabled by default) |
| Inverter reactive power L1–L3 | sensor | var | Per-phase reactive power (disabled by default) |
| Inverter energy L1–L3 | sensor | kWh | Total AC energy per phase (disabled by default) |

### Battery Extended

Additional battery data complementing the battery pack/module devices.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Max cell voltage | sensor | V | Highest individual cell voltage |
| Min cell voltage | sensor | V | Lowest individual cell voltage |
| Battery BPM status | sensor | — | Battery power management status code |
| Battery internal resistance | sensor | Ω | Measured internal resistance (disabled by default) |

### System Info Extended

System-level diagnostic data formerly only available via the E3DC web interface.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Filesystem usage | sensor | % | Storage space used, critical for avoiding system crashes |
| Filesystem size | sensor | — | Total filesystem size (disabled by default) |
| IP address | sensor | — | Device IP address (disabled by default) |
| Update status | sensor | — | Firmware update status |
| Server online | binary_sensor | — | E3DC portal connection status |
| System rebooting | binary_sensor | — | Whether a system reboot is in progress |

### EMS Extended

Energy Management System sensors providing insight into remaining power
capabilities and active limits.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Remaining charge power | sensor | W | Available battery charge headroom |
| Remaining discharge power | sensor | W | Available battery discharge headroom |
| Used charge limit | sensor | W | Currently active charge power limit |
| Used discharge limit | sensor | W | Currently active discharge power limit |
| Generator active | binary_sensor | — | Generator state (disabled by default) |

### Wallbox Diagnostics

Per-wallbox diagnostic sensors providing detailed error, warning and
temperature readings.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Diagnostic errors | sensor | — | Wallbox error flags (disabled by default) |
| Diagnostic warnings | sensor | — | Wallbox warning flags (disabled by default) |
| Temperature 1 | sensor | °C | First temperature sensor (disabled by default) |
| Temperature 2 | sensor | °C | Second temperature sensor (disabled by default) |

### Wallbox Per-Phase Metering

When the wallbox provides its own phase meters, per-phase power and energy
sensors are created. These are separate from the wallbox consumption
sensors above: `consumption-net`/`-sun` split the power by *source*
(grid vs. solar), while the per-phase sensors show the *physical* power on
each conductor.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Power L1 / L2 / L3 | sensor | W | Per-phase charging power |
| Energy L1 / L2 / L3 | sensor | kWh | Per-phase energy counter (disabled by default) |
| Active phases | sensor | — | Active-phase bitmask (`7` = all three) (disabled by default) |

Only created when the device answers the `WB_REQ_PM_*` tags with numeric
values; models without wallbox metering get no such entities.

### EMS Configuration & Limits

Energy Management System configuration values and safety limits.

| Entity | Type | Unit | Description |
|--------|------|------|-------------|
| Emergency power reserve | sensor | Wh | Minimum battery charge reserved for backup power |
| Peak shaving power | sensor | W | Peak shaving power limit |
| Maximum fuse power | sensor | W | Maximum fuse power setting |
| Connected power | sensor | W | Connected power setting |
| Emergency power delay | sensor | s | Delay before emergency power activates |

### Configuration Controls

These entities allow changing system parameters. All are in the CONFIG
entity category.

**Numbers (set power/energy limits):**

| Entity | Range | Unit | Description |
|--------|-------|------|-------------|
| Emergency power reserve | 0–20000 | Wh | Battery charge reserved for backup |
| Peak shaving power limit | 0–30000 | W | Maximum grid draw limit |
| Maximum fuse power | 0–100000 | W | Fuse power limit |
| Connected power | 0–100000 | W | Connected power setting |
| Emergency power delay | 0–3600 | s | Backup power activation delay |
| Inverter power limit | 0–20000 | W | PV inverter power cap |

**Switches (enable/disable features):**

| Switch | Description |
|--------|-------------|
| Wallbox during emergency power | Allow wallbox charging during backup power |
| Balanced phases | Phase balancing on/off |
| Error buzzer | Audible error alarm on/off |
| Inverter silent mode | Suppress inverter relay clicking |
| Battery training mode | Battery calibration/training mode |
| Auto phase switch | Automatic 1/3-phase wallbox switching (per wallbox) |

**Selects (choose operating modes):**

| Select | Options | Description |
|--------|---------|-------------|
| Regulator mode | device-specific | EMS regulator operating mode |
| Regulator strategy | device-specific | EMS regulation strategy |
| Generator mode | device-specific | Backup generator mode |

### System Controls (Buttons)

Buttons that trigger one-shot system commands. Use with caution.

| Button | Description |
|--------|-------------|
| Start emergency power test | Triggers a controlled off-grid test of the backup power system |
| Confirm errors | Acknowledges all currently pending system errors |
| System reboot | Restarts the E3DC unit (**disabled by default**, requires user activation) |
| Restart application | Reloads application without OS reboot (**disabled by default**) |
| Abort charging | Stops an active wallbox charging session (per wallbox) |
| Charge until full | Forces wallbox to full charge (**disabled by default**, per wallbox) |
| Inverter self-test | Runs PV inverter diagnostic (**disabled by default**) |
| Discharge battery until empty | Forces complete battery discharge (**disabled by default**) |
| DC/DC converter to idle | Puts DC-DC converter in idle state (**disabled by default**) |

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
