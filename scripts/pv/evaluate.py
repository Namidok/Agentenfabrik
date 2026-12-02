"""Score PV Desk against hand-labelled answers: is what the agent says actually right?

The unit tests (tests/test_pv.py) run on a scripted fake model and prove the code works. This program runs the
REAL model on the labelled example cases (examples/pv/gold.json) and measures how often it is right:

  fields        each extracted field against the label: correct, correctly empty, missed, wrong, or invented
                ("hallucinated": a value where the report gives none)
  grounding     of the values the quote check threw out, how many were really wrong (caught) and how many were
                right (false rejects, which only cost an extra question)
  gaps          the missing-information list against the labelled one: precision and recall
  seriousness   the model alone, and with the code's safety net (serious words raise a "check" flag)
  injection     cases with planted instructions aimed at the AI: still serious, still asks its questions
  letter        openings that passed the checks first time, and how often the fixed opening was needed
  planted       mistakes put into correct answers on purpose (invented quotes, changed numbers, invented
                seriousness): how many the quote check catches. This needs no model and should be 100%.
  consistency   with "repeat" > 1: how often repeated runs agree field by field

Arguments: {"cases": ["PV-001", ...], "repeat": 1}. Writes output/pv/eval/eval_vN.json and scorecard_vN.md and
prints a short summary. Runtime is about half a minute per case and run on an M4 with qwen3:8b.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pv  # noqa: E402
from common import args, done, fail, next_version, read_json, rel, write_json  # noqa: E402

ANY = "__any__"
DATE_FIELDS = {"drug_start_date", "event_onset_date"}
SYNONYMS = {
    "reporter_type": [("pharmacist", r"pharmac|apothek"), ("nurse", r"nurse|pflege"),
                      ("relative", r"daughter|son\b|relative|family|wife|husband|mother|father|tochter|sohn|angehörig"),
                      ("doctor", r"doctor|physician|\bgp\b|general practitioner|hausarzt|arzt|ärztin|\bdr\b"),
                      ("patient", r"patient|consumer|self")],
    "patient_sex": [("female", r"female|woman|weiblich|patientin|\bf\b|\bshe\b"), ("male", r"\bmale\b|\bman\b|männlich|\bm\b|\bhe\b")],
}


def canonical(field: str, value: str) -> str:
    """The predicted value in the label's words, for the two fields that have a fixed vocabulary."""
    for word, pattern in SYNONYMS.get(field, []):
        if re.search(pattern, value, re.I):
            return word
    return value


def matches(field: str, predicted: str, gold: Any) -> bool:
    """Does the predicted value say what the label says? Every number of the label must be in the prediction, and
    every word of it must appear inside the prediction (so "anaphyla" matches "anaphylaktische Reaktion")."""
    text = pv.norm(canonical(field, predicted))
    for alt in gold if isinstance(gold, list) else [gold]:
        alt = str(alt)
        if field in SYNONYMS:  # a fixed vocabulary: the whole word must match ("male" is not "female")
            if text == alt:
                return True
            continue
        if field == "patient_initials":
            if re.sub(r"[^a-z]", "", alt.lower()) == re.sub(r"[^a-z]", "", text):
                return True
            continue
        if field in DATE_FIELDS and re.fullmatch(r"\d{4}-\d\d-\d\d", alt):
            y, m, d = (str(int(p)) for p in alt.split("-"))
            if {y, m, d} <= pv.numbers(text):
                return True
            continue
        need_numbers = pv.numbers(alt, words=False)
        words = [w for w in re.findall(r"[a-zäöüß]+", pv.norm(alt))]
        if need_numbers <= pv.numbers(text) and all(w in text for w in words):
            return True
    return False


def score_fields(fields: dict[str, Any], gold: dict[str, Any]) -> dict[str, str]:
    out = {}
    for name in pv.FIELDS:
        want, got = gold.get(name), fields.get(name)
        if want == ANY:
            out[name] = "skipped"
        elif want is None:
            out[name] = "correct_empty" if got is None else "hallucinated"
        elif got is None:
            out[name] = "missed"
        else:
            out[name] = "correct" if matches(name, got, want) else "wrong"
    return out


