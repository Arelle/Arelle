"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, cast, Any, Iterator
from collections import OrderedDict, defaultdict  # OrderedDict is not same as dict, has additional key order features
import traceback
from arelle import XbrlConst
from arelle.ModelValue import QName, AnyURI
from arelle.ModelXbrl import ModelXbrl, create as modelXbrlCreate
from arelle.oim.Load import EMPTY_DICT
from arelle.PythonUtil import OrderedSet
from .XbrlReport import addReportProperties, XbrlFact
from .XbrlTypes import XbrlTaxonomyType, XbrlPropertyType
from .XbrlTaxonomyObject import XbrlObject, XbrlReferencableTaxonomyObject, XbrlReportObject, XbrlTaxonomyTagObject
from arelle.typing import TypeGetText

if TYPE_CHECKING:
    from .XbrlTaxonomy import XbrlTaxonomy

_: TypeGetText


def castToDts(modelXbrl: Any, isReport: bool = False) -> Any:
    if not isinstance(modelXbrl, XbrlDts) and isinstance(modelXbrl, ModelXbrl):
        modelXbrl.__class__ = XbrlDts
        dts = cast(XbrlDts, modelXbrl)
        dts.taxonomies = OrderedDict()
        dts.dtsObjectIndex = 0
        dts.xbrlObjects = []
        dts.namedObjects = OrderedDict()  # not visible metadata
        dts.tagObjects = defaultdict(list)  # labels and references
        if isReport:
            addReportProperties(dts)
    return modelXbrl


