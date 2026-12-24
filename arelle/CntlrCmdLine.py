"""
This module is Arelle's controller in command line non-interactive mode

(This module can be a pattern for custom integration of Arelle into an application.)

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import datetime
import fnmatch
import gettext
import glob
import json
import logging
import multiprocessing
import os
import platform
import shlex
import sys
import threading
import time
import traceback
from optparse import SUPPRESS_HELP, Option, OptionGroup, OptionParser
from pprint import pprint
from typing import Any, TYPE_CHECKING, TypeVar, cast

import regex as re
from lxml import etree

from arelle.Cntlr import TypeLogFileName

try:
    import win32file, win32api, win32process, pywintypes
except ImportError: # win32 not installed
    win32file = win32api = win32process = pywintypes = None  # type: ignore[assignment]

from arelle import (
    Cntlr,
    FileSource,
    ModelDocument,
    PluginManager,
    ValidateDuplicateFactsConst,
    Version,
    ViewFileConcepts,
    ViewFileDTS,
    ViewFileFactList,
    ViewFileFactTable,
    ViewFileFormulae,
    ViewFileRelationshipSet,
    ViewFileRenderedGrid,
    ViewFileRoleTypes,
    ViewFileRssFeed,
    ViewFileTests,
    XbrlConst,
    XmlUtil,
)
from arelle.BetaFeatures import BETA_FEATURES_AND_DESCRIPTIONS
from arelle.CompareInstance import compareInstance
from arelle.Locale import format_string, posixLocaleToBCP47Lang, setApplicationLocale, setDisableRTL
from arelle.ModelFormulaObject import FormulaOptions
from arelle.ModelValue import qname
from arelle.ValidateFileSource import ValidateFileSource, isPackage
from arelle.oim.xml.Save import saveOimReportToXmlInstance
from arelle.rendering import RenderingEvaluator
from arelle.RuntimeOptions import RuntimeOptions, RuntimeOptionsException
from arelle.SocketUtils import INTERNET_CONNECTIVITY, OFFLINE, WORK_OFFLINE, WORK_ONLINE
from arelle.SystemInfo import PlatformOS, getSystemInfo, getSystemWordSize, hasWebServer, isCGI, isGAE
from arelle.typing import TypeGetText
from arelle.utils.EntryPointDetection import parseEntrypointFileInput
from arelle.ValidateXbrlDTS import ValidateBaseTaxonomiesMode
from arelle.WebCache import ProxyTuple, proxyTuple

if TYPE_CHECKING:
    from bottle import Bottle # type: ignore[import-untyped]

STILL_ACTIVE = 259 # MS Windows process status constants
PROCESS_QUERY_INFORMATION = 0x400
DISABLE_PERSISTENT_CONFIG_OPTION = "--disablePersistentConfig"
TESTCASE_EXPECTED_ERRORS_OPTION="testcaseExpectedErrors"
UILANG_OPTION = "--uiLang"
INTERNET_RECHECK_CHOICES = ("never", "monthly", "weekly", "daily", "hourly", "quarter-hourly")
INTERNET_RECHECK_ENV_VAR = "ARELLE_INTERNET_RECHECK"
INTERNET_RECHECK_ENV_VALUES = {choice: choice for choice in INTERNET_RECHECK_CHOICES}
WORK_OFFLINE_ENV_VAR = "ARELLE_WORK_OFFLINE"
WORK_OFFLINE_ENV_VALUES = {
    "true": True, "1": True, "yes": True, "on": True,
    "false": False, "0": False, "no": False, "off": False,
}
_: TypeGetText
_T = TypeVar("_T")


def main() -> None:
    """Main program to initiate application from command line or as a separate process (e.g, java Runtime.getRuntime().exec).  May perform
    a command line request, or initiate a web server on specified local port.

       :param argv: Command line arguments.  (Currently supported arguments can be displayed by the parameter *--help*.)
       :type message: [str]
       """
    envArgs = os.getenv("ARELLE_ARGS")
    args = shlex.split(envArgs) if envArgs else sys.argv[1:]
    setApplicationLocale()
    gettext.install("arelle")
    cntlr, options, result = _parseAndRun(args)

    if options.validationExitCode and not result:
        sys.exit(3)


def wsgiApplication(extraArgs: list[str] | None = None) -> CntlrCmdLine:  # for example call wsgiApplication(["--plugins=EDGAR/render"])
    if extraArgs is None:
        extraArgs = []
    return parseAndRun(["--webserver=::wsgi"] + extraArgs)


def _parseAndRun(args: list[str]) -> tuple[Bottle | CntlrCmdLine | None, RuntimeOptions, bool | None]:
    """
    interface used by Main program and py.test (arelle_test.py)
    """
    runtimeOptions, arellePluginModules = parseArgs(args)
    cntlr, result = _configAndRunCntlr(runtimeOptions, arellePluginModules)
    return cntlr, runtimeOptions, result


def parseAndRun(args: list[str]) -> CntlrCmdLine:
    """
    interface used by Main program and py.test (arelle_test.py)
    """
    cntlr, _, _ = _parseAndRun(args)
    return cntlr  # type: ignore[return-value]


PREPARSE_ARG_CONFIGS = frozenset([
    (re.compile(r"^--plugins?.*$"), "plugins"),
    (re.compile(r"^--options(F|f)ile.*$"), "optionsFile"),
])


def preparseArgs(args: list[str], parser: OptionParser) -> dict[str, str]:
    """
    Some command line arguments influence the actual parsing of other arguments.
    This function pre-parses those arguments to allow for processing before full
    argument parseing occurs.
    :param args: Command line arguments
    :param parser: OptionParser to report errors
    :return: Dictionary of pre-parsed options
    """
    preparsedArgs = {}
    for i, arg in enumerate(args):
        for pattern, preparsedArg in PREPARSE_ARG_CONFIGS:
            if pattern.fullmatch(arg):
                __, sep, value = arg.partition("=")
                if sep:  # --arg=value
                    preparsedValue = value
                elif i < len(args) - 1:  # --arg value
                    preparsedValue = args[i + 1]
                else:  # --arg
                    preparsedValue = ""
                if preparsedArg in preparsedArgs:
                    parser.error(_("Multiple '{}' values found during argument preparsing.").format(preparsedArg))
                preparsedArgs[preparsedArg] = preparsedValue
    return preparsedArgs


def parseArgs(args: list[str]) -> tuple[RuntimeOptions, dict[str, Any]]:
    """
    Parses the command line arguments and generates runtimeOptions and arellePluginModules
    :param args: Command Line arguments
    :return: runtimeOptions which is an object of options specified
    and
    arellePluginModules which is a dictionary of commands and moduleInfos
    """
    uiLang = None
    # Check if there is UI language override to use the selected language
    # for help and error messages...
    for _i, _arg in enumerate(args):
        if _arg.startswith((f"{UILANG_OPTION}=", f"{UILANG_OPTION.lower()}=")):
            uiLang = _arg[9:]
            break
        elif _arg in (UILANG_OPTION, UILANG_OPTION.lower()) and _i + 1 < len(args):
            uiLang = args[_i + 1]
            break

    # Check if the config cache needs to be disabled prior to initializing the cntlr
    disable_persistent_config = bool(
        {DISABLE_PERSISTENT_CONFIG_OPTION, DISABLE_PERSISTENT_CONFIG_OPTION.lower()} & set(args)
        )

    # This Cntlr is needed for translations and to enable the web cache.  The cntlr is not used outside the parse function
    cntlr = CntlrCmdLine(uiLang=uiLang, disable_persistent_config=disable_persistent_config)
    usage = "usage: %prog [options]"
    parser = OptionParser(
        usage,
        version=f"Arelle(r) {Version.__version__} ({getSystemWordSize()}bit)",
        conflict_handler="resolve"
        )  # allow reloading plug-in options without errors

    parser.add_option("--statusPipe", action="store", dest="statusPipe", help=SUPPRESS_HELP)
    parser.add_option("--monitorParentProcess", action="store", dest="monitorParentProcess", help=SUPPRESS_HELP)
    parser.add_option(
        "--outputAttribution",
        "--outputattribution",
        action="store",
        dest="outputAttribution",
        help=SUPPRESS_HELP
        )
    parser.add_option("--showOptions", action="store_true", dest="showOptions", help=SUPPRESS_HELP)
    parser.add_option("--gfm", action="store", dest="disclosureSystemName", help=SUPPRESS_HELP)
    # special option for web interfaces to suppress closing an opened modelXbrl
    parser.add_option("--keepOpen", dest="keepOpen", action="store_true", help=SUPPRESS_HELP)

    # ====== GENERAL ARGUMENTS ======
    generalGroup = OptionGroup(parser, _("General Arguments"))
    generalGroup.add_option(
        "-a",
        "--about",
        action="store_true",
        dest="about",
        help=_("Show product version, copyright, and license.")
        )
    generalGroup.add_option(
        "--diagnostics",
        action="store_true",
        dest="diagnostics",
        help=_("Output system diagnostics information")
        )
    generalGroup.add_option(
        "--showEnvironment",
        "--showenvironment",
        action="store_true",
        dest="showEnvironment",
        help=_("Show Arelle's config and cache directory and host OS environment parameters.")
        )
    parser.add_option_group(generalGroup)

    # ====== INPUT FILE ARGUMENTS ======
    inputGroup = OptionGroup(parser, _("Input File Arguments"))
    inputGroup.add_option(
        "-f",
        "--file",
        dest="entrypointFile",
        help=_(
            "`FILENAME` is an entry point, which may be "
            "an XBRL instance, schema, linkbase file, "
            "inline XBRL instance, testcase file, "
            "testcase index file.  `FILENAME` may be "
            "a local file or a URI to a web located file.  "
            "For multiple instance filings may be `|` separated file names or JSON list "
            'of file/parameter dicts [{"file":"filepath"}, {"file":"file2path"} ...].'
            )
        )
    inputGroup.add_option(
        "--username",
        dest="username",
        help=_("user name if needed (with password) for web file retrieval")
        )
    inputGroup.add_option(
        "--password",
        dest="password",
        help=_("password if needed (with user name) for web retrieval")
        )
    inputGroup.add_option(
        "-i",
        "--import",
        dest="importFiles",
        help=_(
            "FILENAME is a list of files to import to the DTS, such as "
            "additional formula or label linkbases.  "
            "Multiple file names are separated by a `|` character. "
            )
        )
    inputGroup.add_option(
        "-d",
        "--diff",
        dest="diffFile",
        help=_(
            "FILENAME is a second entry point when "
            "comparing (diffing) two DTSes producing a versioning report."
            )
        )
    inputGroup.add_option(
        "-r",
        "--report",
        dest="versReportFile",
        help=_("FILENAME is the filename to save as the versioning report.")
        )
    inputGroup.add_option(
        "--package",
        "--packages",
        action="append",
        dest="packages",
        help=_(
            "Load taxonomy packages. Option can be repeated for multiple files. "
            "If a directory is specified, all .zip files in the directory will be loaded. "
            "(Package settings from GUI are no longer shared with cmd line operation. "
            "Cmd line package settings are not persistent.)"
            )
        )
    inputGroup.add_option(
        "--packageManifestName",
        action="store",
        dest="packageManifestName",
        help=_(
            "Provide non-standard archive manifest file name pattern (e.g., *taxonomyPackage.xml).  "
            "Uses unix file name pattern matching.  "
            "Multiple manifest files are supported in archive (such as oasis catalogs).  "
            "(Replaces search for either .taxonomyPackage.xml or catalog.xml)."
            )
        )
    inputGroup.add_option(
        "--skipLoading",
        "--skiploading",
        action="store",
        dest="skipLoading",
        help=_(
            "Skip loading discovered or schemaLocated files matching pattern "
            "(unix-style file name patterns separated by `|`), useful when not all linkbases are needed."
            )
        )
    parser.add_option_group(inputGroup)

    # ====== VALIDATION ARGUMENTS ======
    validationGroup = OptionGroup(parser, _("Validation Arguments"))
    validationGroup.add_option(
        "-v",
        "--validate",
        action="store_true",
        dest="validate",
        help=_(
            "Validate the file according to the entry "
            "file type.  If an XBRL file, it is validated "
            "according to XBRL validation 2.1, calculation linkbase validation "
            "if either --calcDecimals or --calcPrecision are specified, and "
            "SEC EDGAR Filing Manual (if --efm selected) or Global Filer Manual "
            "disclosure system validation (if --gfm=XXX selected). "
            "If a test suite or testcase, the test case variations "
            "are individually so validated. "
            "If formulae are present they will be validated and run unless --formula=none is specified. "
            )
        )
    validationGroup.add_option(
        "--validateDuplicateFacts",
        "--validateduplicatefacts",
        choices=[a.value for a in ValidateDuplicateFactsConst.DUPLICATE_TYPE_ARG_MAP],
        dest="validateDuplicateFacts",
        help=_(
            "Select which types of duplicates should trigger warnings "
            f"({' ,'.join([f'`{a.value}`' for a in ValidateDuplicateFactsConst.DUPLICATE_TYPE_ARG_MAP])})"

            )
        )
    validationGroup.add_option(
        "--validateXmlOim",
        "--validatexmloim",
        "--oim",
        action="store_true",
        dest="validateXmlOim",
        help=_(
            "Enables OIM validation for XML and iXBRL documents. "
            "OIM only formats (`json`, `csv`) are always OIM validated."
            )
        )
    validationGroup.add_option(
        "--validateTableConstraintsSkipLoading",
        "--validatetableconstraintsskiploading",
        action="store_true",
        dest="validateTableConstraintsSkipLoading",
        help=_(
            "Validates an xBRL-CSV report against its Table Constraints metadata only, "
            "without loading the taxonomy or creating facts. Implies --validate."
            )
        )
    validationGroup.add_option(
        "--skipPackageContentLoading",
        "--skippackagecontentloading",
        action="store_true",
        dest="skipPackageContentLoading",
        help=_(
            "Skips loading reports and taxonomies inside report and taxonomy packages. Useful for validating "
            "package structure without asserting anything about the reports and taxonomies within."
            )
        )
    validationGroup.add_option(
        "--baseTaxonomyValidation",
        "--basetaxonomyvalidation",
        choices=("disclosureSystem", "none", "all"),
        dest="baseTaxonomyValidationMode",
        default="disclosureSystem",
        help=_(
            """Specify if base taxonomies should be validated.
                                         Skipping validation of base taxonomy files which are known to be valid can significantly reduce validation time.
                                         `disclosureSystem` - (default) skip validation of base taxonomy files which are known to be valid by the disclosure system
                                         `none` - skip validation of all base taxonomies
                                         `all` - validate all base taxonomies"""
            )
        )
    validationGroup.add_option(
        "--noValidateTestcaseSchema",
        "--novalidatetestcaseschema",
        action="store_false",
        dest="validateTestcaseSchema",
        default=True,
        help=_("Validate testcases against their schemas.")
        )
    validationGroup.add_option(
        "--calc",
        action="store",
        dest="calcs",
        help=_(
            "Specify calculations validations: "
            "none - no calculations validation, "
            # "xbrl21precision - pre-2010 xbrl v2.1 calculations linkbase inferring precision, "
            "c10 or xbrl21 - Calc 1.0 (XBRL 2.1) calculations, "
            "c10d or xbrl21-dedup - Calc 1.0 (XBRL 2.1) calculations with de-duplication, "
            "c11r or round-to-nearest - Calc 1.1 round-to-nearest mode, "
            "c11t or truncation - Calc 1.1 truncation mode"
            )
        )
    validationGroup.add_option(
        "--calcDecimals",
        "--calcdecimals",
        action="store_true",
        dest="calcDecimals",
        help=_("Deprecated - XBRL v2.1 calculation linkbase validation inferring decimals.")
        )
    validationGroup.add_option(
        "--calcPrecision",
        "--calcprecision",
        action="store_true",
        dest="calcPrecision",
        help=_("Deprecated - pre-2010 XBRL v2.1 calculation linkbase validation inferring precision."),
        )
    validationGroup.add_option(
        "--calcDeduplicate",
        "--calcdeduplicate",
        action="store_true",
        dest="calcDeduplicate",
        help=_("Deprecated - de-duplication of consistent facts when performing calculation validation, chooses most accurate fact.")
        )
    validationGroup.add_option(
        "--efm",
        action="store_true",
        dest="validateEFM",
        help=_("Select Edgar Filer Manual (U.S. SEC) disclosure system validation (strict).")
        )
    validationGroup.add_option(
        "--efm-skip-calc-tree",
        action="store_false",
        default=True,
        dest="validateEFMCalcTree",
        help=_("Skip walking of calculation tree during EFM validation.")
        )
    validationGroup.add_option(
        "--disclosureSystem",
        "--disclosuresystem",
        action="store",
        dest="disclosureSystemName",
        help=_(
            "Specify a disclosure system name and"
            " select disclosure system validation.  "
            "Enter --disclosureSystem=help for list of names or help-verbose for list of names and descriptions. "
            )
        )
    validationGroup.add_option(
        "--hmrc",
        action="store_true",
        dest="validateHMRC",
        help=_("Select HMRC disclosure system validation.")
        )
    validationGroup.add_option(
        "--utr",
        action="store_true",
        dest="utrValidate",
        help=_("Select validation with respect to Unit Type Registry.")
        )
    validationGroup.add_option(
        "--utrUrl",
        "--utrurl",
        action="store",
        dest="utrUrl",
        help=_("Override disclosure systems Unit Type Registry location (URL or file path).")
        )
    validationGroup.add_option(
        "--infoset",
        action="store_true",
        dest="infosetValidate",
        help=_("Deprecated - testcase infosets are always compared when a variation provides one.")
        )
    validationGroup.add_option(
        "--compareInstance",
        "--compareinstance",
        dest="compareInstance",
        help=_("Compare instance facts against the instance loaded from the given URI.")
        )
    validationGroup.add_option(
        "--compareFormulaOutput",
        "--compareformulaoutput",
        dest="compareFormulaOutput",
        help=_("Compare formula output facts against the instance loaded from the given URI.")
        )
    validationGroup.add_option(
        "--reportPackage",
        "--reportpackage",
        action="store_true",
        dest="reportPackage",
        help=_("Ignore detected file type and validate all files as Report Packages.")
        )
    validationGroup.add_option(
        "--taxonomyPackage",
        "--taxonomypackage",
        action="store_true",
        dest="taxonomyPackage",
        help=_("Ignore detected file type and validate all files as Taxonomy Packages.")
        )
    validationGroup.add_option(
        "--requireInlineXbrl",
        "--requireinlinexbrl",
        action="store_true",
        dest="requireInlineXbrl",
        help=_("Report an error for any input that is not Inline XBRL.")
        )
    validationGroup.add_option(
        "--validationExitCode",
        action="store_true",
        default=False,
        dest="validationExitCode",
        help=_(
            "Exit with a code indicating validation results: "
            "`0` = valid, no issues "
            "`2` = usage error (existing parser.error usage) "
            "`3` = validation errors found (and/or warnings if `--captureWarnings` is also used)"
            )
        )
    validationGroup.add_option(
        "--parameters",
        action="store",
        dest="parameters",
        help=_("Specify parameters for formula and validation (name=value[,name=value]).")
        )
    validationGroup.add_option(
        "--parameterSeparator",
        "--parameterseparator",
        action="store",
        dest="parameterSeparator",
        help=_("Specify parameters separator string (if other than comma).")
        )
    parser.add_option_group(validationGroup)

    betaGroup = OptionGroup(
        parser, _("Beta Features"),
        _("Caution: these are beta features, use these options at your own risk.")
        )
    for featureName, featureDescription in BETA_FEATURES_AND_DESCRIPTIONS.items():
        assert featureName.startswith("beta"), "All beta options must start with 'beta'"
        betaGroup.add_option(
            f"--{featureName}",
            f"--{featureName.lower()}",
            action="store_true",
            default=False,
            help=featureDescription
            )
    parser.add_option_group(betaGroup)

    # ====== OUTPUT ARGUMENTS ======
    outputGroup = OptionGroup(
        parser,
        _("Output Arguments"),
        _("These arguments can override the system settings for the output options below.")
        )

    outputGroup.add_option(
        "--taxonomyLang",
        "--taxonomylang",
        action="store",
        dest="taxonomyLang",
        help=_("Language for taxonomy text: labels in following file options and formula assertion "
               "messages. Defaults to --uiLang when that is set, otherwise system settings.")
        )
    outputGroup.add_option(
        "--labelLang",
        "--labellang",
        action="store",
        dest="labelLang",
        help=_("Deprecated - use --taxonomyLang.")
        )
    outputGroup.add_option(
        "--disableRtl",
        action="store_true",
        dest="disableRtl",
        default=False,
        help=_(
            "Flag to disable reversing string read order for right to left languages, useful for some locale settings"
            )
        )
    outputGroup.add_option(
        "--labelRole",
        "--labelrole",
        action="store",
        dest="labelRole",
        help=_("Label role for labels in following file options (instead of standard label)")
        )
    parser.add_option_group(outputGroup)

    outputFileGroup = OptionGroup(
        parser,
        _("Output File Arguments"),
        _(
            "These arguments determine the type of file saved by the extension of the file name, "
            "the extension may be any of: `.html`, `.htm`, `.xhtml`, `.json` or `.csv`"
            )
        )
    outputFileGroup.add_option(
        "--DTS",
        "--csvDTS",
        action="store",
        dest="DTSFile",
        help=_("Write DTS tree into `FILE`")
        )
    outputFileGroup.add_option(
        "--facts",
        "--csvFacts",
        action="store",
        dest="factsFile",
        help=_("Write fact list into `FILE`")
        )
    outputFileGroup.add_option(
        "--factListCols",
        action="store",
        dest="factListCols",
        help=_("Columns for fact list file")
        )
    outputFileGroup.add_option(
        "--factTable",
        "--csvFactTable",
        action="store",
        dest="factTableFile",
        help=_("Write fact table into `FILE`")
        )
    outputFileGroup.add_option(
        "--factTableCols",
        action="store",
        dest="factTableCols",
        help=_("Columns for fact table file")
        )
    outputFileGroup.add_option(
        "--concepts",
        "--csvConcepts",
        action="store",
        dest="conceptsFile",
        help=_("Write concepts into `FILE`")
        )
    outputFileGroup.add_option(
        "--pre",
        "--csvPre",
        action="store",
        dest="preFile",
        help=_("Write presentation linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--table",
        "--csvTable",
        action="store",
        dest="tableFile",
        help=_("Write table linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--cal",
        "--csvCal",
        action="store",
        dest="calFile",
        help=_("Write calculation linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--dim",
        "--csvDim",
        action="store",
        dest="dimFile",
        help=_("Write dimensions (of definition) linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--anch",
        action="store",
        dest="anchFile",
        help=_("Write anchoring relationships (of definition) linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--formulae",
        "--htmlFormulae",
        action="store",
        dest="formulaeFile",
        help=_("Write formulae linkbase into `FILE`")
        )
    outputFileGroup.add_option(
        "--viewArcrole",
        "--viewarcrole",
        action="store",
        dest="viewArcrole",
        help=_("Write linkbase relationships for viewArcrole into viewFile")
        )
    outputFileGroup.add_option(
        "--viewFile",
        "--viewfile",
        action="store",
        dest="viewFile",
        help=_("Write linkbase relationships for viewArcrole into viewFile")
        )
    outputFileGroup.add_option(
        "--relationshipCols",
        "--relationshipcols",
        action="store",
        dest="relationshipCols",
        help=_(
            "Extra columns for relationship file (comma or space separated: "
            "Name, Namespace, LocalName, Documentation and References)"
            )
        )
    outputFileGroup.add_option(
        "--roleTypes",
        "--roletypes",
        action="store",
        dest="roleTypesFile",
        help=_("Write defined role types into `FILE`")
        )
    outputFileGroup.add_option(
        "--arcroleTypes",
        "--arcroletypes",
        action="store",
        dest="arcroleTypesFile",
        help=_("Write defined arcrole types into `FILE`")
        )
    outputFileGroup.add_option(
        "--testReport",
        "--csvTestReport",
        "--testreport",
        "--csvtestreport",
        action="store",
        dest="testReport",
        help=_("Write test report of validation (of test cases) into `FILE`")
        )
    outputFileGroup.add_option(
        "--testReportCols",
        "--testreportcols",
        action="store",
        dest="testReportCols",
        help=_("Columns for test report file")
        )
    outputFileGroup.add_option(
        "--rssReport",
        "--rssreport",
        action="store",
        dest="rssReport",
        help=_("Write RSS report into `FILE`")
        )
    outputFileGroup.add_option(
        "--rssReportCols",
        "--rssreportcols",
        action="store",
        dest="rssReportCols",
        help=_("Columns for RSS report file")
        )
    outputFileGroup.add_option(
        "--renderedTableLinkbase",
        action="store",
        dest="renderedTableLinkbaseFile",
        help=_("Write rendered table linkbase grid into `FILE` (format determined by extension: `.html`, `.xlsx`)")
        )
    outputFileGroup.add_option(
        "--saveOIMToXMLReport",
        "--saveoimtoxmlreport",
        "--saveOIMinstance",
        "--saveoiminstance",
        action="store",
        dest="saveOIMToXMLReport",
        help=_("Save a report loaded from OIM into this file XML file name.")
        )
    outputFileGroup.add_option(
        "--deduplicateFacts",
        "--deduplicatefacts",
        choices=[a.value for a in ValidateDuplicateFactsConst.DeduplicationType],
        dest="deduplicateFacts",
        help=_(
            "When using `--saveDeduplicatedInstance` to save a deduplicated instance, check for duplicates of this type"
            f" ({' ,'.join([f'`{a.value}`' for a in ValidateDuplicateFactsConst.DeduplicationType])})."
            )
        )
    outputFileGroup.add_option(
        "--saveDeduplicatedInstance",
        "--savededuplicatedinstance",
        dest="saveDeduplicatedInstance",
        help=_("Save an instance document with duplicates of the provided type (`--deduplicateFacts`) deduplicated.")
        )
    parser.add_option_group(outputFileGroup)

    # ====== LOGGING ARGUMENTS ======
    loggingGroup = OptionGroup(parser, "Logging Arguments")
    loggingGroup.add_option(
        "--logFile",
        "--logfile",
        action="store",
        dest="logFile",
        help=_(
            "Write log messages into file, otherwise they go to standard output.  "
            "If file ends in `.xml` it is xml-formatted, otherwise it is text. "
            )
        )
    loggingGroup.add_option(
        "--logFileMode",
        "--logfilemode",
        action="store",
        dest="logFileMode",
        help=_("Write log file mode, `a`=append if existing, `w`=overwrite if existing. ")
        )
    loggingGroup.add_option(
        "--logFormat",
        "--logformat",
        action="store",
        dest="logFormat",
        help=_(
            'Logging format for messages capture, otherwise default is "[%(messageCode)s] %(message)s - %(file)s".'
            )
        )
    loggingGroup.add_option(
        "--logLevel",
        "--loglevel",
        action="store",
        dest="logLevel",
        help=_(
            "Minimum level for messages capture, otherwise the message is ignored.  "
            "Current order of levels are `debug`, `info`, `info-semantic`, `warning`, `warning-semantic`, `warning`, "
            "`assertion-satisfied`, `inconsistency`, `error-semantic`, `assertion-not-satisfied`, and `error`. "
            )
        )
    loggingGroup.add_option(
        "--logLevelFilter",
        "--loglevelfilter",
        action="store",
        dest="logLevelFilter",
        help=_(
            "Regular expression filter for logLevel.  "
            "(E.g., to not match *-semantic levels, logLevelFilter=(?!^.*-semantic$)(.+). "
            )
        )
    loggingGroup.add_option(
        "--logCodeFilter",
        "--logcodefilter",
        action="store",
        dest="logCodeFilter",
        help=_("Regular expression filter for log message code.")
        )
    loggingGroup.add_option(
        "--logTextMaxLength",
        "--logtextmaxlength",
        action="store",
        dest="logTextMaxLength",
        type="int",
        help=_("Log file text field max length override.")
        )
    # The option is pointless. Set this option, and the result is True, skip it, and the result is the same
    loggingGroup.add_option(
        "--logRefObjectProperties",
        "--logrefobjectproperties",
        action="store_true",
        dest="logRefObjectProperties",
        default=True,
        help=_("Log reference object properties (default).")
        )
    loggingGroup.add_option(
        "--logNoRefObjectProperties",
        "--lognorefobjectproperties",
        action="store_false",
        dest="logRefObjectProperties",
        help=_("Do not log reference object properties.")
        )
    loggingGroup.add_option(
        "--logXmlMaxAttributeLength",
        "--logxmlmaxattributelength",
        action="store",
        dest="logXmlMaxAttributeLength",
        type="int",
        help=_(
            "Truncate XML log file attribute values at length. "
            "The default is `4,096,000` for JSON content and `128` for everything else."
            )
        )
    loggingGroup.add_option(
        "--collectProfileStats",
        action="store_true",
        dest="collectProfileStats",
        help=_("Collect profile statistics, such as timing of validation activities and formulae.")
        )
    parser.add_option_group(loggingGroup)

    # ====== FORMULA OPTIONS ======
    formulaGroup = OptionGroup(parser, _("Formula Options"))

    formulaGroup.add_option(
        "--formula",
        choices=("validate", "run", "none"),
        dest="formulaAction",
        help=_(
            "Specify formula action: "
            "`validate` - validate only, without running, "
            "`run` - validate and run, or "
            "`none` - prevent formula validation or running when also specifying `-v` or `--validate`.  "
            "if this option is not specified, `-v` or `--validate` will validate and run formulas if present"
            )
        )
    formulaGroup.add_option(
        "--formulaRunIDs",
        "--formularunids",
        action="store",
        dest="formulaRunIDs",
        help=_("Specify formula/assertion IDs to run, separated by a `|` character, or a regex expression.")
        )
    formulaGroup.add_option(
        "--formulaCompileOnly",
        "--formulacompileonly",
        action="store_true",
        dest="formulaCompileOnly",
        help=_("Specify formula are to be compiled but not executed.")
        )
    formulaGroup.add_option(
        "--formulaCacheSize",
        "--formulacachesize",
        action="store",
        dest="formulaCacheSize",
        type="int",
        default=10_000_000,
        help=_(
            "Specify the number of fact aspect combinations to cache during formula evaluations. "
            "Negative numbers have no limit. (10,000,000 is default)"
            )
        )
    formulaGroup.add_option(
        "--formulaVarSetTimeout",
        "--formulavarsettimeout",
        action="store",
        dest="formulaVarSetTimeout",
        type="float",
        help=_("Maximum number of seconds per variable set evaluation before logging a timeout error.")
        )
    formulaGroup.add_option(
        "--formulaReportTimeout",
        "--formulareporttimeout",
        action="store",
        dest="formulaReportTimeout",
        type="float",
        help=_("Maximum number of seconds to run all formula processing before logging a timeout error.")
        )
    formulaGroup.add_option(
        "--formulaMaximumMessageInterpolationLength",
        "--formulamaximummessageinterpolationlength",
        action="store",
        dest="formulaMaximumMessageInterpolationLength",
        type="int",
        help=_("Truncate interpolated expressions in formula messages to this length."),
        default=1000
        )
    formulaGroup.add_option(
        "--formulaParamExprResult",
        "--formulaparamexprresult",
        action="store_true",
        dest="formulaParamExprResult",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaParamInputValue",
        "--formulaparaminputvalue",
        action="store_true",
        dest="formulaParamInputValue",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaCallExprSource",
        "--formulacallexprsource",
        action="store_true",
        dest="formulaCallExprSource",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaCallExprCode",
        "--formulacallexprcode",
        action="store_true",
        dest="formulaCallExprCode",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaCallExprEval",
        "--formulacallexpreval",
        action="store_true",
        dest="formulaCallExprEval",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaCallExprResult",
        "--formulacallexprtesult",
        action="store_true",
        dest="formulaCallExprResult",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarSetExprEval",
        "--formulavarsetexpreval",
        action="store_true",
        dest="formulaVarSetExprEval",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarSetExprResult",
        "--formulavarsetexprresult",
        action="store_true",
        dest="formulaVarSetExprResult",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarSetTiming",
        "--formulavarsettiming",
        action="store_true",
        dest="timeVariableSetEvaluation",
        help=_("Specify showing times of variable set evaluation.")
        )
    formulaGroup.add_option(
        "--formulaAsserResultCounts",
        "--formulaasserresultcounts",
        action="store_true",
        dest="formulaAsserResultCounts",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaSatisfiedAsser",
        "--formulasatisfiedasser",
        action="store_true",
        dest="formulaSatisfiedAsser",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaUnsatisfiedAsser",
        "--formulaunsatisfiedasser",
        action="store_true",
        dest="formulaUnsatisfiedAsser",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaUnsatisfiedAsserError",
        "--formulaunsatisfiedassererror",
        action="store_true",
        dest="formulaUnsatisfiedAsserError",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaUnmessagedUnsatisfiedAsser",
        "--formulaunmessagedunsatisfiedasser",
        action="store_true",
        dest="formulaUnmessagedUnsatisfiedAsser",
        help=_("Specify trace messages for unsatisfied assertions with no formula messages.")
        )
    formulaGroup.add_option(
        "--formulaFormulaRules",
        "--formulaformularules",
        action="store_true",
        dest="formulaFormulaRules",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarsOrder",
        "--formulavarsorder",
        action="store_true",
        dest="formulaVarsOrder",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarExpressionSource",
        "--formulavarexpressionsource",
        action="store_true",
        dest="formulaVarExpressionSource",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarExpressionCode",
        "--formulavarexpressioncode",
        action="store_true",
        dest="formulaVarExpressionCode",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarExpressionEvaluation",
        "--formulavarexpressionevaluation",
        action="store_true",
        dest="formulaVarExpressionEvaluation",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarExpressionResult",
        "--formulavarexpressionresult",
        action="store_true",
        dest="formulaVarExpressionResult",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarFilterWinnowing",
        "--formulavarfilterwinnowing",
        action="store_true",
        dest="formulaVarFilterWinnowing",
        help=_("Specify formula tracing.")
        )
    formulaGroup.add_option(
        "--formulaVarFiltersResult",
        "--formulavarfiltersresult",
        action="store_true",
        dest="formulaVarFiltersResult",
        help=_("Specify formula tracing.")
        )
    parser.add_option_group(formulaGroup)

    # ====== TEST OPTIONS ======
    testGroup = OptionGroup(parser, _("Test Options"))
    testGroup.add_option(
        "--testcaseExpectedErrors",
        "--testcaseexpectederrors",
        action="append",
        dest=TESTCASE_EXPECTED_ERRORS_OPTION,
        help=_(
            "For testcase results, specify comma separated additional expected errors by test case id. "
            "`--testcaseExpectedErrors=testcase-index.xml:test_id1|IOerror,oime:invalidTaxonomy`"
            )
        )
    testGroup.add_option(
        "--testcaseFilter",
        "--testcasefilter",
        action="append",
        dest="testcaseFilters",
        help=_(
            "If any filters are provided, any testcase variation path in "
            "the form {testcaseFilepath}:{testcaseVariationId} that doesn't pass any filter "
            "will be skipped."
            )
        )
    testGroup.add_option(
        "--testcaseResultsCaptureWarnings",
        "--testcaseresultscapturewarnings",
        "--captureWarnings",
        action="store_true",
        dest="testcaseResultsCaptureWarnings",
        help=_(
            "Capture warning-level messages as validation results. Applies to testcase variations, "
            "RSS feed items, and when used with `--validationExitCode`, "
            "causes warnings to produce exit code `3`."
            )
        )
    testGroup.add_option(
        "--testcaseResultOptions",
        choices=("match-any", "match-all"),
        action="store",
        dest="testcaseResultOptions",
        help=_(
            "For testcase results, default configuration is to pass if any expected result is matched (`match-any`). "
            "Alternatively, require that all expected results are matched (`match-all`)."
            )
        )
    parser.add_option_group(testGroup)

    # ====== CONFIGURATION OPTIONS ======
    configGroup = OptionGroup(
        parser,
        _("Configuration Options"),
        _(
            "It is possible to specify options to be defaults for the web server, "
            "such as disclosureSystem and validations, but not including file names."
            )
        )
    configGroup.add_option(
        UILANG_OPTION,
        UILANG_OPTION.lower(),
        action="store",
        dest="uiLang",
        help=_(
            "Language for user interface (override system settings, such as program messages).  "
            "Does not save setting. Requires locale country code, e.g. `en-GB` or `en-US`."
            )
        )
    configGroup.add_option(
        "--internetLogDownloads",
        "--internetlogdownloads",
        action="store_true",
        dest="internetLogDownloads",
        help=_("Log info message for downloads to web cache.")
        )
    configGroup.add_option(
        "--abortOnMajorError",
        action="store_true",
        dest="abortOnMajorError",
        help=_("Abort process on major error, such as when load is unable to find an entry or discovered file.")
        )
    configGroup.add_option(
        "--skipDTS",
        "--skipdts",
        action="store_true",
        dest="skipDTS",
        help=_("Skip DTS activities (loading, discovery, validation), useful when an instance needs only to be parsed.")
        )

    if hasWebServer():
        configGroup.add_option(
            "--webserver",
            action="store",
            dest="webserver",
            help=_(
                "start web server on host:port[:server] for REST and web access, e.g., `--webserver locahost:8080`, "
                "or specify nondefault a server name, such as cheroot, `--webserver locahost:8080:cheroot`. "
                "(It is possible to specify options to be defaults for the web server, "
                "such as disclosureSystem and validations, but not including file names.)"
                )
            )
    parser.add_option_group(configGroup)

    # ====== INTERNET CONNECTIVITY ARGUMENTS ======
    internetConnectivityGroup = OptionGroup(parser, _("Internet Connectivity Arguments"))
    internetConnectivityGroup.add_option(
        "--proxy",
        action="store",
        dest="proxy",
        help=_(
            "Modify and re-save proxy settings configuration.  "
            "Enter `system` to use system proxy setting, `none` to use no proxy, "
            "`http://[user[:password]@]host[:port]` "
            " (e.g., http://192.168.1.253, http://example.com:8080, http://joe:secret@example.com:8080), "
            " or `show` to show current setting."
            )
        )
    internetConnectivityGroup.add_option(
        f"--{INTERNET_CONNECTIVITY}",
        f"--{INTERNET_CONNECTIVITY.lower()}",
        choices=("online", OFFLINE),
        dest="internetConnectivity",
        help=_("Deprecated - use --workOffline or --workOnline. Specify internet connectivity: `online` or `offline`")
        )
    internetConnectivityGroup.add_option(
        f"--{WORK_OFFLINE}",
        f"--{WORK_OFFLINE.lower()}",
        action="store_true",
        dest="workOffline",
        help=_("Work offline, loading taxonomies and reports only from the local filesystem. Defaults to the {0} environment variable, if set.").format(WORK_OFFLINE_ENV_VAR)
        )
    internetConnectivityGroup.add_option(
        f"--{WORK_ONLINE}",
        f"--{WORK_ONLINE.lower()}",
        action="store_false",
        dest="workOffline",
        help=_(
            "Work online, downloading taxonomies and reports that are not in the cache. "
            "This is the default unless the {0} environment variable is set, so this option can temporarily override it."
            ).format(WORK_OFFLINE_ENV_VAR)
        )
    internetConnectivityGroup.add_option(
        "--internetTimeout",
        "--internettimeout",
        type="int",
        dest="internetTimeout",
        help=_("Specify internet connection timeout in seconds (0 means unlimited).")
        )
    internetConnectivityGroup.add_option(
        "--internetRecheck",
        "--internetrecheck",
        choices=INTERNET_RECHECK_CHOICES,
        action="store",
        dest="internetRecheck",
        help=_(
            "Specify rechecking for newer cache files 'quarter-hourly', `hourly`, `daily`, `weekly`, `monthly` or `never`. "
            "Defaults to the {0} environment variable, if set."
            ).format(INTERNET_RECHECK_ENV_VAR)
        )
    internetConnectivityGroup.add_option(
        "--noCertificateCheck",
        "--nocertificatecheck",
        action="store_true",
        dest="noCertificateCheck",
        help=_("Specify no checking of internet secure connection certificate")
        )
    internetConnectivityGroup.add_option(
        "--httpsRedirectCache",
        "--httpsredirectcache",
        action="store_true",
        dest="httpsRedirectCache",
        help=_("Treat http and https schemes interchangeably when looking up files from the webcache")
        )
    internetConnectivityGroup.add_option(
        "--cacheDirectory",
        "--cachedirectory",
        action="store",
        dest="cacheDirectory",
        help=_("Override the default location of the cache directory")
        )
    internetConnectivityGroup.add_option(
        "--httpUserAgent",
        "--httpuseragent",
        action="store",
        dest="httpUserAgent",
        help=_("Specify non-standard http header User-Agent value")
        )

    parser.add_option_group(internetConnectivityGroup)

    # ====== CONFIGURATION ARGUMENTS ======
    configArgumentsGroup = OptionGroup(parser, _("Configuration Arguments"))

    configArgumentsGroup.add_option(
        "--optionsFile",
        "--optionsfile",
        action="store",
        dest="optionsFile",
        help=_(
            "Provide a path to a JSON file containing runtime options. "
            "These options will be overridden by any command line options provided."
            )
        )
    configArgumentsGroup.add_option(
        "--xdgConfigHome",
        action="store",
        dest="xdgConfigHome",
        help=_(
            "Specify non-standard location for configuration and cache files "
            "(overrides environment parameter XDG_CONFIG_HOME)."
            )
        )
    configArgumentsGroup.add_option(
        DISABLE_PERSISTENT_CONFIG_OPTION,
        DISABLE_PERSISTENT_CONFIG_OPTION.lower(),
        action="store_true",
        dest="disablePersistentConfig",
        help=_("Prohibits Arelle from reading and writing a config to the local cache.")
        )
    configArgumentsGroup.add_option(
        "--plugin",
        "--plugins",
        action="store",
        dest="plugins",
        help=_(
            "Specify plug-in configuration for this invocation.  "
            "Enter `show` to confirm plug-in configuration.  "
            "Commands show, and module urls are `|` separated: "
            "url specifies a plug-in by its url or filename, "
            "relative URLs are relative to installation plug-in directory, "
            " (e.g., 'http://arelle.org/files/hello_web.py', 'C:\\Program Files\\Arelle\\examples\\plugin\\hello_dolly.py' to load, "
            "or ../examples/plugin/hello_dolly.py for relative use of examples directory) "
            "Local python files do not require .py suffix, e.g., hello_dolly without .py is sufficient, "
            "Packaged plug-in urls are their directory's url (e.g., `--plugins EDGAR/render` or `--plugins xbrlDB`).  "
            )
        )

    parser.add_option_group(configArgumentsGroup)

    pluginOptionsIndex = len(parser.option_list)
    pluginOptionsGroupIndex = len(parser.option_groups)

    preparsedArgs = preparseArgs(args, parser)

    preloadPlugins = []
    optionsFile = preparsedArgs.get("optionsFile")
    optionsFileOptions = {}
    if optionsFile:
        optionsFileOptions = _parseOptionsFile(optionsFile, parser)
        preloadPlugins.extend(optionsFileOptions.get("plugins", "").split("|"))

    preloadPlugins.extend(preparsedArgs.get("plugins", "").split("|"))

    # install any dynamic plugins so their command line options can be parsed if present
    arellePluginModules = {}
    pluginManager = PluginManager.getInstance()
    for pluginCmd in preloadPlugins:
        cmd = pluginCmd.strip()
        if cmd not in ("show", "temp") and len(cmd) > 0 and cmd[0] not in ("-", "~", "+"):
            moduleInfo = pluginManager.addPluginModule(cmd)
            if moduleInfo:
                arellePluginModules[cmd] = moduleInfo
                pluginManager.reset()

    # add plug-in options
    for optionsExtender in cntlr.plugins.hooks("CntlrCmdLine.Options"):
        optionsExtender(parser)
    pluginLastOptionIndex = len(parser.option_list)
    pluginLastOptionsGroupIndex = len(parser.option_groups)

    if not args and isGAE():
        args = ["--webserver=::gae"]
    elif isCGI():
        args = ["--webserver=::cgi"]
    elif PlatformOS.getPlatformOS() == PlatformOS.WINDOWS:
        # if called from java on Windows any empty-string arguments are lost, see:
        # http://bugs.java.com/view_bug.do?bug_id=6518827
        # insert needed arguments
        sourceArgs = args
        args = []
        namedOptions = set()
        optionsWithArg = set()
        optionList = parser.option_list.copy()
        [optionList.extend(group.option_list) for group in parser.option_groups]  # type: ignore[func-returns-value]
        for option in optionList:
            names = str(option).split("/")
            namedOptions.update(names)
            if option.action == "store":
                optionsWithArg.update(names)
        priorArg = None
        for arg in sourceArgs:
            if priorArg in optionsWithArg and arg in namedOptions:
                # probable java/MSFT interface bug 6518827
                args.append("")  # add empty string argument
            # remove quoting if arguments quoted according to http://bugs.java.com/view_bug.do?bug_id=6518827
            if r'\"' in arg:  # e.g., [{\"foo\":\"bar\"}] -> [{"foo":"bar"}]
                arg = arg.replace(r'\"', '"')
            args.append(arg)
            priorArg = arg

    (options, leftoverArgs) = parser.parse_args(args)

    if options.webserver and options.validationExitCode:
        parser.error(_("--validationExitCode can't be used with --webserver"))

    if options.about:
        print(
            _(
                "\narelle(r) {version} ({wordSize}bit {platform})\n\n"
                "An open source XBRL platform\n"
                "{copyrightLabel}\n"
                "http://www.arelle.org\nsupport@arelle.org\n\n"
                'Licensed under the Apache License, Version 2.0 (the "License"); '
                "you may not \nuse this file except in compliance with the License.  "
                "You may obtain a copy \nof the License at "
                "'http://www.apache.org/licenses/LICENSE-2.0'\n\n"
                "Unless required by applicable law or agreed to in writing, software \n"
                'distributed under the License is distributed on an "AS IS" BASIS, \n'
                "WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.  \n"
                "See the License for the specific language governing permissions and \n"
                "limitations under the License."
                "\n\nIncludes:"
                "\n   Python(r) {pythonVersion} (c) 2001-2013 Python Software Foundation"
                "\n   PyParsing (c) 2003-2013 Paul T. McGuire"
                "\n   lxml {lxmlVersion} (c) 2004 Infrae, ElementTree (c) 1999-2004 by Fredrik Lundh"
                "\n   Bottle (c) 2009-2024 Marcel Hellkamp"
                "\n   May include installable plug-in modules with author-specific license terms"
                ).format(
                version=Version.__version__,
                wordSize=getSystemWordSize(),
                platform=platform.machine(),
                copyrightLabel=Version.copyrightLabel,
                pythonVersion=f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
                lxmlVersion=f"{etree.LXML_VERSION[0]}.{etree.LXML_VERSION[1]}.{etree.LXML_VERSION[2]}",
                )
            )
        parser.exit()  # Printing the message in parser.exit sends it to stderr NOT stdout
    elif options.diagnostics:
        pprint(getSystemInfo())
        parser.exit()
    elif options.disclosureSystemName in ("help", "help-verbose"):
        text = _("Disclosure system choices: \n{0}").format(
            " \n".join(cntlr.modelManager.disclosureSystem.dirlist(options.disclosureSystemName))  # type: ignore[arg-type]
            )
        try:
            print(text)
            parser.exit()
        except UnicodeEncodeError:
            print(text.encode("ascii", "replace").decode("ascii"))
            parser.exit()
    elif len(leftoverArgs) != 0 and (not hasWebServer() or options.webserver is None):
        parser.error(_("unrecognized arguments: {}").format(", ".join(leftoverArgs)))
    pluginOptionDestinations = {
        option.dest
        for option in parser.option_list[pluginOptionsIndex:pluginLastOptionIndex]
        }
    for optGroup in parser.option_groups[pluginOptionsGroupIndex:pluginLastOptionsGroupIndex]:
        for groupOption in optGroup.option_list:
            pluginOptionDestinations.add(groupOption.dest)

    baseOptions = {}
    # Collect options from options file
    for optionName, optionValue in optionsFileOptions.items():
        if not hasattr(RuntimeOptions, optionName) and optionName not in pluginOptionDestinations:
            parser.error(_("Unexpected name '{}' found in options file.").format(optionName))

        baseOptions[optionName] = optionValue
    # Collect options from command line
    for optionName, optionValue in vars(options).items():
        if optionName not in baseOptions or optionValue is not None:
            baseOptions[optionName] = optionValue

    pluginOptions = {}
    finalOptions = {}  # Validated options for RuntimeOptions
    for optionName, optionValue in baseOptions.items():
        if optionName in pluginOptionDestinations:
            pluginOptions[optionName] = optionValue
        else:
            if optionName == TESTCASE_EXPECTED_ERRORS_OPTION and optionValue is not None:
                expectedErrors = {}
                for expectedError in optionValue:
                    expectedErrorSplit = expectedError.split("|")
                    if len(expectedErrorSplit) != 2:
                        parser.error(
                            _(
                                "--testcaseExpectedErrors must be in the format "
                                "'--testcaseExpectedErrors=testcase-index.xml:v-1|errorCode1,errorCode2,...'"
                                )
                            )
                    expectedErrors[expectedErrorSplit[0]] = expectedErrorSplit[1].split(",")
                optionValue = expectedErrors
            if optionValue is not None or optionName not in finalOptions:
                finalOptions[optionName] = optionValue
    try:
        runtimeOptions = RuntimeOptions(pluginOptions=pluginOptions, **finalOptions)
    except RuntimeOptionsException as e:
        parser.error(f"{e}, please try\n python CntlrCmdLine.py --help")
    if (
            runtimeOptions.entrypointFile is None and
            not runtimeOptions.showEnvironment and
            not runtimeOptions.proxy and
            not runtimeOptions.plugins and
            not pluginOptions and
            not runtimeOptions.webserver
    ):
        parser.error("No entrypoint specified, please try\n python CntlrCmdLine.py --help")
    return runtimeOptions, arellePluginModules


def createCntlrAndPreloadPlugins(
        uiLang: str | None,
        disablePersistentConfig: bool,
        arellePluginModules: dict[str, Any]
        ) -> CntlrCmdLine:
    """
    This function creates a cntlr and preloads all the necessary plugins.
    :param uiLang: The UI Language
    :param disablePersistentConfig: flag to determine if persistent configs should be ignored
    :param arellePluginModules: a dictionary of commands and moduleInfos
    :return: cntlr
    """
    cntlr = CntlrCmdLine(uiLang=uiLang, disable_persistent_config=disablePersistentConfig)
    if arellePluginModules:
        for cmd, moduleInfo in arellePluginModules.items():
            cntlr.preloadedPlugins[cmd] = moduleInfo
    return cntlr


def _configAndRunCntlr(
        options: RuntimeOptions,
        arellePluginModules: dict[str, Any]
    ) -> tuple[None, None] | tuple[Bottle, None] | tuple[CntlrCmdLine, bool]:
    """
    This function creates and configures a controller based off an options dataclass and
    :param options: RuntimeOptions dataclass
    :param arellePluginModules: a dictionary of commands and moduleInfos
    :return: cntlr
    """
    cntlr = createCntlrAndPreloadPlugins(
        options.uiLang,
        options.disablePersistentConfig,
        arellePluginModules
    )
    if options.webserver:
        cntlr.startLogging(logFileName="logToBuffer",
                           logTextMaxLength=options.logTextMaxLength,
                           logRefObjectProperties=options.logRefObjectProperties)  # type: ignore[arg-type]
        cntlr.postLoggingInit()
        from arelle import CntlrWebMain
        app = CntlrWebMain.startWebserver(cntlr, options)
        if options.webserver == "::wsgi" and app is not None:
            return app, None

        return None, None

    else:
        cntlr.startLogging(logFileName=(options.logFile or "logToPrint"),
                           logFileMode=options.logFileMode,
                           logFormat=(options.logFormat or "[%(messageCode)s] %(message)s - %(file)s"),
                           logLevel=(options.logLevel or "DEBUG"),
                           logToBuffer=getattr(options, "logToBuffer", False),
                           logTextMaxLength=options.logTextMaxLength,  # e.g., used by EDGAR/render to require buffered logging
                           logRefObjectProperties=options.logRefObjectProperties,  # type: ignore[arg-type]
                           logXmlMaxAttributeLength=options.logXmlMaxAttributeLength,
                           logPropagate=options.logPropagate)
        cntlr.postLoggingInit()  # Cntlr options after logging is started
        result = cntlr.run(options)

        return cntlr, result


def configAndRunCntlr(options: RuntimeOptions, arellePluginModules: dict[str, Any]) -> CntlrCmdLine:
    cntlr, _ = _configAndRunCntlr(options, arellePluginModules)
    return cntlr  # type: ignore[return-value]


class ParserForDynamicPlugins:
    def __init__(self, options: RuntimeOptions) -> None:
        self._long_opt: dict[str, Any] = {}
        self._short_opt: dict[str, Any] = {}
        self.conflict_handler: str = "error"
        self.defaults: dict[str, Any] = {}
        self.option_class: type[Option] = Option
        self.options: RuntimeOptions = options

    def add_option(self, *args: Any, **kwargs: Any) -> None:
        if "dest" in kwargs:
            _dest = kwargs["dest"]
            if not hasattr(self.options, _dest):
                setattr(self.options, _dest, kwargs.get("default"))

    def add_option_group(self, featureGroup: OptionGroup, *args: Any, **kwargs: Any) -> None:
        for opt in featureGroup.option_list:
            if hasattr(opt, "dest"):
                self.add_option(dest=opt.dest, default=getattr(opt, "default", None))

    def __getattr__(self, name: str) -> None:
        return None


def _pluginHasCliOptions(moduleInfo: dict[str, Any]) -> bool:
    if "CntlrCmdLine.Options" in moduleInfo["classMethods"]:
        return True
    if imports := moduleInfo.get("imports"):
        return any(_pluginHasCliOptions(importedModule) for importedModule in imports)
    return False


def _parseOptionsFile(optionsFile: str, parser: OptionParser) -> dict[str, Any]:
    """
    Parse the JSON options within the provided filepath.
    :param optionsFile: The path to the JSON options file.
    :param parser: The parser to log an error to if needed.
    :return: The parsed options as a dictionary.
    """
    try:
        with open(optionsFile) as f:
            jsonOptions = json.load(f)
    except OSError:
        parser.error(_("Options file path does not exist: {}").format(optionsFile))

    except Exception as e:
        parser.error(_("Unable to parse options JSON file: {}").format(e))

    if not isinstance(jsonOptions, dict):
        parser.error(_("Options JSON file must contain a JSON object at its root."))

    return jsonOptions


class CntlrCmdLine(Cntlr.Cntlr):
    """
    .. class:: CntlrCmdLin()

    Initialization sets up for platform via Cntlr.Cntlr.
    """

    def __init__(
            self,
            logFileName: TypeLogFileName | None = None,
            uiLang: str | None = None,
            disable_persistent_config: bool = False
        ) -> None:
        super().__init__(
            hasGui=False,
            uiLang=uiLang,
            disable_persistent_config=disable_persistent_config,
            logFileName=logFileName
        )
        self.preloadedPlugins: dict[str, Any] = {}

    def _optionOrEnv(self, optionValue: _T | None, envVar: str, envValues: dict[str, _T]) -> _T | None:
        """Return the option value if provided, otherwise the value envValues maps the environment variable to."""
        if optionValue is not None:
            return optionValue
        envValue = os.getenv(envVar)
        if not envValue:
            return None
        if (key := envValue.strip().lower()) in envValues:
            return envValues[key]
        self.addToLog(_("Environment variable %(envVar)s value %(value)s ignored, expected one of %(choices)s."),
                      messageCode="arelle:environmentVariableError",
                      messageArgs={"envVar": envVar, "value": envValue, "choices": ", ".join(envValues)},
                      level=logging.WARNING)
        return None

    def taxonomyLanguage(self, options: RuntimeOptions) -> str:
        """Language for taxonomy text (labels and formula assertion messages): --taxonomyLang, or
        the deprecated --labelLang, else the user interface language if one was set, else the
        system's. Resolved here because web service requests set options after construction."""
        if lang := options.taxonomyLang or options.labelLang:
            return lang
        if uiLang := options.uiLang or self.config.get("userInterfaceLangOverride"):
            return posixLocaleToBCP47Lang(uiLang)
        return self.modelManager.defaultLang

    def run(self, options: RuntimeOptions, sourceZipStream: Any = None, responseZipStream: Any = None) -> bool:
        """Process command line arguments or web service request, such as to load and validate an XBRL document, or start web server.

        When a web server has been requested, this method may be called multiple times, once for each web service (REST) request that requires processing.
        Otherwise (when called for a command line request) this method is called only once for the command line arguments request.

        :param options: OptionParser options from parse_args of main argv arguments (when called from command line) or corresponding arguments from web service (REST) request.
        :type options: optparse.Values
        """
        hasValidationErrors = False
        assert self.errorManager is not None, "errorManager has not been initialized"
        for b in BETA_FEATURES_AND_DESCRIPTIONS:
            self.betaFeatures[b] = getattr(options, b)
        taxonomyLang = self.taxonomyLanguage(options)

        if options.uiLang and (
            posixLocaleToBCP47Lang(options.uiLang).split("-")[0] != posixLocaleToBCP47Lang(self.uiLang).split("-")[0]
        ):
            # gettext installs a process-wide translation, so the UI language cannot change per run (e.g. web request)
            self.addToLog(
                _("uiLang {0} not applied, messages use {1}. The user interface language can only be set when Arelle starts "
                  "(e.g. --uiLang on the command line or web server) and needs a matching message catalogue. "
                  "uiLang still sets the default taxonomyLang.").format(options.uiLang, self.uiLang),
                messageCode="arelle:uiLangNotApplied",
                level=logging.WARNING)

        if None in (win32file, win32api, win32process, pywintypes):
            if options.statusPipe or options.monitorParentProcess:
                self.addToLog(f"--statusPipe {options.statusPipe} cannot be installed, packages for win32 missing")
                options.statusPipe = options.monitorParentProcess = None

            if options.monitorParentProcess:
                self.addToLog(
                    f"--monitorParentProcess {options.monitorParentProcess} cannot be installed, "
                    f"packages for win32api and win32process missing"
                    )
                options.monitorParentProcess = None

        if options.statusPipe:
            try:
                self.statusPipe = win32file.CreateFile(
                    f"\\\\.\\pipe\\{options.statusPipe}",
                    win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                    0,
                    None,
                    win32file.OPEN_EXISTING,
                    win32file.FILE_FLAG_NO_BUFFERING,
                    None
                )
                self.showStatus = self.showStatusOnPipe  # type: ignore[method-assign]
                self.lastStatusTime = 0.0
                self.parentProcessHandle = None
            except pywintypes.error:  # named pipe doesn't exist
                self.addToLog(f"--statusPipe {options.statusPipe} has not been created by calling program")

        if options.monitorParentProcess:
            try:
                self.parentProcessHandle = win32api.OpenProcess(
                    PROCESS_QUERY_INFORMATION,
                    False,
                    int(options.monitorParentProcess)
                )

                def monitorParentProcess() -> None:
                    if win32process.GetExitCodeProcess(self.parentProcessHandle) != STILL_ACTIVE:  # type: ignore[arg-type]
                        sys.exit()
                    _t = threading.Timer(10.0, monitorParentProcess)
                    _t.daemon = True
                    _t.start()
                monitorParentProcess()
            except (ValueError, pywintypes.error): # parent process doesn't exist
                self.addToLog(f"--monitorParentProcess Process {options.monitorParentProcess} Id is invalid")
                sys.exit()

        if options.showOptions: # debug options
            for optName, optValue in sorted(options.__dict__.items(), key=lambda optItem: optItem[0]):
                self.addToLog(f"Option {optName}={optValue}", messageCode="info")
            self.addToLog(f"sys.argv {sys.argv}", messageCode="info")

        setDisableRTL(options.disableRtl) # not saved to config

        # Some options below (e.g. `packages`) may trigger web requests,
        # so the `workOffline` flag needs to be set early on.
        if (workOffline := self._optionOrEnv(options.workOffline, WORK_OFFLINE_ENV_VAR, WORK_OFFLINE_ENV_VALUES)) is not None:
            self.webCache.workOffline = workOffline

        if options.proxy:
            if options.proxy != "show":
                proxySettings = proxyTuple(options.proxy)
                self.webCache.resetProxies(proxySettings)
                self.config["proxySettings"] = proxySettings
                self.saveConfig()
                self.addToLog(_("Proxy configuration has been set."), messageCode="info")
            useOsProxy, urlAddr, urlPort, user, password = ProxyTuple.coerce(self.config.get("proxySettings")) or proxyTuple("none")
            if useOsProxy:
                self.addToLog(_("Proxy configured to use {0}.").format(
                    _("Microsoft Windows Internet Settings") if sys.platform.startswith("win")
                    else (_("Mac OS X System Configuration") if sys.platform in ("darwin", "macos")
                          else _("environment variables"))), messageCode="info")
            elif urlAddr:
                self.addToLog(_("Proxy setting: http://{0}{1}{2}{3}{4}").format(
                    user if user else "",
                    ":****" if password else "",
                    "@" if (user or password) else "",
                    urlAddr,
                    f":{urlPort}" if urlPort else ""), messageCode="info")
            else:
                self.addToLog(_("Proxy is disabled."), messageCode="info")
        if options.noCertificateCheck:
            self.webCache.noCertificateCheck = True # also resets proxy handler stack
        if options.httpsRedirectCache:
            self.webCache.httpsRedirect = options.httpsRedirectCache
        if options.httpUserAgent:
            self.webCache.httpUserAgent = options.httpUserAgent
        if options.redirectFallbacks:
            for matchPattern, replaceFormat in options.redirectFallbacks.items():
                self.webCache.redirectFallback(matchPattern, replaceFormat)
        if options.cacheDirectory:
            self.webCache.cacheDir = options.cacheDirectory
        if options.plugins:
            resetPlugins = False
            savePluginChanges = True
            showPluginModules = False
            loadPluginOptions = False
            for pluginCmd in options.plugins.split("|"):
                cmd = pluginCmd.strip()
                if cmd == "show":
                    showPluginModules = True
                elif cmd == "temp":
                    savePluginChanges = False
                elif cmd.startswith("+"):
                    moduleInfo = self._pluginManager.addPluginModule(cmd[1:])
                    if moduleInfo:
                        self.addToLog(_("Addition of plug-in {0} successful.").format(moduleInfo.get("name")),
                                      messageCode="info", file=moduleInfo.get("moduleURL"))  # type: ignore[arg-type]
                        resetPlugins = True
                        if _pluginHasCliOptions(moduleInfo):
                            loadPluginOptions = True
                    else:
                        self.addToLog(_("Unable to load plug-in."), messageCode="info", file=cmd[1:])
                elif cmd.startswith("~"):
                    if self._pluginManager.reloadPluginModule(cmd[1:]):
                        self.addToLog(_("Reload of plug-in successful."), messageCode="info", file=cmd[1:])
                        resetPlugins = True
                    else:
                        self.addToLog(_("Unable to reload plug-in."), messageCode="info", file=cmd[1:])
                elif cmd.startswith("-"):
                    if self._pluginManager.removePluginModule(cmd[1:]):
                        self.addToLog(_("Deletion of plug-in successful."), messageCode="info", file=cmd[1:])
                        resetPlugins = True
                    else:
                        self.addToLog(_("Unable to delete plug-in."), messageCode="info", file=cmd[1:])
                else: # assume it is a module or package (may also have been loaded before for option parsing)
                    savePluginChanges = False
                    if cmd in self.preloadedPlugins:
                        moduleInfo =  self.preloadedPlugins[cmd] # already loaded, add activation message to log below
                    else:
                        moduleInfo = self._pluginManager.addPluginModule(cmd)
                        if moduleInfo:
                            resetPlugins = True
                            if _pluginHasCliOptions(moduleInfo):
                                loadPluginOptions = True
                    if moduleInfo:
                        self.addToLog(_("Activation of plug-in {0} successful, version {1}.").format(moduleInfo.get("name"), moduleInfo.get("version")),
                                      messageCode="info", file=moduleInfo.get("moduleURL"))  # type: ignore[arg-type]
                    else:
                        self.addToLog(_('Unable to load "%(name)s" as a plug-in or "%(name)s" is not recognized as a plugin command. '),
                                      messageCode="arelle:pluginParameterError",
                                      messageArgs={"name": cmd, "file": cmd}, level=logging.ERROR)
                if resetPlugins:
                    self._pluginManager.reset()
                    if savePluginChanges:
                        self._pluginManager.save(self)
                if loadPluginOptions:
                    _optionsParser = ParserForDynamicPlugins(options)
                    # add plug-in options
                    for optionsExtender in self.plugins.hooks("CntlrCmdLine.Options"):
                        optionsExtender(_optionsParser)

            if showPluginModules:
                self.addToLog(_("Plug-in modules:"), messageCode="info")
                for name, plugin in sorted(self.plugins.get_plugins().items()):
                    self.addToLog(_("Plug-in: {0}; author: {1}; version: {2}; status: {3}; date: {4}; description: {5}; license {6}.").format(
                        name, plugin.author, plugin.version, plugin.status,
                        plugin.file_date, plugin.description, plugin.license),
                        messageCode="info", file=plugin.module_url)

        if options.packages:
            self.loadPackages(options.packages, options.packageManifestName or "")

        if options.showEnvironment:
            self.addToLog(_("Config directory: {0}").format(self.configDir))
            self.addToLog(_("Cache directory: {0}").format(self.userAppDir))
            for envVar in ("XDG_CONFIG_HOME", WORK_OFFLINE_ENV_VAR, INTERNET_RECHECK_ENV_VAR):
                if envVar in os.environ:
                    self.addToLog(_("{0}={1}").format(envVar, os.environ[envVar]))
            return True

        self.modelManager.customTransforms = None # clear out prior custom transforms
        self.modelManager.loadCustomTransforms()

        self.username = options.username
        self.password = options.password
        if options.disclosureSystemName:
            self.modelManager.validateDisclosureSystem = True
            self.modelManager.disclosureSystem.select(options.disclosureSystemName)
            if options.validateEFM:
                self.addToLog(_("both --efm and --disclosureSystem validation are requested, ignoring --efm only"),
                              messageCode="info", file=options.entrypointFile)  # type: ignore[arg-type]
        elif options.validateEFM:
            self.modelManager.validateDisclosureSystem = True
            self.modelManager.disclosureSystem.select("efm")
        elif options.validateHMRC:
            self.modelManager.validateDisclosureSystem = True
            self.modelManager.disclosureSystem.select("hmrc")
        else:
            self.modelManager.disclosureSystem.select(None)  # just load ordinary mappings
            self.modelManager.validateDisclosureSystem = False
        if self.modelManager.disclosureSystem.keepOpen:
            # Force keepOpen if specified by disclosure system.
            options.keepOpen = True
        if options.baseTaxonomyValidationMode is not None:
            self.modelManager.baseTaxonomyValidationMode = ValidateBaseTaxonomiesMode.fromName(options.baseTaxonomyValidationMode)
        self.modelManager.validateXmlOim = options.validateXmlOim
        self.modelManager.validateTableConstraintsSkipLoading = options.validateTableConstraintsSkipLoading
        if options.validateTableConstraintsSkipLoading:
            options.validate = True
        self.modelManager.skipPackageContentLoading = options.skipPackageContentLoading
        if options.validateDuplicateFacts:
            duplicateTypeArg = ValidateDuplicateFactsConst.DuplicateTypeArg(options.validateDuplicateFacts)
            duplicateType = duplicateTypeArg.duplicateType()
            self.modelManager.validateDuplicateFacts = duplicateType
        self.modelManager.validateAllFilesAsReportPackages = options.reportPackage
        self.modelManager.validateAllFilesAsTaxonomyPackages = options.taxonomyPackage
        self.modelManager.requiredDocumentTypes = ModelDocument.Type.INLINEXBRLTYPES if options.requireInlineXbrl else ()
        if options.utrUrl:  # override disclosureSystem utrUrl
            self.modelManager.disclosureSystem.utrUrl = [options.utrUrl]
            # can be set now because the utr is first loaded at validation time
        if options.skipDTS: # skip DTS loading, discovery, etc
            self.modelManager.skipDTS = True
        if options.skipLoading and isinstance(options.skipLoading, str):
            self.modelManager.skipLoading = re.compile(
                "|".join(fnmatch.translate(f) for f in options.skipLoading.split("|")))

        # disclosure system sets logging filters, override disclosure filters, if specified by command line
        if options.logLevelFilter:
            self.setLogLevelFilter(options.logLevelFilter)
        if options.logCodeFilter:
            self.setLogCodeFilter(options.logCodeFilter)
        from arelle.ValidateXbrlCalcs import ValidateCalcsMode as CalcsMode
        if options.calcDecimals:
            if options.calcPrecision:
                self.addToLog(_("both --calcDecimals and --calcPrecision validation are requested, proceeding with --calcDecimals only"),
                              messageCode="info", file=options.entrypointFile)  # type: ignore[arg-type]
            if options.calcs:
                self.addToLog(_("both --calcDecimals and --calcs validation are requested, proceeding with --calcDecimals only"),
                              messageCode="info", file=options.entrypointFile)  # type: ignore[arg-type]
            self.modelManager.validateCalcs = CalcsMode.XBRL_v2_1 + (options.calcDeduplicate or 0)
        elif options.calcPrecision:
            self.modelManager.validateCalcs = CalcsMode.XBRL_v2_1_INFER_PRECISION
        else:
            try:
                self.modelManager.validateCalcs = {
                     None: CalcsMode.NONE,
                     "none": CalcsMode.NONE,
                     "xbrl21precision": CalcsMode.XBRL_v2_1_INFER_PRECISION,
                     "xbrl21": CalcsMode.XBRL_v2_1,
                     "c10": CalcsMode.XBRL_v2_1,
                     "xbrl21-dedup": CalcsMode.XBRL_v2_1_DEDUPLICATE,
                     "c10d": CalcsMode.XBRL_v2_1_DEDUPLICATE,
                     "round-to-nearest": CalcsMode.ROUND_TO_NEAREST,
                     "c11r": CalcsMode.ROUND_TO_NEAREST,
                     "truncation": CalcsMode.TRUNCATION,
                     "c11t": CalcsMode.TRUNCATION
                    }[options.calcs]
            except KeyError:
                self.addToLog(_("--calc parameter value invalid, parameter ignored"),
                              messageCode="info", file=options.entrypointFile)  # type: ignore[arg-type]
        if options.utrValidate:
            self.modelManager.validateUtr = True
        if options.abortOnMajorError:
            self.modelManager.abortOnMajorError = True
        if options.collectProfileStats:
            self.modelManager.collectProfileStats = True
        if options.outputAttribution:
            self.modelManager.outputAttribution = options.outputAttribution  # type: ignore[attr-defined]
        self.modelManager.validateTestcaseSchema = options.validateTestcaseSchema  # type: ignore[assignment]
        if options.internetTimeout is not None:
            self.webCache.timeout = (options.internetTimeout or None)  # use None if zero specified to disable timeout
        if options.internetLogDownloads:
            self.webCache.logDownloads = True
        if internetRecheck := self._optionOrEnv(options.internetRecheck, INTERNET_RECHECK_ENV_VAR, INTERNET_RECHECK_ENV_VALUES):
            self.webCache.recheck = internetRecheck
        fo = FormulaOptions()
        if options.parameters:
            parameterSeparator = options.parameterSeparator or ","
            for param in options.parameters.split(parameterSeparator):
                key, _sep, value = param.partition("=")
                parameterQname = qname(key, noPrefixIsNoNamespace=True)
                if not parameterQname:
                    self.addToLog(_("Invalid parameter name: %(name)s"),
                                  messageCode="error", level=logging.ERROR, messageArgs={"name": key})
                    return False
                fo.parameterValues[parameterQname] = (None, value)
        fo.maximumMessageInterpolationLength = options.formulaMaximumMessageInterpolationLength
        fo.messageLang = taxonomyLang
        if options.formulaParamExprResult:
            fo.traceParameterExpressionResult = True
        if options.formulaParamInputValue:
            fo.traceParameterInputValue = True
        if options.formulaCallExprSource:
            fo.traceCallExpressionSource = True
        if options.formulaCallExprCode:
            fo.traceCallExpressionCode = True
        if options.formulaCallExprEval:
            fo.traceCallExpressionEvaluation = True
        if options.formulaCallExprResult:
            fo.traceCallExpressionResult = True
        if options.formulaVarSetExprEval:
            fo.traceVariableSetExpressionEvaluation = True
        if options.formulaVarSetExprResult:
            fo.traceVariableSetExpressionResult = True
        if options.formulaAsserResultCounts:
            fo.traceAssertionResultCounts = True
        if options.formulaSatisfiedAsser:
            fo.traceSatisfiedAssertions = True
        if options.formulaUnsatisfiedAsser:
            fo.traceUnsatisfiedAssertions = True
        if options.formulaUnsatisfiedAsserError:
            fo.errorUnsatisfiedAssertions = True
        if options.formulaUnmessagedUnsatisfiedAsser:
            fo.traceUnmessagedUnsatisfiedAssertions = True
        if options.formulaFormulaRules:
            fo.traceFormulaRules = True
        if options.formulaVarsOrder:
            fo.traceVariablesOrder = True
        if options.formulaVarExpressionSource:
            fo.traceVariableExpressionSource = True
        if options.formulaVarExpressionCode:
            fo.traceVariableExpressionCode = True
        if options.formulaVarExpressionEvaluation:
            fo.traceVariableExpressionEvaluation = True
        if options.formulaVarExpressionResult:
            fo.traceVariableExpressionResult = True
        if options.timeVariableSetEvaluation:
            fo.timeVariableSetEvaluation = True
        if options.formulaVarFilterWinnowing:
            fo.traceVariableFilterWinnowing = True
        if options.formulaVarFiltersResult:
            fo.traceVariableFiltersResult = True
        if options.testcaseExpectedErrors:
            fo.testcaseExpectedErrors = options.testcaseExpectedErrors
        if options.testcaseFilters:
            fo.testcaseFilters = options.testcaseFilters
        errorCaptureLevel = None
        if options.testcaseResultsCaptureWarnings:
            errorCaptureLevel = logging.getLevelName("WARNING")
            self.errorManager.setErrorCaptureLevel(cast(int, errorCaptureLevel))
            fo.testcaseResultsCaptureWarnings = True
        if options.testcaseResultOptions:
            fo.testcaseResultOptions = options.testcaseResultOptions
        if options.formulaRunIDs:
            fo.runIDs = options.formulaRunIDs
        if options.formulaCompileOnly:
            fo.compileOnly = True
        if options.formulaAction:
            fo.formulaAction = options.formulaAction
        if options.formulaCacheSize:
            fo.cacheSize = options.formulaCacheSize
        if options.formulaVarSetTimeout is not None:
            fo.formulaVarSetTimeout = options.formulaVarSetTimeout
        if options.formulaReportTimeout is not None:
            fo.formulaReportTimeout = options.formulaReportTimeout
        self.modelManager.formulaOptions = fo

        # run utility command line options that don't depend on entrypoint Files
        hasUtilityPlugin = False
        for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Utility.Run"):
            hasUtilityPlugin = True
            try:
                pluginXbrlMethod(self, options, sourceZipStream=sourceZipStream, responseZipStream=responseZipStream)
            except SystemExit: # terminate operation, plug in has terminated all processing
                return True

        # if no entrypointFile is applicable, quit now
        if options.proxy or options.plugins or hasUtilityPlugin:
            if not (options.entrypointFile or sourceZipStream):
                return True

        entrypointParseResult = parseEntrypointFileInput(self, options.entrypointFile, sourceZipStream, skipPackageEntries=options.skipPackageContentLoading)
        if not entrypointParseResult.success:
            return False
        filesource = entrypointParseResult.filesource
        _entrypointFiles = entrypointParseResult.entrypointFiles
        success = True

        for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Filing.Start"):
            pluginXbrlMethod(self, options, filesource, _entrypointFiles, sourceZipStream=sourceZipStream, responseZipStream=responseZipStream)

        if options.validate and filesource is not None:
            ValidateFileSource(self, filesource).validate(options.reportPackage, options.taxonomyPackage)

        skipContentLoading = options.skipPackageContentLoading and filesource is not None and isPackage(filesource)
        entrypointsRequired = not options.packages and not skipContentLoading
        if entrypointsRequired and len(_entrypointFiles) == 0:
            if options.entrypointFile:
                msg = _("No XBRL entry points could be loaded from provided file: {}").format(options.entrypointFile)
            else:
                # web server post request does not have a file name.
                msg = _("No XBRL entry points could be loaded from provided input")
            self.addToLog(msg, messageCode="error", level=logging.ERROR)
            success = False
        for _entrypoint in _entrypointFiles:
            _entrypointFile = _entrypoint.get("file", None) if isinstance(_entrypoint,dict) else _entrypoint
            if filesource and filesource.isArchive:
                filesource.select(_entrypointFile)
            else:
                _entrypointFile = self.packages.map(_entrypointFile)
                filesource = FileSource.openFileSource(_entrypointFile, self, sourceZipStream)
                if options.validate:
                    ValidateFileSource(self, filesource).validate(options.reportPackage, options.taxonomyPackage)
            self.entrypointFile = _entrypointFile
            timeNow = XmlUtil.dateunionValue(datetime.datetime.now())
            firstStartedAt = startedAt = time.time()
            modelDiffReport = None
            modelXbrl = None
            try:
                if filesource:
                    modelXbrl = self.modelManager.load(
                        filesource,
                        _("views loading"),
                        entrypoint=_entrypoint,
                        errorCaptureLevel=errorCaptureLevel,
                        requiredDocumentTypes=self.modelManager.requiredDocumentTypes,
                    )
                    if filesource.isArchive:
                        # Keep archive filesource potentially used by multiple reports open.
                        modelXbrl.closeFileSource = False
            except ModelDocument.LoadingException:
                pass
            except Exception as err:
                self.addToLog(_("Entry point loading Failed to complete request: \n{0} \n{1}").format(
                            err,
                            traceback.format_exc()),
                              messageCode="Exception",
                              level=logging.ERROR)
                success = False    # loading errors, don't attempt to utilize loaded DTS
            if modelXbrl and modelXbrl.modelDocument:
                loadTime = time.time() - startedAt
                modelXbrl.profileStat(_("load"), loadTime)
                self.addToLog(format_string(self.modelManager.locale,
                                            _("loaded in %.2f secs at %s"),
                                            (loadTime, timeNow)),
                                            messageCode="info", file=self.entrypointFile)  # type: ignore[arg-type]
                if modelXbrl.hasTableRendering:
                    RenderingEvaluator.init(modelXbrl)
                for supplementalModel in getattr(modelXbrl, "supplementalModelXbrls", []):
                    if supplementalModel.hasTableRendering:
                        RenderingEvaluator.init(supplementalModel)
                if options.importFiles:
                    for importFile in options.importFiles.split("|"):
                        fileName = importFile.strip()
                        if sourceZipStream is not None and not (fileName.startswith("http://") or os.path.isabs(fileName)):
                            fileName = os.path.dirname(modelXbrl.uri) + os.sep + fileName # make relative to sourceZipStream
                        ModelDocument.load(modelXbrl, fileName, isSupplemental=True)
                        loadTime = time.time() - startedAt
                        self.addToLog(format_string(self.modelManager.locale,
                                                    _("import in %.2f secs at %s"),
                                                    (loadTime, timeNow)),
                                                    messageCode="info", file=importFile)
                        modelXbrl.profileStat(_("import"), loadTime)
                    if modelXbrl.errors:
                        success = False    # loading errors, don't attempt to utilize loaded DTS
                if modelXbrl.modelDocument.type in ModelDocument.Type.TESTCASETYPES:
                    for pluginXbrlMethod in self.plugins.hooks("Testcases.Start"):
                        pluginXbrlMethod(self, options, modelXbrl)
                else: # not a test case, probably instance or DTS
                    for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Xbrl.Loaded"):
                        pluginXbrlMethod(self, options, modelXbrl, _entrypoint, responseZipStream=responseZipStream)
                    if options.saveOIMToXMLReport:
                        if modelXbrl.loadedFromOIM and modelXbrl.modelDocument is not None:
                            self.showStatus(_("Saving XBRL instance: {0}").format(modelXbrl.modelDocument.basename))
                            saveOimReportToXmlInstance(modelXbrl.modelDocument, options.saveOIMToXMLReport, responseZipStream)
                        else:
                            self.addToLog(_("Report not loaded from OIM, not saving xBRL-XML report."),
                                        messageCode="NotOim",
                                        level=logging.INFO)

            else:
                success = False
            if success and options.diffFile and options.versReportFile:
                try:
                    diffFilesource = FileSource.FileSource(options.diffFile,self)
                    startedAt = time.time()
                    modelXbrl2 = self.modelManager.load(diffFilesource, _("views loading"))
                    if modelXbrl2.errors:
                        if not options.keepOpen:
                            modelXbrl2.close()
                        success = False
                    else:
                        assert modelXbrl is not None
                        loadTime = time.time() - startedAt
                        modelXbrl.profileStat(_("load"), loadTime)
                        self.addToLog(format_string(self.modelManager.locale,
                                                    _("diff comparison DTS loaded in %.2f secs"),
                                                    loadTime),
                                                    messageCode="info", file=self.entrypointFile)  # type: ignore[arg-type]
                        startedAt = time.time()
                        modelDiffReport = self.modelManager.compareDTSes(str(options.versReportFile))
                        diffTime = time.time() - startedAt
                        modelXbrl.profileStat(_("diff"), diffTime)
                        self.addToLog(format_string(self.modelManager.locale,
                                                    _("compared in %.2f secs"),
                                                    diffTime),
                                                    messageCode="info", file=self.entrypointFile)  # type: ignore[arg-type]
                except ModelDocument.LoadingException:
                    success = False
                except Exception as err:
                    success = False
                    self.addToLog(_("[Exception] Failed to load diff file: \n{0} \n{1}").format(
                                err,
                                traceback.format_exc()))
            if success:
                try:
                    primaryModelXbrl = self.modelManager.modelXbrl
                    assert primaryModelXbrl is not None
                    for modelXbrl in [primaryModelXbrl] + getattr(primaryModelXbrl, "supplementalModelXbrls", []):
                        hasFormulae = modelXbrl.hasFormulae
                        isAlreadyValidated = False
                        for pluginXbrlMethod in self.plugins.hooks("ModelDocument.IsValidated"):
                            if pluginXbrlMethod(modelXbrl): # e.g., streaming extensions already has validated
                                isAlreadyValidated = True
                        if options.validate and not isAlreadyValidated:
                            startedAt = time.time()
                            if options.formulaAction: # don't automatically run formulas
                                modelXbrl.hasFormulae = False
                            from arelle import Validate
                            Validate.validate(modelXbrl)
                            if options.formulaAction: # restore setting
                                modelXbrl.hasFormulae = hasFormulae
                            self.addToLog(format_string(self.modelManager.locale,
                                                        _("validated in %.2f secs"),
                                                        time.time() - startedAt),
                                                        messageCode="info", file=self.entrypointFile)  # type: ignore[arg-type]
                        if (modelXbrl.modelDocument.type not in ModelDocument.Type.TESTCASETYPES and  # type: ignore[union-attr]
                                options.formulaAction in ("validate", "run") and  # do nothing here if "none"
                                not isAlreadyValidated):  # formulas can't run if streaming has validated the instance
                            from arelle import ValidateXbrlDimensions
                            from arelle.formula import ValidateFormula
                            startedAt = time.time()
                            if not options.validate:
                                ValidateXbrlDimensions.loadDimensionDefaults(modelXbrl)
                            # setup fresh parameters from formula optoins
                            modelXbrl.parameters = fo.typedParameters(modelXbrl.prefixedNamespaces)  # type: ignore[union-attr]
                            ValidateFormula.validate(modelXbrl, compileOnly=(options.formulaAction != "run"))  # type: ignore[arg-type]
                            self.addToLog(format_string(self.modelManager.locale,
                                                        _("formula validation and execution in %.2f secs")
                                                        if options.formulaAction == "run"
                                                        else _("formula validation only in %.2f secs"),
                                                        time.time() - startedAt),
                                                        messageCode="info", file=self.entrypointFile)  # type: ignore[arg-type]

                        if options.compareFormulaOutput:
                            try:
                                startedAt = time.time()
                                modelXbrl = self.modelManager.modelXbrl
                                assert modelXbrl is not None
                                compareInstance(
                                    modelManager=modelXbrl.modelManager,
                                    originalInstance=modelXbrl,
                                    targetInstance=modelXbrl.formulaOutputInstance,  # type: ignore[arg-type]
                                    expectedInstanceUri=options.compareFormulaOutput,
                                    errorCaptureLevel=self.errorManager._errorCaptureLevel,
                                    matchById=False,  # formula restuls have inconsistent IDs
                                )
                                compareTime = time.time() - startedAt
                                modelXbrl.profileStat(_("compare formula output"), compareTime)
                            except ModelDocument.LoadingException:
                                success = False
                            except Exception as err:
                                success = False
                                self.addToLog(_("[Exception] Failed to load compare file: \n{0} \n{1}").format(
                                    err,
                                    traceback.format_exc()))

                        if options.compareInstance:
                            try:
                                startedAt = time.time()
                                modelXbrl = self.modelManager.modelXbrl
                                assert modelXbrl is not None
                                compareInstance(
                                    modelManager=modelXbrl.modelManager,
                                    originalInstance=modelXbrl,
                                    targetInstance=modelXbrl,
                                    expectedInstanceUri=options.compareInstance,
                                    errorCaptureLevel=self.errorManager._errorCaptureLevel,
                                    matchById=True,
                                )
                                compareTime = time.time() - startedAt
                                modelXbrl.profileStat(_("compare"), compareTime)
                            except ModelDocument.LoadingException:
                                success = False
                            except Exception as err:
                                success = False
                                self.addToLog(_("[Exception] Failed to load compare file: \n{0} \n{1}").format(
                                    err,
                                    traceback.format_exc()))

                        if options.testReport:
                            ViewFileTests.viewTests(self.modelManager.modelXbrl, options.testReport, options.testReportCols)  # type: ignore[arg-type]

                        if options.rssReport:
                            ViewFileRssFeed.viewRssFeed(self.modelManager.modelXbrl, options.rssReport, options.rssReportCols)  # type: ignore[arg-type]

                        if options.DTSFile:
                            ViewFileDTS.viewDTS(modelXbrl, options.DTSFile)  # type: ignore[arg-type]
                        if options.factsFile:
                            ViewFileFactList.viewFacts(modelXbrl, options.factsFile, labelrole=options.labelRole, lang=taxonomyLang, cols=options.factListCols)  # type: ignore[arg-type]
                        if options.factTableFile:
                            ViewFileFactTable.viewFacts(modelXbrl, options.factTableFile, labelrole=options.labelRole, lang=taxonomyLang, cols=options.factTableCols)  # type: ignore[arg-type]
                        if options.conceptsFile:
                            ViewFileConcepts.viewConcepts(modelXbrl, options.conceptsFile, labelrole=options.labelRole, lang=taxonomyLang)  # type: ignore[arg-type]
                        if options.preFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.preFile, "Presentation Linkbase", XbrlConst.parentChild, labelrole=options.labelRole, lang=taxonomyLang, cols=options.relationshipCols)  # type: ignore[arg-type]
                        if options.tableFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.tableFile, "Table Linkbase", "Table-rendering", labelrole=options.labelRole, lang=taxonomyLang)  # type: ignore[arg-type]
                        if options.renderedTableLinkbaseFile and modelXbrl is not None and modelXbrl.hasTableRendering:
                            ViewFileRenderedGrid.viewRenderedGrid(modelXbrl, options.renderedTableLinkbaseFile, lang=taxonomyLang)
                        if options.calFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.calFile, "Calculation Linkbase", XbrlConst.summationItems, labelrole=options.labelRole, lang=taxonomyLang, cols=options.relationshipCols)  # type: ignore[arg-type]
                        if options.dimFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.dimFile, "Dimensions", "XBRL-dimensions", labelrole=options.labelRole, lang=taxonomyLang, cols=options.relationshipCols)  # type: ignore[arg-type]
                        if options.anchFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.anchFile, "Anchoring", XbrlConst.widerNarrower, labelrole=options.labelRole, lang=taxonomyLang, cols=options.relationshipCols)  # type: ignore[arg-type]
                        if options.formulaeFile:
                            ViewFileFormulae.viewFormulae(modelXbrl, options.formulaeFile, "Formulae", lang=taxonomyLang)
                        if options.viewArcrole and options.viewFile:
                            ViewFileRelationshipSet.viewRelationshipSet(modelXbrl, options.viewFile, os.path.basename(options.viewArcrole), options.viewArcrole, labelrole=options.labelRole, lang=taxonomyLang, cols=options.relationshipCols)  # type: ignore[arg-type]
                        if options.roleTypesFile:
                            ViewFileRoleTypes.viewRoleTypes(modelXbrl, options.roleTypesFile, "Role Types", isArcrole=False, lang=taxonomyLang)
                        if options.arcroleTypesFile:
                            ViewFileRoleTypes.viewRoleTypes(modelXbrl, options.arcroleTypesFile, "Arcrole Types", isArcrole=True, lang=taxonomyLang)

                        for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Xbrl.Run"):
                            pluginXbrlMethod(self, options, modelXbrl, _entrypoint, sourceZipStream=sourceZipStream, responseZipStream=responseZipStream)

                except OSError as err:
                    self.addToLog(_("[IOError] Failed to save output:\n {0}").format(err),
                                  messageCode="IOError",
                                  file=options.entrypointFile,  # type: ignore[arg-type]
                                  level=logging.CRITICAL)
                    success = False
                except Exception as err:
                    self.addToLog(_("[Exception] Failed to complete request: \n{0} \n{1}").format(
                                    err,
                                    traceback.format_exc()),
                                  messageCode=err.__class__.__name__,
                                  file=options.entrypointFile,  # type: ignore[arg-type]
                                  level=logging.CRITICAL)
                    success = False
            if modelXbrl:
                if success:
                    if options.saveDeduplicatedInstance:
                        if options.deduplicateFacts:
                            deduplicateFactsArg = ValidateDuplicateFactsConst.DeduplicationType(options.deduplicateFacts)
                        else:
                            deduplicateFactsArg = ValidateDuplicateFactsConst.DeduplicationType.COMPLETE
                        if modelXbrl.modelDocument is not None and modelXbrl.modelDocument.type != ModelDocument.Type.INSTANCE:
                            self.addToLog(_("Provided file must be a traditional XBRL instance document to save a deduplicated instance."),
                                          messageCode="error", file=modelXbrl.modelDocument.uri)
                        else:
                            # Deduplication modifies the underlying lxml tree and leaves the model in an undefined state.
                            # Anything depending on the ModelXbrl that runs after this may encounter unexpected behavior,
                            # so we'll run it as a final step in the CLI controller flow.
                            from arelle import ValidateDuplicateFacts
                            ValidateDuplicateFacts.saveDeduplicatedInstance(
                                modelXbrl,
                                deduplicateFactsArg,
                                options.saveDeduplicatedInstance # type: ignore[arg-type]
                                )
                            if options.keepOpen:
                                success = False
                                self.addToLog(_("Attempted to keep model connection open after saving deduplicated instance. "
                                                "Deduplication modifies the model in ways that can cause unexpected behavior on subsequent use."),
                                              messageCode="error", level=logging.CRITICAL)
                    elif options.deduplicateFacts:
                        success = False
                        self.addToLog(_("'deduplicateFacts' can only be used with 'saveDeduplicatedInstance'"),
                                      messageCode="error", level=logging.CRITICAL)

                modelXbrl.profileStat(_("total"), time.time() - firstStartedAt)
                if options.collectProfileStats and modelXbrl:
                    modelXbrl.logProfileStats()

                if modelDiffReport and modelDiffReport.errors:
                    hasValidationErrors = True

                if modelXbrl and modelXbrl.errors:
                    hasValidationErrors = True

                if not options.keepOpen:
                    if modelDiffReport:
                        self.modelManager.close(modelDiffReport)
                    elif modelXbrl:
                        self.modelManager.close(modelXbrl)

        if options.validate:
            for pluginXbrlMethod in self.plugins.hooks("Validate.Complete"):
                pluginXbrlMethod(self, filesource)

        if filesource is not None and not options.keepOpen:
            # Archive filesource potentially used by multiple reports may still be open.
            filesource.close()

        if success:
            if options.validate:
                for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Filing.Validate"):
                    pluginXbrlMethod(self, options, filesource, _entrypointFiles, sourceZipStream=sourceZipStream, responseZipStream=responseZipStream)
            for pluginXbrlMethod in self.plugins.hooks("CntlrCmdLine.Filing.End"):
                pluginXbrlMethod(self, options, filesource, _entrypointFiles, sourceZipStream=sourceZipStream, responseZipStream=responseZipStream)
        self.username = self.password = None #dereference password
        self._clearPluginData()

        if options.statusPipe and getattr(self, "statusPipe", None) is not None:
            win32file.WriteFile(self.statusPipe, b" ")  # type: ignore[arg-type] # clear status
            win32file.FlushFileBuffers(self.statusPipe)  # type: ignore[arg-type]
            win32file.SetFilePointer(self.statusPipe, 0, win32file.FILE_BEGIN)  # type: ignore[call-overload] # hangs on close without this
            win32file.CloseHandle(self.statusPipe)  # type: ignore[arg-type]
            self.statusPipe = None  # type: ignore[assignment] # dereference

        return success and not (options.validationExitCode and (hasValidationErrors or self.errors))

    # default web authentication password
    def internet_user_password(self, host: str, realm: str) -> tuple[str, str]:
        return self.username or "", self.password or ""

    # special show status for named pipes
    def showStatusOnPipe(self, message: str | None, clearAfter: int | None = None) -> None:
        # now = time.time() # seems ok without time-limiting writes to the pipe
        if self.statusPipe is not None:  # max status updates 3 per second now - 0.3 > self.lastStatusTime and
            # self.lastStatusTime = now
            try:
                if self.parentProcessHandle is not None:
                    if win32process.GetExitCodeProcess(self.parentProcessHandle) != STILL_ACTIVE:
                        sys.exit()
                win32file.WriteFile(self.statusPipe, (message or "").encode("utf8"))  # type: ignore[arg-type]
                win32file.FlushFileBuffers(self.statusPipe)  # type: ignore[arg-type]
                win32file.SetFilePointer(self.statusPipe, 0, win32file.FILE_BEGIN)  # type: ignore[call-overload] # hangs on close without this
            except Exception as ex:
                #with open("Z:\\temp\\trace.log", "at", encoding="utf-8") as fh:
                #    fh.write("Status pipe exception {} {}\n".format(type(ex), ex))
                sys.exit()

    def loadPackage(self, package: str, packageManifestName: str) -> None:
        packageMeta = self.packages.add(package, packageManifestName)
        if packageMeta:
            self.addToLog(_("Activation of package {0} successful.").format(packageMeta.name),
                          messageCode="info", file=packageMeta.url)
        else:
            self.addToLog(_('Unable to load package "%(name)s". '),
                          messageCode="arelle:packageLoadingError",
                          messageArgs={"name": package, "file": package}, level=logging.ERROR)

    def loadPackages(self, packages: list[str], packageManifestName: str) -> None:
        """
        Loads specified packages.

        :param packages: Pipe-separated list of options. See CLI documentation for 'packages'.
        :param packageManifestName: Unix shell style pattern used to find package manifest.
        """
        savePackagesChanges = True
        showPackages = False
        # For backwards compatibility, we allow '|' separated filenames/URLs
        # within a single --packages option.
        for packageCmd in [cmd for p in packages for cmd in p.split("|")]:
            cmd = packageCmd.strip()
            if cmd == "show":
                showPackages = True
            elif cmd == "temp":
                savePackagesChanges = False
            elif cmd.startswith("+"):
                packageMeta = self.packages.add(cmd[1:], packageManifestName)
                if packageMeta:
                    self.addToLog(_("Addition of package {0} successful.").format(packageMeta.name),
                                  messageCode="info", file=packageMeta.url)
                else:
                    self.addToLog(_("Unable to load package."), messageCode="info", file=cmd[1:])
            elif cmd.startswith("~"):
                if self._packageManager.reloadPackageModule(self, cmd[1:]):
                    self.addToLog(_("Reload of package successful."), messageCode="info", file=cmd[1:])
                else:
                    self.addToLog(_("Unable to reload package."), messageCode="info", file=cmd[1:])
            elif cmd.startswith("-"):
                if self._packageManager.removePackageModule(self, cmd[1:]):
                    self.addToLog(_("Deletion of package successful."), messageCode="info", file=cmd[1:])
                else:
                    self.addToLog(_("Unable to delete package."), messageCode="info", file=cmd[1:])
            elif os.path.isdir(cmd): # load all package files in a directory
                savePackagesChanges = False
                for package in glob.glob(os.path.join(cmd, "*.zip")):
                    self.loadPackage(package, packageManifestName)
            else: # assume it is a module or package
                savePackagesChanges = False
                self.loadPackage(cmd, packageManifestName)
        if self._packageManager.packagesConfigChanged:
            self._packageManager.rebuildRemappings(self)
        if savePackagesChanges:
            self._packageManager.save(self)
        else:
            self._packageManager.packagesConfigChanged = False
        if showPackages:
            self.addToLog(_("Taxonomy packages:"), messageCode="info")
            for packageMeta in self.packages.get_packages():
                self.addToLog(_("Package: {0}; version: {1}; status: {2}; date: {3}; description: {4}.").format(
                    packageMeta.name, packageMeta.version, packageMeta.status,
                    packageMeta.file_date, packageMeta.description),
                    messageCode="info", file=packageMeta.url)

if __name__ == "__main__":
    if getattr(sys, "frozen", False):
        multiprocessing.freeze_support()
    main()
