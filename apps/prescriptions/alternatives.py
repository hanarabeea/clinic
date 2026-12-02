"""Alternatives to a medicine (docs/plan/16 phase 30): other products in the catalog with the same active ingredients,
for when the pharmacy doesn't have it. Nothing is ever substituted by itself: the doctor presses "بدّل".

- exact equivalent: the same ingredients (salt included), the same strength and the same form;
- needs clinical judgement: the same active ingredients but another strength, another form, another salt
  ("diclofenac potassium" vs "sodium"), or a strength the catalog doesn't state; each difference is named.

The ingredient list comes from `Drug.generic_name`; strength from `Drug.strength`, else read from the product name
("AUGMENTIN 1 GM 14 TAB" → 1000 mg). The Egyptian catalog has no route of administration: the form stands for it.
"""

import re
from dataclasses import dataclass

from django.db.models import Q

from .models import Drug

SEPARATORS = re.compile(r"\s*(?:\+|&|/|,|\band\b|،)\s*", re.IGNORECASE)
SALTS = {
    "sodium", "potassium", "hydrochloride", "hcl", "hyclate", "monohydrate", "trihydrate", "dihydrate", "sulphate",
    "sulfate", "maleate", "mesylate", "besylate", "citrate", "phosphate", "acetate", "tartrate", "calcium",
    "magnesium", "fumarate", "succinate", "bromide", "chloride",
}  # fmt: skip
UNITS = {"mg": 1.0, "g": 1000.0, "gm": 1000.0, "gram": 1000.0, "mcg": 0.001, "ug": 0.001, "iu": None, "%": None,
         "ml": None, "mg/ml": None, "mg/5ml": None}  # fmt: skip
STRENGTH = re.compile(r"(\d+(?:\.\d+)?)\s*(mg/5\s*ml|mg/ml|mcg|ug|mg|gm|g|gram|iu|ml|%)(?![a-z])", re.IGNORECASE)


def ingredients(generic_name: str) -> tuple:
    text = re.sub(r"\([^)]*\)", " ", generic_name or "")  # "PARACETAMOL(ACETAMINOPHEN)": the other name in brackets
    parts = [" ".join(p.lower().split()) for p in SEPARATORS.split(text) if p.strip()]
    return tuple(sorted(p for p in parts if p))


def base_ingredients(generic_name: str) -> tuple:
    """Without the salt: "diclofenac potassium" and "diclofenac sodium" are the same active moiety."""
    out = []
    for part in ingredients(generic_name):
        words = [w for w in part.split() if w not in SALTS]
        out.append(" ".join(words) or part)
    return tuple(sorted(out))


def strength(drug) -> tuple:
    """((amount in mg or the raw amount, unit), ...) from the strength field, else the product name; () unknown."""
    text = (drug.strength or "") or (drug.name or "")
    found = []
    for amount, unit in STRENGTH.findall(text.lower()):
        unit = unit.replace(" ", "")
        factor = UNITS.get(unit)
        value = float(amount) * factor if factor else float(amount)
        found.append((round(value, 4), "mg" if factor else unit))
    return tuple(found)


@dataclass
class Alternative:
    drug: Drug
    exact: bool
    differences: list  # short Arabic notes ("تركيز مختلف"...)


def alternatives(drug, limit=25) -> list[Alternative]:
    if drug is None or not drug.generic_name:
        return []
    base = base_ingredients(drug.generic_name)
    exact_ing = ingredients(drug.generic_name)
    first = base[0].split()[0] if base else ""
    if not first:
        return []
    # narrow in the database by the first ingredient word, then compare exactly in Python
    candidates = (
        Drug.objects.filter(organization=drug.organization, is_active=True)
        .filter(Q(generic_name__icontains=first))
        .exclude(pk=drug.pk)
        .order_by("-usage_count", "name")[:400]
    )
    mine = strength(drug)
    out = []
    for other in candidates:
        if base_ingredients(other.generic_name) != base:
            continue
        diff = []
        if ingredients(other.generic_name) != exact_ing:
            diff.append("ملح مختلف")
        theirs = strength(other)
        if not mine or not theirs:
            diff.append("التركيز مش مكتوب")
        elif theirs != mine:
            diff.append("تركيز مختلف")
        if (other.form or "") != (drug.form or ""):
            diff.append("شكل مختلف" + (f" ({other.form})" if other.form else ""))
        out.append(Alternative(other, not diff, diff))
    # "(N/A)" in the source's product name: listed, but last
    out.sort(key=lambda a: (not a.exact, "(n/a)" in a.drug.name.lower(), -a.drug.usage_count, a.drug.name))
    return out[:limit]
