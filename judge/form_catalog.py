"""The fields My Forms knows how to ask, and the code that checks answers.

A form is data: a list of field definitions (dicts). Both the Form Builder agent (judge/form_builder.py)
and the web app (backend/forms.py) use this file:
  - CATALOG is the fixed vocabulary. The agent may only pick keys from it, so it can't invent fields.
  - build_fields(rules) turns approved rules (catalog key + params + quote) into form fields.
  - validate(fields, answers, role, partial) checks answers in code. No model ever checks answers.
  - GENERAL_FIELDS and rfa_hg_27_007_rules() are the two seed forms.
Nothing here talks to a database or a model.
"""
import re
import unicodedata

ROLES = ("PI", "Co-Investigator", "Collaborator")
KEY_PERSONNEL = ["PI", "Co-Investigator"]
SITES = [{"value": "uconn_health", "label": "UConn Health"},
         {"value": "uconn_storrs", "label": "UConn Storrs"},
         {"value": "other", "label": "Another institution"}]
YES_NO = [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]
FIELD_TYPES = ("text", "textarea", "email", "number", "date", "select", "multiselect", "yes_no",
               "person_months_by_year", "repeating_group", "info")


def _num(params, name, default=None, lo=0, hi=1e9):
    """A number from rule params, or the default when it is missing or out of range."""
    try:
        value = float(params.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if lo <= value <= hi else default


def _pm(value):
    return f"{value:g}" if isinstance(value, float) else str(value)


# Each catalog entry: what it means (for the model), which params it takes (name -> description), and
# fields(params, rule) -> list of field definitions. Entries with no fields are rules kept for later
# (budget checks, Filler agent) that nobody needs to answer.
def _f_site(p, r):
    return [{"key": "site", "label": "Where will you do your part of this work?", "type": "select",
             "required": True, "options": SITES, "prefill_from": "general_form"},
            {"key": "site_other", "label": "Name of your institution", "type": "text", "required": True,
             "show_if": {"field": "site", "in": ["other"]}, "prefill_from": "general_form"}]


def _f_person_months(p, r):
    single, combined, one = (_num(p, "min_single_pi", None, 0, 12), _num(p, "min_combined_pi", None, 0, 36),
                             _num(p, "min_one_pi", None, 0, 12))
    years = int(_num(p, "years", 5, 1, 10))
    rules = []
    if single is not None:
        rules.append(f"a single PI gives at least {_pm(single)} person-months")
    if combined is not None:
        rules.append(f"with more than one PI, at least {_pm(combined)} combined"
                     + (f", one of them at least {_pm(one)}" if one is not None else ""))
    return [{"key": "person_months", "label": "Your effort on this project (person-months per year)",
             "help": "12 person-months is full time for a calendar year. 1.2 person-months is about 10%.",
             "type": "person_months_by_year", "required": True, "years": years, "min": 0, "max": 12,
             "show_if": {"role": KEY_PERSONNEL}, "prefill_from": "earlier_forms",
             "used_for": ["R&R Budget", "Budget Justification", "Senior/Key Person Profile"],
             "check": {"text": "; ".join(rules)} if rules else None}]


def _f_project_manager(p, r):
    minimum = _num(p, "min_person_months", None, 0, 12)
    return [{"key": "project_manager", "label": "Will you be the center's dedicated Project Manager?",
             "help": (f"The Project Manager gives at least {_pm(minimum)} person-months. " if minimum is not None
                      else "") + "A PI may serve as the Project Manager.",
             "type": "yes_no", "required": True, "options": YES_NO, "show_if": {"role": KEY_PERSONNEL},
             "used_for": ["R&R Budget", "Research Strategy (management)"]}]


def _f_data_submitter(p, r):
    return [{"key": "data_submitter", "label": "Will you be the center's dedicated data submitter?",
             "help": "The data submitter works with the consortium's Data and Coordinating Center.",
             "type": "yes_no", "required": True, "options": YES_NO, "show_if": {"role": KEY_PERSONNEL}}]


def _f_meetings(p, r):
    lo, hi = _num(p, "annual_min", None, 0, 50), _num(p, "annual_max", None, 0, 50)
    extra = f" Each year {_pm(lo)}–{_pm(hi)} center members attend besides the PIs." if lo is not None and hi is not None else ""
    return [{"key": "attends_meetings", "label": "Will you attend the kickoff meeting and the annual meetings?",
             "help": "The budget pays for this travel." + extra, "type": "yes_no", "required": True,
             "options": YES_NO, "used_for": ["R&R Budget (travel)"]}]


def _f_human(p, r):
    return [{"key": "human_samples", "label": "Will your site work with human participants, samples or cells?",
             "type": "yes_no", "required": True, "options": YES_NO, "show_if": {"role": KEY_PERSONNEL},
             "used_for": ["Human Subjects form"]}]


def _f_animals(p, r):
    return [{"key": "vertebrate_animals", "label": "Will your site work with live vertebrate animals?",
             "type": "yes_no", "required": True, "options": YES_NO, "show_if": {"role": KEY_PERSONNEL},
             "used_for": ["Vertebrate Animals section"]}]


def _f_outside(p, r):
    other = {"field": "site", "in": ["other"]}
    return [{"key": "outside_admin_name", "label": "Your institution's grants office contact (name)",
             "type": "text", "required": True, "show_if": other, "used_for": ["Subrecipient form (ICF)"]},
            {"key": "outside_admin_email", "label": "Your institution's grants office contact (email)",
             "type": "email", "required": True, "show_if": other, "used_for": ["Subrecipient form (ICF)"]},
            {"key": "fdp_clearinghouse", "label": "Is your institution in the FDP Expanded Clearinghouse?",
             "type": "select", "required": True, "show_if": other, "used_for": ["Subrecipient form (ICF)"],
             "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"},
                         {"value": "unsure", "label": "I'm not sure"}]}]


