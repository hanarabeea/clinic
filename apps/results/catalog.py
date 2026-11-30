"""The tests whose values the program understands (plan 15 §2.2): name, unit, normal range, and which request on a
prescription they answer ("CBC" → Hb, WBC, platelets).

The ranges are the usual adult ones for women (the clinic is OB/GYN), with a pregnancy range where it differs (Hb,
TSH, fasting sugar); they flag a value, they never decide anything. **A doctor of the clinic should review them
before go-live**; extend this table rather than hard-coding a range elsewhere. A request the table does not know
gets one free result (text, number or an attachment), never a flag.
"""

from dataclasses import dataclass, field
from decimal import Decimal


@dataclass(frozen=True)
class Test:
    key: str
    name: str
    unit: str = ""
    low: Decimal | None = None
    high: Decimal | None = None
    pregnancy_low: Decimal | None = None
    pregnancy_high: Decimal | None = None
    # qualitative tests: the answers offered, and the ones that are abnormal
    choices: tuple = ()
    abnormal: tuple = ()

    @property
    def qualitative(self) -> bool:
        return bool(self.choices)

    def range(self, pregnant: bool = False) -> tuple[Decimal | None, Decimal | None]:
        if pregnant and (self.pregnancy_low is not None or self.pregnancy_high is not None):
            return self.pregnancy_low, self.pregnancy_high
        return self.low, self.high


D = Decimal
POS_NEG = ("Negative", "Positive")
URINE = ("Negative", "Trace", "+", "++", "+++")

TESTS = {t.key: t for t in (
    Test("hb", "Hemoglobin", "g/dL", D("12"), D("16"), pregnancy_low=D("11"), pregnancy_high=D("16")),
    Test("wbc", "WBC", "×10³/µL", D("4"), D("11")),
    Test("plt", "Platelets", "×10³/µL", D("150"), D("400")),
    Test("esr", "ESR", "mm/hr", None, D("20")),
    Test("crp", "CRP", "mg/L", None, D("5")),
    Test("fbs", "Fasting blood sugar", "mg/dL", D("70"), D("100"), pregnancy_low=D("60"), pregnancy_high=D("91")),
    Test("ppbs", "2h post-prandial sugar", "mg/dL", None, D("140"), pregnancy_high=D("120")),
    Test("rbs", "Random blood sugar", "mg/dL", D("70"), D("140")),
    Test("hba1c", "HbA1c", "%", None, D("5.7")),
    Test("ogtt_0", "OGTT fasting", "mg/dL", None, D("91")),
    Test("ogtt_1h", "OGTT 1 hour", "mg/dL", None, D("179")),
    Test("ogtt_2h", "OGTT 2 hours", "mg/dL", None, D("152")),
    Test("chol", "Total cholesterol", "mg/dL", None, D("200")),
    Test("tg", "Triglycerides", "mg/dL", None, D("150")),
    Test("ldl", "LDL", "mg/dL", None, D("130")),
    Test("hdl", "HDL", "mg/dL", D("40"), None),
    Test("alt", "ALT", "U/L", None, D("35")),
    Test("ast", "AST", "U/L", None, D("35")),
    Test("urea", "Urea", "mg/dL", D("15"), D("45")),
    Test("creat", "Creatinine", "mg/dL", D("0.5"), D("1.1")),
    Test("uric", "Uric acid", "mg/dL", D("2.5"), D("6")),
    Test("tsh", "TSH", "mIU/L", D("0.4"), D("4"), pregnancy_low=D("0.1"), pregnancy_high=D("3")),
    Test("ft4", "Free T4", "ng/dL", D("0.8"), D("1.8")),
    Test("vitd", "Vitamin D (25-OH)", "ng/mL", D("30"), D("100")),
    Test("b12", "Vitamin B12", "pg/mL", D("200"), D("900")),
    Test("ferritin", "Ferritin", "ng/mL", D("15"), D("150")),
    Test("prolactin", "Prolactin", "ng/mL", D("4.8"), D("23.3")),
    Test("fsh", "FSH", "mIU/mL", D("3.5"), D("12.5")),
    Test("lh", "LH", "mIU/mL", D("2.4"), D("12.6")),
    Test("amh", "AMH", "ng/mL", D("1"), D("4")),
    Test("bhcg", "β-hCG", "mIU/mL"),
    Test("inr", "INR", "", D("0.8"), D("1.2")),
    Test("blood_group", "Blood group & Rh", choices=("A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")),
    Test("urine_protein", "Urine protein", choices=URINE, abnormal=URINE[2:]),
    Test("urine_sugar", "Urine sugar", choices=URINE, abnormal=URINE[2:]),
    Test("urine_pus", "Urine pus cells", "/HPF", None, D("5")),
    Test("hbsag", "HBsAg", choices=POS_NEG, abnormal=("Positive",)),
    Test("hcv", "HCV Ab", choices=POS_NEG, abnormal=("Positive",)),
    Test("hiv", "HIV Ab", choices=POS_NEG, abnormal=("Positive",)),
    Test("toxo_igm", "Toxoplasma IgM", choices=POS_NEG, abnormal=("Positive",)),
    Test("rubella_igg", "Rubella IgG", choices=POS_NEG, abnormal=("Negative",)),  # negative = not immune
    Test("gbs", "GBS swab", choices=POS_NEG, abnormal=("Positive",)),
    Test("pap", "Pap smear", choices=("NILM", "ASC-US", "LSIL", "HSIL", "Other"), abnormal=("ASC-US", "LSIL", "HSIL")),
)}  # fmt: skip


