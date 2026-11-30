"""The Form Builder agent: announcement -> requirements -> rules -> a draft form.

    step 0  text      read the file (PDF, HTML, Word, text) and split it into the NOFO's sections   (code)
    step A  extract   find the requirements in sections II-IV, each with a quote                    (model)
    step B  map       match requirements to the fixed field catalog (judge/form_catalog.py)        (model)
    step C  build     turn the accepted rules into form fields                                     (code)

The model is whatever agents/llms/form_builder.json says (llama3.1:8b on the VM's Ollama by default),
so announcement text never leaves the VM. The model only reads public announcement text: it never sees
anyone's answers, salaries or budgets. Every quote it returns is checked against the text in code, and
it can only choose catalog keys, so it can't invent requirements or fields. A person approves the draft
before anyone receives it (backend/forms.py and the Judge's send_forms_to_team).

The web app plugs its own functions into SERVICE (see backend/forms.py), so the chat tools below act as
the signed-in user with the same permission checks as the My Forms pages.
"""
import contextvars
import html
import io
import json
import os
import re
import subprocess
import unicodedata
from html.parser import HTMLParser

import httpx

import doc_catalog
import form_catalog as catalog
import judge

NUM_CTX = 16384          # tokens of working memory per call: one piece of a NOFO plus the answer fits
CHUNK_CHARS = 10000      # longer sections are read in pieces: shorter calls, and nothing is cut off silently
NUM_PREDICT = 3000       # the longest answer allowed (tokens): a small model can otherwise loop for many minutes
CALL_TIMEOUT = 300       # seconds before one call is given up on
MAP_BATCH = 25           # requirements per matching call: a small model skips things in a long list
CATEGORIES = ("eligibility", "personnel", "budget", "required_documents", "formatting", "deadline", "other")
SECTION_TITLES = {
    "I": r"(?:Notice of )?Funding Opportunity Description", "II": r"Award Information",
    "III": r"Eligibility Information", "IV": r"Application and Submission Information",
    "V": r"Application Review Information", "VI": r"Award Administration Information",
    "VII": r"Agency Contacts", "VIII": r"Other Information",
}
READ_SECTIONS = ("II", "III", "IV", "extra")   # award limits, eligibility, instructions, + rule-like sentences elsewhere
RULE_WORDS = re.compile(r"person.?months?|limited to|direct costs?|must|required|project manager|data submitter|"
                        r"era commons|orcid|foreign|subaward|page limit|not allowed|set aside|allocated", re.I)

SERVICE = {}                                           # filled in by the web app (backend/forms.py)
CURRENT_USER = contextvars.ContextVar("form_builder_user", default=None)   # set by Judge.reply


class FormBuilderError(RuntimeError):
    pass


def model():
    spec = judge.load_agents()["specialists"].get("form_builder", {})
    return os.environ.get("FORM_BUILDER_MODEL") or spec.get("model") or "llama3.1:8b"


# ============================================================================ step 0: text

class _Text(HTMLParser):
    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "td", "th", "table", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def extract_text(filename, data):
    """Plain text from an announcement file. Raises FormBuilderError with a sentence for people."""
    ext = os.path.splitext(filename.lower())[1]
    if ext == ".pdf":
        from pypdf import PdfReader
        try:
            text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
        except Exception:
            raise FormBuilderError("This PDF couldn't be read.")
    elif ext in (".html", ".htm"):
        parser = _Text()
        parser.feed(data.decode("utf-8", errors="ignore"))
        text = html.unescape("".join(parser.parts))
    elif ext == ".docx":
        import docx
        try:
            text = "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)
        except Exception:
            raise FormBuilderError("This Word file couldn't be read.")
    elif ext in (".txt", ".md"):
        text = data.decode("utf-8", errors="ignore")
    else:
        raise FormBuilderError("Please use the announcement as a PDF, web page (.html), Word (.docx) or text file.")
    text = unicodedata.normalize("NFKC", text)   # PDF ligatures (ﬀ, ﬁ) become normal letters
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    if len(text) < 500:
        raise FormBuilderError("Almost no text could be read from this file. If it's a scanned PDF, it needs "
                               "to be turned into text first (OCR), or use the announcement's web page.")
    return text