def _f_era(p, r):
    return [{"key": "era_commons_id", "label": "Your eRA Commons ID", "type": "text", "required": True,
             "show_if": {"role": ["PI"]}, "prefill_from": "general_form",
             "used_for": ["Senior/Key Person Profile (Credential field)"]}]


def _f_training(p, r):
    return [{"key": "research_security_training_date", "label": "Date you completed research security training",
             "type": "date", "required": True, "show_if": {"role": KEY_PERSONNEL}, "prefill_from": "general_form"}]


def _f_info(p, r):
    text = str(p.get("text") or (r or {}).get("source_quote") or "").strip()[:300]
    return [{"key": "", "label": "Please note", "type": "info", "text": text}] if text else []


def _f_multi_pi(p, r):
    return [{"key": "multi_pi_note", "label": "If this application has more than one PI", "type": "info",
             "text": "Each PI signs the Multiple PI Certification by hand. The app prepares it but never signs.",
             "show_if": {"role": ["PI"]}}]


def _none(p, r):
    return []


CATALOG = {
    "site": {"about": "where each person will do the work (their institution or site)", "params": {},
             "fields": _f_site},
    "person_months": {"about": "how much effort (person-months) PIs and key personnel must give",
                      "params": {"min_single_pi": "minimum person-months for a single PI",
                                 "min_combined_pi": "minimum combined person-months when there are several PIs",
                                 "min_one_pi": "minimum for at least one of several PIs",
                                 "years": "number of budget years"},
                      "fields": _f_person_months},
    "project_manager": {"about": "a dedicated Project Manager and their minimum effort",
                        "params": {"min_person_months": "the Project Manager's minimum person-months"},
                        "fields": _f_project_manager},
    "data_submitter": {"about": "a dedicated person who submits data to a coordinating center", "params": {},
                       "fields": _f_data_submitter},
    "attends_meetings": {"about": "people who must attend kickoff or annual meetings (travel)",
                         "params": {"annual_min": "fewest center members at annual meetings",
                                    "annual_max": "most center members at annual meetings"},
                         "fields": _f_meetings},
    "human_samples": {"about": "research with human participants, samples or cells", "params": {},
                      "fields": _f_human},
    "vertebrate_animals": {"about": "research with live vertebrate animals", "params": {}, "fields": _f_animals},
    "outside_institution": {"about": "people at other institutions (subawards, subrecipient paperwork)",
                            "params": {}, "fields": _f_outside},
    "era_commons_id": {"about": "PIs must have an eRA Commons ID", "params": {}, "fields": _f_era},
    "research_security_training": {"about": "research security training for senior/key personnel", "params": {},
                                   "fields": _f_training},
    "multiple_pi": {"about": "rules for applications with more than one PI", "params": {}, "fields": _f_multi_pi},
    "info_note": {"about": "an important rule people should know but don't answer (e.g. no foreign subawards)",
                  "params": {"text": "the note to show, in one short sentence"}, "fields": _f_info},
    "direct_cost_cap": {"about": "the most the budget may ask for in direct costs (not a question for people)",
                        "params": {"amount": "dollar amount", "per_year": "true if the cap is per year"},
                        "fields": _none},
    "collaborative_set_aside": {"about": "a percent of direct costs that must be set aside (not a question)",
                                "params": {"percent": "the percent"}, "fields": _none},
}
ORDER = list(CATALOG)            # fields appear in catalog order
BASE_RULES = [{"catalog_key": "site", "params": {}, "source_quote": ""},
              {"catalog_key": "person_months", "params": {}, "source_quote": ""},
              {"catalog_key": "outside_institution", "params": {}, "source_quote": ""}]   # subrecipient paperwork


