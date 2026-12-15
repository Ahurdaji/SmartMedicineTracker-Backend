"""
Checks for register and profile update: name, email, phone and password.

Every problem is returned as {"code": ..., "message": ...}.
- "code" never changes, so the app can show its own Arabic / English / Turkish text.
- "message" is a ready-to-show English sentence.
"""
import re

# ── Phone numbers ─────────────────────────────────────────
# One entry per country, used by the phone check below AND by GET /api/countries/
# (the country picker in the app).
#   iso      : 2-letter country code (the flag is made from it)
#   dial     : the country calling code
#   masks    : how to group the digits, one mask per allowed length.
#              Each X is one digit. The number is WITHOUT the country code
#              and WITHOUT the leading 0.  Turkey: 531 379 26 86 -> "XXX XXX XX XX"
COUNTRIES = [
    # iso, dial,  English,                Arabic,                 Turkish,                    masks
    ('TR', '+90',  'Turkey',               'تركيا',                'Türkiye',                  ['XXX XXX XX XX']),
    ('SY', '+963', 'Syria',                'سوريا',                'Suriye',                   ['XXX XXX XXX']),
    ('JO', '+962', 'Jordan',               'الأردن',               'Ürdün',                    ['X XXXX XXXX']),
    ('LB', '+961', 'Lebanon',              'لبنان',                'Lübnan',                   ['X XXX XXX', 'XX XXX XXX']),
    ('PS', '+970', 'Palestine',            'فلسطين',               'Filistin',                 ['XXX XXX XXX']),
    ('IQ', '+964', 'Iraq',                 'العراق',               'Irak',                     ['XXX XXX XXXX']),
    ('SA', '+966', 'Saudi Arabia',         'السعودية',             'Suudi Arabistan',          ['XX XXX XXXX']),
    ('AE', '+971', 'United Arab Emirates', 'الإمارات',             'Birleşik Arap Emirlikleri', ['XX XXX XXXX']),
    ('QA', '+974', 'Qatar',                'قطر',                  'Katar',                    ['XXXX XXXX']),
    ('KW', '+965', 'Kuwait',               'الكويت',               'Kuveyt',                   ['XXXX XXXX']),
    ('BH', '+973', 'Bahrain',              'البحرين',              'Bahreyn',                  ['XXXX XXXX']),
    ('OM', '+968', 'Oman',                 'عُمان',                'Umman',                    ['XXXX XXXX']),
    ('YE', '+967', 'Yemen',                'اليمن',                'Yemen',                    ['XXX XXX XXX']),
    ('EG', '+20',  'Egypt',                'مصر',                  'Mısır',                    ['XXX XXX XXXX']),
    ('LY', '+218', 'Libya',                'ليبيا',                'Libya',                    ['XX XXX XXXX']),
    ('TN', '+216', 'Tunisia',              'تونس',                 'Tunus',                    ['XX XXX XXX']),
    ('DZ', '+213', 'Algeria',              'الجزائر',              'Cezayir',                  ['XXX XX XX XX']),
    ('MA', '+212', 'Morocco',              'المغرب',               'Fas',                      ['XXX XXX XXX']),
    ('SD', '+249', 'Sudan',                'السودان',              'Sudan',                    ['XX XXX XXXX']),
    ('IR', '+98',  'Iran',                 'إيران',                'İran',                     ['XXX XXX XXXX']),
    ('IL', '+972', 'Israel',               'إسرائيل',              'İsrail',                   ['XX XXX XXXX']),
    ('DE', '+49',  'Germany',              'ألمانيا',              'Almanya',                  ['XXX XXXXXXX', 'XXX XXXXXXXX']),
    ('GB', '+44',  'United Kingdom',       'المملكة المتحدة',      'Birleşik Krallık',         ['XXXX XXXXXX']),
    ('FR', '+33',  'France',               'فرنسا',                'Fransa',                   ['X XX XX XX XX']),
    ('NL', '+31',  'Netherlands',          'هولندا',               'Hollanda',                 ['X XXXX XXXX']),
    ('SE', '+46',  'Sweden',               'السويد',               'İsveç',                    ['XX XXX XX', 'XX XXX XXX', 'XX XXX XX XX']),
    ('US', '+1',   'United States',        'الولايات المتحدة',     'Amerika Birleşik Devletleri', ['XXX XXX XXXX']),
    ('CA', '+1',   'Canada',               'كندا',                 'Kanada',                   ['XXX XXX XXXX']),
]


def _flag(iso):
    """'TR' -> 🇹🇷"""
    return ''.join(chr(0x1F1E6 + ord(ch) - ord('A')) for ch in iso.upper())


