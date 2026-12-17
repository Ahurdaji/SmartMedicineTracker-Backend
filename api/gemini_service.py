"""
Gemini = the only source of medicine information (search by text in any language + scan by photo).
Interactions are NOT decided here: they come from DDInter (see interactions.py), matched by active ingredient.
"""
import json
import os

from google import genai
from google.genai import types

_client = None


def get_client():
    global _client
    if _client is None:
        api_key = os.environ.get('GEMINI_API_KEY')
        if not api_key:
            raise ValueError("GEMINI_API_KEY not set in environment")
        # short limit per call (GEMINI_TIMEOUT_SECONDS, default 15), so a stuck call cannot hold the app's request
        timeout = float(os.environ.get('GEMINI_TIMEOUT_SECONDS', 15))
        _client = genai.Client(api_key=api_key, http_options=types.HttpOptions(
            timeout=int(timeout * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),   # we retry ourselves in _generate_json
        ))
    return _client


def _models():
    return [
        os.environ.get('GEMINI_MODEL', 'gemini-3.5-flash-lite'),
        os.environ.get('GEMINI_FALLBACK_MODEL', 'gemini-3.8-flash'),
        os.environ.get('GEMINI_FALLBACK_MODEL_2', 'gemini-3.7-flash'),
    ]


def _generate_json(contents):
    """Ask Gemini (main model, then fallback) for a JSON answer and parse it."""
    client = get_client()
    config = types.GenerateContentConfig(response_mime_type='application/json', temperature=0)
    last_error = None
    import time
    models = _models()
    attempts = [(models[0], 0), (models[0], 1)] + [(m, 0) for m in models[1:]]   # main model twice, then fallbacks
    started = time.time()
    no_quota = set()
    for model, n in attempts:
        if time.time() - started > 35:          # keep the whole answer under the app's 60 s wait
            break
        if model in no_quota:                   # daily quota used up: retrying only wastes more quota
            continue
        if n:
            time.sleep(1.5)
        try:
            response = client.models.generate_content(model=model, contents=contents, config=config)
            text = (response.text or '').strip()
            if text.startswith("```"):
                text = text.split("```")[1]
                if text.startswith("json"):
                    text = text[4:]
            return json.loads(text.strip())
        except Exception as e:  # 503 overload, bad JSON, timeout ... -> try the next model
            import logging
            logging.getLogger('api').warning('Gemini %s failed: %s', model, str(e)[:200])
            last_error = e
            if getattr(e, 'code', None) == 429:
                no_quota.add(model)
    raise last_error or TimeoutError('Gemini did not answer in time')


LANG_NAMES = {'en': 'English', 'tr': 'Turkish', 'ar': 'Arabic'}


def _language_rules(lang):
    language = LANG_NAMES.get(lang, 'English')
    script = {
        'ar': 'Write "name" in Arabic letters the way Arab pharmacies write it (e.g. "بانادول", "أوغمنتين").',
        'tr': 'Write "name" the way it is sold in Turkey (brand names keep their Latin spelling).',
        'en': 'Write "name" in English.',
    }.get(lang, 'Write "name" in English.')
    return f"""
The app user reads {language}. Everything the user sees must be in {language}:
- "name", "active_ingredients_display", "strength", "form" and "description" in {language}.
  {script}
  "active_ingredients_display" = the same substances as "active_ingredients", translated to {language}
  (e.g. Arabic "باراسيتامول", Turkish "parasetamol").
- ONLY "active_ingredients" stays in English (it is used internally for the interaction database)."""


# Shared rules so text search and photo scan describe medicines the same way.
_INGREDIENT_RULES = """
- "active_ingredients" is a LIST with one item per active substance, written as the standard
  English generic name in lowercase WITH its strength/dosage (e.g. "acetaminophen 500mg", "caffeine 65mg"),
  the way drug-interaction databases (DrugBank / DDInter) write it.
  Use these names: "acetaminophen" (not paracetamol), "salbutamol" (not albuterol),
  "acetylsalicylic acid" (not aspirin), "clavulanic acid" (not potassium clavulanate).
  Drop salt words when the base drug is the usual name ("amlodipine", not "amlodipine besylate").
- "active_ingredients_display" mirrors "active_ingredients" but translated to the user's language,
  also including the strength for each substance (e.g. Arabic: "باراسيتامول 500mg + كافيين 65mg").
- Combination products list every active substance with its dose (e.g. Augmentin -> ["amoxicillin 500mg", "clavulanic acid 125mg"]).
- The name in Arabic or Turkish must be translated / transliterated to the name used on the package in Latin letters.
- Never invent a medicine. If you are not sure it is a real medicine, leave it out."""


