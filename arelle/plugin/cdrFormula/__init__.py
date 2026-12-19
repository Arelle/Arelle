"""
CDR formula: runs the FFIEC Central Data Repository (CDR) formula linkbase of a loaded FFIEC taxonomy
against the loaded instance: Call Report edits on a Call Report, and UBPR ratio formulas on a UBPR
instance (each reported UBPR value is recomputed and compared).

See COPYRIGHT.md for copyright information.

The formula linkbase is discovered with the taxonomy (linkbaseRef role .../2003/role/formulaLinkbaseRef);
each edit is a formula resource whose select attribute holds a CDR expression, linked from the edit's
concept by the .../2003/arcrole/concept-formula arc.  Edit messages are labels with roles ruleMessage1
and ruleMessage2.

The edits run during validation (-v), whenever the loaded DTS has a CDR formula linkbase.

Modules:
  cdrParser       tokenizer and precedence parser of CDR expressions (the grammar is in its docstring)
  cdrEvaluator    evaluates a parsed expression over facts, with the CDR's NULL semantics and the
                  CDR and UBPR functions
  cdrValidator    finds the edits and ratio formulas in the DTS, loads the facts, runs them and logs results
  cdrXbrlFormula  translates the edits to an XBRL Formula 1.0 linkbase, so that Arelle's formula
                  processor can run them and its results can be compared with the evaluator's

Command line options:
  --cdr-prior-instances FILES     other instances of the same institution, separated by |: Call Reports
                                  of prior periods for edits referring to [-P1Q], [-P1Y] and similar
                                  offsets; for a UBPR instance, the institution's Call Reports of the
                                  current and prior quarters (unrounded source items)
  --cdr-rules NAMES               only these edits (names separated by |), e.g. R.RCA.1|Neg.RCA
  --cdr-trace                     log each edit's outcome, including passes and undecided edits
  --cdr-save-xbrl-formula FILE    also save the edits translated to an XBRL Formula 1.0 linkbase (see
                                  cdrXbrlFormula for how to run it)
  --cdr-no-formula                do not run the edits (they run by default when the plug-in is loaded)

Example, a Call Report with its prior quarter:
  arelleCmdLine.py --plugins cdrFormula --packages call-report041-2026-09-30-v301.zip -v \\
      -f "FFIEC CDR Call FI 1000856(ID RSSD) 09302026.xbrl.xml" \\
      --cdr-prior-instances "FFIEC CDR Call FI 1000856(ID RSSD) 06302026.xbrl.xml"
For a UBPR instance, pass the institution's Call Reports of the current and seven prior quarters with
--cdr-prior-instances.

Logged messages:
  cdrFormula:ruleType1    ERROR, a validity edit (formula role ruleType1) failed
  cdrFormula:ruleType2    WARNING, a quality edit (formula role ruleType2) failed
  cdrFormula:pass, cdrFormula:unknown
                          INFO, with --cdr-trace: an edit passed, or was not decided and why
  cdrFormula:ratioDiffers WARNING, a UBPR value differs from the value computed by its formula
  cdrFormula:ratioUndecided
                          INFO, with --cdr-trace: a UBPR value is reported but its formula gives no value
  cdrFormula:summary      INFO, counts of outcomes and of the reasons edits were not decided
  cdrFormula:syntaxError, cdrFormula:evaluationError, cdrFormula:nonBooleanResult,
  cdrFormula:priorInstanceError
                          ERROR, a formula that does not parse, cannot be evaluated or gives a value
                          that is not true or false, or an instance of --cdr-prior-instances not loaded
  cdrFormula:noFacts, cdrFormula:xbrlFormulaSaved
                          INFO
Validity and quality edits: FFIEC's "Guidelines for Resolving Edits" define the two types.  The CDR does
not accept a report until its validity edits pass, while a failed quality edit may instead be explained.
The taxonomies do not name the types, but their messages show which role is which: ruleType1 messages
ask the bank to revise ("must ... Please revise"), and ruleType2 messages to "revise or explain" (in
v301, 2026, 1,039 of the 1,046 ruleType1 edits and 2,408 of the 2,569 ruleType2 edits).  Every edit
that compares with a prior quarter is ruleType2, which fits the Guidelines' note that a quality edit may
flag inconsistent data between reporting periods.  Hence ERROR for ruleType1 and WARNING for ruleType2.

Sources of the language: FFIEC publishes the formula linkbases with each Call Report and UBPR taxonomy
(CDR taxonomy download page), the CDR Interchange Specification, and the UBPR User's Guide (Technical
Information).  Where those leave semantics open, this plug-in follows what makes published, accepted
reports pass (see cdrEvaluator).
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
    parser.add_option("--cdr-save-xbrl-formula", action="store", dest="cdrSaveXbrlFormula",
                      help=_("Save the CDR edits translated to an XBRL Formula 1.0 linkbase in this file."))
    parser.add_option("--cdr-no-formula", action="store_true", dest="cdrNoFormula",
                      help=_("Do not run CDR formula edits."))


def cmdLineFilingStart(cntlr: CntlrCmdLine, options: RuntimeOptions, *args: Any, **kwargs: Any) -> None:
    _options["enabled"] = not getattr(options, "cdrNoFormula", False)
    prior = getattr(options, "cdrPriorInstances", None)
    _options["priorInstances"] = [p.strip() for p in prior.split("|") if p.strip()] if prior else []
    rules = getattr(options, "cdrRules", None)
    _options["rules"] = {r.strip() for r in rules.split("|") if r.strip()} if rules else None
    _options["trace"] = bool(getattr(options, "cdrTrace", False))
    _options["saveXbrlFormula"] = getattr(options, "cdrSaveXbrlFormula", None)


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