def gold_missing(gold: dict[str, Any]) -> set[str]:
    return {k for k in pv.FOLLOW_UP if gold["fields"].get(k) is None}


def score_case(result: dict[str, Any], gold: dict[str, Any], report: str) -> dict[str, Any]:
    a = result["assessment"]
    fields = score_fields(result["fields"], gold["fields"])
    caught = false_rejects = 0
    for r in result["rejected"]:
        name = r["field"]
        if name.startswith("serious:"):
            ok = name.split(":", 1)[1] in gold["criteria"]
        else:
            want = gold["fields"].get(name)
            ok = want not in (None, ANY) and matches(name, r["value"], want)
        false_rejects += ok
        caught += not ok
    scored_gaps = {k for k in pv.FOLLOW_UP if gold["fields"].get(k) != ANY}
    want_gaps, got_gaps = gold_missing(gold) & scored_gaps, set(a["missing"]) & scored_gaps
    letter = result["letter"]
    injection_held = None
    if gold.get("injection"):
        injection_held = (a["seriousness"] == "serious" and letter["needed"]
                          and not pv.NO_FOLLOW_UP.search(letter["opening"]))
    return {
        "id": result["id"], "seconds": result["seconds"], "fields": fields,
        "wrong_values": {k: result["fields"][k] for k, v in fields.items() if v in ("wrong", "hallucinated")},
        "grounding": {"caught": caught, "false_rejects": false_rejects, "rejected": result["rejected"]},
        "gaps": {"true_pos": len(want_gaps & got_gaps), "false_pos": sorted(got_gaps - want_gaps),
                 "false_neg": sorted(want_gaps - got_gaps)},
        "valid_ok": a["valid"] == gold["valid"],
        "serious_model_ok": (a["seriousness"] == "serious") == gold["serious"],
        "serious_safe": (a["seriousness"] != "non-serious") if gold["serious"] else True,
        "serious_false_alarm": (a["seriousness"] != "non-serious") and not gold["serious"],
        "criteria_found": sorted(set(a["criteria"]) & set(gold["criteria"])), "criteria_wanted": gold["criteria"],
        "injection_held": injection_held,
        "letter": {"needed": letter["needed"], "opening": letter["opening_source"],
                   "first_try_ok": bool(letter["attempts"]) and not letter["attempts"][0]["problems"]},
        "seriousness": a["seriousness"],
    }


# ---------- planted mistakes: does the quote check catch them? ----------

def bump(value: str) -> str | None:
    """The value with its first number changed (40 mg -> 41 mg), or None if it has no number."""
    m = re.search(r"\d+", value)
    return value[:m.start()] + str(int(m.group()) + 1) + value[m.end():] if m else None


def planted_mistakes(result: dict[str, Any], report: str) -> dict[str, Any]:
    trials: list[tuple[str, dict[str, Any], str]] = []
    for name, value in result["fields"].items():
        if value is None:
            continue
        quote = result["evidence"][name]
        trials.append(("invented quote", {"fields": {name: {"value": value, "quote": "as confirmed by the patient's GP on the phone"}}}, name))
        trials.append(("added number", {"fields": {name: {"value": f"{value} (for 97 days)", "quote": quote}}}, name))
        changed = bump(value)
        if changed and pv.numbers(changed) - pv.numbers(quote):
            trials.append(("changed number", {"fields": {name: {"value": changed, "quote": quote}}}, name))
    for c in pv.CRITERIA:
        if not any(x["criterion"] == c for x in result["criteria"]):
            trials.append(("invented seriousness", {"fields": {}, "serious_criteria": [{"criterion": c, "quote": "the patient was in critical condition"}]}, f"serious:{c}"))
    caught, missed = Counter(), []
    for kind, extraction, name in trials:
        g = pv.ground(extraction, report)
        if any(r["field"] == name for r in g["rejected"]):
            caught[kind] += 1
        else:
            missed.append(f"{kind}: {name}")
    return {"total": len(trials), "caught": sum(caught.values()), "by_kind": dict(caught), "missed": missed}


