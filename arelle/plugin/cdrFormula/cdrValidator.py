"""
Runs the CDR formula linkbase of a loaded FFIEC taxonomy (Call Report edits) against the loaded
instance.

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import datetime
import time
from collections import Counter
from decimal import Decimal
from typing import Any

from lxml import etree

from arelle import XbrlConst
from arelle.ModelDtsObject import ModelConcept
from arelle.ModelXbrl import ModelXbrl

from .cdrEvaluator import CdrEvaluationError, EvaluationContext, FactSource, evaluate, toMessageText
from .cdrParser import CdrSyntaxError, parse

# the CDR moved its URIs from http://www.ffiec.gov/ to https://www.cdr.ffiec.gov/ (by 2026)
CDR_URI_BASES = ("http://www.ffiec.gov/", "https://www.cdr.ffiec.gov/")
CONCEPT_FORMULA_ARCROLES = tuple(b + "2003/arcrole/concept-formula" for b in CDR_URI_BASES)
XBRLI = "http://www.xbrl.org/2003/instance"


def roleName(role: str | None) -> str:
    return (role or "").rsplit("/", 1)[-1]


def hasCdrFormula(modelXbrl: ModelXbrl) -> bool:
    return any(modelXbrl.relationshipSet(a).modelRelationships for a in CONCEPT_FORMULA_ARCROLES)


def periodEnd(context) -> datetime.date | None:
    d = context.endDatetime  # instants and end dates are held as the following midnight
    if d is None:
        return None
    if getattr(d, "dateOnly", False) or (d.hour == 0 and d.minute == 0 and d.second == 0):
        d = d - datetime.timedelta(days=1)
    return d.date() if isinstance(d, datetime.datetime) else d


def typedValue(concept: ModelConcept | None, text: str | None, isNil: bool) -> Any:
    if isNil or text is None:
        return None
    text = text.strip()
    if concept is not None:
        if concept.isNumeric:
            return Decimal(text)
        if concept.baseXsdType == "boolean":
            return text.lower() in ("true", "1")
    return text


def factValue(fact) -> Any:
    if fact.isNil:
        return None
    v = fact.xValue
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v)) if isinstance(v, float) else Decimal(v)
    if isinstance(v, (datetime.date, datetime.datetime)):
        return v
    return str(v)


def loadPriorInstance(modelXbrl: ModelXbrl, path: str, facts: FactSource, entity: str | None) -> set[datetime.date]:
    """Add the facts of another period's instance of the same institution, read without a DTS."""
    tree = etree.parse(path)
    root = tree.getroot()
    contexts: dict[str, tuple[str | None, datetime.date]] = {}
    for c in root.iter(f"{{{XBRLI}}}context"):
        ident = c.findtext(f"{{{XBRLI}}}entity/{{{XBRLI}}}identifier")
        end = c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}instant") or c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}endDate")
        if end:
            contexts[c.get("id")] = (ident.strip() if ident else None, datetime.date.fromisoformat(end.strip()[:10]))
    dates = set()
    for elt in root:
        if not isinstance(elt.tag, str):
            continue
        ctxRef = elt.get("contextRef")
        if ctxRef not in contexts:
            continue
        ident, end = contexts[ctxRef]
        if entity and ident and ident != entity:
            continue
        localName = etree.QName(elt).localname
        concepts = modelXbrl.nameConcepts.get(localName)
        concept = concepts[0] if concepts else None
        isNil = elt.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in ("true", "1")
        try:
            facts.add(localName, end, typedValue(concept, elt.text, isNil))
        except Exception:
            facts.add(localName, end, (elt.text or "").strip())
        dates.add(end)
    return dates


def ruleMessages(modelXbrl: ModelXbrl, concept: ModelConcept) -> dict[str, str]:
    msgs = {}
    for rel in modelXbrl.relationshipSet(XbrlConst.conceptLabel).fromModelObject(concept):
        lbl = rel.toModelObject
        if lbl is not None and roleName(lbl.role).startswith("ruleMessage"):
            msgs[roleName(lbl.role)] = lbl.textValue
    return msgs


