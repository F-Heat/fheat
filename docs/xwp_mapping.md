# XWärmeplan mapping

F|Heat → XWärmeplan 1.0, as implemented in [`fheat_core/export/xwp/`](../src/fheat_core/export/xwp/). Status 15.12.2026.

Every exported class has a table of its attributes in `mapping.py` (`CLASSES`): for each attribute the source (a column of an F|Heat layer or a key of the network summary, both as constants of `fheat_core/columns.py`, a field of `XWPExportConfig`, a field of the network, a rule F|Heat derives, a nested data type, the geometry or a reference set by the builder), the F|Heat unit, the XWärmeplan unit with the factor between them and the code list. `mappers.py` picks the F|Heat objects and fills each class from its table; the few values F|Heat derives (suitability stage, interim year; id, building type and construction period of a building block) are the `RULES` there. The rest of the export names no class, attribute or code of XWärmeplan, so a change of the standard touches `mapping.py` and the test data.

Two tests keep the table honest: `tests/test_xwp_evidence.py` against the original of the XLeitstelle (XSD, with the order of the attributes, and feature catalogue) and against F|Heat, every source has to exist in the F|Heat schemas (`schemas.py`), so a renamed column fails a test before an export; `tests/test_xwp_mappers.py` that the records hold exactly the attributes of the table and that the export reads no column or summary key as text.

Version 1 writes `WP_Plan` with one `WP_Bereich` (mode `plan`) or only the `WP_Bereich` (mode `fragment`), plus `WP_Waermelinie`, `WP_Waermenetz`, one class of supply areas and the heated buildings as `WP_GebaeudeBaublock` (E12). The export writes GML only, checked against the XSD; JSON-FG is not offered (see "JSON-FG" below).

## Guiding rule

F|Heat writes what it computes in the XWärmeplan standard; it is not a tool for the heat planning itself. The technical plan (Philipp Sommer, 19.10.2026) sets the scope: what F|Heat does not compute comes from `XWPExportConfig` with that plan's defaults. Nothing beyond it except the building blocks (E12): no further object types, no decisions per area, no editing of plan content. Where the technical plan and the standard disagree, the technical plan applies unless the output would not conform; then the standard applies (decisions below). Why F|Heat keeps its internal names and writes XWärmeplan only at the edge: [ADR 0004](adr/0004-xwaermeplan-zwei-ausgaben.md).

## Sources

Every row names its source in the column **Source**:

