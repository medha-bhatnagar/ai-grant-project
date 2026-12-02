"""Makes the made-up fillable TEST FORMS used to measure the document filler (python samples/test_forms/make_test_forms.py).

They mimic real grant forms but use their own, unfamiliar field names, so the filler can't rely on a known map:
the model has to match each field from its name and the printed label next to it. Every page says TEST FORM.
The expected answer for every field is in answer_key.json next to this file.
"""
from pathlib import Path

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

HERE = Path(__file__).resolve().parent
INK = HexColor("#16324A")


class Form:
    def __init__(self, filename, title, subtitle):
        self.c = canvas.Canvas(str(HERE / filename), pagesize=letter)
        self.c.setTitle(f"TEST FORM - {title}")
        self.title, self.subtitle = title, subtitle
        self._page_header()

    def _page_header(self):
        c = self.c
        c.setFillColor(HexColor("#9A5200")); c.setFont("Helvetica-Bold", 9)
        c.drawString(40, 765, "TEST FORM - made up for software testing. Not a real institutional or sponsor form.")
        c.setFillColor(INK); c.setFont("Helvetica-Bold", 14); c.drawString(40, 740, self.title)
        c.setFont("Helvetica", 9); c.setFillColor(HexColor("#44525C")); c.drawString(40, 726, self.subtitle)
        self.y = 700

    def section(self, text):
        if self.y < 90:
            self.c.showPage(); self._page_header()
        self.c.setFillColor(INK); self.c.setFont("Helvetica-Bold", 10.5)
        self.c.drawString(40, self.y, text); self.y -= 22

    def text(self, name, label, width=300, tooltip=True, x_label=40, x_field=230, same_line=False):
        if self.y < 70:
            self.c.showPage(); self._page_header()
        c = self.c
        c.setFillColor(HexColor("#1A242C")); c.setFont("Helvetica", 9.5)
        c.drawString(x_label, self.y + 4, label)
        c.acroForm.textfield(name=name, tooltip=label if tooltip else "", x=x_field, y=self.y - 2, width=width, height=16,
                             borderWidth=0.5, borderColor=HexColor("#9AA7AE"), fillColor=HexColor("#F7F9FA"),
                             textColor=HexColor("#1A242C"), fontSize=9, forceBorder=True)
        if not same_line:
            self.y -= 24

    def yes_no(self, name_yes, name_no, label):
        """Two separate checkboxes, the way many institutional forms do yes/no."""
        if self.y < 70:
            self.c.showPage(); self._page_header()
        c = self.c
        c.setFillColor(HexColor("#1A242C")); c.setFont("Helvetica", 9.5); c.drawString(40, self.y + 4, label)
        for i, (name, word) in enumerate(((name_yes, "Yes"), (name_no, "No"))):
            x = 330 + i * 60
            c.acroForm.checkbox(name=name, tooltip="", x=x, y=self.y, size=11, buttonStyle="check",
                                borderColor=HexColor("#44525C"), fillColor=HexColor("#FFFFFF"))
            c.drawString(x + 15, self.y + 2, word)
        self.y -= 24

    def checkbox(self, name, label):
        c = self.c
        c.acroForm.checkbox(name=name, tooltip="", x=40, y=self.y, size=11, buttonStyle="check",
                            borderColor=HexColor("#44525C"), fillColor=HexColor("#FFFFFF"))
        c.setFillColor(HexColor("#1A242C")); c.setFont("Helvetica", 9.5); c.drawString(58, self.y + 2, label)
        self.y -= 24

    def signature(self, name, label):
        self.text(name, label, width=220, tooltip=False)

    def save(self):
        self.c.save()


