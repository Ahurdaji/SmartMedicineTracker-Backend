"""
Checks for register and profile update: name, email, phone and password.

Every problem is returned as {"code": ..., "message": ...}.
- "code" never changes, so the app can show its own Arabic / English / Turkish text.
- "message" is a ready-to-show English sentence.
"""
import re

# ── Phone numbers ─────────────────────────────────────────
# Country code -> (country, allowed digit counts WITHOUT the country code
# and WITHOUT the leading 0).
# Example: Turkey +90 5313792686 -> 10 digits.
PHONE_RULES = {
    '+90':  ('Turkey', (10,)),
    '+963': ('Syria', (9,)),
    '+962': ('Jordan', (9,)),
    '+961': ('Lebanon', (7, 8)),
    '+970': ('Palestine', (9,)),
    '+972': ('Palestine / Israel', (9,)),
    '+964': ('Iraq', (10,)),
    '+966': ('Saudi Arabia', (9,)),
    '+971': ('United Arab Emirates', (9,)),
    '+974': ('Qatar', (8,)),
    '+965': ('Kuwait', (8,)),
    '+973': ('Bahrain', (8,)),
    '+968': ('Oman', (8,)),
    '+967': ('Yemen', (9,)),
    '+20':  ('Egypt', (10,)),
    '+212': ('Morocco', (9,)),
    '+213': ('Algeria', (9,)),
    '+216': ('Tunisia', (8,)),
    '+218': ('Libya', (9,)),
    '+249': ('Sudan', (9,)),
    '+98':  ('Iran', (10,)),
    '+49':  ('Germany', (10, 11)),
    '+44':  ('United Kingdom', (10,)),
    '+33':  ('France', (9,)),
    '+31':  ('Netherlands', (9,)),
    '+46':  ('Sweden', (7, 8, 9)),
    '+1':   ('USA / Canada', (10,)),
}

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
