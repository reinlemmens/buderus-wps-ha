# Panel settings: circuits 3 and 4

Settings read off the heat pump's front panel (installer level), with the date each
value was seen. Circuit layout: see [installation-config.md](installation-config.md)
(C3 = App 0 floor, module E13; C4 = App 2 floor, module E14).

## Menu structure: Circuit 2, 3, ... (mixed circuits)

From the installation manual's menu overview (Tabel 30). Item names as the panel shows
them in English, with the Dutch manual name in brackets. Items marked ✓ were
photographed on 2026-12-02.

```
Installer level
└── Circuit 2, 3, ...
    ├── Mixing valve mode (Shuntklepstand) ✓
    ├── Heating curve (Stooklijn)
    ├── Room sensor (Kamersensor), accessory
    │   ├── Room temperature influence (Invloed kamertemperatuur), if installed
    │   └── Confirm room sensor (Bevestigen kamersensor)
    ├── Temp. increase/decrease (Temp.toename/-afname inst.), without room sensor
    └── Regulator settings (Regelaarinstellingen) ✓
        ├── P constant
        ├── I constant
        ├── D constant
        ├── Minimum PID signal
        ├── Maximum PID signal
        ├── Mixing valve running time
        ├── Mixing valve fully closed
        └── Mixing valve start closing
```

The "Knob operating range" item (Bedrijfsgebied knop, 0–6 K, factory 6 K = ±3 K at the
knob's end stops) exists only under Circuit 1. The manual says room sensors for
circuits 2, 3, ... have no knob, so the item isn't shown there. Confirmed on the panel on
2026-12-02: Circuit 4 → Room sensor has no such item. The fixed −3.0 K room setpoint
offset that E14 applies on C4 (issue #23) therefore can't be changed from this menu.

## Snapshot 2026-12-02 08:25 (local, UTC+1)

18 photos, `PXL_20261202_072459782.jpg` … `PXL_20261202_072525252.jpg` (file names are
UTC, 07:24:59–07:25:25). Nothing was changed.

| Setting | C3 | C4 | Factory (Tabel 173) |
|---|---|---|---|
| Mixing valve mode | Heating | not photographed | |
| Regulator settings → P constant | 1.0 | 1.0 | 1 |
| I constant | 300.0 | 300.0 | 300 |
| D constant | 0.0 | 0.0 | 0.0 |
| Minimum PID signal | 0% | 0% | 0% |
| Maximum PID signal | 100% | 100% | 100% |
| Mixing valve running time | 300s | 300s | 300s |
| Mixing valve fully closed | 2.0K | 2.0K | 2K |
| Mixing valve start closing | 2.0K | 2.0K | 2K |
| Room sensor → Knob operating range | not present | not present | (Circuit 1 only) |

- **C3 vs C4: identical, all at factory defaults.** The regulator settings don't explain
  the C4 offset.
- Which photos are C4 is inferred: the first eight (08:24:59–08:25:07 local) show only
  the "Regulator settings" header. They were taken before the user went back up to the
  circuit menu, which then shows "Circuit 3" (08:25:13 "Mixing valve mode", 08:25:16
  "Regulator settings"). The eight that follow (08:25:18–08:25:25) are C3.

## Earlier panel values (not re-photographed on 2026-12-02)

| Date | Circuit | Setting | Value | Source |
|---|---|---|---|---|
| 2026-11-19 ~16:00 | C4 | Room temperature influence | 3.0 → 5.0 (changed by user) | menu change + bus diff |
| 2026-11-21 12:07 | C3 | Room temperature normal | 21.5 | menu photo |
| 2026-11-21 12:07 | C3 | Room temperature influence | 5.0 | menu photo, module idx 218 = 0x0032 |
| 2026-11-21 12:08 | C4 | Room temperature influence | 5.0 | module idx 218 = 0x0032 |
| 2026-11-23 / 25 | C4 | Confirm room sensor | Yes → No when stacked alarm popups were confirmed with OK | HA history + bus recording (#23) |
