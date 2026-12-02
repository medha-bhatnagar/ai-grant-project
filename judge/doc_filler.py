"""Document filler: fills a fillable PDF form from data the app already has (people's form answers, the
application, and the administrator data), and reports what it did with every field.

How it decides what goes where:
  Tier 1  a known form (forms/fill_maps/<form>.json): a map, field by field, written and checked by a person.
  Tier 2  any other fillable PDF: the local model (llama3.1:8b) reads each field's name and the label printed
          next to it and picks ONE data key from a fixed list (or "none"). Code checks every pick.

The model never sees anyone's data and never writes a value: values only come from the database. It never
fills a signature, never submits anything, and a person checks the draft before it's used.

Try it on one file without the web app (prints the plan; uses the model for unknown forms):
    python judge/doc_filler.py samples/test_forms/test_key_personnel.pdf
"""
import io
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAPS = ROOT / "forms" / "fill_maps"
SERVICE = {}            # filled in by the web app (backend/fill.py): "fill" -> function(user, app, document, person)
BATCH = 25              # fields per model call (a small model skips things in long lists)


def _institution_keys(prefix, whose):
    return {
        f"{prefix}.legal_name": ("text", f"{whose} legal name"),
        f"{prefix}.address": ("text", f"{whose} street address"),
        f"{prefix}.city": ("text", f"{whose} city"),
        f"{prefix}.state": ("text", f"{whose} state (two letters)"),
        f"{prefix}.zip": ("text", f"{whose} ZIP / postal code"),
        f"{prefix}.congressional_district": ("text", f"{whose} congressional district"),
        f"{prefix}.uei": ("text", f"{whose} Unique Entity ID (UEI, SAM.gov)"),
        f"{prefix}.fein": ("text", f"{whose} employer identification number (EIN / FEIN / TIN)"),
        f"{prefix}.era_commons_ipf": ("text", f"{whose} eRA Commons institutional profile (IPF) number"),
        f"{prefix}.fa_rate": ("text", f"{whose} indirect cost (F&A) rate, percent"),
        f"{prefix}.fa_base": ("text", f"{whose} F&A rate base (MTDC, TDC, ...)"),
        f"{prefix}.fa_agreement_date": ("text", f"date of {whose} negotiated F&A rate agreement"),
        f"{prefix}.cognizant_agency": ("text", f"{whose} cognizant federal agency for rates"),
        f"{prefix}.fringe_rate": ("text", f"{whose} fringe benefit rate, percent"),
        f"{prefix}.human_subjects_assurance": ("text", f"{whose} human subjects assurance (FWA) number"),
        f"{prefix}.animal_welfare_assurance": ("text", f"{whose} animal welfare assurance (OLAW) number"),
        f"{prefix}.fdp_clearinghouse": ("yesno", f"is {whose} in the FDP Expanded Clearinghouse"),
        f"{prefix}.coi_policy_compliant": ("yesno", f"does {whose} have a compliant conflict-of-interest (FCOI) policy"),
        f"{prefix}.aor.name": ("text", f"{whose} authorized organizational representative / signing official: name"),
        f"{prefix}.aor.title": ("text", f"{whose} signing official: title"),
        f"{prefix}.aor.email": ("text", f"{whose} signing official: email"),
        f"{prefix}.aor.phone": ("text", f"{whose} signing official: phone"),
        f"{prefix}.sps.name": ("text", f"{whose} sponsored programs office contact: name"),
        f"{prefix}.sps.email": ("text", f"{whose} sponsored programs office contact: email"),
        f"{prefix}.grants_admin.name": ("text", f"{whose} grants office / administrative contact: name"),
        f"{prefix}.grants_admin.email": ("text", f"{whose} grants office / administrative contact: email"),
        f"{prefix}.grants_admin.phone": ("text", f"{whose} grants office / administrative contact: phone"),
    }


