"""The documents an application package needs, and who on the team provides each one.

Like form_catalog.py, this is a fixed list: the Form Builder may only pick keys from it, so it can't invent a
document. backend/checklist.py turns it into one checklist per person when an announcement is read.

who: "pi"           the contact PI (the application's owner) prepares it
     "each_key"     every senior/key person (PIs and Co-Investigators) provides their own
     "each_pi"      every PI provides their own (only when there is more than one PI)
     "each_coi"     every Co-Investigator provides their own
     "outside"      every team member at another institution (subrecipient paperwork)
     "everyone"     every team member
when: "nih"          always for NIH announcements
      "announcement" only when the announcement asks for it (the model found it, with a quote)
      "multi_pi"     only when the team has more than one PI
      "outside"      only when someone on the team is at another institution
      "coi"          whenever the team has a Co-Investigator (any sponsor)
match: words that, in an uploaded document's name or category, mean it is this document (ticks it off)
"""
import re

DOCS = {
    "team_form": {"title": "Team information form (My forms)", "who": "everyone", "when": "nih", "match": [],
                  "about": "the information form each team member fills in on My forms"},
    "biosketch": {"title": "Biographical sketch (from SciENcv)", "who": "each_key", "when": "nih",
                  "match": ["biosketch", "biographical sketch", "bio sketch", "cv"],
                  "about": "biographical sketch / biosketch of senior/key personnel"},
    "security_training": {"title": "Research security training certificate", "who": "each_key", "when": "nih",
                          "match": ["security training", "research security"],
                          "about": "research security training for senior/key personnel"},
    "specific_aims": {"title": "Specific Aims", "who": "pi", "when": "nih", "match": ["specific aims", "aims"],
                      "page_limit": 1, "about": "the Specific Aims page"},
    "research_strategy": {"title": "Research Strategy", "who": "pi", "when": "nih",
                          "match": ["research strategy", "research plan", "approach"], "page_limit": 12,
                          "about": "the Research Strategy (and its page limit)"},
    "project_summary": {"title": "Project Summary / Abstract and Project Narrative", "who": "pi", "when": "nih",
                        "match": ["abstract", "project summary", "project narrative", "narrative"],
                        "about": "project summary/abstract and narrative"},
    "bibliography": {"title": "Bibliography and References", "who": "pi", "when": "nih",
                     "match": ["bibliography", "references"], "about": "bibliography and references cited"},
    "budget": {"title": "Budget (R&R detailed budget)", "who": "pi", "when": "nih",
               "match": ["budget"], "not": ["justification"], "about": "the budget and its limits"},
    "budget_justification": {"title": "Budget Justification", "who": "pi", "when": "nih",
                             "match": ["budget justification", "justification"],
                             "about": "budget justification, including justifying key personnel effort"},
    "facilities": {"title": "Facilities & Other Resources", "who": "pi", "when": "nih",
                   "match": ["facilities", "resources"], "not": ["resource sharing"],
                   "about": "facilities and other resources"},
    "equipment": {"title": "Equipment", "who": "pi", "when": "nih", "match": ["equipment"],
                  "about": "major equipment available"},
    "dms_plan": {"title": "Data Management and Sharing Plan", "who": "pi", "when": "nih",
                 "match": ["data management", "dms plan", "data sharing"],
                 "about": "data management and sharing plan (DMS Plan) or genomic data sharing"},
    "resource_sharing": {"title": "Resource Sharing Plan", "who": "pi", "when": "announcement",
                         "match": ["resource sharing"], "about": "a resource sharing plan (software, models, materials)"},
    "letters": {"title": "Letters of support or collaboration", "who": "pi", "when": "announcement",
                "match": ["letter of support", "letters of support", "letter of collaboration", "letters"],
                "about": "letters of support or collaboration"},
    "human_subjects": {"title": "Human Subjects and Clinical Trials information", "who": "pi", "when": "announcement",
                       "match": ["human subjects", "irb"], "about": "human subjects, human samples, or IRB information"},
    "vertebrate_animals": {"title": "Vertebrate Animals section", "who": "pi", "when": "announcement",
                           "match": ["vertebrate animals", "iacuc", "animal"], "about": "research with vertebrate animals"},
    "leadership_plan": {"title": "Multiple PD/PI Leadership Plan", "who": "pi", "when": "multi_pi",
                        "match": ["leadership plan"], "about": "a leadership plan when there are multiple PIs"},
    "multi_pi_certification": {"title": "Multiple PI Certification (signed by hand)", "who": "each_pi", "when": "multi_pi",
                               "match": ["multiple pi certification", "pi certification", "certification"],
                               "about": "each PI's signed Multiple PI Certification"},
    "coi_research_plan": {"title": "Research plan section", "who": "each_coi", "when": "coi",
                          "match": ["research plan", "research strategy", "research section"],
                          "about": "each Co-Investigator's part of the research plan, for the PI to combine"},
    "coi_budget": {"title": "Budget for their part of the work", "who": "each_coi", "when": "coi",
                   "match": ["budget"], "not": ["justification"],
                   "about": "each Co-Investigator's budget for their part of the work"},
    "subaward_package": {"title": "Subrecipient package (ICF form, budget, justification, scope of work, F&A rate agreement)",
                         "who": "outside", "when": "outside",
                         "match": ["icf", "subrecipient", "subaward", "scope of work", "rate agreement"],
                         "about": "subaward paperwork from other institutions"},
}
ORDER = list(DOCS)
ANNOUNCEMENT_KEYS = [k for k, d in DOCS.items() if d["when"] in ("announcement", "nih")]


def research_strategy_pages(text):
    """The Research Strategy page limit, if the announcement states one ("limited to 30 pages")."""
    m = re.search(r"Research Strategy[^.]{0,120}?limited to (\d{1,2}) pages", text or "", re.I | re.S)
    return int(m.group(1)) if m else None


def matches(key, text):
    """Does a document name/category look like this catalog document?"""
    d = DOCS.get(key, {})
    low = f" {str(text or '').lower()} "
    if any(word in low for word in d.get("not", [])):
        return False
    return any(re.search(rf"\b{re.escape(word)}\b", low) for word in d.get("match", []))
