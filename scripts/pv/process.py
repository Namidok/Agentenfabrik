"""Process adverse event reports with PV Desk's four steps (see pv.py) and save the case and the draft letter.

Arguments (one JSON object):
  {"case": "PV-003"}           one of the synthetic example cases in examples/pv/cases
  {"all": true}                every example case
  {"text": "<the report>"}     a new report, saved to output/pv/inbox first

Writes output/pv/<ID>/case_vN.json and letter_vN.md (never overwrites) and prints one short JSON summary.
Nothing is ever sent: the letter is a draft for a person to approve.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import pv  # noqa: E402
from common import args, done, fail, next_version, rel, write_json  # noqa: E402


def save(result: dict[str, Any], report: str) -> dict[str, str]:
    folder = pv.OUT / result["id"]
    case_file = write_json(next_version(folder, "case"), {**result, "report": report})
    out = {"case_file": rel(case_file)}
    if result["letter"]["needed"]:
        letter = next_version(folder, "letter", ".md")
        letter.write_text(result["letter"]["text"], encoding="utf-8")
        out["letter_file"] = rel(letter)
    return out


def summary(result: dict[str, Any], files: dict[str, str]) -> dict[str, Any]:
    a = result["assessment"]
    return {"id": result["id"], "seconds": result["seconds"], "seriousness": a["seriousness"], "criteria": a["criteria"],
            "valid": a["valid"], "invalid_because": a["invalid_because"], "missing": a["missing"],
            "rejected": [f"{r['field']}: {r['reason']}" for r in result["rejected"]],
            "suspicious_instructions": a["suspicious_instructions"],
            "drug": result["fields"]["drug_name"], "event": result["fields"]["event"],
            "questions": len(result["letter"]["questions"]), "opening": result["letter"]["opening_source"], **files}


def main() -> None:
    a = args()
    if a.get("text"):
        report = str(a["text"]).strip()
        if len(report) < 20:
            fail("The report is too short to be a case.")
        case_id = "NEW-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        inbox = pv.OUT / "inbox" / f"{case_id}.txt"
        inbox.parent.mkdir(parents=True, exist_ok=True)
        inbox.write_text(report + "\n", encoding="utf-8")
        jobs = [(case_id, report)]
    elif a.get("all"):
        jobs = [(c, pv.read_case(c)) for c in pv.example_ids()]
    elif a.get("case"):
        try:
            jobs = [(str(a["case"]).upper(), pv.read_case(str(a["case"]).upper()))]
        except ValueError as e:
            fail(str(e), examples=pv.example_ids())
    else:
        fail('Give {"case": "PV-003"}, {"all": true} or {"text": "<the report>"}.', examples=pv.example_ids())

    provider, ask = pv.model_call()
    results = []
    for case_id, report in jobs:
        try:
            result = pv.process_case(case_id, report, provider, ask)
        except Exception as e:  # one broken case must not stop the others
            results.append({"id": case_id, "error": str(e)[:300]})
            continue
        results.append(summary(result, save(result, report)))
    if len(results) == 1 and "error" in results[0]:
        fail(results[0]["error"], id=results[0]["id"])
    done({"ok": True, "cases": results, "note": "Drafts only. Nothing was sent; a person approves every letter."})


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(json.dumps({"ok": False, "error": str(e)[:300]}))
        raise SystemExit(1)
