"""Feature records -> features with their ids and the references between them.

Sets what a record cannot know: the id of the feature, its geometry
attribute and the attributes with source "reference" in
``mapping.CLASSES``. The writer turns the features into GML.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from fheat_core.export.xwp import mapping
from fheat_core.export.xwp.config import XWPExportConfig
from fheat_core.export.xwp.mappers import plan_key

#: Namespace of the feature ids: uuid5(ID_NAMESPACE, "<RS>/<feature type>/<F|Heat key>")
ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://github.com/F-Heat/fheat/xwaermeplan")


@dataclass
class Feature:
    """One XWaermeplan object; a reference is the id (UUID) of the object it points to."""

    featuretype: str
    id: uuid.UUID
    properties: dict[str, Any]


def feature_id(regional_key: str, featuretype: str, key: str) -> uuid.UUID:
    return uuid.uuid5(ID_NAMESPACE, f"{regional_key}/{featuretype}/{key}")


def plan_id(config: XWPExportConfig) -> uuid.UUID:
    """Id of the WP_Plan the area belongs to.

    Mode plan: the written plan. Mode fragment: the municipality's
    ``plan_id``, without one an id derived from the Regionalschlüssel, the
    same for every export of the municipality.
    """
    rs = config.resolved_regional_key
    if config.mode == "plan":
        return feature_id(rs, mapping.PLAN, plan_key(config))
    if config.plan_id:
        return uuid.UUID(config.plan_id)
    return uuid.uuid5(ID_NAMESPACE, f"{rs}/{mapping.PLAN}")


def build_features(records: Sequence[dict], config: XWPExportConfig) -> list[Feature]:
    """The features of ``records``; in mode "fragment" the area refers to a plan outside the file."""
    rs = config.resolved_regional_key
    bereich = next(r for r in records if r["featuretype"] == mapping.AREA)
    references = {"plan": plan_id(config), "area": feature_id(rs, mapping.AREA, bereich["key"])}

    features, seen = [], set()
    for record in records:
        featuretype, key = record["featuretype"], record["key"]
        fid = feature_id(rs, featuretype, key)
        n = 1
        while fid in seen:  # e.g. two street segments with the same geometry
            n += 1
            fid = feature_id(rs, featuretype, f"{key}#{n}")
        seen.add(fid)
        properties = dict(record["properties"])
        if record["geometry"] is not None:
            properties[record["geometry_property"]] = record["geometry"]
        for name, attribute in mapping.CLASSES[featuretype].items():
            if attribute.source == "reference":
                properties[name] = references[attribute.name]
        features.append(Feature(featuretype, fid, properties))
    return features
