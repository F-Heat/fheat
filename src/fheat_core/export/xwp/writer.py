"""Write features as GML and check the file against the XSD.

GML is the only format (docs/xwp_mapping.md, "JSON-FG").
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Iterable

import shapely
from shapely.geometry.polygon import orient

from fheat_core.export.xwp import mapping
from fheat_core.export.xwp.builder import Feature

SUFFIX = ".gml"
COORDINATE_DECIMALS = 3  # mm

#: the tag of the version, not ``main``: there the next version replaces the XSD
XSD_URL = ("https://gitlab.opencode.de/xleitstelle/xwaermeplan/spezifikation/-/raw/"
           f"{mapping.SCHEMA_VERSION}/xsd/waermeplan.xsd")
SF_NAMESPACE = "http://www.opengis.net/ogcapi-features-1/1.0/sf"
SF_XSD = "http://schemas.opengis.net/ogcapi/features/part1/1.0/xml/core-sf.xsd"
GML_NAMESPACE = "http://www.opengis.net/gml/3.2"
XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"
XSI_NAMESPACE = "http://www.w3.org/2001/XMLSchema-instance"


def gml_path(path) -> Path:
    """``path`` as a Path; ValueError unless it names a GML file."""
    path = Path(path)
    if path.suffix.lower() != SUFFIX:
        raise ValueError(f"{path}: the suffix must be {SUFFIX}; XWaermeplan is written as GML only.")
    return path


def write(features: Iterable[Feature], srid: int, path) -> Path:
    """Write ``features`` with coordinates in ``EPSG:<srid>`` to the GML file ``path``."""
    from lxml import etree

    path = gml_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    root = etree.Element(
        f"{{{SF_NAMESPACE}}}FeatureCollection",
        nsmap={None: mapping.NAMESPACE, "gml": GML_NAMESPACE, "xlink": XLINK_NAMESPACE,
               "xsi": XSI_NAMESPACE, "sf": SF_NAMESPACE},
        attrib={
            f"{{{XSI_NAMESPACE}}}schemaLocation": (
                f"{mapping.NAMESPACE} {XSD_URL} {SF_NAMESPACE} {SF_XSD} "
                f"{GML_NAMESPACE} https://schemas.opengis.net/gml/3.2.1/gml.xsd"
            ),
            _gml("id"): f"GML_{uuid.uuid4()}",
        },
    )
    for feature in features:
        member = etree.SubElement(root, f"{{{SF_NAMESPACE}}}featureMember")
        element = etree.SubElement(member, _xwp(feature.featuretype), {_gml("id"): f"GML_{feature.id}"})
        _attributes(element, feature.featuretype, feature.properties, srid, f"GML_{feature.id}_geometry")
    etree.ElementTree(root).write(str(path), pretty_print=True, xml_declaration=True, encoding="UTF-8")
    return path


def _gml(name: str) -> str:
    return f"{{{GML_NAMESPACE}}}{name}"


def _xwp(name: str) -> str:
    return f"{{{mapping.NAMESPACE}}}{name}"


def _attributes(parent, class_name: str, properties: dict, srid: int, geometry_id: str) -> None:
    """The attributes of one object or data type, in the order of its table, which is that of the XSD."""
    from lxml import etree

    for name, attribute in mapping.CLASSES[class_name].items():
        if name not in properties:
            continue
        value = properties[name]
        element = etree.SubElement(parent, _xwp(name))
        if attribute.source == "geometry":
            _geometry(element, value, srid, geometry_id)
        elif attribute.source == "reference":
            element.set(f"{{{XLINK_NAMESPACE}}}href", f"#GML_{value}")
        elif attribute.source == "nested":
            _attributes(etree.SubElement(element, _xwp(attribute.name)), attribute.name, value, srid, geometry_id)
        elif attribute.uom is not None:
            element.set("uom", value["uom"])
            element.text = str(value["value"])
        else:
            element.text = str(value)


def _geometry(parent, geometry, srid: int, geometry_id: str) -> None:
    """A MultiPolygon as gml:MultiSurface or a MultiLineString as gml:MultiCurve."""
    from lxml import etree

    areal = geometry.geom_type == "MultiPolygon"
    multi = etree.SubElement(parent, _gml("MultiSurface" if areal else "MultiCurve"),
                             {_gml("id"): geometry_id, "srsName": f"EPSG:{srid}"})
    for i, part in enumerate(geometry.geoms):
        member = etree.SubElement(multi, _gml("surfaceMember" if areal else "curveMember"))
        element = etree.SubElement(member, _gml("Polygon" if areal else "LineString"),
                                   {_gml("id"): f"{geometry_id}_{i}"})
        if not areal:
            _positions(element, part)
            continue
        part = orient(part)  # exterior counterclockwise, interiors clockwise
        for name, rings in (("exterior", [part.exterior]), ("interior", part.interiors)):
            for ring in rings:
                _positions(etree.SubElement(etree.SubElement(element, _gml(name)), _gml("LinearRing")), ring)


def _positions(parent, line) -> None:
    from lxml import etree

    coordinates = shapely.get_coordinates(line).ravel()
    etree.SubElement(parent, _gml("posList")).text = " ".join(f"{c:.{COORDINATE_DECIMALS}f}" for c in coordinates)


def validate_gml(path, schema_dir) -> list[str]:
    """XSD findings of a written GML file, offline.

    ``schema_dir`` holds ``waermeplan.xsd`` of the written version and a
    ``catalog.xml`` (OASIS XML catalog) that maps the imported OGC and W3C
    schemas to local copies; nothing is fetched from the network.
    """
    from lxml import etree

    schema_dir = Path(schema_dir).resolve()  # the import below needs a file URI
    ns = "{urn:oasis:names:tc:entity:xmlns:xml:catalog}"
    catalog = etree.parse(str(schema_dir / "catalog.xml")).getroot()
    local = {u.get("name"): str(schema_dir / u.get("uri")) for u in catalog.iter(f"{ns}uri")}

    class CatalogResolver(etree.Resolver):
        def resolve(self, url, pubid, context):
            return self.resolve_filename(local[url], context) if url in local else None

    parser = etree.XMLParser(no_network=True)
    parser.resolvers.add(CatalogResolver())
    xsd = schema_dir / "waermeplan.xsd"
    namespace = etree.parse(str(xsd)).getroot().get("targetNamespace")
    # the root element is sf:FeatureCollection, so both schemas are needed
    wrapper = (
        '<schema xmlns="http://www.w3.org/2001/XMLSchema">'
        f'<import namespace="{namespace}" schemaLocation="{xsd.as_uri()}"/>'
        f'<import namespace="{SF_NAMESPACE}" schemaLocation="{SF_XSD}"/>'
        "</schema>"
    )
    schema = etree.XMLSchema(etree.fromstring(wrapper.encode(), parser))
    document = etree.parse(str(path), etree.XMLParser(no_network=True))
    if schema.validate(document):
        return []
    return [f"line {e.line}: {e.message}" for e in schema.error_log]
