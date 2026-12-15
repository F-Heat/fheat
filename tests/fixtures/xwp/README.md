# Testdaten XWärmeplan

## Beispiel Burgsteinfurt (Golden-File-Test)

`burgsteinfurt_auszug.gpkg` ist ein Ausschnitt der NRW-Rohdaten um das Beispiel-Planungsgebiet (`examples/planungsgebiet.gpkg`, plus 150 m Rand), abgerufen über den F|Heat-NRW-Adapter:

| Layer | Inhalt | Quelle, Lizenz |
|---|---|---|
| `gebaeude` | 1471 Gebäude mit Wärmebedarf, Typ, Block-ID | LANUV NRW, Datensatz Kommunale Wärmeplanung (opengeodata.nrw.de), voraussichtlich Datenlizenz Deutschland – Namensnennung – 2.0 (vor Veröffentlichung prüfen) |
| `strassen` | 182 Straßenabschnitte | wie oben |
| `flurstuecke` | 959 Flurstücke | Geobasis NRW, ALKIS (INSPIRE-Flurstücke), Datenlizenz Deutschland – Zero – 2.0 |
| `planungsgebiet` | Planungsgebiet des Beispiels | F\|Heat |

`golden_burgsteinfurt.json` hält die Kennzahlen des daraus erzeugten Wärmeplans fest (`tests/test_xwp_golden.py`). Nach einer gewollten Änderung des Mappings mit `FHEAT_UPDATE_GOLDEN=1 python -m pytest tests/test_xwp_golden.py` neu schreiben und den Diff prüfen.

## XSD 1.0 für die Offline-Prüfung

`xsd-1.0/` enthält die XSD des Standards und alle importierten Schemas mit einem XML-Katalog (`catalog.xml`), damit die Schemaprüfung kein Netz braucht. Nicht von Hand ändern.

| Ordner | Quelle | Stand |
|---|---|---|
| `waermeplan.xsd` | XLeitstelle, https://gitlab.opencode.de/xleitstelle/xwaermeplan/spezifikation, `xsd/waermeplan.xsd` | Tag `1.0` (Commit `3a87246`, 10.12.2026), Git-Blob `22c972f46e9fe4453b8e95a3af9859ec1df4e884` |
| `schemas.opengis.net/` (GML 3.2.1, ISO 19139, OGC API Features `core-sf`, GML-SF-Profil) | Open Geospatial Consortium, http://schemas.opengis.net | abgerufen 12.10.2026 |
| `www.w3.org/` | W3C, http://www.w3.org/1999/xlink.xsd und http://www.w3.org/2001/xml.xsd | abgerufen 12.10.2026 |

Zeilenenden auf LF vereinheitlicht, sonst unverändert.

## Belege aus dem Original (`tests/test_xwp_evidence.py`)

`tests/test_xwp_evidence.py` prüft die Tabellen in `mapping.py` gegen diese Dateien.

| Datei | Quelle im Repo `spezifikation` (Tag `1.0`) | Stand |
|---|---|---|
| `oak-1.0-einheiten.json` | `objektartenkatalog/XWaermeplan.zip`, Git-Blob `715ea8f6c96c4abb4fcaea59d58a570cbcbb01ad` | erzeugt mit `python scripts/extract_xwp_units.py <ZIP> tests/fixtures/xwp/oak-1.0-einheiten.json` |

`oak-1.0-einheiten.json` enthält Klasse → Attribut → Maßeinheit aus den Paketen `WP_Basisobjekte`, `WP_Raumobjekte` und `WP_Reporting`; die übrigen Pakete im ZIP sind veraltet. Die XSD selbst führt keine Einheiten. Im Katalog fehlt bei `°C` das Grad-Zeichen (U+FFFD); das Skript setzt es wieder ein (`REPAIRS`). Nicht von Hand ändern.

## Lizenz

- **OGC-Schemas:** OGC Document/Software Notice, https://www.ogc.org/about/policies/ ; Weitergabe mit Herkunftsangabe erlaubt.
- **W3C `xml.xsd`, `xlink.xsd`:** W3C Software and Document License.
- **XWärmeplan (XLeitstelle):** Das Repo `spezifikation` enthält keine Lizenzdatei. Die Datei liegt hier nur zur Validierung in den Tests; die Nutzungsbedingungen sind bei der XLeitstelle zu klären.