| Short | Source |
| --- | --- |
| XSD | `waermeplan.xsd` 1.0, element and multiplicity (`tests/fixtures/xwp/xsd-1.0/`, Git blob `22c972f`) |
| OAK | feature catalogue 1.0, unit of a measure (`objektartenkatalog/XWaermeplan.zip`, extract in `tests/fixtures/xwp/oak-1.0-einheiten.json`) |
| KB | `Konsistenzbedingungen.pdf` of 8.12.2026, conditions the XSD does not enforce, by class and number |
| TP | technical plan, section "Mapping matrix" unless named otherwise |
| LANUV | the building data of the LANUV NRW, `KWP-NRW_meta.zip` in [opengeodata.nrw.de/produkte/umwelt_klima/energie/kwp/](https://www.opengeodata.nrw.de/produkte/umwelt_klima/energie/kwp/): "Kurzdokumentation Raumwärmebedarfsmodell NRW" (version 2, 17.12.2024) and the column documentation `Dokumentation_Spalten_Raumwaerme.xlsx` |
| ALKIS | ALKIS object catalogue, attribute `gebaeudefunktion` of `AX_Gebaeude` ([ALKIS-OK des Freistaates Sachsen](https://www.landesvermessung.sachsen.de/content/Anlage_01_ALKIS-OK_SN.html), on the AFIS-ALKIS-ATKIS application schema) |
| Interpretation | neither says it; reason in the section below |

## Plan and area

| XWärmeplan | Source | Transformation | Source |
| --- | --- | --- | --- |
| `WP_Plan.name` | `XWPExportConfig.plan_name` | | XSD `WP_Plan/name` 1..1; TP |
| `WP_Plan.planungsverantwortlicheStelle` | `municipality_name`, `municipality_key` | `WP_Gemeinde` with `name` and `regionalSchluessel12` = RS (rule below) or `regional_key` | XSD `WP_Plan/planungsverantwortlicheStelle` 1..1, `WP_Gemeinde/name` 1..1; TP |
| `WP_Plan.verfahrensart` | `procedure` | default 1000 Regelverfahren | XSD `WP_VerfahrenArtType`; TP |
| `WP_Plan.gesetzlicheGrundlage` | `legal_basis` | default 1000 WPG; 2000 for `procedure` 4000, 5100, 5200 and 3000, 4000 or 9999 for 9000 | XSD `WP_GesetzlicheGrundlageType`; TP; KB `WP_Plan` 2, 3 |
| `WP_Plan.planstatus` | `plan_status` | no default; 2000 (only the suitability check) is refused | XSD `WP_PlanStatusType`, 1..1 |
| `WP_Plan.reporting` | `reporting` | no default; 1000 and 4000 (aggregated data in the plan) are refused, F\|Heat writes none | XSD `WP_ReportingDatenType`, 1..1 |
| `WP_Plan.zieljahr` | `target_year` | default 2045, as text | XSD `WP_Plan/zieljahr` 1..1 (string); TP |
| `WP_Plan.basisJahrDatenerfassung` | `base_year` | as text | XSD 1..1 (string); TP |
| `WP_Plan.beschlussDatum` | `decision_date` | mandatory for `planstatus` 5000, 6000, 7000 | XSD 0..1; KB `WP_Plan` 8 |
| `WP_Plan.raeumlicherGeltungsbereich` | `boundary=` of the export, else union of `parcels_gdf` | MultiPolygon | XSD 1..1 MultiSurface; TP |
| `WP_Bereich.nummer`, `.name` | `area_number` (0), `area_name` ("F\|Heat") | | XSD `WP_Bereich/nummer`, `/name` 1..1; Interpretation (values) |
| `WP_Bereich.geltungsbereich` | plan boundary | only in mode fragment: the XSD wants it only where it differs from the plan | XSD 0..1 MultiSurface |
| `WP_Bereich.gehoertZuPlan` | the `WP_Plan`; in mode fragment `plan_id`, without one `uuid5` of the RS | the municipality's plan, not in the file; a derived id is named in the report's notes | XSD `WP_Bereich/gehoertZuPlan` 1..1; decision 21.10.2026 |

**Regionalschlüssel.** Since 2009 a municipality outside any association repeats its three-digit code after a 0: RS = AGS[0:5] + "0" + AGS[5:8] + AGS[5:8]. Steinfurt 05566084 → 055660084084, Münster (kreisfrei) 05515000 → 055150000000. Every NRW municipality is outside any association; the NRW adapter gives the AGS as `NRWDataAdapter.municipality_key`. For a member of an Amt, Samt- or Verbandsgemeinde the RS has to be passed as `regional_key`. Source: Destatis (Krajzar, "Methoden – Verfahren – Entwicklungen" 1/2009), not XWärmeplan; the technical plan's form `ss r kk 0000 ggg` is the one before 2009 and gives the same key only for kreisfreie Städte.

## WP_Waermelinie (WPG Anlage 2 I.2.2)

| XWärmeplan | Source (`wld_gdf`) | Transformation | Source |
| --- | --- | --- | --- |
| `position` | geometry | LineString → MultiLineString | XSD 1..1 MultiCurve; TP |
| `waermeMenge` | `heat_demand` (kWh/a) | ÷ 1000 → MWh/a | XSD 0..1; OAK MWh/a; TP |
| `waermelinienDichte` | `heat_line_density` (kWh/(a·m)) | ÷ 1000 → MWh/(m·a) | XSD 1..1; OAK MWh/(m*a); TP |
| `laenge` | `length` (m) | unchanged | XSD 0..1; OAK m; TP |

Segments without heat demand, length or a density above 0 are left out (KB `WP_Waermelinie` 17). A segment that leaves the plan boundary is cut to it (TP "Consistency": geometries inside the area): `laenge` is the length inside, `waermelinienDichte` stays, `waermeMenge` = density × that length; a part shorter than 0.5 m is left out. The report's notes name how many segments were cut and how much heat demand lies outside. The density rule spreads a segment's heat demand evenly along the street, so the part outside takes its share even when the buildings it serves lie inside.

## WP_Waermenetz (WPG Anlage 2 I.2.8 a)

One per `NetworkResult` (a pipeline state in phase RESULTS).

| XWärmeplan | Source | Transformation | Source |
| --- | --- | --- | --- |
| `position` | every edge of `net_gdf` (route, house and source connections) | buffered by `network_buffer`, default `buffer_distance` of `FHeatConfig` (50 m), dissolved; cut to the plan boundary | XSD 1..1 MultiSurface (via `WP_Flaechenobjekt`); TP; E4 |
| `laenge` | `result_summary.total_network_length_m` | m, with the house connections | XSD `WP_ThermischesNetz/laenge` 1..1 "Gesamtlänge des Netzes"; OAK m; E16 |
| `anzahlGebaeudeAnschluss` | `result_summary.total_buildings` | connected buildings, not house-connection edges | XSD 1..1 "Anzahl der Gebäude mit Anschluss an das Netz"; TP |
| `status` | `network_status`, the same for every network | default 3000 potenziell | XSD `WP_NetzStatusType`, 1..1; TP |
| `medium` | `network_medium` | default 1000 Wasser | XSD `WP_TransportmediumType`, 0..1 (mandatory for existing networks, KB `WP_Waermenetz` 18); TP |
| `temperatur` | `result_summary.supply_temperature_c` | °C | XSD 0..1 (mandatory for existing networks, KB 23); OAK °C; TP |
| `name`, `netzID`, `betreiber` | `NetworkResult.name`, `.key`, `.operator` | | XSD 0..1 each |

`eeNachEnergietraeger` is not written (E3): it asks for the final energy, the fuel or electricity used. F\|Heat knows only the heat fed into the network, which for a heat pump is about three times the electricity.

## Supply areas

`supply_year` picks the class: `"zieljahr"` → `WP_WaermeversorgungsgebietZieljahr`, `"2030"`/`"2035"`/`"2040"` → `WP_WaermeversorgungsgebietStuetzjahr` with `stuetzjahr` 1000/2000/3000 (XSD `WP_StuetzjahrType`; TP). One area per polygon of `planning_area_gdf`, the planning areas the planner draws (E17).

| XWärmeplan | Source | Transformation | Source |
| --- | --- | --- | --- |
| `position` | geometry | cut to the plan boundary | XSD 1..1 MultiSurface; TP "Consistency" |
| `versorgungsart` | `supply_type`, the same for every area | default 40001 Prüfgebiet Wärmenetz; F\|Heat makes no decision per area | XSD `WP_WaermeversorgungsgebietTypType`, 1..1; TP |
| `waermeMenge` | `heat_demand` (kWh/a) of the heated buildings whose representative point lies in the area and the plan boundary | sum ÷ 1000 → MWh/a; where areas overlap, a building counts in each (named in the notes) | XSD 0..1 "Jährlicher Wärmebedarf aller Objekte, die dem Wärmeversorgungsgebiet zugeordnet sind"; OAK MWh/a |
| `eignungDezentraleVersorgung`, `eignungWasserstoffnetz` (target year only) | rule "no_statement" | 5000 for a Prüfgebiet (E2), else not written: F\|Heat does not assess decentral or hydrogen supply | XSD `WP_EignungsstufeType`, 0..1; mandatory in the Regelverfahren, KB `WP_WaermeversorgungsgebietZieljahr` 24–26; E2 |
| `eignungWaermenetz` (target year only) | rule "suitability": heat demand ÷ area with `suitability_thresholds` | 5000 for a Prüfgebiet (E2); otherwise the stage from the thresholds, not written without them, see below | XSD `WP_EignungsstufeType`, 0..1, same condition; TP; E2 |

**Why not the suitability polygons.** A supply area is a "beplantes Teilgebiet": parcels or blocks "von der planungsverantwortlichen Stelle für die Untersuchung der möglichen Wärmeversorgungsarten [...] zusammengefasst" (WPG § 3, quoted by the XSD at `WP_BeplantesTeilgebiet`). The planning area is that choice; the suitability polygons are a result of the analysis whose number depends on `buffer_distance` (with 0.5 m nearly every block of Burgsteinfurt is one, 686 in all). They stay in the F\|Heat output.

**Why no suitability from the density by default.** A planning area holds streets and open spaces too, so its heat demand density is below the block density the guideline thresholds refer to.

## WP_GebaeudeBaublock (WPG Anlage 2 I.2.5, I.2.6)

WPG § 3, quoted by the XSD at `WP_Baublock`: a "Baublock" is "ein Gebäude oder mehrere Gebäude oder Liegenschaften", bounded on several or all sides by streets or other borders. F\|Heat writes one block per `block_id`: the heated buildings (`heat_demand` > 0) with the same id of the source (NRW: LANUV `Block_ID`), with their footprints (E13). A heated building without an id, e.g. of a source that has none, is a block of its own: "ein Gebäude" in the definition. A building counts when its representative point lies inside the plan boundary; its footprint is cut to it. Unheated buildings and buildings outside the plan boundary belong to no block; the notes count the heated ones outside. A block whose type and construction period are both unknown is left out and its buildings are counted in the notes (KB `WP_GebaeudeBaublock` 8).

Type and construction period are the predominant ones ("Überwiegender Gebäudetyp im Baublock", "Überwiegendes Baujahr der Gebäude"): the code most buildings of the block have, as the XSD counts buildings too in `WP_BaujahrAngaben/anteil`; at a tie the one with more floor area. Buildings of unknown type or period do not count; the block is 9998 only if all are unknown.

| XWärmeplan | Source (`buildings_gdf`) | Transformation | Source |
| --- | --- | --- | --- |
| `position` | the footprints | union, cut to the plan boundary, MultiPolygon | XSD 1..1 MultiSurface (via `WP_Flaechenobjekt`); E13 |
| `baublockId` | `block_id` | as it is; without one the hash of the area | XSD `WP_Baublock/baublockId` 0..1; S8 |
| `gebaeudetyp` | `function`, else `building_type` | see below | XSD 0..1 `WP_GebaeudeTypType`, mandatory in the Regelverfahren, KB 9; E14 |
| `ueberwiegendBaujahrJZ` | `construction_year`, else `age` | the decade class, see below | XSD 0..1 `WP_BaualtersklasseJZType`, mandatory in the Regelverfahren, KB 7; E15 |
| `nutzflaeche` | `floor_area` (m²) | sum ÷ 10 000 → ha, the whole building's also when its footprint is cut; not written when a building of the block has none | XSD 0..1 "Gesamtnutzfläche der Gebäude im Baublock in Hektar"; OAK ha; LANUV `NF` "Nutzfläche (Energiebezugsfläche)" |

**Building type of a building (E14).** First the ALKIS building function (`function`, four digits, also in the CityGML form `31001_1010`), in `mapping.FUNCTION_TYPES` for every one of the 232 functions the NRW adapter knows (`tests/test_xwp_evidence.py`). ALKIS records the predominant use ("Gebäudefunktion ist die zum Zeitpunkt der Erhebung vorherrschend funktionale Bedeutung des Gebäudes (Dominanzprinzip)"); `WP_GebaeudeTyp` 1000 is the Wohngebäude of GEG § 3, "überwiegend dem Wohnen", including homes.

| WP_GebaeudeTyp | ALKIS function | Reason |
| --- | --- | --- |
| 1000 | 1000 Wohngebäude, 1010 Wohnhaus, 1020–1025 Wohnheime (Kinder-, Senioren-, Schwestern-, Studenten-, Schullandheim), 1110 Wohngebäude mit Gemeinbedarf, 1210 Land- und forstwirtschaftliches Wohngebäude, 1311 Ferienhaus, 1312 Wochenendhaus, 3064 Obdachlosenheim, 3066 Asylbewerberheim | a Wohngebäude, or a home, which GEG § 3 counts with them. 1110: the subtype would follow the number of dwellings, which F\|Heat does not know (decision 22.10.2026) |
| 10001 | 1221 Bauernhaus, 1223 Forsthaus | decision 22.10.2026 |
| 10004 | 1100 Gemischt genutztes Gebäude mit Wohnen, 3052 Heilanstalt, Pflegeanstalt, Pflegestation | decision 22.10.2026 |
| 9998 | 9998 nach Quellenlage nicht zu spezifizieren | the source does not know the use |
| 20001 | 1121 Wohn- und Verwaltungsgebäude, 1122 Wohn- und Bürogebäude, 2020 Bürogebäude, 2030 Kreditinstitut, 2040 Versicherung, 2310 Gebäude für Handel und Dienstleistung mit Wohnen, 3010–3019 (Verwaltung, Parlament, Rathaus, Post(amt), Zollamt, Gericht, Botschaft, Kreisverwaltung, Bezirksregierung, Finanzamt) | "Büro-, Verwaltungs-, Amtsgebäude"; 1121, 1122, 2310: decision 22.10.2026 |
| 20002 | 1120 Wohngebäude mit Handel und Dienstleistungen, 1123 Wohn- und Geschäftsgebäude, 1222 Wohn- und Wirtschaftsgebäude, 2051–2056 Kaufhaus, Einkaufszentrum, Markthalle, Laden, Kiosk, Apotheke | "Gebäude des Groß- und Einzelhandels"; 1120, 1123, 1222: decision 22.10.2026 |
| 20003 | 2070–2073 Beherbergung (Hotel, Jugendherberge, Hütte mit Übernachtung), 2080–2083 Bewirtung (Gaststätte, Hütte ohne Übernachtung, Kantine) | "Beherbergung und Gastronomie" |
| 20004 | 3051 Krankenhaus, 3242 Sanatorium | "Krankenhäuser" |
| 20005 | 2092 Kino, 3030–3038 Gebäude für kulturelle Zwecke (Schloss, Theater, Konzertgebäude, Museum, Rundfunk, Veranstaltungsgebäude, Bibliothek, Burg), 3100 Gebäude für öffentliche Zwecke mit Wohnen | "Kultureinrichtungen"; 3100: decision 22.10.2026 |
| 20006 | 2160 Gebäude für Forschungszwecke, 3020–3024 Bildung und Forschung (allgemein und berufsbildende Schule, Hochschule, Forschungsinstitut), 3065 Kinderkrippe, Kindergarten, Kindertagesstätte | "Bildungseinrichtungen" |
| 20007 | 3210–3212 Sport, Turnhalle, Gebäude zum Sportplatz, 3230 Gebäude im Stadion | "Sporteinrichtungen" |
| 20008 | 3220–3222 Badegebäude, Hallenbad, Gebäude im Freibad, 3241 Badegebäude für medizinische Zwecke | "Schwimmbäder" |
| 20009 | 2140–2143 Vorratshaltung, Kühlhaus, Speicher, Lager; 2150 Speditionsgebäude | "Lagergebäude" |
| 20010 | 1130 Wohngebäude mit Gewerbe und Industrie, 1131 Wohn- und Betriebsgebäude, 1220 Land- und forstwirtschaftliches Wohn- und Betriebsgebäude, 2320 Gebäude für Industrie mit Wohnen, 2100–2121 Gewerbe und Industrie, Produktion, Fabrik, Betriebsgebäude, Brauerei, Brennerei, Werkstatt, Sägewerk; 2170–2172 Grundstoffgewinnung; 2200–2213 sonstige Gebäude für Gewerbe und Industrie, Mühlen, Schöpfwerk | "Industrie und Gewerbe"; 1130, 1131, 1220, 2320: decision 22.10.2026 |
| 2000 | every other function of the groups Wirtschaft oder Gewerbe (2xxx) and öffentliche Zwecke (3xxx), 1310 Gebäude zur Freizeitgestaltung, 1313 Gartenhaus | not predominantly Wohnen, no fitting subtype |

Without a known function the building type of F\|Heat (`building_type`) decides: EFH, RH, MFH and GMFH → 1000, NWG → 2000, anything else → 9998. LANUV names these the residential types (`WG_Typ`: "EFH = Ein- und Zweifamilienhaus, RH = Reihenhaus, MFH = Mehrfamilienhaus, GMFH = Großes Mehrfamilienhaus (inkl. Hochhäuser)") and separates them by touching buildings and floor area ("EFH: max. zwei Hauptgebäude, die sich berühren, mit max. 280 m² Nutzfläche; RH: min. drei …; MFH: Nutzfläche 280–400 m²; GMFH: > 400 m²", Kurzdokumentation, "Gebäudemerkmale" 7). The subtypes 10001–10004 count dwellings (1–2 freistehend, 1–2 gereiht, 3–12, 13 and more), which the LANUV types do not tell, so only the main category 1000 is verifiable. The NRW adapter sets NWG for every LANUV `WG_NWG` = NWG; the flex adapter documents EFH, RH, MFH and GMFH.

**Construction period of a building (E15).** First the construction year (`construction_year`, flex adapter), else the LANUV age class (`age`, the year after the type in `GEBAEUDETY`: "Wohngebäudetyp + Baualtersklasse"), else 9998. The NRW `BAK` is not used: it comes from `validFrom`, the date of the parcel record. Written is the class by decades (`JZ`), not the one after the Mikrozensus (`MZ`), whose 2011–2019 and "ab 2020" do not fit the LANUV class "ab 2016". A LANUV class across several periods gets the one with the larger part of its years, an even split would be 9998 (`mapping.construction_period`). A building the NRW adapter merged from parts of different classes ("1945, 2022") is 9998 unless the classes fall into one period.

| LANUV class | years (LANUV, "Gebäudemerkmale" 3) | WP_BaualtersklasseJZ |
| --- | --- | --- |
| 1900 | vor 1900 | 1100 vor 1919 |
| 1945 | 1900 bis 1945 | 2100 1919–1949 (27 of 46 years) |
| 1960 | 1946 bis 1960 | 3100 1950–1959 (10 of 15) |
| 1970 | 1961 bis 1970 | 3200 1960–1969 (9 of 10) |
| 1980 | 1971 bis 1980 | 3300 1970–1979 (9 of 10) |
| 1985 | 1981 bis 1985 | 3400 1980–1989 |
| 1995 | 1986 bis 1995 | 3500 1990–1999 (6 of 10) |
| 2000 | 1996 bis 2000 | 3500 (4 of 5) |
| 2005 | 2001 bis 2005 | 4100 2000–2009 |
| 2010 | 2006 bis 2010 | 4100 (4 of 5) |
| 2015 | 2011 bis 2015 | 4200 2010–2015 |
| 2022 | ab 2016 | 4300 ab 2016 |

The years of the classes are checked against the XSD (`tests/test_xwp_evidence.py`).

**Not written.**

- `WP_EnergieBaublock`: its `waermeMenge` and `waermeDichte` are "Erzeugernutzwärme" (XSD), the heat the generators deliver, losses in the building included. F\|Heat's heat demand is useful heat: LANUV "Raumwärmebedarf (Nutzenergie)" plus hot water, or the calculated demand. F\|Heat has no Erzeugernutzwärme, and without the two the class would carry nothing. The heat lines and supply areas take the heat demand, because their XSD documentation asks for "Wärmeverbrauch oder Wärmebedarf" without that restriction.
- `verteilungBaujahr`: optional, the predominant category is what the plan asks for.

**Data protection.** A block may hold a single building; whether the municipality publishes such blocks is its decision. The report's notes count them.

## Feature ids

`uuid5(<F|Heat namespace>, "<RS>/<feature type>/<key>")`, so reruns and plan updates keep the ids (TP "Architecture"):

| Feature | Key | Source |
| --- | --- | --- |
| `WP_Plan` | plan name (mode plan) | TP |
| `WP_Bereich` | `<plan name, plan_id or "">/<nummer>/<hash of the boundary>` | TP; the boundary keeps two exports into one plan apart |
| `WP_Waermelinie`, supply areas | hash of the geometry, normalised and rounded to 0.1 m | Interpretation: the WLD has no stable street id |
| `WP_Waermenetz` | `NetworkResult.key`, else its name, else `N01`, `N02`, … | TP |
| `WP_GebaeudeBaublock` | `block_id`, also written as `baublockId`; without one the hash of its area | Interpretation: the id of the source is stable, `building_id` is a running number |

A second feature with the same key gets `#2`. The `gml:id` of a geometry follows from that of its feature; only the root `gml:id` is new on every write. In mode fragment without `plan_id` the area refers to `uuid5(<F|Heat namespace>, "<RS>/WP_Plan")`, the same for every export of the municipality.

## Checks

The report collects all findings instead of stopping at the first, and **the file is written only when there is none**: the export writes `<name>.partial.gml` next to the target, checks it, and moves it into place only without findings (`report.file`), so a written file is verifiably conformant (TP "Validation and testing"):

1. **consistency**: valid, non-empty geometries inside the plan boundary (0.5 m tolerance); the heat lines carry the heat demand of the street segments inside the plan boundary (computed apart from the mapper); `laenge` of a network equals its network length; the supply areas carry the heat demand of the heated buildings inside them (computed apart from the mapper); every heated building inside the plan boundary, except those of unknown type and construction period, lies in exactly one building block, and the blocks carry the floor area of these buildings when every one has a floor area (both computed apart from the mapper). A geographic CRS is rejected before anything is built.
2. **conformity**: the conditions of the standard the XSD does not enforce (`mapping.CONFORMITY`): the three suitability stages of a target-year area in the Regelverfahren (`verfahrensart` 1000), `medium` and `temperatur` of an existing network (`status` 1000). Those on `WP_Plan` raise in `XWPExportConfig`; the mappers keep those on heat lines and building blocks.
3. **schema**: once the others have no finding, the GML against the XSD, offline through an XML catalog (`schema_dir=`, test data in `tests/fixtures/xwp/xsd-1.0/`). The package does not contain the XSD: the repository `spezifikation` has no licence file. The XSD does not check where references lead; the builder sets every one itself, to the area or the plan.

Besides the findings the report carries **notes**, which do not make it fail: which plan boundary was used (passed or the union of the parcels), how many heat lines were cut at it with the heat demand outside, which map features lie wholly outside it and were left out, how many heated buildings lie outside it and belong to no building block, that no planning area is drawn or that planning areas overlap, how many buildings are left out for want of type and construction period, how many building blocks hold a single building (data protection), and, in mode fragment, the derived plan id and that `WP_Bereich.nummer` has to be unique within the municipality's plan (XSD documentation of `nummer`).

## JSON-FG

Not offered (decision 22.10.2026): GML is enough for a conformant file.

## Not mapped

No XWärmeplan slot: nominal diameters, flow velocities, volume flows, simultaneity factor, heat losses per edge, the hourly load profile. They stay in the F|Heat GeoPackage and tables (TP). Out of scope for version 1 (TP "Summary"): the rest of the stock analysis (`WP_EnergieBaublock`, see above), energy balance, aggregates, measures, the heat source (`source_gdf`; the XSD has no class for the feed-in point of a network).

## Interpretations

Where neither the standard nor the technical plan decides:

- **Ids from a geometry hash** for heat lines and supply areas: the WLD has no stable street id, and the standard does not regulate ids (`implementierung`, `Referenzplaene/readme.md`).
- **`WP_Bereich` number 0, name "F|Heat"**: the XSD only asks for both; numbers start at 0 by default (XSD documentation of `nummer`).

## Decisions (E1–E4, E12–E17)

| | Technical plan | Standard | Decision | Implemented |
| --- | --- | --- | --- | --- |
| E1 Version | 0.9.5 with xplan-tools 1.20 on Python 3.12 | 1.0 since 10.12.2026; xplan-tools and its successor xmas-core know only 0.9.6 | 1.0, the GML written by F\|Heat (decision 15.12.2026, [ADR 0005](adr/0005-xwaermeplan-1-0-eigener-writer.md)) | yes |
| E2 Suitability from thresholds | stage from the heat demand density, thresholds in the config | code 5000 means "no statement possible (for versorgungsart = 4000)" | supply type Prüfgebiet (4000, 40001–40003) → 5000 in `eignungDezentraleVersorgung`, `eignungWaermenetz`, `eignungWasserstoffnetz`; thresholds only otherwise; option stays, off by default. Other supply types need all three stages in the Regelverfahren, which F\|Heat cannot give; the conformity check stops such an export | yes |
| E3 Energy carrier of the source | code from the config, quantity from F\|Heat | `endenergie` is final energy | not written: F\|Heat computes the heat fed in, not the final energy (decision 15.12.2026) | yes |
| E4 Network area | buffer around all edges, dissolved, width configurable, default `buffer_distance` | only asks for a MultiSurface | buffer around all edges of `net_gdf` (route, house and source connections), dissolved, cut to the plan boundary; width `network_buffer`, default the calculation's `buffer_distance` (50 m); no planning area | yes |
| E12 Building data | version 1 without building blocks | `WP_Baublock`: "ein Gebäude oder mehrere Gebäude oder Liegenschaften" (WPG § 3) | the heated buildings as `WP_GebaeudeBaublock` (decision 22.10.2026); no `WP_EnergieBaublock`, whose heat values are Erzeugernutzwärme | yes |
| E13 Building block | – | "ein Gebäude oder mehrere Gebäude" | the heated buildings with the same `block_id`, with their footprints (decision 15.12.2026; until then every building was a block); without an id every building of its own (NRW: also with the municipality name, the collective id of LANUV) | yes |
| E14 Building type | – | `WP_GebaeudeTyp`, 1000 after GEG § 3 | ALKIS function, else the LANUV type to the main category, else 9998 | yes |
| E15 Construction period | – | by decades (`JZ`) or after the Mikrozensus (`MZ`) | construction year, else the LANUV age class, to the `JZ` class with the larger part; else 9998 (decision 15.12.2026) | yes |
| E16 Network length | route length without house connections | "Gesamtlänge des Netzes" | with the house connections (decision 15.12.2026) | yes |
| E17 Supply areas | one per suitability polygon | "beplantes Teilgebiet", grouped by the planning authority (WPG § 3) | one per planning area the planner draws, also without a calculated network (decision 15.12.2026) | yes |

Further decisions of 21.10.2026, implemented: in mode `fragment` the municipality's `plan_id` is optional (without it, an id derived from the RS and a note in the report); the supply type and suitability per area (`SupplyDecision`) and the status per network are dropped, the config's values apply to every area and network.

## Open

Nothing.