def search_medicines(query: str, lang: str = 'en') -> list:
    """Typed search in any language (Arabic / Turkish / English, misspellings ok) -> up to 5 medicines."""
    language = LANG_NAMES.get(lang, 'English')
    prompt = f"""You are a pharmacist assistant. A user typed this medicine search (any language, may be misspelled):
"{query}"

Return ONLY a JSON array (max 5 items, best match first) of real medicines that match it.
Each item:
{{
  "name": "brand or generic name, no dosage",
  "active_ingredients": ["english generic names"],
  "active_ingredients_display": ["same substances in the user's language"],
  "strength": "most common strength, e.g. 500 mg, or null",
  "form": "tablet / capsule / syrup / injection / cream / ... or null",
  "description": "one short sentence: what it is used for",
  "usage": "2-3 sentences: what conditions or symptoms this medicine treats",
  "how_to_use": "1-2 sentences: typical dosage and how to take it (with food, timing, etc.)",
  "composition": "full composition list in {language}: every active substance with its amount per unit, plus key excipients if known (e.g. 'Ferrous fumarate 100mg, Microcrystalline cellulose, Magnesium stearate'). Null if unknown."
}}
Rules:{_INGREDIENT_RULES}{_language_rules(lang)}
- The search text may be misspelled or written phonetically in Arabic/Turkish letters
  (e.g. "بندول" = Panadol, "اسبرين" = Aspirin, "parasetamol" = Paracetamol): find what the user meant.
- If the query is an active ingredient (e.g. "ibuprofen"), return that generic plus a few well-known brands.
- If nothing matches, return [].
Return ONLY the JSON array."""
    data = _generate_json(prompt)
    if isinstance(data, dict):
        data = data.get('results') or data.get('medicines') or [data]
    return [d for d in data if isinstance(d, dict) and (d.get('name') or '').strip()][:5]


def identify_medicine_from_image(image_bytes: bytes, mime_type: str = 'image/jpeg', lang: str = 'en') -> dict:
    """Photo of a medicine box (Arabic / Turkish / English) -> one medicine."""
    language = LANG_NAMES.get(lang, 'English')
    prompt = f"""You are a pharmacist assistant. Look at this medicine package image.
Ignore manufacturer, batch numbers, expiry dates, barcode and instructions.

Return ONLY this JSON:
{{
  "name": "the medicine name, no dosage; exactly "unknown" if you cannot identify it",
  "active_ingredients": ["english generic names"],
  "active_ingredients_display": ["same substances in the user's language"],
  "strength": "strength printed on the box, or null",
  "form": "tablet / capsule / syrup / ... or null",
  "description": "one short sentence: what it is used for",
  "usage": "2-3 sentences: what conditions or symptoms this medicine treats",
  "how_to_use": "1-2 sentences: typical dosage and how to take it (with food, timing, etc.)",
  "composition": "full composition list in {language}: every active substance with its amount per unit, plus key excipients if known. Null if unknown.",
  "confidence": "high" or "medium" or "low"
}}
Rules:{_INGREDIENT_RULES}{_language_rules(lang)}"""
    contents = [types.Content(parts=[
        types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
        types.Part.from_text(text=prompt),
    ])]
    data = _generate_json(contents)
    if isinstance(data, list):
        data = data[0] if data else {}
    return data


def identify_medicine(medicine_name: str, lang: str = 'en') -> dict:
    """Text scanned from a box -> one medicine (best match of search_medicines)."""
    results = search_medicines(medicine_name, lang)
    if not results:
        return {'name': 'unknown', 'active_ingredients': [], 'confidence': 'low'}
    best = dict(results[0])
    best.setdefault('confidence', 'medium')
    return best


def find_related_ingredient(ingredient: str, ddinter_names: list):
    """The interaction database has no data for `ingredient`. Ask for substances whose interactions are
    essentially the same (enantiomer, racemate, prodrug, metabolite, salt, extremely close analog),
    then keep the first one that really is in the database. Small prompt, so it does not eat the quota.
    Returns (name or None, reason)."""
    prompt = f"""You are a clinical pharmacist. A drug-interaction database has no entry for "{ingredient}".
List up to 3 substances (standard English generic names, lowercase, US names like DrugBank) whose drug
interactions are expected to be essentially the SAME as "{ingredient}": the same molecule in another form
(enantiomer, racemate, prodrug, active metabolite, salt or ester) or an extremely close analog with the same
mechanism. Best first. If nothing is that close, return an empty list. Do not list loosely related drugs.

Return ONLY this JSON: {{"related": ["..."], "reason": "one short English sentence"}}"""
    data = _generate_json(prompt)
    if isinstance(data, list):
        data = {'related': data}
    from .interactions import normalize_ingredient
    known = set(ddinter_names)
    for name in data.get('related') or []:
        name = normalize_ingredient(str(name))       # same spelling rules as everywhere else
        if name in known and name != ingredient.lower():
            return name, data.get('reason')
    return None, data.get('reason')