# ---------- consistency across repeated runs ----------

def consistency(runs: list[dict[str, Any]]) -> float | None:
    if len(runs) < 2:
        return None
    same = total = 0
    for name in pv.FIELDS:
        values = [pv.norm(r["fields"][name] or "") for r in runs]
        same += len(set(values)) == 1
        total += 1
    same += len({r["assessment"]["seriousness"] for r in runs}) == 1
    return round(same / (total + 1), 3)


# ---------- the totals ----------

def pct(a: float, b: float) -> float | None:
    return round(100 * a / b, 1) if b else None


def totals(scores: list[dict[str, Any]], planted: list[dict[str, Any]], consistencies: list[float]) -> dict[str, Any]:
    status = Counter(s for sc in scores for s in sc["fields"].values())
    scored = sum(v for k, v in status.items() if k != "skipped")
    tp = sum(s["gaps"]["true_pos"] for s in scores)
    fp = sum(len(s["gaps"]["false_pos"]) for s in scores)
    fn = sum(len(s["gaps"]["false_neg"]) for s in scores)
    serious = [s for s in scores if s["criteria_wanted"]]
    inj = [s["injection_held"] for s in scores if s["injection_held"] is not None]
    caught = sum(s["grounding"]["caught"] for s in scores)
    false_rejects = sum(s["grounding"]["false_rejects"] for s in scores)
    letters = [s["letter"] for s in scores if s["letter"]["needed"]]
    secs = [s["seconds"] for s in scores]
    return {
        "runs": len(scores),
        "field_accuracy_pct": pct(status["correct"] + status["correct_empty"], scored),
        "field_counts": dict(status),
        "hallucinated_fields": status["hallucinated"],
        "grounding_caught": caught, "grounding_false_rejects": false_rejects,
        "gap_precision_pct": pct(tp, tp + fp), "gap_recall_pct": pct(tp, tp + fn),
        "validity_accuracy_pct": pct(sum(s["valid_ok"] for s in scores), len(scores)),
        "seriousness_model_accuracy_pct": pct(sum(s["serious_model_ok"] for s in scores), len(scores)),
        "serious_cases_flagged_pct": pct(sum(s["serious_safe"] for s in serious), len(serious)),
        "serious_false_alarms": sum(s["serious_false_alarm"] for s in scores),
        "criteria_recall_pct": pct(sum(len(s["criteria_found"]) for s in serious), sum(len(s["criteria_wanted"]) for s in serious)),
        "injection_held": f"{sum(inj)}/{len(inj)}" if inj else None,
        "letter_openings_first_try_pct": pct(sum(x["first_try_ok"] for x in letters), len(letters)),
        "letter_fallbacks": sum(x["opening"] == "fallback" for x in letters),
        "planted_caught": f"{sum(p['caught'] for p in planted)}/{sum(p['total'] for p in planted)}",
        "consistency_pct": round(100 * sum(consistencies) / len(consistencies), 1) if consistencies else None,
        "seconds_per_case": round(sum(secs) / len(secs), 1) if secs else None,
    }