@dataclass(frozen=True)
class Panel:
    """A request as written on a prescription and the tests it is answered with."""

    starts: tuple  # lower-case starts of the request name ("cbc", "fbs")
    tests: tuple = field(default=())


PANELS = (
    Panel(("cbc",), ("hb", "wbc", "plt")),
    Panel(("esr",), ("esr",)),
    Panel(("crp",), ("crp",)),
    Panel(("fbs",), ("fbs",)),
    Panel(("ppbs",), ("ppbs",)),
    Panel(("rbs",), ("rbs",)),
    Panel(("hba1c",), ("hba1c",)),
    Panel(("ogtt", "gtt", "منحنى"), ("ogtt_0", "ogtt_1h", "ogtt_2h")),
    Panel(("lipid",), ("chol", "tg", "ldl", "hdl")),
    Panel(("liver",), ("alt", "ast")),
    Panel(("kidney",), ("urea", "creat")),
    Panel(("serum uric",), ("uric",)),
    Panel(("tsh",), ("tsh",)),
    Panel(("free t3", "free t4"), ("ft4",)),
    Panel(("vitamin d",), ("vitd",)),
    Panel(("vitamin b12",), ("b12",)),
    Panel(("serum ferritin",), ("ferritin",)),
    Panel(("prolactin",), ("prolactin",)),
    Panel(("fsh",), ("fsh", "lh")),
    Panel(("amh",), ("amh",)),
    Panel(("pregnancy test",), ("bhcg",)),
    Panel(("pt, ptt", "pt,", "inr"), ("inr",)),
    Panel(("blood group",), ("blood_group",)),
    Panel(("urine analysis",), ("urine_protein", "urine_sugar", "urine_pus")),
    Panel(("hbsag",), ("hbsag",)),
    Panel(("hcv",), ("hcv",)),
    Panel(("hiv",), ("hiv",)),
    Panel(("toxoplasma",), ("toxo_igm",)),
    Panel(("rubella",), ("rubella_igg",)),
    Panel(("gbs",), ("gbs",)),
    Panel(("pap",), ("pap",)),
)


def tests_for_request(name: str) -> tuple:
    """The catalog tests a request is answered with; () = a free result."""
    low = (name or "").strip().lower()
    for panel in PANELS:
        if any(low.startswith(s) for s in panel.starts):
            return panel.tests
    return ()


def flag(test: Test, value_num=None, value_text="", pregnant=False) -> str:
    """ "low" / "high" / "abnormal" / "" (normal or nothing to compare with)."""
    if test.qualitative:
        return "abnormal" if value_text in test.abnormal else ""
    if value_num is None:
        return ""
    low, high = test.range(pregnant)
    if low is not None and value_num < low:
        return "low"
    if high is not None and value_num > high:
        return "high"
    return ""