def subaward_commitment():
    f = Form("test_subaward_commitment.pdf", "Subaward Commitment Form",
             "Completed by the subrecipient institution and returned to the prime applicant's sponsored programs office.")
    f.section("Part A. Prime application")
    f.text("Txt1", "Prime applicant institution")
    f.text("PI_Prime", "Prime contact PI")
    f.text("Proj_Ttl", "Project title", width=330)
    f.text("FOA_No", "Funding opportunity number")
    f.text("Spons", "Sponsor (prime funding agency)")
    f.section("Part B. Subrecipient")
    f.text("Sub_Org_Legal", "Subrecipient legal name")
    f.text("SubUEI", "Unique Entity ID (SAM.gov)")
    f.text("Sub_EIN", "Employer identification number (EIN)", tooltip=False)
    f.text("Sub_Addr", "Street address")
    f.text("Sub_City", "City", width=150)
    f.text("Sub_St", "State", width=50)
    f.text("Sub_Zip", "ZIP code", width=80)
    f.text("Cong_Dist", "Congressional district", width=80)
    f.yes_no("FDP_Y", "FDP_N", "Is the subrecipient a member of the FDP Expanded Clearinghouse?")
    f.section("Part C. Subrecipient investigator and contacts")
    f.text("SubPI_Nm", "Subrecipient principal investigator")
    f.text("SubPI_eRA", "PI eRA Commons user name", tooltip=False)
    f.text("SubPI_Email", "PI email")
    f.text("Sub_AdminNm", "Administrative (grants office) contact")
    f.text("Sub_AdminEmail", "Administrative contact email")
    f.text("Sub_AdminPh", "Administrative contact phone", tooltip=False)
    f.section("Part D. Rates and compliance")
    f.text("IDC_Rate", "Indirect cost (F&A) rate, percent", width=80)
    f.text("IDC_Base", "Rate base (e.g. MTDC, TDC)", width=80)
    f.text("Rate_Agr_Dt", "Date of negotiated rate agreement", width=120)
    f.text("Cog_Agency", "Cognizant federal agency", width=150)
    f.yes_no("HS_Y", "HS_N", "Does the subrecipient's work involve human subjects?")
    f.text("FWA_No", "Human subjects assurance (FWA) number", tooltip=False)
    f.section("Part E. Budget and authorization (completed by the subrecipient)")
    f.text("Budget_Total", "Total subaward amount requested, all years ($)", width=120)
    f.text("Period_Start", "Proposed start date", width=120)
    f.text("Period_End", "Proposed end date", width=120)
    f.signature("AOR_Sig", "Signature of authorized organizational representative")
    f.text("AOR_Nm", "Authorized official name")
    f.text("AOR_Ttl", "Authorized official title")
    f.text("Sign_Dt", "Date signed", width=120, tooltip=False)
    f.save()


def key_personnel():
    f = Form("test_key_personnel.pdf", "Key Personnel Information Sheet",
             "One sheet per senior/key person, kept with the application file by the department.")
    f.section("1. Person")
    f.text("F01", "Full name")
    f.text("F02", "Position or rank")
    f.text("F03", "Department")
    f.text("F04", "Organization")
    f.text("F05", "Email")
    f.text("F06", "Telephone")
    f.text("F07", "eRA Commons ID")
    f.text("F08", "ORCID iD")
    f.section("2. This application")
    f.text("F09", "Application title", width=330)
    f.text("F10", "Opportunity number")
    f.text("F11", "Role on project")
    f.text("F12", "Calendar months, year 1", width=80)
    f.text("F13", "Research security training completed on (date)", width=120)
    f.text("F14", "Department chair (name)")
    f.signature("F15", "Signature")
    f.text("F16", "Date", width=120)
    f.save()


def institution_sheet():
    f = Form("test_institution_sheet.pdf", "Applicant Institution Information Sheet",
             "Prepared by the applicant's sponsored programs office for every proposal package.")
    f.section("Applicant organization")
    f.text("org_name", "Legal name of applicant organization")
    f.text("org_uei", "UEI")
    f.text("org_ein", "EIN / TIN")
    f.text("org_ipf", "eRA Commons institutional profile (IPF) number")
    f.text("org_street", "Address")
    f.text("org_city", "City", width=150)
    f.text("org_state", "State", width=50)
    f.text("org_zip", "Postal code", width=80)
    f.text("org_cd", "Congressional district of applicant", width=80)
    f.section("Officials")
    f.text("aor_name", "Signing official")
    f.text("aor_title", "Signing official's title")
    f.text("aor_email", "Signing official's email")
    f.text("aor_phone", "Signing official's phone")
    f.text("sps_name", "Sponsored programs contact")
    f.text("sps_email", "Sponsored programs contact email")
    f.section("Rates and assurances")
    f.text("fa_pct", "F&A rate (%)", width=80)
    f.text("fa_base", "F&A base", width=80)
    f.text("fa_date", "Rate agreement date", width=120)
    f.text("fringe_pct", "Fringe benefit rate (%)", width=80)
    f.text("fwa", "Human subjects assurance number")
    f.text("olaw", "Animal welfare assurance number")
    f.yes_no("cs_yes", "cs_no", "Does the announcement require cost sharing?")
    f.text("sps_received", "Date received by SPS", width=120)
    f.save()


if __name__ == "__main__":
    subaward_commitment(); key_personnel(); institution_sheet()
    print("made:", ", ".join(p.name for p in sorted(HERE.glob("test_*.pdf"))))