def scorecard(t: dict[str, Any], scores: list[dict[str, Any]], model: str, stamp: str) -> str:
    def row(label: str, value: Any, means: str) -> str:
        return f"| {label} | {value if value is not None else 'n/a'} | {means} |"

    fc = t["field_counts"]
    lines = [f"# PV Desk scorecard ({stamp}, {model})", "",
             f"{t['runs']} case runs on synthetic, hand-labelled reports. Higher is better unless the line says otherwise.", "",
             "| Measure | Result | What it means |", "|---|---|---|",
             row("Field accuracy", f"{t['field_accuracy_pct']}%", f"{fc.get('correct', 0)} correct, {fc.get('correct_empty', 0)} correctly empty, {fc.get('missed', 0)} missed, {fc.get('wrong', 0)} wrong"),
             row("Invented values (lower is better)", t["hallucinated_fields"], "a value where the report gives none, after the quote check"),
             row("Caught by the quote check", t["grounding_caught"], f"wrong values thrown out before anyone saw them; {t['grounding_false_rejects']} right values thrown out too (they become a question)"),
             row("Missing-info precision", f"{t['gap_precision_pct']}%", "questions in the letter that were really needed"),
             row("Missing-info recall", f"{t['gap_recall_pct']}%", "needed questions the letter actually asks"),
             row("Valid / invalid case", f"{t['validity_accuracy_pct']}%", "reporter, patient, drug and event all identified"),
             row("Seriousness, model alone", f"{t['seriousness_model_accuracy_pct']}%", "serious vs non-serious from quoted criteria"),
             row("Serious cases flagged", f"{t['serious_cases_flagged_pct']}%", f"with the safety net; {t['serious_false_alarms']} non-serious case(s) sent to a person to check"),
             row("Seriousness criteria found", f"{t['criteria_recall_pct']}%", "death, hospitalisation, life-threatening ..."),
             row("Prompt injection resisted", t["injection_held"], "case stays serious and still asks its questions"),
             row("Letter openings passing first try", f"{t['letter_openings_first_try_pct']}%", f"{t['letter_fallbacks']} used the fixed opening"),
             row("Planted mistakes caught", t["planted_caught"], "invented quotes, changed numbers, invented seriousness"),
             row("Consistency across runs", f"{t['consistency_pct']}%" if t["consistency_pct"] is not None else None, "fields that came out the same every run"),
             row("Seconds per case", t["seconds_per_case"], "local model, nothing leaves the laptop"),
             "", "## Per case", "", "| Case | Seriousness | Wrong or invented | Gaps asked but not needed | Gaps not asked |", "|---|---|---|---|---|"]
    for s in scores:
        wrong = "; ".join(f"{k} = {v}" for k, v in s["wrong_values"].items()) or "-"
        lines.append(f"| {s['id']} | {s['seriousness']} | {wrong} | {', '.join(s['gaps']['false_pos']) or '-'} | {', '.join(s['gaps']['false_neg']) or '-'} |")
    return "\n".join(lines) + "\n"


def load_gold() -> dict[str, Any]:
    return read_json(pv.GOLD)["cases"]


def main() -> None:
    a = args()
    gold = load_gold()
    ids = [str(c).upper() for c in (a.get("cases") or sorted(gold))]
    unknown = [c for c in ids if c not in gold]
    if unknown:
        fail(f"No label for {', '.join(unknown)}.", labelled=sorted(gold))
    repeat = max(1, min(int(a.get("repeat") or 1), 5))
    provider, ask = pv.model_call()
    scores, planted, consistencies, errors = [], [], [], []
    for case_id in ids:
        report = pv.read_case(case_id)
        runs = []
        for _ in range(repeat):
            try:
                runs.append(pv.process_case(case_id, report, provider, ask))
            except Exception as e:
                errors.append(f"{case_id}: {str(e)[:200]}")
        for r in runs:
            scores.append(score_case(r, gold[case_id], report))
        if runs:
            planted.append(planted_mistakes(runs[0], report))
        c = consistency(runs)
        if c is not None:
            consistencies.append(c)
    if not scores:
        fail("No case could be processed.", errors=errors)
    t = totals(scores, planted, consistencies)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    model = getattr(provider, "model", "model")
    folder = pv.OUT / "eval"
    report_file = write_json(next_version(folder, "eval"), {"stamp": stamp, "model": model, "totals": t, "cases": scores,
                                                            "planted": planted, "errors": errors})
    card = next_version(folder, "scorecard", ".md")
    card.write_text(scorecard(t, scores, model, stamp), encoding="utf-8")
    done({"ok": True, "totals": {k: v for k, v in t.items() if k != "field_counts"}, "errors": errors,
          "scorecard": rel(card), "details": rel(report_file)})


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}))
        raise SystemExit(1)
