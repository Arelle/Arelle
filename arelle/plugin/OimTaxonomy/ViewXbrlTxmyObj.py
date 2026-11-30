"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from types import GenericAlias
from typing import TYPE_CHECKING, Any, Iterable, Union, get_origin

from arelle import ViewWinTree, XbrlConst
from arelle.PythonUtil import OrderedSet
from arelle.typing import TypeGetText
from .XbrlConst import qnStdLabel
from .XbrlCube import XbrlCube, XbrlCubeDimension
from .XbrlDimension import XbrlDomain
from .XbrlGroup import XbrlGroup
from .XbrlNetwork import XbrlNetwork, XbrlRelationshipSet, XbrlRelationship
from .XbrlTaxonomyObject import EMPTY_DICT, XbrlTaxonomyObject, XbrlReferencableTaxonomyObject
from ...ModelValue import QName

if TYPE_CHECKING:
    from tkinter.ttk import Notebook
    from .XbrlDts import XbrlDts

_: TypeGetText


def viewXbrlTxmyObj(
    xbrlDts: XbrlDts,
    objClass: type[Any],
    tabWin: Notebook,
    header: str,
    additionalViews: Iterable[tuple[Any, ...]] | None = None,
) -> None:
    xbrlDts.modelManager.showStatus(_("viewing concepts"))
    view = ViewXbrlTxmyObj(xbrlDts, objClass, tabWin, header)
    view.propNameTypes = []
    initialParentObjProp = True
    for propName, propType in getattr(objClass, "__annotations__", {}).items():
        if initialParentObjProp:
            if isinstance(propType, str):
                continue
            elif get_origin(propType) is Union:
                if any(arg.__name__.startswith("Xbrl") for arg in propType.__args__):
                    continue
            elif propType.__name__.startswith("Xbrl"):  # skip taxonomy alias type
                continue
        if not isinstance(propType, GenericAlias):  # set, dict, etc
            view.propNameTypes.append((propName, propType))
    # add label col if first col is name for Concepts pane
    if view.propNameTypes and view.propNameTypes[0][0] == "name":
        if objClass.__name__ in ("XbrlConcept", "XbrlFact"):
            view.propNameTypes.insert(0, ("label", str))
        else:
            view.propNameTypes[0] = ("name", view.propNameTypes[0][1])
    # check nested object types
    for i in range(len(view.propNameTypes), 10):
        view.propNameTypes.append( (f"col{i + 1}", str))
    view.colNames = tuple(propName for propName, _propType in view.propNameTypes[1:])
    view.treeView["columns"] = view.colNames
    firstCol = True
    for propName, propType in view.propNameTypes:
        colName = propName
        if firstCol:
            firstCol = False
            colName = "#0"
            w = 360
        elif isinstance(propType, (int, float, Decimal)):
            w = 50
        else:
            w = 120
        view.treeView.column(colName, width=w, anchor="w")
        view.treeView.heading(colName, text=propName)
    view.treeView["displaycolumns"] = view.colNames
    if objClass.__name__ == "XbrlReference":
        view.labelrole = None
    else:
        view.labelrole = qnStdLabel  # type: ignore[assignment]
    view.view()
    view.blockSelectEvent = 1
    view.blockViewModelObject = 0
    view.treeView.bind("<<TreeviewSelect>>", view.treeviewSelect, "+")
    view.treeView.bind("<Enter>", view.treeviewEnter, "+")
    view.treeView.bind("<Leave>", view.treeviewLeave, "+")

    # languages menu
    view.contextMenu()
    if objClass.__name__ != "XbrlConcept":
        view.menuAddExpandCollapse() # for tree view panes but not for Concept table pane
    view.menuAddClipboard()
    view.menuAddLangs()

    view.menuAddLabelRoles(usedLabelroles=
        [("1Name",XbrlConst.conceptNameLabelRole),
         ("2Standard Label", qnStdLabel)] +
        [(f"3{t}", t) for t in sorted(xbrlDts.labelTypes) if t != qnStdLabel])
    view.menuAddNameStyle()
    view.menuAddViews(addClose=False, additionalViews=additionalViews, additionalViewMethod=viewXbrlTxmyObj)