# Every value the filler can use. (kind, description) -- the description is what the model reads.
KEYS = {
    "person.full_name": ("text", "the person this form is for: full name"),
    "person.email": ("text", "the person: work email"),
    "person.phone": ("text", "the person: work phone"),
    "person.orcid": ("text", "the person: ORCID iD"),
    "person.era_commons_id": ("text", "the person: eRA Commons user name / ID"),
    "person.title": ("text", "the person: position title or rank"),
    "person.department": ("text", "the person: department"),
    "person.organization": ("text", "the person: organization / institution they work at"),
    "person.role": ("text", "the person: role on this project (PI, Co-Investigator, Collaborator)"),
    "person.person_months_y1": ("text", "the person: effort in year 1, calendar/person months"),
    "person.research_security_training_date": ("text", "the person: date research security training was completed"),
    "person.human_subjects": ("yesno", "does the person's part involve human subjects, participants, samples or cells"),
    "person.vertebrate_animals": ("yesno", "does the person's part involve live vertebrate animals"),
    "application.title": ("text", "the application / project / proposal title"),
    "application.number": ("text", "the funding opportunity / announcement number (e.g. RFA-HG-27-007)"),
    "application.sponsor": ("text", "the sponsor / funding agency"),
    "application.contact_pi": ("text", "the application's contact PI at the applicant institution (prime PI)"),
    "application.sponsor_due": ("text", "the sponsor's application due date"),
    "application.cost_sharing_required": ("yesno", "does the announcement require cost sharing"),
    "application.cost_sharing_amount": ("text", "cost sharing amount (0 when none is required)"),
    "application.sponsor_is_nsf": ("yesno", "is the sponsor the National Science Foundation (NSF)"),
    **_institution_keys("applicant", "the applicant (prime) institution's"),
    **_institution_keys("institution", "the person's own institution's (the subrecipient's, if outside)"),
}
NONE, SIGNATURE = "none", "signature"


class FillError(Exception):
    pass


# ============================================================================ reading a form

def _pdf(data):
    from pypdf import PdfReader
    try:
        return PdfReader(io.BytesIO(data))
    except Exception:
        raise FillError("This file couldn't be opened as a PDF.")


def _text_runs(page, sizes=None):
    """(text, x, y) for each piece of printed text on a page. sizes: optional list to collect (size, text)."""
    runs = []

    def visit(text, cm, tm, font, size):
        if text.strip():
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            runs.append((text.strip(), x, y))
            if sizes is not None:
                sizes.append(((size or 0) * max(abs(tm[0]), abs(tm[3]), 1e-9) * max(abs(cm[0]), abs(cm[3]), 1e-9),
                              text.strip()))
    try:
        page.extract_text(visitor_text=visit)
    except Exception:
        pass
    return runs


def _nearby(runs, rect):
    """The printed text around a field: the line to its left (and, for small boxes, the word just to its right,
    like the 'No' after a checkbox), else the text just above it."""
    x0, y0, x1, y1 = rect
    mid = (y0 + y1) / 2
    same = [(x, t) for t, x, y in runs if abs(y - mid) < 9]
    left = sorted((x, t) for x, t in same if x < x0 + 2 and x0 - x < 420)
    right = sorted((x, t) for x, t in same if x1 - 2 <= x < x1 + 40) if x1 - x0 < 30 else []
    text = " ".join(t for _, t in left)[-160:]
    if right:
        text += f" [box] {right[0][1][:30]}"
    if text.strip():
        return text.strip()
    above = [(y - y1, t) for t, x, y in runs if 0 < y - y1 < 22 and x0 - 40 < x < x1]
    return min(above)[1][:160] if above else ""


def _sections(runs, rows):
    """Printed lines with no field on their row (headings, instructions), highest first: (y, text)."""
    return sorted(((y, t) for t, x, y in runs if all(abs(y - r) >= 9 for r in rows)), reverse=True)