def split_sections(text):
    """{'overview': ..., 'I': ..., 'II': ...}. The table of contents repeats every heading, and the text also
    mentions sections by name ("Section III. Eligibility Information contains ..."), so headings are taken in
    order from the start of Part 2 (the full text): each section is the first heading after the previous one."""
    part2 = list(re.finditer(r"Part 2\.?\s*Full Text of (?:the )?Announcement", text, re.I))
    pos = part2[-1].end() if part2 else 0
    if not part2:   # no Part 2 heading: skip the table of contents (the first run of headings) if there is one
        firsts = list(re.finditer(rf"Section\s+I\.\s*{SECTION_TITLES['I']}", text, re.I))
        pos = firsts[-1].start() if len(firsts) > 1 else 0
    starts = {}
    for num, title in SECTION_TITLES.items():
        m = re.compile(rf"Section\s+{num}\.\s*{title}", re.I).search(text, pos)
        if m:
            starts[num], pos = m.start(), m.end()
    if not starts:
        return {"overview": text}
    order = list(starts.items())
    sections = {"overview": text[:order[0][1]]}
    for i, (num, start) in enumerate(order):
        end = order[i + 1][1] if i + 1 < len(order) else len(text)
        sections[num] = text[start:end].strip()
    return sections


def extra_sentences(text, sections, limit=12000):
    """Rule-like sentences outside Sections II-IV. Printed PDFs often move a page's label/value rows (for
    example "Award Budget") away from their section, and Section I can hold limits too."""
    inside = [sections[n] for n in ("II", "III", "IV") if sections.get(n)]
    out, size = [], 0
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        sentence = sentence.strip()
        if 30 <= len(sentence) <= 600 and RULE_WORDS.search(sentence) and not any(sentence in s for s in inside):
            out.append(sentence)
            size += len(sentence) + 1
            if size > limit:
                break
    return "\n".join(dict.fromkeys(out))


TODAY = None   # tests pin "today" so announcements with fixed dates keep working after those dates pass


def metadata(text, today=None):
    """Facts read with plain patterns (no model): number, title, activity code, due date, agency."""
    from datetime import date, datetime
    nofo = r"((?:RFA|PAR|PAS|PA|OTA)-(?:[A-Z]{2}-)?\d{2}-\d{3})"   # RFA-HG-27-007, PAR-25-123, PA-25-301
    notice = r"(NOT-[A-Z]{2}-\d{2}-\d{3})"                         # a notice (e.g. NOT-TR-26-007), not a NOFO
    # a funding opportunity number wins over a notice number: a notice usually points to the NOFO it's about
    found = (re.search(r"Funding Opportunity Number[^A-Z]{0,20}" + nofo, text) or re.search(r"\b" + nofo + r"\b", text)
             or re.search(r"Notice Number[^A-Z]{0,20}" + notice, text) or re.search(r"\b" + notice + r"\b", text))
    title = (re.search(r"(?:Notice of )?Funding Opportunity Title\s*:?\s+(.{10,250}?)\s+(?:Activity Code|Announcement Type|"
                       r"Related Notices|Assistance Listing|Funding Opportunity Number)", text, re.S)
             or re.search(r"(?:Notice of )?Funding Opportunity Title\s*:?\s+([^\n]{10,250})", text)
             or re.search(r"\bTitle\s*:\s*([^\n]{10,250})", text))
    code = re.search(r"Activity Code\s+([A-Z][A-Z0-9]{1,3})\b", text)
    # the first due date that hasn't passed: announcements also list past rounds, release and expiry dates
    month = r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}"
    today = today or TODAY or date.today()
    due_iso = None
    for label in re.finditer(r"(?:Application Due Dates?|Due Dates? for Applications|Due Date)", text):
        for m in re.finditer(month, text[label.end():label.end() + 600]):
            try:
                day = datetime.strptime(m.group(0), "%B %d, %Y").date()
            except ValueError:
                continue
            if day >= today:
                due_iso = day.isoformat()
                break
        if due_iso:
            break
    return {"opportunity_id": found.group(1) if found else None,
            "title": re.sub(r"\s+", " ", title.group(1)).strip() if title else None,
            "mechanism": code.group(1) if code else None, "due_date": due_iso, "project_years": project_years(text),
            "agency": "NIH" if re.search(r"National Institutes of Health|\bNIH\b", text) else None}