def renderMessage(source: str, ctx: EvaluationContext) -> str:
    try:
        return toMessageText(evaluate(parse(source), ctx)).strip()
    except (CdrSyntaxError, CdrEvaluationError) as err:
        return f"(message not rendered: {err})"


def validate(modelXbrl: ModelXbrl, options: dict[str, Any] | None = None) -> Counter:
    options = options or {}
    startedAt = time.time()
    cntlr = modelXbrl.modelManager.cntlr
    cntlr.showStatus(_("CDR formula: compiling"))

    # facts of the instance, by local name and period end
    facts = FactSource()
    reportDates: Counter[datetime.date] = Counter()
    entities: Counter[str] = Counter()
    for fact in modelXbrl.factsInInstance:
        if fact.context is None or fact.concept is None:
            continue
        end = periodEnd(fact.context)
        if end is None:
            continue
        facts.add(fact.concept.name, end, factValue(fact))
        reportDates[end] += 1
        entities[fact.context.entityIdentifier[1]] += 1
    if not reportDates:
        modelXbrl.info("cdrFormula:noFacts", _("CDR formula: the instance has no facts to validate."), modelObject=modelXbrl)
        return Counter()
    reportDate = max(reportDates)
    entity = entities.most_common(1)[0][0] if entities else None

    priorDates: set[datetime.date] = set()
    for path in options.get("priorInstances") or ():
        try:
            priorDates |= loadPriorInstance(modelXbrl, path, facts, entity)
        except (OSError, etree.XMLSyntaxError) as err:
            modelXbrl.error("cdrFormula:priorInstanceError", _("CDR formula: prior-period instance %(file)s not loaded: %(error)s"),
                            modelObject=modelXbrl, file=path, error=err)
    priorDates.discard(reportDate)

    formConcepts = {c.name for rel in modelXbrl.relationshipSet(XbrlConst.parentChild).modelRelationships
                    for c in (rel.fromModelObject, rel.toModelObject) if isinstance(c, ModelConcept)}
    ctx = EvaluationContext(facts, reportDate, priorDates, formConcepts or None)
    trace = options.get("trace", False)
    onlyRules = options.get("rules")
    counts: Counter[str] = Counter()
    unknownReasons: Counter[str] = Counter()

    cntlr.showStatus(_("CDR formula: evaluating edits"))
    for arcrole in CONCEPT_FORMULA_ARCROLES:
        for rel in modelXbrl.relationshipSet(arcrole).modelRelationships:
            concept, formula = rel.fromModelObject, rel.toModelObject
            if concept is None or formula is None:
                continue
            ruleType = roleName(formula.role)
            editName = concept.name.split("_", 1)[-1] if "_" in concept.name else concept.name
            if onlyRules and editName not in onlyRules:
                continue
            select = formula.get("select") or ""
            counts[f"{ruleType} total"] += 1
            try:
                prog = parse(select)
            except CdrSyntaxError as err:
                counts[f"{ruleType} syntax error"] += 1
                modelXbrl.error("cdrFormula:syntaxError", _("Edit %(edit)s: %(error)s"),
                                modelObject=formula, edit=editName, error=err)
                continue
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

    modelXbrl.info("cdrFormula:summary",
                   _("CDR formula: report date %(date)s, entity %(entity)s, %(priors)s prior periods loaded; %(counts)s; "
                     "undecided because of: %(reasons)s; %(secs)s secs"),
                   modelObject=modelXbrl, date=reportDate.isoformat(), entity=entity, priors=len(priorDates),
                   counts=", ".join(f"{k} {v}" for k, v in sorted(counts.items())),
                   reasons="; ".join(f"{k} {v}" for k, v in unknownReasons.most_common()) or "none",
                   secs=f"{time.time() - startedAt:.1f}")
    cntlr.showStatus("")
    return counts