def read_fields(data):
    """Every fillable field: name, kind (text / button / signature), its on-states, label, nearby text, the
    heading above it (section) and the form's title (form)."""
    reader = _pdf(data)
    fields, title = {}, ""
    for pno, page in enumerate(reader.pages, 1):
        runs, sizes = None, []
        widgets = [a.get_object() for a in page.get("/Annots") or [] if a.get_object().get("/Subtype") == "/Widget"]
        rows = [(float(a["/Rect"][1]) + float(a["/Rect"][3])) / 2 for a in widgets if "/Rect" in a]
        heads = None
        for annot in page.get("/Annots") or []:
            a = annot.get_object()
            if a.get("/Subtype") != "/Widget":
                continue
            parent = a.get("/Parent")
            parent = parent.get_object() if parent else None
            name = a.get("/T") or (parent.get("/T") if parent else None)
            if not name:
                continue
            name = str(name)
            ft = a.get("/FT") or (parent.get("/FT") if parent else None)
            tu = a.get("/TU") or (parent.get("/TU") if parent else None) or ""
            if runs is None:
                runs = _text_runs(page, sizes)
                heads = _sections(runs, rows)
                if pno == 1 and sizes:   # the title: the biggest printed text on page 1
                    title = max(sizes, key=lambda st: st[0])[1][:120]
            states = []
            ap = a.get("/AP")
            if str(ft) == "/Btn" and ap and "/N" in ap.get_object():
                states = [str(s) for s in ap.get_object()["/N"].keys() if str(s) != "/Off" and str(s).startswith("/")]
            f = fields.setdefault(name, {"name": name, "kind": {"/Tx": "text", "/Btn": "button", "/Sig": "signature",
                                                               "/Ch": "text"}.get(str(ft), "text"),
                                         "label": str(tu), "nearby": "", "states": [], "page": pno,
                                         "section": "", "form": ""})
            f["states"] += [s for s in states if s not in f["states"]]
            if not f["nearby"]:
                rect = [float(v) for v in a["/Rect"]]
                f["nearby"] = _nearby(runs, rect)
                f["section"] = next((t for y, t in reversed(heads) if y > rect[3]), "")[:160]
    if not fields:
        raise FillError("This PDF has no fillable fields. Only fillable PDF forms can be filled for now.")
    for f in fields.values():
        f["form"] = title
    return list(fields.values())


def known_map(fields):
    """The map for a known form, if every one of its fingerprint fields is in this PDF."""
    names = {f["name"] for f in fields}
    for path in sorted(MAPS.glob("*.json")):
        m = json.loads(path.read_text())
        if set(m["match_fields"]) <= names:
            return m
    return None


# ============================================================================ deciding what goes where

def _is_signature(f):
    text = " ".join((f["name"], f["label"], f["nearby"])).lower()
    return f["kind"] == "signature" or "signature" in text


def _is_signing_date(f):
    label = (f["label"] or f["nearby"] or f["name"]).strip().lower().rstrip(":")
    return label in {"date", "date signed"} or "date signed" in label or "signature date" in label


def plan_tier1(m, fields):
    """Plan from a known form's map: {field: decision}."""
    plan = {}
    for f in fields:
        name = f["name"]
        spec = m["fields"].get(name)
        if spec and spec.get("signature"):
            plan[name] = {"status": "signature"}
        elif spec and spec.get("leave"):
            plan[name] = {"status": "needs_you", "reason": spec["leave"]}
        elif spec:
            plan[name] = {"key": spec["key"], "states": spec.get("states")}
        elif name in m.get("leave", {}):
            plan[name] = {"status": "needs_you", "reason": m["leave"][name]}
        elif name in m.get("not_applicable", []):
            plan[name] = {"status": "not_applicable", "reason": "not needed for this application"}
        else:
            plan[name] = {"status": "needs_you", "reason": "not on this form's map"}
    return plan


MATCH_SYSTEM = (
    "You match the fillable fields of a form to the data keys of a grant application database.\n"
    "For each field choose the ONE data key whose value belongs in it. Use the printed label (nearby_text) more "
    "than the internal field name: internal names are often short or misleading.\n"
    "Choose \"none\" when no key fits (amounts of money, budget figures, dates something will be signed or received, "
    "names of people the database doesn't hold, anything a person must decide). Choose \"signature\" for signature boxes.\n"
    "\"applicant\" keys are the prime applicant institution; \"institution\" keys are the institution of the person "
    "the form is for (the subrecipient, when the form is about a subrecipient). Use the field's section heading "
    "and the form title to tell which one a field is about.\n"
    "A checkbox that means yes or no gets a yes/no key and check_when \"yes\" (tick it if the answer is yes) or "
    "\"no\" (tick it if the answer is no). Text fields never get a yes/no key.")