class XbrlDts(ModelXbrl): # complete wrapper for ModelXbrl
    taxonomies: OrderedDict[QName, XbrlTaxonomyType]
    xbrlObjects: list[XbrlObject]  # not visible metadata
    dtsObjectIndex: int
    namedObjects: OrderedDict[QName, XbrlReferencableTaxonomyObject]  # not visible metadata
    tagObjects: defaultdict[QName, list[XbrlReferencableTaxonomyObject]]  # labels and references
    # objects only present for XbrlReports
    linkTypes: dict[str, AnyURI]
    linkGroups: dict[str, AnyURI]
    facts: dict[str, XbrlFact]  # type: ignore[assignment]
    groupContents: defaultdict[QName, OrderedSet[QName]]

    def __init__(self, isReport: bool = False, *args: Any, **kwargs: Any) -> None:
        super(XbrlDts, self).__init__(*args, **kwargs)
        self.dtsObjectIndex = 0
        self.xbrlObjects: list[XbrlObject] = []
        self.namedObjects = OrderedDict()
        self.tagObjects = defaultdict(list)
        if isReport:
            addReportProperties(self)

    @property
    def xbrlTaxonomy(self) -> XbrlTaxonomy:
        return cast("XbrlTaxonomy", self.modelDocument)

    @property
    def labelTypes(self) -> set[Any]:
        return set(obj.labelType for l in self.tagObjects.values() for obj in l if hasattr(obj, "labelType"))

    @property
    def referenceTypes(self) -> set[Any]:
        return set(obj.referenceType for l in self.tagObjects.values() for obj in l if hasattr(obj, "referenceType"))

    def labelValue(
            self,
            name: QName,
            labelType: QName,
            lang: str | None = None,
            fallbackToName: bool = True
        ) -> str | tuple[tuple[str | None, ...], ...] | None:
        if labelType == XbrlConst.conceptNameLabelRole:
            return str(name)
        if lang is None:
            lang = self.modelXbrl.modelManager.defaultLang
        for tagObj in self.tagObjects.get(name, ()):
            tagLang = getattr(tagObj, "language", lang)
            if (getattr(tagObj, "labelType", None) == labelType and  # causes skipping of reference objects
                (not lang or tagLang.startswith(lang) or lang.startswith(tagLang))):  # TBD replace with 2.1 language detection
                if hasattr(tagObj, "value"):
                    value: str | None = tagObj.value
                    return value
                elif len(getattr(tagObj, "properties", ())) > 0:
                    propertyView: tuple[tuple[str | None, ...], ...] = tagObj.propertyView
                    return propertyView
        # give up
        if fallbackToName:
            return str(name)
        return None

    def referenceProperties(self, name: QName, referenceType: QName | None, lang: str | None = None) -> defaultdict[QName | None, list[XbrlPropertyType]]:
        refProperties: defaultdict[QName | None, list[XbrlPropertyType]] = defaultdict(list)
        if lang is None:
            lang = self.modelXbrl.modelManager.defaultLang
        for tagObj in self.tagObjects.get(name, ()):
            tagLang = getattr(tagObj, "language", None) or lang
            refType = getattr(tagObj, "referenceType", None)
            if (refType is not None and (not referenceType or referenceType == refType) and  # causes skipping of label objects
                (not lang or tagLang.startswith(lang) or lang.startswith(tagLang))):  # TBD replace with 2.1 language detection
                refProperties[refType].extend(getattr(tagObj, "properties", []))
        return refProperties

    # UI thread viewTaxonomyObject
    def viewTaxonomyObject(self, objectId: str | int) -> None:
        """Finds taxonomy object, if any, and synchronizes any views displaying it to bring the model object into scrollable view region and highlight it
        :param objectId: string which includes _ordinalNumber, produced by ModelObject.objectId(), or integer object index
        """
        xbrlObj: XbrlObject | str | int = ""
        try:
            if isinstance(objectId, XbrlObject):
                xbrlObj = objectId
            elif isinstance(objectId, str) and objectId.startswith("_"):
                xbrlObj = self.xbrlObjects[int(objectId.rpartition("_")[2])]
            if xbrlObj is not None:
                for view in self.views:
                    view.viewModelObject(xbrlObj)
        except (IndexError, ValueError, AttributeError) as err:
            self.modelManager.addToLog(_("Exception viewing properties {0} {1} at {2}").format(
                            xbrlObj,
                            err, traceback.format_exc()))

    # dts-wide object accumulator properties
    def filterNamedObjects(self, _class: type[Any], _type: Any = None, _lang: str | None = None) -> Iterator[Any]:
        if issubclass(_class, XbrlReferencableTaxonomyObject):
            for obj in self.namedObjects.values():
                if isinstance(obj, _class):
                    yield obj
        elif issubclass(_class, XbrlTaxonomyTagObject):
            for objs in self.tagObjects.values():
                for obj in objs:
                    if (isinstance(obj, _class) and
                        (not _type or _type == obj._type) and
                        (not _lang or not obj.language or _lang.startswith(obj.language) or obj.language.startswith(_lang))):
                        yield obj
        elif issubclass(_class, XbrlReportObject):
            for obj in getattr(self, "facts", EMPTY_DICT).values():
                yield obj

    def error(self, *args: Any, **kwargs: Any) -> None:
        if "xbrlObject" in kwargs:
            argValue = kwargs["xbrlObject"]
            if isinstance(argValue, (tuple, list, set, OrderedSet)):
                kwargs["sourceFileLines"] = [a.entryLoadingUrl for a in argValue]
            else:
                kwargs["sourceFileLine"] = argValue.entryLoadingUrl
        elif "modelObject" in kwargs:
            modelObject = kwargs["modelObject"]
            if hasattr(modelObject, "entryLoadingUrl"):
                kwargs["sourceFileLine"] = modelObject.entryLoadingUrl
        super(XbrlDts, self).error(*args, **kwargs)

    def warning(self, *args: Any, **kwargs: Any) -> None:
        if "xbrlObject" in kwargs:
            argValue = kwargs["xbrlObject"]
            if isinstance(argValue, (tuple,list)):
                kwargs["sourceFileLines"] = [a.entryLoadingUrl for a in argValue]
            else:
                kwargs["sourceFileLine"] = argValue.entryLoadingUrl
        super(XbrlDts, self).warning(*args, **kwargs)


def create(*args: Any, **kwargs: Any) -> XbrlDts:
    return cast(XbrlDts, modelXbrlCreate(*args, **kwargs))
