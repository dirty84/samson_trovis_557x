# Fork dirty84 – FW-2.00-Delta auf Toms Integration

Basis: [Tom-Bom-badil/samson_trovis_557x](https://github.com/Tom-Bom-badil/samson_trovis_557x) `v2026.12.1-beta3` (ee7dfce), trovis-modbus 3.2.2.
Geprüft an: TROVIS 5573-0001, FW 2.00, HW 129, Anlage 1.0 (Diskussion [#95](https://github.com/Tom-Bom-badil/samson_trovis_557x/discussions/95)).

Der Fork enthält nur, was Toms Stand für FW 2.00 noch fehlt. Jeder Teil kann entfallen, sobald Tom ihn übernimmt.

| Teil | Dateien | Warum | Entfällt, wenn |
|---|---|---|---|
| Betriebsart ohne HR40074 | `fw200_compat.py`, `__init__.py` (`_async_set_operating_mode`) | Die Library prüft STANDBY/TAG/NACHT über `active_mode` (HR40074..77). FW 2.00 hat die Register nicht, der Schreibvorgang bricht ab. Bestätigung stattdessen über Status-Coils, Ownership-Coil (CL90) oder Readback des Befehlsregisters. Felddaten: Das Standby-Bit (CL1009) bleibt bei GLT-Standby meist 0, CL90 stimmt immer. | trovis-modbus bestätigt ohne `active_mode` |
| Anzeige der Betriebsart | `select.py`, `fw200_compat.py` | Ohne `active_mode` zeigt die Select-Entität bei GLT `unknown`. Der zuletzt über HA gesetzte Modus wird angezeigt, solange CL90 auf GLT steht. | wie oben |
| Kaputte Coil-Exceptions lernen | `fw200_compat.py`, `coordinator.py` (`_async_diagnose_garbled_block`) | FW 2.00 antwortet auf fehlende Coils mit einem defekten Exception-Frame statt 0x02. Toms Auto-Ausschluss sieht das nicht. Hier wird es in dieselbe firmware-gebundene Auto-Liste gelernt (jede Adresse 2× einzeln bestätigt). | Tom lernt `ModbusProtocolError` mit Call-Präfix |
| Kurze Verbindungsabbrüche überbrücken | `link_grace.py`, `coordinator.py` (`_bridge_link_error`) | ESP-Aussetzer machen sonst alle Entitäten für einen Poll unavailable. Bis 180 s bleiben die letzten echten Werte, Wiederholung alle 15 s. | Tom bietet Ähnliches an |
| Setup-Wiederholung ohne Anlagenkennziffer | `setup_guard.py`, `__init__.py` | Bricht die Verbindung zwischen Identitäts-Read und erstem Poll ab, fehlen Kp/Tn/Ty bis zum nächsten Reload. | Tom prüft `system_code` nach dem ersten Poll |
| Langzeitstatistik der Soll-Werte | `sensor.py` | VL-Soll, RL-Soll und max. VL-Soll ändern sich laufend; ohne `state_class` endet die Statistik. | Tom setzt `measurement` |

Weggefallen gegenüber `v2026.09.9-fw200g` (bei Tom enthalten): Auto-Ausschluss bei 0x02, Ausschlüsse beim Rekonfigurieren behalten, Fühler-Erkennung mit Ausschlüssen, Timeout 5 s und Abstand 0,2 s (Library), Resync nach fremder Antwort (`ModbusDesyncError` in modbus-connection), Rückgabe auf Automatik ohne `active_mode` (Library 3.2.2).

## Hinweis zu den Ausschlusslisten

Die im alten Fork gelernten Listen liegen als Text in den Optionen. Toms Integration übernimmt sie als **manuelle** Ausschlüsse. Manuelle Ausschlüsse überleben ein Firmware-Update. Vor einem Update auf 2.63/3.x deshalb beide Textfelder leeren, sonst bleiben HR40074..77 (`active_mode`) ausgeschlossen.

## Neu aufsetzen auf einen neuen Upstream-Stand

```bash
git fetch https://github.com/Tom-Bom-badil/samson_trovis_557x main:refs/remotes/upstream/main
git rebase --onto upstream/main <letzter-upstream-commit> fw200-on-beta3
PYTHON_BIN=python3 ./script/run_checks.sh
```
