"""
Runs the CDR formula linkbase of a loaded FFIEC taxonomy against the loaded instance:

- Call Report edits (formula roles ruleType1, ruleType2): each edit passes, fails (logged with its
  rendered message) or is not decided (it refers to an item not reported).
- UBPR ratio formulas (formula role ratioFormula): each UBPR value reported in the instance is
  recomputed from its formula and compared at the reported precision.  The UBPR computes in thousands
  of dollars, so USD values are read divided by 1000.  Intermediate UBPR values are computed from their
  own formulas; Call Report instances given with --cdr-prior-instances supply unrounded source items
  and let earlier quarters be computed too (the UBPR instance carries only rounded copies).

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import datetime
import time
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any

from lxml import etree

from arelle import XbrlConst
from arelle.ModelDtsObject import ModelConcept
from arelle.ModelInstanceObject import ModelContext, ModelFact
from arelle.ModelXbrl import ModelXbrl
from arelle.typing import TypeGetText

from .cdrEvaluator import (CdrEvaluationError, EvaluationContext, FactSource, FormulaFactSource,
                           agreesWithReported, evaluate, toMessageText)
from .cdrParser import CdrSyntaxError, Node, parse
from .cdrXbrlFormula import formulaLinkbase

# the CDR moved its URIs from http://www.ffiec.gov/ to https://www.cdr.ffiec.gov/ (by 2026)
CDR_URI_BASES = ("http://www.ffiec.gov/", "https://www.cdr.ffiec.gov/")
CONCEPT_FORMULA_ARCROLES = tuple(b + "2003/arcrole/concept-formula" for b in CDR_URI_BASES)
XBRLI = "http://www.xbrl.org/2003/instance"
RULE_ROLES = ("ruleType1", "ruleType2")
RATIO_ROLES = ("ratioFormula",)

_: TypeGetText


def roleName(role: str | None) -> str:
    """The last segment of a formula resource role, e.g. ruleType1 or ratioFormula."""
    return (role or "").rsplit("/", 1)[-1]


def hasCdrFormula(modelXbrl: ModelXbrl) -> bool:
    """Whether the DTS has CDR concept-formula relationships (under either URI base)."""
    return any(modelXbrl.relationshipSet(a).modelRelationships for a in CONCEPT_FORMULA_ARCROLES)


def periodEnd(context: ModelContext) -> datetime.date | None:
    """The calendar date of a context's instant or end date.  CDR facts are keyed by period end only:
    a period offset such as -P1Q names a period end, whatever the period's start."""
    d = context.endDatetime  # instants and end dates are held as the following midnight
    if d is None:
        return None
    if getattr(d, "dateOnly", False) or (d.hour == 0 and d.minute == 0 and d.second == 0):
        d = d - datetime.timedelta(days=1)
    return d.date() if isinstance(d, datetime.datetime) else d


def textValue(concept: ModelConcept | None, text: str | None, isNil: bool, isUnitized: bool, scale: Decimal) -> Any:
    """A fact value from its text.  Facts with a unit are numbers (the v301 taxonomy leaves some
    numeric types unresolvable, so the concept's type is not relied on); USD values are divided by scale."""
    if isNil or text is None:
        return None
    text = text.strip()
    if isUnitized:
        try:
            return Decimal(text) / scale
        except InvalidOperation:
            return text
    if concept is not None and concept.baseXsdType == "boolean":
        return text.lower() in ("true", "1")
    return text


def factValue(fact: ModelFact, scale: Decimal) -> Any:
    """A loaded fact's value for the evaluator: None if nil, Decimal if it has a unit (USD divided by
    scale), else bool, date or str."""
    if fact.isNil:
        return None
    if fact.unit is not None or fact.unitID:
        isUsd = any(m.localName == "USD" for m in (fact.unit.measures[0] if fact.unit is not None else ()))
        try:
            v = Decimal(fact.value.strip())
        except (InvalidOperation, AttributeError):
            return fact.value
        return v / scale if isUsd else v
    x = fact.xValue
    if isinstance(x, bool) or x is None:
        return x
    if isinstance(x, (datetime.date, datetime.datetime)):
        return x
    return str(x)


