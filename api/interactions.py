"""Drug-drug interaction lookup using the DDInter data in the Drug_Interactions table."""
import re

from .models import DrugInteraction

RANK = {'Low': 1, 'Medium': 2, 'High': 3}

# Common alternative names -> the name DDInter uses
SYNONYMS = {
    'aspirin': 'acetylsalicylic acid',
    'paracetamol': 'acetaminophen',
    'adrenaline': 'epinephrine',
    'noradrenaline': 'norepinephrine',
    'salbutamol': 'albuterol',
}


_known_names = None


def known_names():
    """All drug names that exist in DDInter (loaded once)."""
    global _known_names
    if _known_names is None:
        names = set(DrugInteraction.objects.values_list('drug_a', flat=True).distinct())
        names.update(DrugInteraction.objects.values_list('drug_b', flat=True).distinct())
        _known_names = names
    return _known_names


def match_names(text, known):
    """Find the DDInter drug names that appear as whole words inside a free-text ingredient field."""
    text = (text or '').lower()
    for alt, std in SYNONYMS.items():
        text = re.sub(r'\b' + re.escape(alt) + r'\b', std, text)
    found = {n for n in known if n in text and re.search(r'(?<![a-z])' + re.escape(n) + r'(?![a-z])', text)}
    # drop a name that is only part of a longer matched name
    return {n for n in found if not any(n != m and n in m for m in found)}


def ingredient_names(*texts):
    """'Warfarin sodium vitamin K antagonist ...' -> {'warfarin'} (names as DDInter writes them)."""
    known = known_names()
    names = set()
    for text in texts:
        names |= match_names(text, known)
    return names


def find_interaction(ingredients_a, ingredients_b):
    """Return (severity, 'x + y') of the strongest DDInter match between two sets of names, or None."""
    best = None
    for a in ingredients_a:
        for b in ingredients_b:
            if a == b:
                continue
            first, second = sorted((a, b))
            row = DrugInteraction.objects.filter(drug_a=first, drug_b=second).first()
            if row and (best is None or RANK[row.severity] > RANK[best[0]]):
                best = (row.severity, f'{first} + {second}')
    return best