def _match_schema(names):
    return {"type": "object", "properties": {"matches": {"type": "array", "items": {
        "type": "object", "properties": {
            "field": {"type": "string", "enum": names},
            "key": {"type": "string", "enum": [*KEYS, NONE, SIGNATURE]},
            "check_when": {"type": "string", "enum": ["", "yes", "no"]}},
        "required": ["field", "key"]}}}, "required": ["matches"]}


def plan_tier2(fields, model_name, on_event=print, outside=False):
    """Ask the model to match fields to keys, a batch at a time, then check every answer in code.
    outside: the person works at another institution than the applicant (only says so; no names are sent)."""
    import form_builder   # the same Ollama helper (answer cap, salvage, timeouts)
    plan, todo = {}, []
    for f in fields:
        if _is_signature(f):
            plan[f["name"]] = {"status": "signature"}
        elif _is_signing_date(f):
            plan[f["name"]] = {"status": "needs_you", "reason": "the date the form is signed"}
        else:
            todo.append(f)
    keys_text = "\n".join(f"- {k}: {d}" for k, (_kind, d) in KEYS.items())
    for i in range(0, len(todo), BATCH):
        group = todo[i:i + BATCH]
        on_event(f"document filler matches fields {i + 1}-{i + len(group)} of {len(todo)} ({model_name})")
        listing = json.dumps([{"field": f["name"], "type": "checkbox" if f["kind"] == "button" else "text",
                               "label": f["label"], "nearby_text": f["nearby"], "section": f.get("section", "")}
                              for f in group], indent=0)
        who = ("The person this form is for works at ANOTHER institution than the applicant (a subrecipient)."
               if outside else "The person this form is for works at the applicant institution.")
        reply = form_builder.ask_json(model_name, MATCH_SYSTEM + "\nDATA KEYS:\n" + keys_text,
                                      f"FORM TITLE: {group[0].get('form', '')}\n{who}\nFIELDS:\n" + listing,
                                      _match_schema([f["name"] for f in group]))
        answers = {}
        for item in reply.get("matches") or []:
            if isinstance(item, dict) and item.get("field") in {f["name"] for f in group}:
                answers.setdefault(item["field"], item)
        for f in group:
            plan[f["name"]] = _check_pick(f, answers.get(f["name"]))
    _pair_boxes(fields, plan)
    return plan


def _question(f):
    """The question a Yes/No box belongs to ('Is the subrecipient in the FDP Clearinghouse?'), or None."""
    m = re.match(r"(.*?)\s*(?:\b(?:yes|no))?\s*\[box\]\s*(yes|no)\b", f["nearby"], re.I)
    return (m.group(1).strip().lower(), m.group(2).lower()) if f["kind"] == "button" and m and m.group(1).strip() else None


def _pair_boxes(fields, plan):
    """A Yes box and a No box under the same question use the same answer: if the model matched one of them,
    the other gets the same key (each ticks on its own printed word)."""
    keys = {}
    for f in fields:
        q, d = _question(f), plan.get(f["name"], {})
        if q and d.get("key"):
            keys.setdefault(q[0], d["key"])
    for f in fields:
        q = _question(f)
        if q and not plan.get(f["name"], {}).get("key") and q[0] in keys:
            plan[f["name"]] = {"key": keys[q[0]], "check_when": q[1], "tier": 2}


# Code's own checks on a model pick (the model only proposes; these decide).
SUB_WORDS = re.compile(r"\bsub(recipient|award|contract|contractor|site)?s?\b|\byour (institution|organization)", re.I)
PRIME_WORDS = re.compile(r"\bprime\b|\bapplicant\b|\blead (institution|organization)\b|\bpass.through\b", re.I)
MONEY_WORDS = re.compile(r"\$|\bamount\b|\bbudget\b|\btotal\b|\bdollars?\b", re.I)
DATE_WORD = re.compile(r"\bdate\b", re.I)
DATE_KEYS = {"application.sponsor_due", "person.research_security_training_date",
             "applicant.fa_agreement_date", "institution.fa_agreement_date"}