def loadOtherInstance(modelXbrl: ModelXbrl, path: str, facts: FactSource, entity: str | None, scale: Decimal) -> set[datetime.date]:
    """Add the facts of another instance of the same institution (another period, or for UBPR the Call
    Report of the same period), read without a DTS.  Facts of other entities are skipped.  Returns the
    period ends loaded."""
    root = etree.parse(path).getroot()
    contexts: dict[str, tuple[str | None, datetime.date]] = {}
    for c in root.iter(f"{{{XBRLI}}}context"):
        ctxId = c.get("id")
        ident = c.findtext(f"{{{XBRLI}}}entity/{{{XBRLI}}}identifier")
        endText = c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}instant") or c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}endDate")
        if ctxId and endText:
            contexts[ctxId] = (ident.strip() if ident else None, datetime.date.fromisoformat(endText.strip()[:10]))
    usdUnits = {u.get("id") for u in root.iter(f"{{{XBRLI}}}unit")
                if any((m.text or "").strip().endswith(":USD") for m in u.iter(f"{{{XBRLI}}}measure"))}
    dates: set[datetime.date] = set()
    for elt in root:
        if not isinstance(elt.tag, str):
            continue
        ctxRef = elt.get("contextRef")
        if ctxRef is None or ctxRef not in contexts:
            continue
        factEntity, end = contexts[ctxRef]
        if entity and factEntity and factEntity != entity:
            continue
        localName = etree.QName(elt).localname
        concepts = modelXbrl.nameConcepts.get(localName)
        unitRef = elt.get("unitRef")
        isNil = elt.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in ("true", "1")
        facts.add(localName, end, textValue(concepts[0] if concepts else None, elt.text, isNil,
                                            unitRef is not None, scale if unitRef in usdUnits else Decimal(1)))
        dates.add(end)
    return dates


def ruleMessages(modelXbrl: ModelXbrl, concept: ModelConcept) -> dict[str, str]:
    """An edit's message labels by role name (ruleMessage1 short, ruleMessage2 long).  The messages are
    CDR expressions themselves, e.g. 'text' & cc:RCONC752[P0], rendered by renderMessage."""
    msgs = {}
    for rel in modelXbrl.relationshipSet(XbrlConst.conceptLabel).fromModelObject(concept):
        lbl = rel.toModelObject
        if lbl is not None and roleName(lbl.role).startswith("ruleMessage"):
            msgs[roleName(lbl.role)] = lbl.textValue
    return msgs


def saveXbrlFormula(modelXbrl: ModelXbrl, rules: list[tuple[ModelConcept, str, Any, str, Node]], path: str) -> None:
    """Save the edits translated to an XBRL Formula 1.0 linkbase (see cdrXbrlFormula)."""
    doc, skipped = formulaLinkbase([(name, prog) for _c, name, _f, _r, prog in rules], modelXbrl.qnameConcepts.values())
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc)
    modelXbrl.info("cdrFormula:xbrlFormulaSaved",
                   _("CDR formula: %(count)s edits saved as XBRL formula assertions in %(file)s; %(skipped)s not translated%(reasons)s"),
                   modelObject=modelXbrl, count=len(rules) - len(skipped), file=path, skipped=len(skipped),
                   reasons="".join(f"\n  {k}: {v}" for k, v in sorted(skipped.items())[:20]))


def renderMessage(source: str, ctx: EvaluationContext) -> str:
    """A message label evaluated in the edit's context, or a note saying why it could not be rendered."""
    try:
        return toMessageText(evaluate(parse(source), ctx)).strip()
    except (CdrSyntaxError, CdrEvaluationError) as err:
        return f"(message not rendered: {err})"


