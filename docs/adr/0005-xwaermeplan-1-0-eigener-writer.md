# ADR 0005: XWärmeplan 1.0, GML ohne xplan-tools

- Status: angenommen
- Datum: 15.12.2026
- Löst ab: [ADR 0002](0002-xwaermeplan-xplan-tools.md), Entscheidungen 1, 2, 5 (Abgleich mit dem Modell) und 7
- Ergänzt: [ADR 0004](0004-xwaermeplan-zwei-ausgaben.md)

## Kontext

Seit 10.12.2026 gilt XWärmeplan 1.0. xplan-tools 1.26 und der Nachfolger `xmas-core` (2.0.0rc32, Python 3.14) kennen nur 0.9.6; ein Termin für 1.0 ist nicht bekannt. F|Heat muss kein XWärmeplan lesen oder umwandeln, nur die ausgegebene Datei muss konform sein.

## Entscheidungen

1. **F|Heat schreibt die GML selbst** (`writer.py`, lxml) aus der Tabelle `mapping.CLASSES`. Die Tabelle steht in der Reihenfolge der XSD; ein Test prüft das.
2. **Maßstab ist die XSD.** `schema_dir` ist Pflicht: Ohne Prüfung gegen die XSD gibt es keine Datei. Die Prüfebene „Aufbau“ (xplan-tools) entfällt.
3. **Regeln außerhalb der XSD** stehen in `Konsistenzbedingungen.pdf`. Die für die geschriebenen Klassen stehen in `mapping.py` und werden in `XWPExportConfig`, den Mappern und der Ebene Konformität geprüft.
4. **Baujahr nach Jahrzehnten** (`ueberwiegendBaujahrJZ`): Jede LANUV-Klasse fällt eindeutig in eine Klasse. In den Mikrozensus-Klassen wäre „ab 2016“ nicht eindeutig.
5. **Netzlänge mit Hausanschlüssen.** Der Standard verlangt die „Gesamtlänge des Netzes“; der technische Plan sah die Trasse vor.
6. **Kein `eeNachEnergietraeger`.** Die Option `source_energy_carrier` schrieb die eingespeiste Wärme als Endenergie. Endenergie ist der eingesetzte Energieträger, den F|Heat nicht berechnet.
7. **Versorgungsgebiete sind die eingezeichneten Planungsgebiete** (`planning_area_gdf`), nicht die Eignungspolygone. Nach WPG § 3 fasst die planungsverantwortliche Stelle ein beplantes Teilgebiet zusammen; die Eignungspolygone sind ein Rechenergebnis, ihre Zahl hängt vom Puffer ab (Burgsteinfurt: 686 bei 0,5 m).
8. **Ein Baublock sind die beheizten Gebäude mit derselben `block_id`** (NRW: `Block_ID` des LANUV), nicht mehr jedes Gebäude für sich (ADR 0004 Nr. 5). Gebäudetyp und Baujahr sind die überwiegenden nach der Zahl der Gebäude. Ein Gebäude ohne Kennung bleibt ein eigener Baublock; der Gemeindename, den das LANUV als Sammelkennung einträgt, gilt als keine Kennung.

## Folgen

- Keine Abhängigkeit von xplan-tools und der GDAL-Python-Bindung; das Extra `[xwp]` ist nur noch lxml und läuft mit jeder Python-Version von F|Heat.
- Eine neue Version des Standards heißt: XSD und Einheiten in `tests/fixtures/xwp/` tauschen, `mapping.py` anpassen, bis `tests/test_xwp_evidence.py` grün ist, und die Konsistenzbedingungen lesen.
- fheat-web liest Beschreibungen aus dem Modell von xplan-tools (`builder.appschema`) und braucht die XSD 1.0; beides muss es mit dem neuen `FHEAT_REF` umstellen.