# a pick of one of these keys stands only if the field's own label / name says what the key is
MUST_SAY = {
    ".fa_rate": r"f\s*&\s*a|indirect|\bidc\b|facilities",
    ".fringe_rate": r"fringe",
    ".fa_base": r"\bbase\b",
    ".fa_agreement_date": r"agreement|negotiat",
    "application.sponsor_due": r"\bdue\b|deadline",
    "person.research_security_training_date": r"training",
    "person.person_months_y1": r"month|effort",
    "application.cost_sharing_amount": r"cost.?shar|match",
}


CONTACT_PI_WORDS = re.compile(r"\bcontact (pi|principal investigator)\b|\bprime\b.{0,20}\b(pi|principal investigator|investigator)\b", re.I)
# which official a field is about, from its own words: (pattern, key part)
ROLES = (
    (re.compile(r"authori[sz]ed|signing|signatory|\baor\b|organi[sz]ational representative", re.I), "aor"),
    (re.compile(r"sponsored programs?", re.I), "sps"),
    (re.compile(r"\badmin(istrative)?\b|grants? office", re.I), "grants_admin"),
)


def _words(f):
    """The field's own words: label, nearby text and its internal name split into words (SubPI_Nm -> Sub PI Nm)."""
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", f["name"]).replace("_", " ")
    return " ".join((f["label"], f["nearby"], name))


def _whose(f):
    """'applicant' or 'institution' when the form says which institution a field is about, else None.
    Looks at the field's own words, then its section heading, then the form title; a place that names both
    sides (or neither) doesn't decide."""
    for text in (_words(f), f.get("section", ""), f.get("form", "")):
        sub, prime = bool(SUB_WORDS.search(text)), bool(PRIME_WORDS.search(text))
        if sub != prime:
            return "institution" if sub else "applicant"
    return None


def _check_pick(f, item):
    """Code's check of one model pick. Anything that doesn't fit becomes 'needs you'."""
    if not item or item.get("key") in (None, NONE):
        return {"status": "needs_you", "reason": "no saved data fits this field"}
    key = item["key"]
    if key == SIGNATURE:
        return {"status": "signature"}
    if key not in KEYS:
        return {"status": "needs_you", "reason": "no saved data fits this field"}
    kind = KEYS[key][0]
    if f["kind"] == "button":
        # the word printed right after the box ("[box] Yes" / "[box] No") decides, not the model
        after = re.search(r"\[box\]\s*(yes|no)\b", f["nearby"], re.I)
        when = after.group(1).lower() if after else item.get("check_when")
        if kind != "yesno" or when not in ("yes", "no"):
            return {"status": "needs_you", "reason": "unclear which answer ticks this box"}
        return {"key": _side(f, key), "check_when": when, "tier": 2}
    if kind == "yesno":
        return {"status": "needs_you", "reason": "a yes/no answer doesn't belong in a text box"}
    words = _words(f)
    if MONEY_WORDS.search(words) and key != "application.cost_sharing_amount":
        return {"status": "needs_you", "reason": "amounts of money are for a person to enter"}
    if DATE_WORD.search(words) and key not in DATE_KEYS:
        return {"status": "needs_you", "reason": "no saved date fits this field"}
    if key == "person.full_name" and CONTACT_PI_WORDS.search(words):
        key = "application.contact_pi"          # "Prime / contact PI" is the application's PI, not this person
    key = _role(f, key)
    for ending, pattern in MUST_SAY.items():
        if key.endswith(ending) and not re.search(pattern, words, re.I):
            return {"status": "needs_you", "reason": "no saved data fits this field"}
    return {"key": _side(f, key), "tier": 2}


def _role(f, key):
    """Swap aor / sps / grants_admin when the field's own words name exactly one of those officials."""
    m = re.fullmatch(r"(applicant|institution)\.(aor|sps|grants_admin)\.(\w+)", key)
    if not m:
        return key
    named = {role for pattern, role in ROLES if pattern.search(_words(f))}
    if len(named) == 1 and m.group(2) not in named:
        swapped = f"{m.group(1)}.{named.pop()}.{m.group(3)}"
        return swapped if swapped in KEYS else key
    return key