def team_role_field():
    return {"key": "", "label": "Your role on this team", "type": "info", "text": "{team_role}"}


def build_fields(rules):
    """Rules -> form fields. Always has the team role, site, effort and (for other institutions) their grants
    office contact; then the rules in catalog order.
    Unknown keys are dropped. Each field keeps the announcement quote it came from ("Why we ask")."""
    chosen = {}
    for rule in BASE_RULES + list(rules or []):
        key = rule.get("catalog_key")
        if key in CATALOG and (key not in chosen or rule.get("source_quote")):
            chosen[key] = rule
    fields = [team_role_field()]
    for key in sorted(chosen, key=ORDER.index):
        rule = chosen[key]
        for f in CATALOG[key]["fields"](rule.get("params") or {}, rule):
            if rule.get("source_quote"):
                f["rule"] = {"quote": str(rule["source_quote"])[:600], "catalog_key": key}
            fields.append({k: v for k, v in f.items() if v is not None})
    return fields


# ---------------------------------------------------------------- the two seed forms

GENERAL_FIELDS = [
    {"key": "full_name", "label": "Full name", "type": "text", "required": True},
    {"key": "email", "label": "Work email", "type": "email", "required": True},
    {"key": "phone", "label": "Work phone", "type": "text"},
    {"key": "orcid", "label": "ORCID iD", "type": "text", "help": "For example 0000-0002-1825-0097."},
    {"key": "era_commons_id", "label": "eRA Commons ID", "type": "text",
     "help": "Needed if you will be a PI on an NIH application."},
    {"key": "organization", "label": "Primary organization", "type": "select", "required": True, "options": SITES},
    {"key": "organization_other", "label": "Name of your organization", "type": "text", "required": True,
     "show_if": {"field": "organization", "in": ["other"]}},
    {"key": "department", "label": "Department", "type": "text"},
    {"key": "title", "label": "Title or rank", "type": "text", "help": "For example Associate Professor."},
    {"key": "appointment", "label": "Appointment type", "type": "select",
     "options": [{"value": "12-month", "label": "12-month (calendar year)"},
                 {"value": "9-month", "label": "9-month (academic year)"}]},
    {"key": "education", "label": "Education", "type": "repeating_group", "help": "Degrees, newest first.",
     "fields": [{"key": "degree", "label": "Degree", "type": "text", "required": True},
                {"key": "field", "label": "Field", "type": "text"},
                {"key": "institution", "label": "Institution", "type": "text", "required": True},
                {"key": "year", "label": "Year", "type": "number", "min": 1950, "max": 2100}]},
    {"key": "research_security_training_date", "label": "Date you completed research security training",
     "type": "date"},
    {"key": "sciencv_biosketch", "label": "Do you have a current biosketch in SciENcv?", "type": "yes_no",
     "options": YES_NO},
]

# Where a General-form answer can prefill an announcement field: announcement key -> general key.
GENERAL_PREFILL = {"era_commons_id": "era_commons_id", "research_security_training_date": "research_security_training_date",
                   "site": "organization", "site_other": "organization_other"}


def rfa_hg_27_007_rules():
    """The hand-written RFA-HG-27-007 rules (quotes copied from the notice). Also the demo fallback."""
    return [
        {"catalog_key": "person_months", "params": {"min_single_pi": 3, "min_combined_pi": 3, "min_one_pi": 2, "years": 5},
         "source_quote": "For single PD/PI applications, the PD/PI is expected to devote at least 3 person months, "
                         "based on a 12-month calendar."},
        {"catalog_key": "project_manager", "params": {"min_person_months": 4},
         "source_quote": "Budgets should include support for a dedicated Project Manager who will devote a minimum "
                         "of 4 person months, based on a 12-month calendar"},
        {"catalog_key": "data_submitter", "params": {},
         "source_quote": "each center will be expected to have a dedicated data submitter that will liaise with the DACC"},
        {"catalog_key": "attends_meetings", "params": {"annual_min": 2, "annual_max": 6},
         "source_quote": "for the PD(s)/PI(s) and 2–6 members of the center to attend annual consortium meetings"},
        {"catalog_key": "human_samples", "params": {}, "source_quote": ""},
        {"catalog_key": "vertebrate_animals", "params": {}, "source_quote": ""},
        {"catalog_key": "outside_institution", "params": {}, "source_quote": ""},
        {"catalog_key": "era_commons_id", "params": {},
         "source_quote": "All PD(s)/PI(s) must include their eRA Commons ID in the Credential field of the "
                         "Senior/Key Person Profile form."},
        {"catalog_key": "research_security_training", "params": {}, "source_quote": ""},
        {"catalog_key": "multiple_pi", "params": {}, "source_quote": ""},
        {"catalog_key": "info_note", "params": {"text": "Foreign subawards are not allowed for this announcement."},
         "source_quote": "Applications involving foreign subawards/subcontracts submitted in response to this NOFO "
                         "will be deemed noncompliant and will not be considered for funding."},
        {"catalog_key": "direct_cost_cap", "params": {"amount": 2000000, "per_year": True},
         "source_quote": "Application budgets are limited to $2M direct costs per year."},
        {"catalog_key": "collaborative_set_aside", "params": {"percent": 20},
         "source_quote": "20% of the direct costs must be allocated to support collaborative work"},
    ]