class ViewXbrlTxmyObj(ViewWinTree.ViewTree):
    propNameTypes: list[tuple[str, Any]]
    colNames: tuple[str, ...]
    blockSelectEvent: int
    blockViewModelObject: int

    def __init__(self, xbrlDts: XbrlDts, objClass: type[Any], tabWin: Notebook, header: str) -> None:
        super(ViewXbrlTxmyObj, self).__init__(xbrlDts, tabWin, header, True, None)
        self.xbrlDts = xbrlDts
        self.objClass = objClass

    def view(self) -> None:
        # sort by labels
        self.setColumnsSortable()
        self.tag_has = defaultdict(list)
        role = self.labelrole
        lang = self.lang
        self.clearTreeView()
        self.id = 1
        nodeNum = 0
        excludedNamespaces = XbrlConst.ixbrlAll.union(
            (XbrlConst.xbrli, XbrlConst.link, XbrlConst.xlink, XbrlConst.xl,
             XbrlConst.xbrldt,
             XbrlConst.xhtml))
        for obj in self.xbrlDts.filterNamedObjects(self.objClass, role, lang):  # type: ignore[no-untyped-call]  # this is a yield generator
            propName = self.propNameTypes[0][0]
            node = self.treeView.insert("", "end",
                                        f"_{self.id}_{obj.dtsObjectIndex}",
                                        text=str(self.xbrlDts.labelValue(obj.getProperty(propName, self.labelrole), self.labelrole, self.lang)),  # type: ignore[arg-type]
                                        tags=("odd" if nodeNum & 1 else "even",))
            self.tag_has[f"_{obj.dtsObjectIndex}"].append(node)
            self.id += 1
            nodeNum += 1
            for propName, _propType in self.propNameTypes[1:]:
                self.treeView.set(node, propName, str(obj.getProperty(propName)))
            if isinstance(obj, XbrlGroup):
                self.viewGroupContent(node, nodeNum, obj)
            elif isinstance(obj, XbrlCube):
                self.viewDims(node, nodeNum, obj)
            elif isinstance(obj, (XbrlNetwork, XbrlDomain)):
                self.viewRoots(node, nodeNum, obj)

    def viewProps(self, parentNode: str, nodeNum: int, obj: XbrlReferencableTaxonomyObject | XbrlCubeDimension) -> str:
        propView = obj.propertyView
        node = self.treeView.insert(parentNode, "end",
                                    f"_{self.id}_{obj.dtsObjectIndex}",
                                    text=propView[0][1],
                                    tags=("odd" if nodeNum & 1 else "even",))
        self.tag_has[f"_{obj.dtsObjectIndex}"].append(node)
        nodeNum += 1
        self.id += 1
        for i, propViewEntry in enumerate(propView[1:]):
            if i >= len(self.colNames):
                print(f"i problem {i}")
            if len(propViewEntry) < 2:
                print(f"propViewEntry problem {propViewEntry} class {type(obj).__name__}")
            self.treeView.set(node, self.colNames[i], propViewEntry[1])
        # process nested objects
        for propName, propType in getattr(type(obj), "__annotations__", EMPTY_DICT).items():
            childObj = getattr(obj, propName, None)
            if isinstance(getattr(propType, "__origin__", None), type(Union)):  # Optional[ ] type
                if isinstance(propType.__args__[0], XbrlTaxonomyObject):  # type: ignore[arg-type]  # e.g. dateResolution object
                    childObj = getattr(obj, propName, None)
                    if childObj is not None:
                        self.viewProps(node, nodeNum, childObj)
            elif getattr(propType, "__origin__", None) in (set, OrderedSet) and issubclass(propType.__args__[0], XbrlTaxonomyObject):  # type: ignore[arg-type]
                if childObj is not None and len(childObj) > 0 and propName != "relationships":
                    for childObjObj in childObj:
                        self.viewProps(node, nodeNum, childObjObj)
        return node

    def viewGroupContent(self, parentNode: str, nodeNum: int, obj: XbrlGroup) -> None:
        # related content for the Group object are under tagged content
        for relatedObjQn in self.xbrlDts.groupContents.get(obj.name, ()):
            relatedObj = self.xbrlDts.namedObjects.get(relatedObjQn)  # type: ignore[call-overload]
            if relatedObj is not None:
                node = self.viewProps(parentNode, nodeNum, relatedObj)
                nodeNum += 1
                if isinstance(relatedObj, XbrlCube):
                    self.viewDims(node, nodeNum, relatedObj)
                elif isinstance(relatedObj, (XbrlNetwork, XbrlDomain)):
                    self.viewRoots(node, nodeNum, relatedObj)

    def viewDims(self, parentNode: str, nodeNum: int, obj: XbrlCube) -> None:
        for cubeDim in obj.cubeDimensions:
            node = self.viewProps(parentNode, nodeNum, cubeDim)
            nodeNum += 1
            domName = getattr(cubeDim, "domainName", None)
            if domName:
                domObj = self.xbrlDts.namedObjects.get(domName)
                if domObj is not None:
                    domNode = self.viewProps(node, nodeNum, domObj)
                    nodeNum += 1
                    self.viewRoots(domNode, nodeNum, domObj)

    def viewRoots(self, parentNode: str, nodeNum: int, obj: XbrlNetwork | XbrlDomain) -> None:
        for qn in obj.relationshipRoots:
            rootObj = self.xbrlDts.namedObjects.get(qn)
            if rootObj is not None:
                node = self.treeView.insert(parentNode, "end",
                                            f"_{self.id}_{rootObj.dtsObjectIndex}",
                                            text=str(rootObj.getProperty("label", self.labelrole, self.lang, "")),  # type: ignore[no-untyped-call]
                                            tags=("odd" if nodeNum & 1 else "even",))
                self.id += 1
                nodeNum += 1
                for relObj in obj.relationshipsFrom.get(qn, ()):
                    self.viewRelationships(node, nodeNum, obj, relObj, set())

    def viewRelationships(self, parentNode: str, nodeNum: int, obj: XbrlRelationshipSet, relObj: XbrlRelationship, visited: set[QName]) -> None:
        target = relObj.target
        qnObj = self.xbrlDts.namedObjects.get(target)  # type: ignore[call-overload]
        if qnObj is not None:
            loop = target in visited
            txt = str(self.xbrlDts.labelValue(relObj.target, self.labelrole, self.lang))  # type: ignore[arg-type]
            if loop:
                txt = "(loop) " + txt
            node = self.treeView.insert(parentNode, "end",
                                        f"_{self.id}_{qnObj.dtsObjectIndex}",
                                        text=txt,
                                        tags=("odd" if nodeNum & 1 else "even",))
            self.id += 1
            nodeNum += 1
            if not loop:
                visited.add(target)
                for relTgtObj in obj.relationshipsFrom.get(relObj.target, ()):
                    self.viewRelationships(node, nodeNum, obj, relTgtObj, visited)
                visited.remove(target)

    def treeviewEnter(self, *args: Any) -> None:
        self.blockSelectEvent = 0

    def treeviewLeave(self, *args: Any) -> None:
        self.blockSelectEvent = 1

    def treeviewSelect(self, event: Any) -> None:
        if self.blockSelectEvent == 0 and self.blockViewModelObject == 0:
            self.blockViewModelObject += 1
            selection = self.treeView.selection()
            if selection is not None and len(selection)>0:
                self.xbrlDts.viewTaxonomyObject(selection[0])
            self.blockViewModelObject -= 1

    def viewModelObject(self, txmyObj: XbrlDts) -> None:
        if self.blockViewModelObject == 0:
            self.blockViewModelObject += 1
            try:
                items = self.tag_has.get(f"_{txmyObj.dtsObjectIndex}")
                if items:
                    for item in items:
                        if self.treeView.exists(item):
                            self.treeView.see(item)
                            self.treeView.selection_set(item)
                            break
            except (AttributeError, KeyError, ValueError):
                    self.treeView.selection_set(())
            self.blockViewModelObject -= 1