def _side(f, key):
    """Swap applicant.X <-> institution.X when the form itself says which institution the field is about."""
    side, _, rest = key.partition(".")
    if side in ("applicant", "institution"):
        whose = _whose(f)
        if whose and whose != side and f"{whose}.{rest}" in KEYS:
            return f"{whose}.{rest}"
    return key


# ============================================================================ filling

def _button_state(f, decision, value):
    """Which on-state to set for a checkbox or radio group, or None to leave it unticked."""
    if value not in ("yes", "no"):
        return None
    if decision.get("states") is not None:   # tier 1: the map says exactly which state
        return (decision["states"] or {}).get(value)
    if decision.get("check_when"):           # a single checkbox: tick it when the answer matches
        return (f["states"] or ["/Yes"])[0] if value == decision["check_when"] else None
    for s in f["states"]:                    # a radio group with Yes/No states
        if re.sub(r"[^a-z]", "", s.lower()) == value:
            return s
    return None


def short_label(key):
    """'institution.uei' -> "Their institution: Unique Entity ID (UEI, SAM.gov)", for the report."""
    desc = KEYS[key][1]
    for long, short in (("the person this form is for: ", ""), ("the person: ", ""),
                        ("the person's own institution's (the subrecipient's, if outside) ", "Their institution: "),
                        ("the applicant (prime) institution's ", "Applicant institution: ")):
        desc = desc.replace(long, short)
    return desc[:1].upper() + desc[1:]


def resolve(fields, plan, values):
    """Turn the plan into what to write, plus a report row for every field."""
    texts, buttons, report = {}, {}, []
    for f in fields:
        d = plan.get(f["name"], {"status": "needs_you", "reason": "not matched"})
        label = f["label"] if len(f["label"]) > 3 and f["label"].lower() != "undefined" else ""
        if d.get("key") and (not label or d.get("tier") != 2):   # known forms: say what the box really holds
            label = short_label(d["key"])
        row = {"field": f["name"], "label": (label or re.sub(r"\s+", " ", f["nearby"]))[:120], "page": f["page"]}
        if d.get("status"):
            report.append({**row, "status": d["status"], "reason": d.get("reason")})
            continue
        got = values.get(d["key"]) or {}
        value, source = got.get("value"), got.get("source")
        row.update(key=d["key"], source=source)
        if value in (None, ""):
            report.append({**row, "status": "needs_you", "reason": "nothing saved for this yet"})
        elif f["kind"] == "button":
            state = _button_state(f, d, value)
            if state:
                buttons[f["name"]] = state
                report.append({**row, "status": "filled", "value": "ticked" if d.get("check_when") else state.strip("/")})
            else:
                report.append({**row, "status": "filled", "value": "left unticked"})
        else:
            texts[f["name"]] = str(value)
            report.append({**row, "status": "filled", "value": str(value)})
    return texts, buttons, report


def write_pdf(data, texts, buttons):
    from pypdf import PdfWriter
    from pypdf.generic import NameObject
    writer = PdfWriter(clone_from=io.BytesIO(data))
    for page in writer.pages:
        names_here = set()
        for annot in page.get("/Annots") or []:
            a = annot.get_object()
            parent = a.get("/Parent")
            parent = parent.get_object() if parent else None
            name = str(a.get("/T") or (parent.get("/T") if parent else "") or "")
            names_here.add(name)
            if name in buttons:
                state = buttons[name]
                ap = a.get("/AP")
                has = ap and state in [str(s) for s in ap.get_object().get("/N", {}).keys()]
                a[NameObject("/AS")] = NameObject(state if has else "/Off")
                (parent if parent is not None and "/T" not in a else a)[NameObject("/V")] = NameObject(state)
        here = {k: v for k, v in texts.items() if k in names_here}
        if here:
            writer.update_page_form_field_values(page, here, auto_regenerate=False)
    writer._root_object.get("/AcroForm", {}).pop("/NeedAppearances", None)   # pypdf drew the text; keep the form's own boxes
    out = io.BytesIO()
    writer.write(out)
    # check: the values really are in the saved file
    if texts:
        from pypdf import PdfReader
        saved = PdfReader(io.BytesIO(out.getvalue())).get_fields() or {}
        missing = [k for k, v in texts.items() if str((saved.get(k) or {}).get("/V", "")) != v]
        if missing:
            raise FillError(f"Couldn't write {len(missing)} field(s): {', '.join(missing[:5])}")
    return out.getvalue()


