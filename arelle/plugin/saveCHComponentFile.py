"""
Save CHComponentFile is an example of a plug-in to both GUI menu and command line/web service
that will save the presentation tree of concepts in Charlie Hoffman's Component schema.

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import io
import os
from optparse import OptionParser, Values
from tkinter import Menu
from typing import Any, cast

from lxml import etree

from arelle import XbrlConst, XmlUtil
from arelle.Cntlr import Cntlr
from arelle.CntlrWinMain import CntlrWinMain
from arelle.ModelDtsObject import ModelConcept, ModelType
from arelle.ModelRelationshipSet import ModelRelationshipSet
from arelle.ModelValue import QName
from arelle.ModelXbrl import ModelXbrl
from arelle.ModelObjectFactory import parser as modelObjectParser
from arelle.typing import TypeGetText
from arelle.Version import authorLabel, copyrightLabel

_: TypeGetText


def generateCHComponent(dts: ModelXbrl, componentFile: str) -> None:
    if dts.fileSource.isArchive:
        return
    file = io.StringIO("""
<nsmap>
  <Component/>
</nsmap>
"""
     )
    parser, parserLookupName, parserLookupClass = modelObjectParser(dts, None)
    xmlDocument = etree.parse(file, parser=parser, base_url=componentFile)
    file.close()
    for componentElt in xmlDocument.iter(tag="Component"):
        break

    # use presentation relationships for broader and narrower concepts
    arcrole = XbrlConst.parentChild
    # sort URIs by definition
    linkroleUris: list[tuple[str, str]] = []
    relationshipSet = dts.relationshipSet(arcrole)
    if relationshipSet:
        for linkroleUri in relationshipSet.linkRoleUris:
            modelRoleTypes = dts.roleTypes.get(linkroleUri)
            if modelRoleTypes:
                roledefinition = (modelRoleTypes[0].genLabel(strip=True) or modelRoleTypes[0].definition or linkroleUri)
            else:
                roledefinition = linkroleUri
            linkroleUris.append((roledefinition, linkroleUri))
        linkroleUris.sort()

        # for each URI in definition order
        for roledefinition, linkroleUri in linkroleUris:
            elt = etree.SubElement(componentElt, "Network", attrib={
                                        "identifier": linkroleUri,
                                        "label": roledefinition})
            linkRelationshipSet = dts.relationshipSet(arcrole, linkroleUri)
            for rootConcept in linkRelationshipSet.rootConcepts:
                genConcept(dts, elt, cast(ModelConcept, rootConcept), None, arcrole, linkRelationshipSet, set())

    fh = open(componentFile, "w", encoding="utf-8")
    XmlUtil.writexml(fh, xmlDocument, encoding="utf-8")
    fh.close()

    dts.info("info:saveCHComponentFile",
             _("Component file for %(entryFile)s in file %(componentOutputFile)s."),
             modelObject=dts,
             entryFile=dts.uri, componentOutputFile=componentFile)


def xbrliType(type: ModelType) -> QName | str:
    if type is not None:
        if type.qname.namespaceURI == XbrlConst.xbrli:  # type: ignore[union-attr]
            return cast(QName, type.qname)
        qnameDerivedFrom = type.qnameDerivedFrom
        if isinstance(qnameDerivedFrom, list): # union
            if qnameDerivedFrom == XbrlConst.qnDateUnionXsdTypes:
                return "xbrli:dateTimeItemType"
        elif qnameDerivedFrom is not None:
            if qnameDerivedFrom.namespaceURI == XbrlConst.xbrli:  # xbrli type
                return qnameDerivedFrom
            return xbrliType(type.modelXbrl.qnameTypes.get(qnameDerivedFrom))  # type: ignore[union-attr,arg-type]
    return ""


def genConcept(
    dts: ModelXbrl,
    parentElt: etree._Element,
    concept: ModelConcept,
    preferredLabel: str | None,
    arcrole: str,
    relationshipSet: ModelRelationshipSet,
    visited: set[ModelConcept],
) -> None:
    try:
        if concept is not None:
            attrs = {"name": str(concept.qname),
                     "label": concept.label(preferredLabel, linkroleHint=relationshipSet.linkrole),  # type: ignore[arg-type]
                     "prefix": concept.qname.prefix}  # type: ignore[union-attr]
            if concept.isHypercubeItem:
                tag = "Table"
            elif concept.isDimensionItem:
                tag = "Axis"
            elif concept.name.endswith("Domain"):  # type: ignore[union-attr]
                tag = "Domain"
            elif concept.name.endswith("Member"):  # type: ignore[union-attr]
                tag = "Member"
            else:
                if concept.name.endswith("LineItems"):  # type: ignore[union-attr]
                    tag = "LineItems"
                else:
                    tag = "Concept"
                attrs["dataType"] = str(concept.type.qname)  # type: ignore[union-attr]
                attrs["baseDataType"] = str(xbrliType(concept.type))  # type: ignore[arg-type]
                attrs["abstract"] = str(concept.isAbstract).lower()
                attrs["periodType"] = concept.periodType

            elt = etree.SubElement(parentElt, tag, attrib=attrs)  # type: ignore[arg-type]
            if concept not in visited:
                visited.add(concept)
                for modelRel in relationshipSet.fromModelObject(concept):
                    genConcept(dts, elt, cast(ModelConcept, modelRel.toModelObject), modelRel.preferredLabel, arcrole, relationshipSet, visited)
                visited.remove(concept)
    except AttributeError:  # bad relationship
        return


def saveCHComponentMenuEntender(cntlr: CntlrWinMain, menu: Menu, *args: Any, **kwargs: Any) -> None:
    # Extend menu with an item for the savedts plugin
    menu.add_command(label="Save CH Component file",
                     underline=0,
                     command=lambda: saveCHComponentMenuCommand(cntlr))


def saveCHComponentMenuCommand(cntlr: CntlrWinMain) -> None:
    # save DTS menu item has been invoked
    if cntlr.modelManager is None or cntlr.modelManager.modelXbrl is None:
        cntlr.addToLog("No taxonomy loaded.")
        return

        # get file name into which to save log file while in foreground thread
    componentFile = cntlr.uiFileDialog("save",
            title=_("arelle - Save Component file"),
            initialdir=cntlr.config.setdefault("chComponentFileDir","."),
            filetypes=[(_("Component file .xml"), "*.xml")],
            defaultextension=".xml")
    if not componentFile:
        return
    cntlr.config["chComponentFileDir"] = os.path.dirname(componentFile)
    cntlr.saveConfig()

    try:
        generateCHComponent(cntlr.modelManager.modelXbrl, componentFile)
    except Exception as ex:
        dts = cntlr.modelManager.modelXbrl
        dts.error("exception",
            _("Component file generation exception: %(error)s"), error=ex,
            modelXbrl=dts,
            exc_info=True)


def saveCHComponentCommandLineOptionExtender(parser: OptionParser, *args: Any, **kwargs: Any) -> None:
    # extend command line options with a save DTS option
    parser.add_option("--save-CH-component",
                      action="store",
                      dest="chComponentFile",
                      help=_("Save Charlie Hoffman Component semantic definition in specified xml file."))


def saveCHComponentCommandLineXbrlRun(cntlr: Cntlr, options: Values, modelXbrl: ModelXbrl, *args: Any, **kwargs: Any) -> None:
    # extend XBRL-loaded run processing for this option
    if getattr(options, "chComponentFile", False):
        if cntlr.modelManager is None or cntlr.modelManager.modelXbrl is None:
            cntlr.addToLog("No taxonomy loaded.")
            return
        generateCHComponent(cntlr.modelManager.modelXbrl, options.chComponentFile)


__pluginInfo__ = {
    "name": "Save CH Component",
    "version": "0.9",
    "description": "This plug-in adds a feature to output a Charlie Hoffman Component file. "
                   "This provides a semantic definition of taxonomy contents.",
    "license": "Apache-2",
    "author": authorLabel,
    "copyright": copyrightLabel,
    # classes of mount points (required)
    "CntlrWinMain.Menu.Tools": saveCHComponentMenuEntender,
    "CntlrCmdLine.Options": saveCHComponentCommandLineOptionExtender,
    "CntlrCmdLine.Xbrl.Run": saveCHComponentCommandLineXbrlRun,
}
