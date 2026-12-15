"""Drug-drug interaction lookup using the DDInter data in the Drug_Interactions table."""
import re

from .models import DrugInteraction

# Drug_Interactions is filled by `python manage.py import_ddinter <folder>`:
# names are lowercase, drug_a < drug_b, severity is High / Medium / Low.
RANK = {'Low': 1, 'Medium': 2, 'High': 3}

# Common alternative names -> the name DDInter uses
SYNONYMS = {
    'aspirin': 'acetylsalicylic acid',
    'paracetamol': 'acetaminophen',
    'adrenaline': 'epinephrine',
    'noradrenaline': 'norepinephrine',
    'albuterol': 'salbutamol',          # this DDInter copy uses salbutamol
    'levalbuterol': 'levosalbutamol',
    'chlorphenamine': 'chlorpheniramine',
    'clavulanate': 'clavulanic acid',
    'potassium clavulanate': 'clavulanic acid',
    'vitamin c': 'ascorbic acid',
    'glibenclamide': 'glyburide',
    'paracetamol (acetaminophen)': 'acetaminophen',
}

# Salt / form words Gemini sometimes adds ("amlodipine besylate") - DDInter uses the base name
SALT_WORDS = {'maleate', 'hydrochloride', 'hcl', 'sodium', 'potassium', 'calcium', 'besylate', 'besilate',
              'mesylate', 'sulfate', 'sulphate', 'citrate', 'tartrate', 'succinate', 'fumarate',
              'phosphate', 'acetate', 'bromide', 'dihydrate', 'trometamol', 'tromethamine', 'monohydrate', 'trihydrate', 'magnesium'}

_known_names = None


def known_names():
    """All drug names that exist in DDInter (loaded once, lowercased)."""
    global _known_names
    if _known_names is None:
        names = set(DrugInteraction.objects.values_list('drug_a', flat=True).distinct())
        names.update(DrugInteraction.objects.values_list('drug_b', flat=True).distinct())
        _known_names = {n.lower() for n in names}
    return _known_names


def match_names(text, known):
    """Find DDInter drug names that appear as whole words inside a free-text field."""
    text = (text or '').lower()
    for alt, std in SYNONYMS.items():
        text = re.sub(r'\b' + re.escape(alt) + r'\b', std, text)
    found = {n for n in known if re.search(r'(?<![a-z])' + re.escape(n) + r'(?![a-z])', text)}
    return {n for n in found if not any(n != m and n in m for m in found)}


def ingredient_names(*texts):
    """Extract DDInter-known ingredient names from free text fields."""
    known = known_names()
    names = set()
    for text in texts:
        names |= match_names(text, known)
    return names


def find_interaction(ingredients_a, ingredients_b):
    """Return (severity, 'x + y') of the strongest DDInter match, or None."""
    best = None
    for a in ingredients_a:
        for b in ingredients_b:
            if a == b:
                continue
            first, second = sorted((a.lower(), b.lower()))
            row = (DrugInteraction.objects.filter(drug_a=first, drug_b=second).first()
                   or DrugInteraction.objects.filter(drug_a=second, drug_b=first).first())
            if row and row.severity in RANK and (best is None or RANK[row.severity] > RANK[best[0]]):
                best = (row.severity, f'{a} + {b}')
    return best


def normalize_ingredient(name):
    """One ingredient name from Gemini -> the DDInter spelling when we can find it (lowercase)."""
    text = (name or '').strip().lower()
    if not text:
        return ''
    known = known_names()
    if text in known:
        return text
    text = SYNONYMS.get(text, text)
    if text in known:
        return text
    base = ' '.join(w for w in text.split() if w not in SALT_WORDS)
    base = SYNONYMS.get(base, base)
    if base in known:
        return base
    for alt, std in SYNONYMS.items():          # a DDInter copy may use the other spelling
        if std == base and alt in known:
            return alt
    found = match_names(text, known)          # e.g. "amlodipine besylate" -> "amlodipine"
    if len(found) == 1:
        return next(iter(found))
    return base or text                        # not in DDInter: keep it, no interaction data for it


def normalize_ingredients(items):
    """List (or comma text) of ingredients -> unique DDInter-style names, order kept."""
    if isinstance(items, str):
        items = items.split(',')
    out = []
    for item in items or []:
        n = normalize_ingredient(str(item))
        if n and n not in out:
            out.append(n)
    return out


def medicine_ingredients(medicine):
    """DDInter names of a catalog medicine, from its ACTIVE INGREDIENTS only (never the brand name)."""
    return ingredient_names(medicine.active_ingredient)


# ─── Ingredients that are not in DDInter ─────────────────────────────────────
def related_ingredient(name):
    """DDInter name of a closely related ingredient (from Ingredient_Mapping, else asked to Gemini once).
    Returns (related_name or None, reason). Gemini's answer is only kept if it is a real DDInter name."""
    from .models import IngredientMapping
    row = IngredientMapping.objects.filter(ingredient=name).first()
    if row:
        return row.related, row.reason
    try:
        from .gemini_service import find_related_ingredient
        related, reason = find_related_ingredient(name, sorted(known_names()))
    except Exception:
        return None, None                     # Gemini busy: do not store, try again next time
    related = (related or '').strip().lower() or None
    if related and related not in known_names():
        related = None
    IngredientMapping.objects.create(ingredient=name[:200], related=related, reason=(reason or '')[:400] or None)
    return related, reason


def resolve_medicine(medicine):
    """Active ingredients of a catalog medicine, ready for DDInter.
    Returns (names, via, unverified):
      names      = DDInter names to check
      via        = {ddinter_name: original_ingredient} for ingredients replaced by a related one
      unverified = ingredients with no DDInter data at all"""
    known = known_names()
    names, via, unverified = set(), {}, []
    for raw in (medicine.active_ingredient or '').split(','):
        raw = raw.strip().lower()
        if not raw:
            continue
        n = normalize_ingredient(raw)
        if n in known:
            names.add(n)
            continue
        found = match_names(raw, known)       # older rows with long free text
        if found:
            names |= found
            continue
        rel, _ = related_ingredient(n)
        if rel:
            names.add(rel)
            via[rel] = n
        elif n not in unverified:
            unverified.append(n)
    return names, via, unverified


def check_medicines(med_a, med_b):
    """Strongest DDInter interaction between two medicines, or None.
    {'severity', 'a', 'b', 'via': [(original, related), ...]}"""
    names_a, via_a, _ = resolve_medicine(med_a)
    names_b, via_b, _ = resolve_medicine(med_b)
    result = find_interaction(names_a, names_b)
    if not result:
        return None
    sev, pair = result
    a, b = pair.split(' + ', 1)
    via = [(v[n], n) for n, v in ((a, via_a), (b, via_b)) if n in v]
    return {'severity': sev, 'a': a, 'b': b, 'via': via}