def countries_list():
    """The list GET /api/countries/ returns."""
    return [{
        'iso': iso,
        'flag': _flag(iso),
        'dial_code': dial,
        'name_en': en,
        'name_ar': ar,
        'name_tr': tr,
        'digits': [m.count('X') for m in masks],
        'masks': masks,
    } for iso, dial, en, ar, tr, masks in COUNTRIES]


# Dial code -> (country name, allowed digit counts). Built from COUNTRIES,
# so the check and the picker can never disagree. (+1 = USA and Canada.)
PHONE_RULES = {}
for _iso, _dial, _en, _ar, _tr, _masks in COUNTRIES:
    _name, _lengths = PHONE_RULES.get(_dial, (None, ()))
    PHONE_RULES[_dial] = (
        _en if _name is None else f'{_name} / {_en}',
        tuple(sorted(set(_lengths) | {m.count('X') for m in _masks})),
    )

NAME_MAX = 100
EMAIL_MAX = 150
PASSWORD_MIN = 8
PASSWORD_MAX = 128

EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def _err(code, message):
    return {'code': code, 'message': message}


def clean_name(value):
    """Returns (name, errors). The name is kept exactly as typed, only the
    spaces at the start and end are removed."""
    name = (value or '').strip()
    if not name:
        return name, [_err('name_required', 'Full name is required.')]
    if len(name) > NAME_MAX:
        return name, [_err('name_too_long', f'Full name must be at most {NAME_MAX} characters.')]
    return name, []


def clean_email(value):
    email = (value or '').strip().lower()
    if not email:
        return email, [_err('email_required', 'Email is required.')]
    if len(email) > EMAIL_MAX or not EMAIL_RE.match(email):
        return email, [_err('email_invalid', 'Enter a valid email address, like name@example.com.')]
    return email, []


def clean_phone(country_code, number):
    """Returns (country_code, digits, errors).
    Both empty -> no phone (the phone is optional)."""
    code = (country_code or '').strip().replace(' ', '')
    raw = (number or '').strip()

    if not code and not raw:
        return None, None, []

    if code and not code.startswith('+'):
        code = '+' + code
    if not code:
        return None, None, [_err('phone_country_code_required', 'Choose a country code for the phone number.')]
    if code not in PHONE_RULES:
        return None, None, [_err('phone_country_code_unsupported', f'Country code {code} is not supported.')]
    if not raw:
        return None, None, [_err('phone_number_required', 'Enter the phone number, or remove the country code.')]

    # Allow spaces, dashes, dots and brackets, e.g. "531 379 26 86"
    digits = re.sub(r'[\s\-\.\(\)]', '', raw)
    if not digits.isdigit():
        return None, None, [_err('phone_number_invalid', 'The phone number can only contain digits.')]

    country, lengths = PHONE_RULES[code]
    # People often type the local leading 0 (0531...): drop it.
    if digits.startswith('0') and len(digits) - 1 in lengths:
        digits = digits[1:]

    if len(digits) not in lengths:
        expected = ' or '.join(str(n) for n in lengths)
        return None, None, [_err(
            'phone_number_wrong_length',
            f'A phone number for {country} ({code}) must have {expected} digits, without the country code.'
        )]
    return code, digits, []


def check_password(password, name='', email=''):
    """Returns a list of every rule the password breaks (empty list = OK)."""
    password = password or ''
    if not password:
        return [_err('password_required', 'Password is required.')]

    errors = []
    if len(password) < PASSWORD_MIN:
        errors.append(_err('password_too_short', f'Password must be at least {PASSWORD_MIN} characters.'))
    if len(password) > PASSWORD_MAX:
        errors.append(_err('password_too_long', f'Password must be at most {PASSWORD_MAX} characters.'))
    if not any(ch.isalpha() for ch in password):
        errors.append(_err('password_no_letter', 'Password must contain at least one letter.'))
    if not any(ch.isdigit() for ch in password):
        errors.append(_err('password_no_digit', 'Password must contain at least one number.'))
    if any(ch.isspace() for ch in password):
        errors.append(_err('password_has_space', 'Password cannot contain spaces.'))

    lowered = password.lower()
    email_user = (email or '').split('@')[0].lower()
    if (email_user and len(email_user) >= 4 and email_user in lowered) or \
            (name and lowered == name.replace(' ', '').lower()):
        errors.append(_err('password_too_similar', 'Password cannot be your name or email.'))
    return errors


def error_response_body(errors):
    """errors: {"field": [ {code, message}, ... ]} -> the JSON the API returns.
    "error" keeps the old format (one text) so older app versions still work."""
    first = next(iter(errors.values()))[0]['message']
    return {'error': first, 'errors': errors}