def project_years(text):
    """The longest project period the announcement allows, in years (12 months -> 1), or None.
    Read with a plain pattern, so the effort questions ask for the right number of years."""
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
             "ten": 10, "twelve": 12, "eighteen": 18, "twenty-four": 24, "thirty-six": 36}
    found = re.search(r"(?:maximum |total )?project period[^.]{0,80}?\b(\d{1,2}|" + "|".join(words) +
                      r")[\s-]*(years?|months?)\b", text, re.I)
    if not found:
        return None
    n, unit = found.group(1).lower(), found.group(2).lower()
    n = int(n) if n.isdigit() else words[n]
    years = -(-n // 12) if unit.startswith("month") else n
    return years if 1 <= years <= 10 else None


def chunks(text, size=CHUNK_CHARS):
    """Split long text at paragraph ends, with a little overlap so a rule isn't cut in half."""
    out, start = [], 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind("\n", start + size // 2, end)
            end = cut if cut > start else end
        out.append(text[start:end])
        start = end if end >= len(text) else max(end - 400, start + 1)
    return out


# ============================================================================ the model calls

def ask_json(model_name, system, user, schema):
    """One call that must return JSON matching schema. Local Ollama unless the model is a claude-* name."""
    if model_name.startswith("claude"):
        result = judge.claude_call(model_name, system, user, schema)
        if not isinstance(result, dict):
            raise judge.LLMError("The model didn't return valid JSON.")
        return result
    try:
        response = httpx.post(f"{judge.setting('ollama_url')}/api/chat", timeout=CALL_TIMEOUT, json={
            "model": model_name, "stream": False, "format": schema,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "options": {"temperature": 0, "num_ctx": NUM_CTX, "num_predict": NUM_PREDICT}})
    except httpx.TimeoutException:
        raise judge.LLMError(f"The local model took longer than {CALL_TIMEOUT // 60} minutes on one part.")
    except httpx.HTTPError as e:
        raise judge.LLMError(f"The local model isn't reachable ({e}). Is Ollama running?")
    if response.status_code == 404:
        raise judge.LLMError(f"Model '{model_name}' isn't downloaded on this machine. Run: ollama pull {model_name}")
    response.raise_for_status()
    try:
        content = response.json()["message"]["content"]
    except (KeyError, ValueError):
        raise judge.LLMError(f"Model '{model_name}' didn't return valid JSON.")
    try:
        return json.loads(content)
    except ValueError:
        salvaged = salvage_list(content, schema)   # cut off at NUM_PREDICT: keep the complete items
        if salvaged is None:
            raise judge.LLMError(f"Model '{model_name}' didn't return valid JSON.")
        return salvaged


def salvage_list(content, schema):
    """An answer cut off part-way ({"rules": [{…}, {…}, {… ) → the complete items before the cut, or None.
    Only for schemas whose answer is one list (all of ours)."""
    keys = list((schema.get("properties") or {}).keys())
    if len(keys) != 1:
        return None
    start = re.search(r'"%s"\s*:\s*\[' % re.escape(keys[0]), content)
    if not start:
        return None
    decoder, pos, items = json.JSONDecoder(), start.end(), []
    while True:
        while pos < len(content) and content[pos] in " \t\r\n,":
            pos += 1
        try:
            item, pos = decoder.raw_decode(content, pos)
        except ValueError:
            break
        items.append(item)
    return {keys[0]: items}


REQUIREMENTS_SCHEMA = {"type": "object", "required": ["requirements"], "properties": {"requirements": {
    "type": "array", "items": {"type": "object", "required": ["category", "requirement", "source_quote"],
                               "properties": {"category": {"type": "string", "enum": list(CATEGORIES)},
                                              "requirement": {"type": "string"},
                                              "source_quote": {"type": "string"}}}}}}
EXTRACT_SYSTEM = (
    "You read one part of a funding announcement (NOFO) and list its requirements for applicants.\n"
    "List each rule an applicant must follow: effort (person-months) for PIs and staff, required roles (for "
    "example a project manager or a data submitter), meetings and travel, budget limits and set-asides, "
    "who may apply, foreign subawards, human subjects or animals, registrations (eRA Commons, ORCID), "
    "required documents and page limits.\n"
    "For each, give the category, the requirement in your own short words, and source_quote: the exact "
    "sentence from the text, copied word for word. Never invent a requirement, and never write a quote "
    "that isn't in the text. Skip general background, review criteria and contact details.")


ECHO = catalog.normalize(EXTRACT_SYSTEM)


def batches(items, size=None):
    size = size or MAP_BATCH
    return [items[i:i + size] for i in range(0, len(items), size)] or [[]]


def extract_requirements(sections, model_name, on_event=print):
    """Step A: requirements from sections II-IV, one model call per chunk. Quotes are checked here."""
    found, seen, failed, calls = [], set(), [], 0
    for num in READ_SECTIONS:
        text = sections.get(num)
        if not text:
            continue
        label = "OTHER SENTENCES FROM THE ANNOUNCEMENT" if num == "extra" else f"SECTION {num} OF THE ANNOUNCEMENT"
        for part in chunks(text):
            on_event(f"form builder reads {label.lower()} ({len(part):,} characters, {model_name})")
            calls += 1
            try:
                reply = ask_json(model_name, EXTRACT_SYSTEM, f"{label}:\n{part}", REQUIREMENTS_SCHEMA)
            except judge.LLMError as e:   # one slow or garbled piece shouldn't lose the rest of the announcement
                failed.append(str(e))
                on_event(f"form builder skipped one part of {label.lower()}: {e}")
                continue
            for item in reply.get("requirements") or []:
                if not isinstance(item, dict):
                    continue
                quote = str(item.get("source_quote", "")).strip()[:800]
                req = str(item.get("requirement", "")).strip()[:400]
                norm = catalog.normalize(quote)
                if not req or norm in seen or (len(req) >= 10 and catalog.normalize(req) in ECHO):
                    continue    # empty, a repeat, or the model repeating our own instructions back
                seen.add(norm)
                found.append({"id": f"r{len(found) + 1}", "section": num,
                              "category": item.get("category") if item.get("category") in CATEGORIES else "other",
                              "requirement": req, "source_quote": quote,
                              "quote_found": catalog.quote_in(quote, text)})
    if calls and len(failed) == calls:
        raise judge.LLMError(failed[-1])
    return found


PARAM_RANGES = {"min_single_pi": (0, 12), "min_combined_pi": (0, 36), "min_one_pi": (0, 12), "years": (1, 10),
                "min_person_months": (0, 12), "annual_min": (0, 50), "annual_max": (0, 50),
                "amount": (1000, 1e9), "percent": (0, 100)}
RULES_SCHEMA = {"type": "object", "required": ["rules"], "properties": {"rules": {"type": "array", "items": {
    "type": "object", "required": ["catalog_key", "params", "source_quote", "unclear"],
    "properties": {"catalog_key": {"type": "string", "enum": list(catalog.CATALOG)},
                   "params": {"type": "object", "properties": {
                       **{name: {"type": "number"} for name in PARAM_RANGES},
                       "per_year": {"type": "boolean"}, "text": {"type": "string"}}},
                   "source_quote": {"type": "string"},
                   "unclear": {"type": "boolean"},
                   "note": {"type": "string"}}}}}}


def map_system():
    lines = [f'- {key}: {entry["about"]}' + (" (params: " + "; ".join(f"{p} = {d}" for p, d in entry["params"].items())
                                             + ")" if entry["params"] else "")
             for key, entry in catalog.CATALOG.items()]
    return ("You match an announcement's requirements to a fixed list of form fields (the catalog).\n"
            "For each requirement that matches a catalog key, return one rule: the catalog_key, params with the "
            "numbers stated in the quote (only numbers that are really there), and the requirement's source_quote "
            "copied exactly. Leave out requirements that match no key. Set unclear to true, and say why in note, "
            "when the quote is ambiguous (for example a budget cap that doesn't say whether it is per year).\n"
            "CATALOG:\n" + "\n".join(lines))


def clean_params(raw):
    """Keep only known params, as numbers in a sensible range. Returns (params, problems)."""
    params, problems = {}, []
    for name, value in (raw or {}).items():
        if name in PARAM_RANGES:
            lo, hi = PARAM_RANGES[name]
            try:
                number = float(value)
            except (TypeError, ValueError):
                problems.append(f"{name} isn't a number")
                continue
            if lo <= number <= hi:
                params[name] = int(number) if number.is_integer() else number
            else:
                problems.append(f"{name}={value} is out of range")
        elif name == "per_year" and isinstance(value, bool):
            params[name] = value
        elif name == "text" and isinstance(value, str) and value.strip():
            params[name] = value.strip()[:300]
    return params, problems


def number_in_quote(value, quote):
    """Is this number really written in the quote? ($2,000,000 also as "$2M" or "2 million"; 20 as "20%")."""
    if isinstance(value, bool):
        return True
    q = catalog.normalize(quote).replace(",", "")
    whole = int(value) if float(value).is_integer() else value
    forms = {f"{whole}"}
    if isinstance(whole, int) and whole >= 1_000_000:
        m = f"{whole / 1_000_000:g}"
        forms |= {f"{m}m", f"{m} m", f"{m} million"}
    return any(re.search(rf"(?<![\d.]){re.escape(f)}(?![\d])", q) for f in forms)


def _checked_params(raw, quote):
    """clean_params, then drop any number the quote doesn't state (the model fills unknown numbers with 0)."""
    params, problems = clean_params(raw)
    for name in [n for n, v in params.items() if n in PARAM_RANGES and not number_in_quote(v, quote)]:
        del params[name]
    return params, problems


def map_rules(requirements, full_text, model_name, on_event=print):
    """Step B: requirements -> catalog rules. Code checks keys, quotes, numbers and duplicates."""
    usable = [r for r in requirements if r["quote_found"]]
    if not usable:
        return []
    on_event(f"form builder matches {len(usable)} requirements to the form fields ({model_name})")
    items = []
    for group in batches(usable):
        listing = "\n".join(f'{i + 1}. [{r["category"]}] {r["requirement"]} QUOTE: "{r["source_quote"]}"'
                            for i, r in enumerate(group))
        items += ask_json(model_name, map_system(), "REQUIREMENTS:\n" + listing, RULES_SCHEMA).get("rules") or []
    rules, keys = [], {}
    for item in items:
        key = item.get("catalog_key") if isinstance(item, dict) else None
        if key not in catalog.CATALOG:
            continue
        quote = str(item.get("source_quote", "")).strip()[:800]
        if key in keys:   # the same field from another sentence: keep the numbers both quotes really state
            if catalog.quote_in(quote, full_text):
                extra, _ = _checked_params(item.get("params"), quote)
                first = keys[key]
                if len(extra) > len(first["params"]):   # this sentence says more: it becomes the rule's quote
                    first["params"], extra = {**first["params"], **extra}, first["params"]
                    first["source_quote"], first["quote_found"] = quote, True
                for name, value in extra.items():
                    first["params"].setdefault(name, value)
            continue
        params, problems = _checked_params(item.get("params"), quote)
        flags = list(problems)
        if not catalog.quote_in(quote, full_text):
            flags.append("the quote wasn't found in the announcement")
        if item.get("unclear"):
            flags.append(str(item.get("note") or "the announcement is unclear here")[:200])
        if key == "direct_cost_cap" and "per_year" not in params:
            flags.append("it doesn't say whether the cap is per year or for the whole project")
        rule = {"catalog_key": key, "params": params, "source_quote": quote,
                "quote_found": catalog.quote_in(quote, full_text),
                "flag": "; ".join(flags) or None, "status": "pending"}
        keys[key] = rule
        rules.append(rule)
    return rules


DOCS_SCHEMA = {"type": "object", "required": ["documents"], "properties": {"documents": {"type": "array", "items": {
    "type": "object", "required": ["doc_key", "source_quote"],
    "properties": {"doc_key": {"type": "string", "enum": doc_catalog.ANNOUNCEMENT_KEYS},
                   "source_quote": {"type": "string"},
                   "page_limit": {"type": "number"}}}}}}


def map_documents(requirements, full_text, model_name, on_event=print):
    """Step B2: which documents the announcement asks for, from the fixed document list (with quotes)."""
    usable = [r for r in requirements if r["quote_found"]]
    if not usable:
        return []
    lines = "\n".join(f"- {k}: {doc_catalog.DOCS[k]['about']}" for k in doc_catalog.ANNOUNCEMENT_KEYS)
    on_event(f"form builder lists the documents the announcement asks for ({model_name})")
    items = []
    for group in batches(usable):
        listing = "\n".join(f'{i + 1}. [{r["category"]}] {r["requirement"]} QUOTE: "{r["source_quote"]}"'
                            for i, r in enumerate(group))
        items += ask_json(model_name, "You list which application documents an announcement's requirements ask for. "
                          "Use only these document keys, one entry per document, with the requirement's quote copied "
                          "exactly, and page_limit only if the quote states one. Leave out anything that isn't a "
                          "document.\nDOCUMENTS:\n" + lines, "REQUIREMENTS:\n" + listing, DOCS_SCHEMA).get("documents") or []
    out, seen = [], set()
    for item in items:
        key = item.get("doc_key") if isinstance(item, dict) else None
        if key not in doc_catalog.DOCS or key in seen:
            continue
        quote = str(item.get("source_quote", "")).strip()[:800]
        if not catalog.quote_in(quote, full_text) or not doc_catalog.matches(key, quote):
            continue    # no proof in the announcement, or the sentence isn't about this document: not added
        seen.add(key)
        pages = item.get("page_limit")
        pages = int(pages) if isinstance(pages, (int, float)) and 0 < pages <= 100 and str(int(pages)) in quote else None
        out.append({"doc_key": key, "source_quote": quote, "page_limit": pages})
    return out


def read_announcement(filename, data):
    """Step 0 only (no model): text, sections and facts. Enough for the standard NIH checklist and dates."""
    text = extract_text(filename, data)
    sections = split_sections(text)
    if not any(sections.get(n) for n in ("II", "III", "IV")):
        raise FormBuilderError("This doesn't look like an NIH funding announcement: Sections II-IV weren't found.")
    sections["extra"] = extra_sentences(text, sections)
    meta = metadata(text)
    meta["research_strategy_pages"] = doc_catalog.research_strategy_pages(text)
    return text, sections, meta


def build_from_file(filename, data, on_event=print, model_name=None, read=None):
    """Steps 0, A, B and C for one announcement file. Returns everything a person needs to review it."""
    model_name = model_name or model()
    text, sections, meta = read or read_announcement(filename, data)
    requirements = extract_requirements(sections, model_name, on_event)
    rules = map_rules(requirements, text, model_name, on_event)
    documents = map_documents(requirements, text, model_name, on_event)
    if meta.get("project_years"):   # the project period read from the text sets how many years of effort to ask for
        for rule in rules:
            if rule["catalog_key"] == "person_months":
                rule["params"]["years"] = meta["project_years"]
        if not any(r["catalog_key"] == "person_months" and r["quote_found"] for r in rules):
            rules.append({"catalog_key": "person_months", "params": {"years": meta["project_years"]},
                          "source_quote": "", "quote_found": True, "flag": None, "status": "pending"})
    fields = catalog.build_fields([r for r in rules if r["quote_found"]])
    return {"meta": meta, "model": model_name, "sections": {k: v for k, v in sections.items() if k in READ_SECTIONS},
            "requirements": requirements, "rules": rules, "documents": documents, "fields": fields}


# ============================================================================ MongoDB: grants.opportunities

SAVE_SCRIPT = r"""
const a = EJSON.parse(process.env.JUDGE_ARGS);
const d = db.getSiblingDB(process.env.JUDGE_DB);
d.opportunities.updateOne({opportunity_id: a.id}, {$set: a.set, $setOnInsert: {created_at: new Date()}}, {upsert: true});
print("saved");
"""


def save_opportunity(opportunity_id, fields):
    """Store an announcement's text, requirements and rules next to the other opportunities, so every
    specialist sees the same rules. Written only to our own database (write_db refuses team databases)."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,60}", str(opportunity_id or "")):
        raise FormBuilderError("The announcement number doesn't look right (for example RFA-HG-27-007).")
    env = {**os.environ, "JUDGE_DB": judge.write_db(),
           "JUDGE_ARGS": json.dumps({"id": opportunity_id, "set": fields}, default=str)}
    try:
        proc = subprocess.run([judge.MONGOSH, judge.setting("mongo_url"), "--quiet", "--norc", "--eval", SAVE_SCRIPT],
                              capture_output=True, text=True, timeout=60, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FormBuilderError(f"The grants database isn't reachable ({e}).")
    if proc.returncode != 0 or not proc.stdout.strip().endswith("saved"):
        raise FormBuilderError("Couldn't save to the grants database: " + (proc.stderr or proc.stdout).strip()[-200:])


def team_members(request_id):
    """The grant team for one request (Mongo grants.team), or [] if there is none."""
    try:
        rows = judge.run_query({"op": "find", "collection": "team", "filter": {"request_id": request_id},
                                "projection": {"_id": 0}})
    except judge.QueryError as e:
        raise FormBuilderError(f"The grant team list can't be read right now ({str(e)[:120]}).")
    try:
        data = json.loads(rows)
    except ValueError:
        raise FormBuilderError(rows.strip()[:200] or "The team list couldn't be read.")
    return data if isinstance(data, list) else []


# ============================================================================ chat tools

def _service(name, *args):
    user = CURRENT_USER.get()
    if not user:
        return "ERROR: forms can only be used by a signed-in user in the web app."
    if name not in SERVICE:
        return "ERROR: forms are only available in the web app."
    try:
        return SERVICE[name](user, *args)
    except Exception as e:  # the message goes back to the model, which tells the user
        return f"ERROR: {getattr(e, 'detail', None) or e}"


TOOLS = {
    "draft_announcement_form": (
        "make the DRAFT information form for one application's announcement, from the announcement file "
        "uploaded to that application. Nothing is sent. args: {\"application_id\": str (e.g. SAMPLE-001)}",
        lambda args: _service("draft", str(args.get("application_id", "")))),
    "form_status": (
        "who on an application's team has or hasn't submitted their form (counts and names only). "
        "args: {\"application_id\": str}",
        lambda args: _service("status", str(args.get("application_id", "")))),
}


if __name__ == "__main__":
    # Try the agent on one file, without the web app:  python judge/form_builder.py RFA-HG-27-007.pdf
    import sys
    if len(sys.argv) != 2:
        sys.exit("usage: python judge/form_builder.py ANNOUNCEMENT_FILE  (.pdf, .html, .docx or .txt)")
    with open(sys.argv[1], "rb") as f:
        data = f.read()
    out = build_from_file(os.path.basename(sys.argv[1]), data, on_event=print)
    print("\nANNOUNCEMENT:", json.dumps(out["meta"]))
    print(f"\nREQUIREMENTS ({len(out['requirements'])}, model {out['model']}):")
    for r in out["requirements"]:
        print(f"  {'ok ' if r['quote_found'] else 'NO QUOTE'} [{r['section']}/{r['category']}] {r['requirement']}")
    print(f"\nRULES ({len(out['rules'])}):")
    for r in out["rules"]:
        print(f"  {r['catalog_key']} {json.dumps(r['params'])}" + (f"   FLAG: {r['flag']}" if r["flag"] else ""))
    print(f"\nDOCUMENTS THE ANNOUNCEMENT ASKS FOR ({len(out['documents'])}):",
          ", ".join(d["doc_key"] + (f" ({d['page_limit']} pages)" if d["page_limit"] else "") for d in out["documents"]) or "none",
          f"| Research Strategy limit read from the text: {out['meta'].get('research_strategy_pages')}")
    print(f"\nFORM: {sum(1 for f in out['fields'] if f.get('type') != 'info')} questions:",
          ", ".join(f["key"] for f in out["fields"] if f.get("key")))
