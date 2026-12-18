"""
CDR formula: runs the FFIEC Central Data Repository (CDR) formula linkbase of a loaded FFIEC taxonomy
against the loaded instance: Call Report edits on a Call Report, and UBPR ratio formulas on a UBPR
instance (each reported UBPR value is recomputed and compared).

The formula linkbase is discovered with the taxonomy (linkbaseRef role .../2003/role/formulaLinkbaseRef);
each edit is a formula resource whose select attribute holds a CDR expression, linked from the edit's
concept by the .../2003/arcrole/concept-formula arc.  Edit messages are labels with roles ruleMessage1
and ruleMessage2.

Command line options:
  --cdr-formula                   run CDR formula edits when validating (on by default when the plug-in is loaded)
  --cdr-prior-instances FILES     other instances of the same institution, separated by |: Call Reports
                                  of prior periods for edits referring to [-P1Q], [-P1Y] and similar
                                  offsets; for a UBPR instance, the institution's Call Reports of the
                                  current and prior quarters (unrounded source items)
  --cdr-rules NAMES               only these edits (names separated by |), e.g. R.RCA.1|Neg.RCA
  --cdr-trace                     log each edit's outcome, including passes and undecided edits

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from optparse import OptionParser
from typing import TYPE_CHECKING, Any

from arelle.typing import TypeGetText
from arelle.Version import authorLabel, copyrightLabel

from .cdrValidator import hasCdrFormula, validate

if TYPE_CHECKING:
    from arelle.CntlrCmdLine import CntlrCmdLine
    from arelle.RuntimeOptions import RuntimeOptions
    from arelle.ValidateXbrl import ValidateXbrl

_: TypeGetText

_options: dict[str, Any] = {"enabled": True}


def cmdLineOptionExtender(parser: OptionParser, *args: Any, **kwargs: Any) -> None:
    parser.add_option("--cdr-prior-instances", action="store", dest="cdrPriorInstances",
                      help=_("Instances of prior periods of the same institution, separated by |."))
    parser.add_option("--cdr-rules", action="store", dest="cdrRules",
                      help=_("Run only these CDR edits, names separated by |."))
    parser.add_option("--cdr-trace", action="store_true", dest="cdrTrace",
                      help=_("Log the outcome of every CDR edit."))
    parser.add_option("--cdr-no-formula", action="store_true", dest="cdrNoFormula",
                      help=_("Do not run CDR formula edits."))


def cmdLineFilingStart(cntlr: CntlrCmdLine, options: RuntimeOptions, *args: Any, **kwargs: Any) -> None:
    _options["enabled"] = not getattr(options, "cdrNoFormula", False)
    prior = getattr(options, "cdrPriorInstances", None)
    _options["priorInstances"] = [p.strip() for p in prior.split("|") if p.strip()] if prior else []
    rules = getattr(options, "cdrRules", None)
    _options["rules"] = {r.strip() for r in rules.split("|") if r.strip()} if rules else None
    _options["trace"] = bool(getattr(options, "cdrTrace", False))


def validateFinally(val: ValidateXbrl, *args: Any, **kwargs: Any) -> None:
    modelXbrl = val.modelXbrl
    if _options.get("enabled") and modelXbrl.modelDocument is not None and hasCdrFormula(modelXbrl):
        validate(modelXbrl, _options)


__pluginInfo__ = {
    "name": "CDR Formula",
    "version": "0.1",
    "description": "Runs FFIEC CDR formula linkbases: Call Report edits, and UBPR ratio formulas recomputed and compared.",
    "license": "Apache-2",
    "author": authorLabel,
    "copyright": copyrightLabel,
    "CntlrCmdLine.Options": cmdLineOptionExtender,
    "CntlrCmdLine.Filing.Start": cmdLineFilingStart,
    "Validate.Finally": validateFinally,
}