# ---------------------------------------------------------------- checking answers (code, never a model)

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_TEXT = 4000


def normalize(text):
    """For comparing quotes: same letters (PDF ligatures like 'ﬀ' become 'ff'), dashes and spaces."""
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    text = re.sub(r"[‐‑‒–—−]", "-", text).replace("’", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", text).strip()


def quote_in(quote, text):
    q = normalize(quote).strip(' ."')
    return len(q) >= 12 and q in normalize(text)


def visible(field, answers, role):
    cond = field.get("show_if")
    if not cond:
        return True
    if "role" in cond:
        return role in cond["role"]
    return answers.get(cond.get("field")) in cond.get("in", [])


def _check_value(f, v):
    """An error sentence for one non-empty value, or None."""
    t = f.get("type")
    options = [o["value"] for o in f.get("options", [])]
    if t in ("text", "textarea", "email"):
        if not isinstance(v, str) or len(v) > MAX_TEXT:
            return "Please enter text (at most 4,000 characters)."
        if t == "email" and not EMAIL.match(v.strip()):
            return "Please enter a valid email address."
    elif t == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "Please enter a number."
        if "min" in f and v < f["min"] or "max" in f and v > f["max"]:
            return f"Please enter a number from {f.get('min')} to {f.get('max')}."
    elif t == "date":
        if not isinstance(v, str) or not DATE.match(v):
            return "Please enter a date."
    elif t in ("select", "yes_no"):
        if v not in (options or ["yes", "no"]):
            return "Please choose one of the options."
    elif t == "multiselect":
        if not isinstance(v, list) or any(x not in options for x in v):
            return "Please choose from the options."
    elif t == "person_months_by_year":
        years = int(f.get("years", 5))
        if not isinstance(v, list) or len(v) != years:
            return f"Please give a value for each of the {years} years."
        for x in v:
            if x in (None, ""):
                continue
            if isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x <= f.get("max", 12):
                return f"Each year must be a number from 0 to {f.get('max', 12)}."
    elif t == "repeating_group":
        if not isinstance(v, list) or len(v) > 50:
            return "Please check the rows."
        for row in v:
            if not isinstance(row, dict):
                return "Please check the rows."
            for sub in f.get("fields", []):
                sv = row.get(sub["key"])
                if _empty(sv):
                    if sub.get("required"):
                        return f"Each row needs a {sub['label'].lower()}."
                    continue
                err = _check_value(sub, sv)
                if err:
                    return f"{sub['label']}: {err}"
    return None


def _empty(v):
    return v is None or v == "" or v == [] or (isinstance(v, list) and all(x in (None, "") for x in v))


def validate(fields, answers, role="", partial=False):
    """Check answers against the form. Returns {field key: error sentence}; empty means OK.
    partial=True (saving a draft) skips "required". Unknown keys are refused, never stored."""
    if not isinstance(answers, dict):
        return {"": "Answers must be a set of fields."}
    by_key = {f["key"]: f for f in fields if f.get("key") and f.get("type") != "info"}
    errors = {k: "This question isn't on the form." for k in answers if k not in by_key}
    for key, f in by_key.items():
        if not visible(f, answers, role):
            continue
        v = answers.get(key)
        if _empty(v):
            if f.get("required") and not partial:
                errors[key] = "This answer is required."
            continue
        err = _check_value(f, v)
        if err:
            errors[key] = err
    return errors


def check_template_fields(fields):
    """Is a field list safe to store and draw? Used when a person edits a draft template."""
    if not isinstance(fields, list) or not fields or len(fields) > 80:
        return "A form needs between 1 and 80 fields."
    keys = set()
    for f in fields:
        if not isinstance(f, dict) or f.get("type") not in FIELD_TYPES or not str(f.get("label", "")).strip():
            return "Each field needs a label and a known type."
        key = f.get("key", "")
        if f["type"] != "info":
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,59}", str(key)) or key in keys:
                return f"Field keys must be unique lowercase names ({key!r})."
            keys.add(key)
    return None