def validate(modelXbrl: ModelXbrl, options: dict[str, Any] | None = None) -> Counter[str]:
    """Run the CDR formulas of the DTS against the instance, log the results, and return the counts of
    outcomes, keyed e.g. "ruleType1 pass", "ruleType2 unknown", "ratio agrees".

    options (all optional): priorInstances, a list of instance paths of the same institution; rules, a set
    of edit names to run; trace, log every outcome; saveXbrlFormula, a path to save the edits translated
    to XBRL formula.

    The report date is the latest period end in the instance, and the institution is the entity of most
    facts.  An instance with UBPR ratio formulas is validated as a UBPR instance: its reported values are
    recomputed.  Otherwise the edits (roles ruleType1, ruleType2) run.  For a Call Report, the items on
    the form are the concepts of its presentation linkbase, which lets the evaluator tell "item not on
    form" from "item on form not reported" when it explains an undecided edit.
    """
    options = options or {}
    startedAt = time.time()
    cntlr = modelXbrl.modelManager.cntlr
    cntlr.showStatus(_("CDR formula: compiling"))
    counts: Counter[str] = Counter()
    onlyRules = options.get("rules")

    # formulas, parsed
    rules: list[tuple[ModelConcept, str, Any, str, Node]] = []  # concept, edit name, formula, role, program
    ratios: dict[str, tuple[ModelConcept, Any, Node]] = {}
    for arcrole in CONCEPT_FORMULA_ARCROLES:
        for rel in modelXbrl.relationshipSet(arcrole).modelRelationships:
            concept, formula = rel.fromModelObject, rel.toModelObject
            if not isinstance(concept, ModelConcept) or formula is None or not concept.name:
                continue
            role = roleName(formula.role)
            name = concept.name.split("_", 1)[-1] if role in RULE_ROLES else concept.name
            if onlyRules and name not in onlyRules:
                continue
            try:
                prog = parse(formula.get("select") or "")
            except CdrSyntaxError as err:
                counts[f"{role} syntax error"] += 1
                modelXbrl.error("cdrFormula:syntaxError", _("Formula of %(concept)s: %(error)s"),
                                modelObject=formula, concept=name, error=err)
                continue
            if role in RULE_ROLES:
                rules.append((concept, name, formula, role, prog))
            elif role in RATIO_ROLES:
                ratios[concept.name.upper()] = (concept, formula, prog)
    isUbpr = bool(ratios)
    if options.get("saveXbrlFormula") and rules:
        saveXbrlFormula(modelXbrl, rules, options["saveXbrlFormula"])
    scale = Decimal(1000) if isUbpr else Decimal(1)

    # the instance's report date and institution
    reportDates: Counter[datetime.date] = Counter()
    entities: Counter[str] = Counter()
    for fact in modelXbrl.factsInInstance:
        if fact.context is not None:
            end = periodEnd(fact.context)
            if end is not None:
                reportDates[end] += 1
                entities[fact.context.entityIdentifier[1]] += 1
    if not reportDates:
        modelXbrl.info("cdrFormula:noFacts", _("CDR formula: the instance has no facts to validate."), modelObject=modelXbrl)
        return counts
    reportDate = max(reportDates)
    entity = entities.most_common(1)[0][0]

    # facts: other instances first (for UBPR, unrounded Call Report items win over the UBPR copies)
    formulaFacts = FormulaFactSource({k: v[2] for k, v in ratios.items()}) if isUbpr else None
    facts = formulaFacts or FactSource()
    otherDates: set[datetime.date] = set()
    for path in options.get("priorInstances") or ():
        try:
            otherDates |= loadOtherInstance(modelXbrl, path, facts, entity, scale)
        except (OSError, etree.XMLSyntaxError) as err:
            modelXbrl.error("cdrFormula:priorInstanceError", _("CDR formula: instance %(file)s not loaded: %(error)s"),
                            modelObject=modelXbrl, file=path, error=err)
    reported: dict[str, ModelFact] = {}  # concept name (upper case) -> fact at the report date
    instanceDates: set[datetime.date] = set()
    for fact in modelXbrl.factsInInstance:
        if fact.context is None or fact.concept is None or not fact.concept.name:
            continue
        end = periodEnd(fact.context)
        if end is None:
            continue
        factName = fact.concept.name
        facts.add(factName, end, factValue(fact, scale))
        instanceDates.add(end)
        if end == reportDate:
            reported[factName.upper()] = fact
    priorDates = (otherDates | instanceDates) - {reportDate}

    formConcepts = None
    if not isUbpr:
        formConcepts = {c.name for rel in modelXbrl.relationshipSet(XbrlConst.parentChild).modelRelationships
                        for c in (rel.fromModelObject, rel.toModelObject) if isinstance(c, ModelConcept) and c.name} or None
    ctx = EvaluationContext(facts, reportDate, priorDates, formConcepts)
    if formulaFacts is not None:
        formulaFacts.reportDate = reportDate
        formulaFacts.allDates = otherDates | instanceDates
        formulaFacts.deriveDates = otherDates - {reportDate}  # quarters with Call Report source data
        formulaFacts.contexts[reportDate] = ctx
    trace = options.get("trace", False)
    unknownReasons: Counter[str] = Counter()

    cntlr.showStatus(_("CDR formula: evaluating edits"))
    for concept, editName, formula, ruleType, prog in rules:
        counts[f"{ruleType} total"] += 1
        ctx.reset()
        try:
            result = evaluate(prog, ctx)
        except (CdrEvaluationError, ArithmeticError, ValueError, TypeError) as err:
            counts[f"{ruleType} evaluation error"] += 1
            modelXbrl.error("cdrFormula:evaluationError", _("Edit %(edit)s could not be evaluated: %(error)s"),
                            modelObject=formula, edit=editName, error=getattr(err, "message", err))
            continue
        if result is True:
            counts[f"{ruleType} pass"] += 1
            if trace:
                modelXbrl.info("cdrFormula:pass", _("Edit %(edit)s passed"), modelObject=formula, edit=editName)
        elif result is None:
            counts[f"{ruleType} unknown"] += 1
            reason = ", ".join(sorted(ctx.nullReasons)) or "unknown"
            unknownReasons[reason] += 1
            if trace:
                modelXbrl.info("cdrFormula:unknown", _("Edit %(edit)s not decided (%(reason)s): %(missing)s"),
                               modelObject=formula, edit=editName, reason=reason,
                               missing=", ".join(ctx.missingFacts[:10]))
        elif result is False:
            counts[f"{ruleType} fail"] += 1
            msgs = ruleMessages(modelXbrl, concept)
            text = renderMessage(msgs["ruleMessage1"], ctx) if "ruleMessage1" in msgs else ""
            level = "ERROR" if ruleType == "ruleType1" else "WARNING"
            modelXbrl.log(level, f"cdrFormula:{ruleType}", _("Edit %(edit)s failed: %(message)s"),
                          modelObject=concept, edit=editName, message=text)
        else:
            counts[f"{ruleType} non-boolean result"] += 1
            modelXbrl.error("cdrFormula:nonBooleanResult", _("Edit %(edit)s gave %(value)s, not true or false"),
                            modelObject=formula, edit=editName, value=toMessageText(result))

    if formulaFacts is not None:
        cntlr.showStatus(_("CDR formula: recomputing UBPR values"))
        for key, (concept, formula, prog) in sorted(ratios.items()):
            ratioFact = reported.get(key)
            if ratioFact is None or not concept.name:
                continue
            reportedValue = factValue(ratioFact, scale)
            decimals = "0" if isinstance(reportedValue, Decimal) and scale != 1 and ratioFact.unit is not None and \
                any(m.localName == "USD" for m in ratioFact.unit.measures[0]) else ratioFact.decimals
            computed = formulaFacts.computed(concept.name, reportDate)
            if computed is None:
                counts["ratio undecided"] += 1
                if trace:
                    modelXbrl.info("cdrFormula:ratioUndecided", _("UBPR %(concept)s reported %(reported)s, formula gives no value"),
                                   modelObject=ratioFact, concept=concept.name, reported=toMessageText(reportedValue))
            elif agreesWithReported(computed, reportedValue, decimals):
                counts["ratio agrees"] += 1
            else:
                counts["ratio differs"] += 1
                modelXbrl.warning("cdrFormula:ratioDiffers",
                                  _("UBPR %(concept)s reported %(reported)s, formula gives %(computed)s: %(select)s"),
                                  modelObject=ratioFact, concept=concept.name, reported=toMessageText(reportedValue),
                                  computed=toMessageText(computed), select=(formula.get("select") or "")[:300])

    modelXbrl.info("cdrFormula:summary",
                   _("CDR formula: report date %(date)s, entity %(entity)s, %(priors)s other periods loaded; %(counts)s; "
                     "undecided because of: %(reasons)s; %(secs)s secs"),
                   modelObject=modelXbrl, date=reportDate.isoformat(), entity=entity, priors=len(priorDates),
                   counts=", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
                   reasons="; ".join(f"{k} {v}" for k, v in unknownReasons.most_common()) or "none",
                   secs=f"{time.time() - startedAt:.1f}")
    cntlr.showStatus("")
    return counts