def summarize(report):
    count = lambda s: sum(1 for r in report if r["status"] == s)
    return {"total": len(report), "filled": count("filled"), "needs_you": count("needs_you"),
            "signature": count("signature"), "not_applicable": count("not_applicable")}


def plan_for(fields, model_name=None, force_tier2=False, on_event=print, outside=False):
    """(plan, tier, form map or None)."""
    m = None if force_tier2 else known_map(fields)
    if m:
        on_event(f"document filler recognised '{m['title']}' (known form, no model needed)")
        return plan_tier1(m, fields), "known form", m
    if not model_name:
        raise FillError("This form isn't one the app knows, and no model is set up to match its fields.")
    return plan_tier2(fields, model_name, on_event, outside), "AI matching", None


def fill(data, values, model_name=None, force_tier2=False, on_event=print):
    """Fill one PDF. values: {key: {"value": ..., "source": ...}}. Returns the new PDF, the report and counts."""
    fields = read_fields(data)
    name = lambda k: str((values.get(k) or {}).get("value") or "").strip().lower()
    outside = bool(name("institution.legal_name")) and name("institution.legal_name") != name("applicant.legal_name")
    plan, tier, m = plan_for(fields, model_name, force_tier2, on_event, outside)
    texts, buttons, report = resolve(fields, plan, values)
    pdf = write_pdf(data, texts, buttons)
    return {"pdf": pdf, "report": report, "tier": tier, "form_id": m["form_id"] if m else None,
            "title": m["title"] if m else None, **summarize(report)}


def model():
    """The filler uses the Form Builder's model (agents/llms/form_builder.json), so it stays on the VM."""
    try:
        import judge
        return judge.load_agents()["specialists"]["form_builder"]["model"]
    except Exception:
        return os.environ.get("FILLER_MODEL", "llama3.1:8b")


# ============================================================================ chat tool

def _service(*args):
    import form_builder
    user = form_builder.CURRENT_USER.get()
    if not user:
        return "ERROR: documents can only be filled by a signed-in user in the web app."
    if "fill" not in SERVICE:
        return "ERROR: filling documents is only available in the web app."
    try:
        return SERVICE["fill"](user, *args)
    except Exception as e:
        return f"ERROR: {getattr(e, 'detail', None) or e}"


TOOLS = {
    "fill_document": (
        "fill a fillable PDF form already uploaded to an application, for one team member, from saved answers and "
        "the institution's administrator data. Makes a DRAFT copy for a person to check; signs and sends nothing. "
        "args: {\"application_id\": str, \"document\": str (the uploaded document's name), "
        "\"person\": str (team member's name; empty = yourself)}",
        lambda args: _service(str(args.get("application_id", "")), str(args.get("document", "")),
                              str(args.get("person", "")))),
}


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    if len(sys.argv) < 2:
        sys.exit("usage: python judge/doc_filler.py FORM.pdf [--ai]   (--ai: use model matching even for known forms)")
    data = Path(sys.argv[1]).read_bytes()
    fields = read_fields(data)
    plan, tier, m = plan_for(fields, model(), "--ai" in sys.argv)
    print(f"\n{Path(sys.argv[1]).name}: {len(fields)} fields, {tier}" + (f" ({m['title']})" if m else ""))
    for f in fields:
        d = plan[f["name"]]
        what = d.get("status") or (d["key"] + (f" (tick when {d['check_when']})" if d.get("check_when") else ""))
        print(f"  {f['name'][:34]:34} | {(f['label'] or f['nearby'])[:40]:40} -> {what}")
