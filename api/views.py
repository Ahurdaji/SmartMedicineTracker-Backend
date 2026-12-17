from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from rest_framework import status
from django.contrib.auth.models import User
from django.contrib.auth.hashers import make_password, check_password
from django.db import connection, transaction
from rest_framework_simplejwt.tokens import RefreshToken
from .models import Medicine, UserMedicine, MedicineSchedule, DeviceToken, DoseLog, UserChronicDisease, UserDrugAllergy, UserSafetyProfile
from .serializers import *
from .interactions import ingredient_names, find_interaction, normalize_ingredients, medicine_ingredients, resolve_medicine, check_medicines
from .validators import (clean_name, clean_email, clean_phone, countries_list,
                         check_password as validate_password_rules, error_response_body)
from .models import PasswordResetCode
import logging
from django.core.cache import cache

log = logging.getLogger('api')
GEMINI_CACHE_SECONDS = 60 * 60 * 24 * 30   # remember each Gemini answer for 30 days


def _request_lang(request):
    """App language from the Accept-Language header the app sends (en / tr / ar)."""
    lang = (request.META.get('HTTP_ACCEPT_LANGUAGE') or 'en')[:2].lower()
    return lang if lang in ('en', 'tr', 'ar') else 'en'


def _display(med, item):
    """Catalog row for ids + internal English ingredients; what the user SEES comes from Gemini in their language."""
    data = MedicineSerializer(med).data
    shown = item.get('active_ingredients_display') or item.get('active_ingredients') or []
    if isinstance(shown, str):
        shown = [shown]
    data['name'] = (item.get('name') or med.name).strip()
    data['active_ingredient'] = ', '.join(str(x).strip() for x in shown if str(x).strip()) or med.active_ingredient
    for f in ('strength', 'form', 'description'):
        if item.get(f):
            data[f] = item[f]
    return data


# ─── Interaction texts in the app language ──────────────
_TXT = {
    'pair': {'en': 'Interaction between {a} and {b} (DDInter data).',
             'ar': 'تضارب بين {a} و {b} (بيانات DDInter).',
             'tr': '{a} ile {b} arasında etkileşim (DDInter verisi).'},
    'via': {'en': ' Note: {orig} is not in DDInter, so this is based on the closely related ingredient {rel}.',
            'ar': ' ملاحظة: مادة {orig} غير موجودة في DDInter، لذلك هذا التضارب مبني على مادة قريبة منها هي {rel}.',
            'tr': ' Not: {orig} DDInter\'da yok; bu sonuç ona çok yakın olan {rel} maddesine dayanıyor.'},
    'unverified': {'en': 'There is no verified interaction information for {items} in {name}. Please ask your pharmacist before taking it with your other medicines.',
                   'ar': 'لا توجد معلومات تضارب موثّقة للمادة {items} في {name}. يرجى استشارة الصيدلي قبل تناوله مع أدويتك الأخرى.',
                   'tr': '{name} içindeki {items} için doğrulanmış etkileşim bilgisi yok. Diğer ilaçlarınızla birlikte kullanmadan önce eczacınıza danışın.'},
}


def _txt(key, lang, **kw):
    return _TXT[key].get(lang, _TXT[key]['en']).format(**kw)


def _conflict_text(result, lang):
    text = _txt('pair', lang, a=result['a'], b=result['b'])
    for orig, rel in result['via']:
        text += _txt('via', lang, orig=orig, rel=rel)
    return text


def _fallback_items(query, lang):
    """Gemini could not answer: best answer we already have, so the patient still gets a result.
    1) the same search saved in another app language, 2) medicines saved before whose name matches,
    3) the text is an ingredient DDInter knows (e.g. "ibuprofen")."""
    for other in ('en', 'tr', 'ar'):
        if other != lang:
            items = cache.get(_cache_key('search:' + other, query))
            if items:
                return items
    q = ' '.join(query.split())
    rows = list(Medicine.objects.filter(name__icontains=q).order_by('catalog_id')[:5])
    if rows:
        return [{'name': m.name, 'active_ingredients': m.active_ingredient.split(', '),
                 'strength': m.strength, 'form': m.form, 'description': m.description} for m in rows]
    from .interactions import known_names, normalize_ingredient
    n = normalize_ingredient(q)
    if n in known_names():
        return [{'name': n.title(), 'active_ingredients': [n]}]
    return []


def _fallback_from_text(text):
    """Photo scan fallback: words read on the box on the phone (ML Kit) -> a medicine we already know."""
    text = (text or '').lower()
    if not text.strip():
        return None
    for m in Medicine.objects.order_by('catalog_id'):
        name = (m.name or '').lower()
        if len(name) >= 4 and name in text:
            return {'name': m.name, 'active_ingredients': m.active_ingredient.split(', '),
                    'strength': m.strength, 'form': m.form, 'description': m.description, 'confidence': 'medium'}
    from .interactions import ingredient_names
    found = sorted(ingredient_names(text))
    if found:
        return {'name': ' + '.join(f.title() for f in found), 'active_ingredients': found, 'confidence': 'low'}
    return None


def _cache_key(kind, text):
    import hashlib
    norm = ' '.join((text or '').lower().split())
    return f'gemini:{kind}:' + hashlib.sha1(norm.encode('utf-8')).hexdigest()


def _save_gemini_medicine(item):
    """Store one Gemini medicine so the user can add it (user medicines point to a catalog row).
    One row per name; the active ingredients are kept in DDInter spelling."""
    name = (item.get('name') or '').strip()[:150]
    ingredients = normalize_ingredients(item.get('active_ingredients') or item.get('active_ingredient') or [])
    active = ', '.join(ingredients)[:200] or name.lower()
    med = Medicine.objects.filter(name__iexact=name).order_by('catalog_id').first()
    if med is None:
        med = Medicine.objects.create(
            name=name, active_ingredient=active,
            strength=(item.get('strength') or None), form=(item.get('form') or None),
            description=(item.get('description') or None),
        )
    else:
        changed = False
        if ingredients and med.active_ingredient != active:
            med.active_ingredient = active; changed = True
        for f in ('strength', 'form', 'description'):
            if not getattr(med, f) and item.get(f):
                setattr(med, f, item.get(f)); changed = True
        if changed:
            med.save()
    return med




def get_user_profile(user_id):
    """The user's info as the app sees it (no password)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT user_id, name, email, phone_country_code, phone_number "
            "FROM Users WHERE user_id = %s", [user_id])
        row = cursor.fetchone()
    if not row:
        return None
    return {'user_id': row[0], 'name': row[1], 'email': row[2],
            'phone_country_code': row[3], 'phone_number': row[4]}


# ─── 1. تسجيل مستخدم جديد ───────────────────────────
@api_view(['POST'])
@permission_classes([AllowAny])
def register(request):
    errors = {}
    name, e = clean_name(request.data.get('name'))
    if e: errors['name'] = e
    email, e = clean_email(request.data.get('email'))
    if e: errors['email'] = e
    phone_code, phone_number, e = clean_phone(
        request.data.get('phone_country_code'), request.data.get('phone_number'))
    if e: errors['phone_number'] = e
    password = request.data.get('password') or ''
    e = validate_password_rules(password, name=name, email=email)
    if e: errors['password'] = e
    # تأكيد كلمة السر اختياري: إذا انبعت لازم يطابق
    confirm = request.data.get('password_confirm')
    if confirm is not None and confirm != password:
        errors['password_confirm'] = [{'code': 'password_mismatch',
                                       'message': 'Passwords do not match.'}]

    with connection.cursor() as cursor:
        if 'email' not in errors:
            cursor.execute("SELECT user_id FROM Users WHERE email = %s", [email])
            if cursor.fetchone():
                errors['email'] = [{'code': 'email_taken',
                                    'message': 'This email is already registered.'}]
        if errors:
            return Response(error_response_body(errors),
                            status=status.HTTP_400_BAD_REQUEST)

        cursor.execute(
            "INSERT INTO Users (name, email, password_hash, phone_country_code, phone_number) "
            "VALUES (%s, %s, %s, %s, %s)",
            [name, email, make_password(password), phone_code, phone_number]
        )
        cursor.execute("SELECT TOP 1 user_id FROM Users WHERE email = %s", [email])
        custom_user_id = cursor.fetchone()[0]

    return Response({
        'message': 'Account created successfully',
        'user_id': custom_user_id,
        'user': get_user_profile(custom_user_id),
    }, status=status.HTTP_201_CREATED)


# ─── 2. تسجيل الدخول ────────────────────────────────
@api_view(['POST'])
@permission_classes([AllowAny])
def login_user(request):
    email = (request.data.get('email') or '').strip()
    password = request.data.get('password')

    if not email or not password:
        return Response({'error': 'email and password are required'},
                        status=status.HTTP_400_BAD_REQUEST)

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT user_id, name, email, password_hash FROM Users WHERE email = %s",
            [email]
        )
        row = cursor.fetchone()

    if not row or not check_password(password, row[3]):
        return Response({'error': 'Invalid email or password'},
                        status=status.HTTP_400_BAD_REQUEST)

    custom_user_id, name = row[0], row[1]
    temp_username = f'user_{custom_user_id}'
    profile = get_user_profile(custom_user_id)

    temp_user, _ = User.objects.get_or_create(username=temp_username)

    refresh = RefreshToken.for_user(temp_user)
    return Response({
        'token': str(refresh.access_token),
        'user_id': custom_user_id,
        'username': temp_username,
        'name': name,
        'email': profile['email'],
        'phone_country_code': profile['phone_country_code'],
        'phone_number': profile['phone_number'],
    })


# ─── 3. البحث عن دواء (Gemini بأي لغة) ───────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def search_medicine(request):
    query = request.GET.get('q', '').strip()
    if not query:
        return Response({'error': 'Please provide a search term'},
                        status=status.HTTP_400_BAD_REQUEST)

    lang = _request_lang(request)
    key = _cache_key('search:' + lang, query)
    items = cache.get(key)
    if items is None:
        try:
            from .gemini_service import search_medicines
            items = search_medicines(query, lang)
            if items:                      # never remember an empty answer
                cache.set(key, items, GEMINI_CACHE_SECONDS)
            log.info('search %r [%s] -> %s', query, lang, [(i.get('name'), i.get('active_ingredients')) for i in items])
        except Exception as e:
            log.warning('search %r: Gemini failed (%s), using saved results', query, str(e)[:120])
            items = _fallback_items(query, lang)
            if not items:
                return Response({'error': 'AI service failed', 'detail': str(e)},
                                status=status.HTTP_503_SERVICE_UNAVAILABLE)

    results, seen = [], set()
    for item in items:
        med = _save_gemini_medicine(item)
        if med.catalog_id not in seen:
            seen.add(med.catalog_id)
            results.append(_display(med, item))
    return Response(results)


# ─── 4. فحص التضارب (DDInter، بالمواد الفعالة) ────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def check_interaction(request):
    """drug1 / drug2 = active ingredients (comma separated) or medicine names known to the app."""
    lang = _request_lang(request)

    def medicine_for(text):
        med = Medicine.objects.filter(name__iexact=text.strip()).first()
        return med or Medicine(name=text, active_ingredient=', '.join(normalize_ingredients(text)))

    a = medicine_for(request.GET.get('drug1', ''))
    b = medicine_for(request.GET.get('drug2', ''))
    result = check_medicines(a, b)
    if result:
        return Response({'has_conflict': True, 'severity': result['severity'],
                         'description': _conflict_text(result, lang)})
    unverified = resolve_medicine(a)[2] + resolve_medicine(b)[2]
    if unverified:
        return Response({'has_conflict': False, 'unverified': True,
                         'description': _txt('unverified', lang, items=', '.join(unverified),
                                             name=f'{a.name} / {b.name}')})
    return Response({'has_conflict': False})


# ─── 5. إضافة دواء للمستخدم ─────────────────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def add_medicine(request):
    catalog_id = request.data.get('catalog') or request.data.get('catalog_id')

    # جلب الدواء الجديد
    new_medicine = Medicine.objects.filter(catalog_id=catalog_id).first()
    if not new_medicine:
        return Response({'error': 'Medicine not found'},
                        status=status.HTTP_404_NOT_FOUND)
    custom_user_id = int(request.user.username.split('_')[1])

    # جلب أدوية المستخدم الحالية
    user_medicines = UserMedicine.objects.filter(
        user_id=custom_user_id
    ).select_related('catalog')

    # فحص التضارب باستخدام DDInter (بالمواد الفعالة فقط)
    lang = _request_lang(request)
    _, _, unverified = resolve_medicine(new_medicine)

    rank = {'Low': 1, 'Medium': 2, 'High': 3}
    best = None
    for um in user_medicines:
        result = check_medicines(new_medicine, um.catalog)
        if result and (best is None or rank[result['severity']] > rank[best['severity']]):
            best = result
            if result['severity'] == 'High':
                break
    highest_severity = best['severity'] if best else None
    conflict_description = _conflict_text(best, lang) if best else ''
    unverified_text = _txt('unverified', lang, items=', '.join(unverified), name=new_medicine.name) if unverified else None

    # إذا التضارب عالي — ارفض الإضافة
    confirmed = str(request.data.get('confirmed', '')).lower() in ('true', '1')

    # فحص الحساسية (فقط إذا بروفايل الأمان مفعّل)
    allergy_match = None
    profile = UserSafetyProfile.objects.filter(user_id=custom_user_id).first()
    if profile and profile.is_active:
        haystack = f"{new_medicine.name} {new_medicine.active_ingredient}".lower()
        for al in UserDrugAllergy.objects.filter(user_id=custom_user_id):
            if al.allergy_name.lower() in haystack:
                allergy_match = al.allergy_name
                break
    if allergy_match and not confirmed:
        return Response({
            'allowed': False,
            'requires_confirmation': True,
            'reason': 'allergy',
            'allergy': allergy_match,
            'message': f'You are allergic to {allergy_match}. Send confirmed=true to add this medicine anyway.'
        }, status=status.HTTP_409_CONFLICT)
    if highest_severity == 'High' and not confirmed:
        return Response({
            'allowed': False,
            'requires_confirmation': True,
            'severity': 'High',
            'message': 'High-risk interaction! Send confirmed=true to add this medicine anyway.',
            'description': conflict_description + (('\n\n' + unverified_text) if unverified_text else '')
        }, status=status.HTTP_409_CONFLICT)

    # أضف الدواء
    data = request.data.copy()
    data['user_id'] = custom_user_id
    serializer = UserMedicineSerializer(data=data)
    if serializer.is_valid():
        serializer.save()
        response_data = {
            'allowed': True,
            'message': 'Medicine added successfully',
            'data': serializer.data
        }
        if highest_severity:
            response_data['warning'] = True
            response_data['severity'] = highest_severity
            response_data['description'] = conflict_description
        if unverified_text:
            # some ingredients have no DDInter data: never say "no interaction" for them
            response_data['unverified'] = True
            response_data['unverified_ingredients'] = unverified
            response_data['unverified_message'] = unverified_text
        if allergy_match:
            response_data['warning'] = True
            response_data['allergy'] = allergy_match
        return Response(response_data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─── 5b. عدد التعارضات لأدوية المستخدم ─────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def interaction_count(request):
    custom_user_id = int(request.user.username.split('_')[1])
    user_medicines = list(UserMedicine.objects.filter(
        user_id=custom_user_id
    ).select_related('catalog'))

    count = 0
    checked_pairs = set()

    for i, um1 in enumerate(user_medicines):
        for j, um2 in enumerate(user_medicines):
            if i >= j:
                continue
            pair_key = tuple(sorted([um1.catalog.catalog_id, um2.catalog.catalog_id]))
            if pair_key in checked_pairs:
                continue
            checked_pairs.add(pair_key)

            if check_medicines(um1.catalog, um2.catalog):
                count += 1

    return Response({'interaction_count': count})


# ─── 6. قائمة أدوية المستخدم ────────────────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def user_medicines(request):
    custom_user_id = int(request.user.username.split('_')[1])
    medicines = UserMedicine.objects.filter(
        user_id=custom_user_id
    ).select_related('catalog')
    serializer = UserMedicineSerializer(medicines, many=True)
    return Response(serializer.data)


# ─── 7. حذف دواء ────────────────────────────────────
@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_medicine(request, medicine_id):
    try:
        medicine = UserMedicine.objects.get(
            medicine_id=medicine_id,
            user_id=int(request.user.username.split('_')[1])
        )
        medicine.delete()
        return Response({'message': 'Medicine deleted successfully'})
    except UserMedicine.DoesNotExist:
        return Response({'error': 'Medicine not found'},
                        status=status.HTTP_404_NOT_FOUND)


# ─── 8. إضافة جدول دواء ─────────────────────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def add_schedule(request):
    custom_user_id = int(request.user.username.split('_')[1])
    medicine_id = request.data.get('medicine') or request.data.get('medicine_id')
    if not UserMedicine.objects.filter(medicine_id=medicine_id, user_id=custom_user_id).exists():
        return Response({'error': 'Medicine not found'}, status=status.HTTP_404_NOT_FOUND)
    serializer = MedicineScheduleSerializer(data=request.data)
    if serializer.is_valid():
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)
    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


# ─── 9. قائمة جداول الأدوية ─────────────────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_schedules(request):
    custom_user_id = int(request.user.username.split('_')[1])
    schedules = MedicineSchedule.objects.filter(
        medicine__user_id=custom_user_id
    )
    serializer = MedicineScheduleSerializer(schedules, many=True)
    return Response(serializer.data)


# ─── 10. حفظ Device Token للـ Firebase ──────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def save_device_token(request):
    token = request.data.get('token')
    device_type = request.data.get('device_type', 'android')

    custom_user_id = int(request.user.username.split('_')[1])
    DeviceToken.objects.update_or_create(
        user_id=custom_user_id,
        defaults={'token': token, 'device_type': device_type}
    )
    return Response({'message': 'Token saved successfully'})


# ─── 11. تحديث دواء ─────────────────────────────────
@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def update_medicine(request, medicine_id):
    custom_user_id = int(request.user.username.split('_')[1])
    try:
        medicine = UserMedicine.objects.get(
            medicine_id=medicine_id,
            user_id=custom_user_id
        )
    except UserMedicine.DoesNotExist:
        return Response({'error': 'Medicine not found'},
                        status=status.HTTP_404_NOT_FOUND)

    # مواعيد التذكير (اختياري): إذا انبعتت "times" منفحصها قبل ما نغيّر أي شي
    times = None
    if 'times' in request.data:
        times, errors = parse_times(request.data.get('times'))
        if errors:
            return Response(error_response_body({'times': errors}),
                            status=status.HTTP_400_BAD_REQUEST)

    # Update allowed fields
    medicine.dosage = request.data.get('dosage', medicine.dosage)
    medicine.instructions = request.data.get('instructions', medicine.instructions)
    medicine.start_date = request.data.get('start_date', medicine.start_date)
    medicine.end_date = request.data.get('end_date', medicine.end_date)
    medicine.duration_type = request.data.get('duration_type', medicine.duration_type)
    with transaction.atomic():
        medicine.save()
        if times is not None:
            replace_schedule_times(medicine, times)

    serializer = UserMedicineSerializer(medicine)
    return Response({
        'message': 'Medicine updated successfully',
        'data': serializer.data,
        'schedules': MedicineScheduleSerializer(
            medicine.medicineschedule_set.order_by('time_of_day'), many=True).data,
    })


# ─── 12. تسجيل أخذ جرعة ─────────────────────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def mark_dose(request):
    from django.utils import timezone
    custom_user_id = int(request.user.username.split('_')[1])

    medicine_id = request.data.get('medicine_id')
    scheduled_time = request.data.get('scheduled_time')
    taken = request.data.get('taken', True)

    if not medicine_id or not scheduled_time:
        return Response({'error': 'medicine_id and scheduled_time are required'},
                        status=status.HTTP_400_BAD_REQUEST)

    # الدواء لازم يكون للمستخدم نفسه
    if not UserMedicine.objects.filter(medicine_id=medicine_id, user_id=custom_user_id).exists():
        return Response({'error': 'Medicine not found'},
                        status=status.HTTP_404_NOT_FOUND)

    # لو الجرعة مسجلة من قبل → حدّثها، وإلا أنشئ جديدة
    log, created = DoseLog.objects.update_or_create(
        user_id=custom_user_id,
        medicine_id=medicine_id,
        scheduled_time=scheduled_time,
        defaults={
            'taken': taken,
            'taken_at': timezone.now() if taken else None
        }
    )

    return Response({
        'message': 'Dose logged successfully',
        'log_id': log.log_id,
        'taken': taken
    }, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

# ─── 13. تاريخ الجرعات ──────────────────────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def dose_history(request):
    custom_user_id = int(request.user.username.split('_')[1])
    logs = DoseLog.objects.filter(user_id=custom_user_id).order_by('-scheduled_time')
    serializer = DoseLogSerializer(logs, many=True)
    return Response(serializer.data)


# ─── 14. تحديث بيانات المستخدم ──────────────────────
@api_view(['PUT'])
@permission_classes([IsAuthenticated])
def update_profile(request):
    """Send only the fields you want to change: name, email,
    phone_country_code + phone_number. To remove the phone, send
    phone_number as an empty string."""
    custom_user_id = int(request.user.username.split('_')[1])
    data = request.data
    errors = {}
    updates = {}

    if 'name' in data:
        name, e = clean_name(data.get('name'))
        if e: errors['name'] = e
        else: updates['name'] = name

    if 'email' in data:
        email, e = clean_email(data.get('email'))
        if e:
            errors['email'] = e
        else:
            with connection.cursor() as cursor:
                cursor.execute("SELECT user_id FROM Users WHERE email = %s AND user_id <> %s",
                               [email, custom_user_id])
                if cursor.fetchone():
                    errors['email'] = [{'code': 'email_taken',
                                        'message': 'This email is already registered.'}]
                else:
                    updates['email'] = email

    if 'phone_number' in data and not str(data.get('phone_number') or '').strip():
        # رقم فاضي = احذف الرقم
        updates['phone_country_code'] = None
        updates['phone_number'] = None
    elif 'phone_number' in data or 'phone_country_code' in data:
        code, number, e = clean_phone(data.get('phone_country_code'), data.get('phone_number'))
        if e:
            errors['phone_number'] = e
        else:
            updates['phone_country_code'] = code
            updates['phone_number'] = number

    if errors:
        return Response(error_response_body(errors), status=status.HTTP_400_BAD_REQUEST)
    if not updates:
        return Response(error_response_body({'non_field_errors': [{
            'code': 'nothing_to_update',
            'message': 'Send at least one of: name, email, phone_country_code + phone_number.'}]}),
            status=status.HTTP_400_BAD_REQUEST)

    columns = list(updates)  # أسماء الأعمدة من الكود، مو من المستخدم
    set_sql = ', '.join(f'[{c}] = %s' for c in columns)
    with connection.cursor() as cursor:
        cursor.execute(f"UPDATE Users SET {set_sql} WHERE user_id = %s",
                       [updates[c] for c in columns] + [custom_user_id])

    return Response({'message': 'Profile updated successfully',
                     'user': get_user_profile(custom_user_id)})


# ─── 15. إرسال إشعار تذكير ──────────────────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def send_reminder(request):
    from .firebase import send_notification

    custom_user_id = int(request.user.username.split('_')[1])

    # Get user's device token
    try:
        device = DeviceToken.objects.get(user_id=custom_user_id)
    except DeviceToken.DoesNotExist:
        return Response({'error': 'No device token found'},
                        status=status.HTTP_404_NOT_FOUND)

    medicine_name = request.data.get('medicine_name', 'your medicine')
    time = request.data.get('time', '')

    success = send_notification(
        device_token=device.token,
        title="💊 Medicine Reminder",
        body=f"Time to take {medicine_name}! {time}"
    )

    if success:
        return Response({'message': 'Notification sent successfully'})
    else:
        return Response({'error': 'Failed to send notification'},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ─── 16. الأمراض المزمنة (جلب + حفظ) ────────────────
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def chronic_diseases(request):
    custom_user_id = int(request.user.username.split('_')[1])

    # GET → رجّع أمراض المستخدم
    if request.method == 'GET':
        diseases = UserChronicDisease.objects.filter(user_id=custom_user_id)
        serializer = UserChronicDiseaseSerializer(diseases, many=True)
        return Response(serializer.data)

    # POST → احفظ القائمة الجديدة (تستبدل القديمة)
    diseases = request.data.get('diseases')
    if not isinstance(diseases, list):
        return Response({'error': 'diseases must be a list, e.g. ["diabetes", "asthma"]'},
                        status=status.HTTP_400_BAD_REQUEST)

    clean_names = []
    for name in diseases:
        name = str(name).strip().lower()
        if name and name not in clean_names:
            clean_names.append(name)

    with transaction.atomic():
        UserChronicDisease.objects.filter(user_id=custom_user_id).delete()
        for name in clean_names:
            UserChronicDisease.objects.create(user_id=custom_user_id, disease_name=name)

    saved = UserChronicDisease.objects.filter(user_id=custom_user_id)
    return Response({
        'message': 'Chronic diseases saved successfully',
        'diseases': UserChronicDiseaseSerializer(saved, many=True).data
    }, status=status.HTTP_201_CREATED)



# ─── 17. ملخص الجرعات لكل يوم (للتقويم) ─────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def dose_summary(request):
    from django.utils import timezone
    custom_user_id = int(request.user.username.split('_')[1])

    month = request.GET.get('month')
    try:
        year, mon = [int(x) for x in month.split('-')]
        base = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = base.replace(year=year, month=mon)
        if mon == 12:
            end = base.replace(year=year + 1, month=1)
        else:
            end = base.replace(year=year, month=mon + 1)
    except (AttributeError, ValueError):
        return Response({'error': 'month is required, e.g. ?month=2026-11'},
                        status=status.HTTP_400_BAD_REQUEST)

    logs = DoseLog.objects.filter(
        user_id=custom_user_id,
        scheduled_time__gte=start,
        scheduled_time__lt=end
    )

    days = {}
    for log in logs:
        day = log.scheduled_time.strftime('%Y-%m-%d')
        if day not in days:
            days[day] = {'date': day, 'taken': 0, 'not_taken': 0}
        if log.taken:
            days[day]['taken'] += 1
        else:
            days[day]['not_taken'] += 1

    result = []
    for day in sorted(days):
        item = days[day]
        item['status'] = 'green' if item['not_taken'] == 0 else 'red'
        result.append(item)

    return Response(result)


# ─── 19. حفظ نتيجة الـ AI (Gemini) في كتالوج الأدوية ─────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def ai_save(request):
    name = (request.data.get('name') or '').strip()
    if not name:
        return Response({'error': 'name is required'}, status=status.HTTP_400_BAD_REQUEST)
    ingredients = request.data.get('active_ingredients') or request.data.get('active_ingredient') or ''
    existed = Medicine.objects.filter(name__iexact=name).exists()
    med = _save_gemini_medicine({
        'name': name, 'active_ingredients': ingredients,
        'strength': request.data.get('strength'), 'form': request.data.get('form'),
        'description': request.data.get('description'),
    })
    return Response({'catalog_id': med.catalog_id, 'name': med.name, 'created': not existed},
                    status=status.HTTP_200_OK if existed else status.HTTP_201_CREATED)


# ─── 20. حساسية الأدوية (جلب + حفظ) ─────────────────
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def allergies(request):
    custom_user_id = int(request.user.username.split('_')[1])

    if request.method == 'GET':
        items = UserDrugAllergy.objects.filter(user_id=custom_user_id)
        return Response(UserDrugAllergySerializer(items, many=True).data)

    names = request.data.get('allergies')
    if not isinstance(names, list):
        return Response({'error': 'allergies must be a list, e.g. ["penicillin"]'},
                        status=status.HTTP_400_BAD_REQUEST)

    clean_names = []
    for name in names:
        name = str(name).strip().lower()
        if name and name not in clean_names:
            clean_names.append(name)

    with transaction.atomic():
        UserDrugAllergy.objects.filter(user_id=custom_user_id).delete()
        for name in clean_names:
            UserDrugAllergy.objects.create(user_id=custom_user_id, allergy_name=name)

    saved = UserDrugAllergy.objects.filter(user_id=custom_user_id)
    return Response({
        'message': 'Allergies saved successfully',
        'allergies': UserDrugAllergySerializer(saved, many=True).data
    }, status=status.HTTP_201_CREATED)


# ─── 21. تفعيل بروفايل الأمان (جلب + حفظ) ───────────
@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def safety_profile(request):
    custom_user_id = int(request.user.username.split('_')[1])

    if request.method == 'GET':
        row = UserSafetyProfile.objects.filter(user_id=custom_user_id).first()
        return Response({'active': bool(row.is_active) if row else False})

    active = request.data.get('active')
    if not isinstance(active, bool):
        return Response({'error': 'active must be true or false'},
                        status=status.HTTP_400_BAD_REQUEST)

    row = UserSafetyProfile.objects.filter(user_id=custom_user_id).first()
    if row:
        row.is_active = active
        row.save()
    else:
        UserSafetyProfile.objects.create(user_id=custom_user_id, is_active=active)
    return Response({'active': active}, status=status.HTTP_200_OK)


# ─── Identify Medicine (Gemini AI) ───────────────────────────
@api_view(['POST'])
@permission_classes([IsAuthenticated])
def identify_medicine(request):
    image_b64 = (request.data.get('image_base64') or '').strip()
    scanned_text = (request.data.get('scanned_text') or '').strip()

    if not image_b64 and not scanned_text:
        return Response({'error': 'image_base64 or scanned_text is required'},
                        status=status.HTTP_400_BAD_REQUEST)

    lang = _request_lang(request)
    try:
        if image_b64:
            import base64 as _b64
            from .gemini_service import identify_medicine_from_image
            result = identify_medicine_from_image(_b64.b64decode(image_b64), lang=lang)
        else:
            key = _cache_key('identify:' + lang, scanned_text)
            result = cache.get(key)
            if result is None:
                from .gemini_service import identify_medicine as gemini_identify
                result = gemini_identify(scanned_text, lang)
                cache.set(key, result, GEMINI_CACHE_SECONDS)
    except Exception as e:
        log.warning('identify-medicine: Gemini failed (%s), trying the text read on the phone', str(e)[:120])
        result = _fallback_from_text(scanned_text)
        if result is None:
            return Response({'error': 'AI service failed', 'detail': str(e)},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)

    log.info('identify-medicine result: %s', result)
    name = (result.get('name') or result.get('standardName') or '').strip()
    if not name or name.lower() == 'unknown':
        return Response({'standardName': 'unknown', 'name': 'unknown', 'activeIngredient': '',
                         'active_ingredient': '', 'confidence': 'low'}, status=status.HTTP_200_OK)

    med = _save_gemini_medicine(result)
    shown = _display(med, result)
    # The app looks the scanned name up with /medicines/search/ next: answer that from here, no 2nd Gemini call.
    cache.set(_cache_key('search:' + lang, shown['name']), [result], GEMINI_CACHE_SECONDS)
    return Response({
        'catalog_id': med.catalog_id,
        'standardName': shown['name'],
        'name': shown['name'],
        'activeIngredient': shown['active_ingredient'],
        'active_ingredient': shown['active_ingredient'],
        'strength': shown.get('strength'),
        'form': shown.get('form'),
        'description': result.get('description') or shown.get('description'),
        'usage': result.get('usage'),
        'how_to_use': result.get('how_to_use'),
        'composition': result.get('composition'),
        'confidence': result.get('confidence') or 'medium',
    }, status=status.HTTP_200_OK)


# ─── 22. قائمة الدول لاختيار مفتاح الهاتف ───────────
@api_view(['GET'])
@permission_classes([AllowAny])
def countries(request):
    # ?lang=ar / en / tr  -> "name" بلغة التطبيق (افتراضياً إنكليزي)
    lang = (request.GET.get('lang') or 'en').lower()[:2]
    if lang not in ('ar', 'en', 'tr'):
        lang = 'en'
    data = countries_list()
    for c in data:
        c['name'] = c[f'name_{lang}']
    return Response(data)


# ─── 23. تعديل مواعيد التذكير لدواء موجود ───────────
MAX_TIMES_PER_DAY = 12


def parse_times(value):
    """["08:00", "20:30"] -> ([time(8,0), time(20,30)], errors)"""
    import datetime
    if not isinstance(value, list) or not value:
        return None, [{'code': 'times_required',
                       'message': 'Send "times" as a list with at least one time, like ["08:00", "20:00"].'}]
    if len(value) > MAX_TIMES_PER_DAY:
        return None, [{'code': 'too_many_times',
                       'message': f'A medicine can have at most {MAX_TIMES_PER_DAY} reminder times.'}]
    result = []
    for item in value:
        try:
            parsed = datetime.datetime.strptime(str(item).strip()[:5], '%H:%M').time()
        except ValueError:
            return None, [{'code': 'time_invalid',
                           'message': f'"{item}" is not a valid time. Use 24-hour HH:MM, like "08:00" or "20:30".'}]
        if parsed in result:
            return None, [{'code': 'time_duplicate',
                           'message': f'The time {parsed.strftime("%H:%M")} is there twice.'}]
        result.append(parsed)
    return sorted(result), []


def replace_schedule_times(medicine, times):
    """Makes the medicine's reminders exactly `times`.
    - a time that stays the same keeps its schedule (and its schedule_id)
    - a removed time is deleted, a new time is added
    The reminder scheduler reads this table every minute, so new times work
    right away. Dose history (Dose_Logs) is linked to the medicine, not to
    the schedule, so it is not touched."""
    existing = list(MedicineSchedule.objects.filter(medicine=medicine))
    template = existing[0] if existing else None
    keep = set()
    for sch in existing:
        t = sch.time_of_day.replace(second=0, microsecond=0)
        if t in times and t not in keep:
            keep.add(t)
        else:
            sch.delete()
    for t in times:
        if t not in keep:
            MedicineSchedule.objects.create(
                medicine=medicine,
                time_of_day=t,
                repeat_type=template.repeat_type if template else 'daily',
                days_of_week=template.days_of_week if template else None,
                enabled=template.enabled if template else True,
            )


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def medicine_schedules(request, medicine_id):
    custom_user_id = int(request.user.username.split('_')[1])
    medicine = UserMedicine.objects.filter(medicine_id=medicine_id, user_id=custom_user_id).first()
    if not medicine:
        return Response({'error': 'Medicine not found'}, status=status.HTTP_404_NOT_FOUND)

    if request.method == 'PUT':
        times, errors = parse_times(request.data.get('times'))
        if errors:
            return Response(error_response_body({'times': errors}),
                            status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            replace_schedule_times(medicine, times)

    schedules = MedicineSchedule.objects.filter(medicine=medicine).order_by('time_of_day')
    data = MedicineScheduleSerializer(schedules, many=True).data
    if request.method == 'PUT':
        return Response({'message': 'Reminder times updated successfully', 'schedules': data})
    return Response(data)


# ─── 24. نسيت كلمة السر (كود من 6 أرقام على الإيميل) ──
RESET_MAX_ATTEMPTS = 5          # محاولات غلط قبل ما يبطل الكود
RESET_MIN_SECONDS_BETWEEN = 60  # لازم يستنى دقيقة بين كل طلب كود
RESET_MAX_PER_HOUR = 5          # أكتر شي 5 أكواد بالساعة لنفس الإيميل

GENERIC_FORGOT_MESSAGE = ('If this email is registered, a 6-digit code has been sent to it. '
                          'The code is valid for 15 minutes.')


def _user_by_email(email):
    with connection.cursor() as cursor:
        cursor.execute("SELECT user_id, name, email FROM Users WHERE email = %s", [email])
        return cursor.fetchone()


def _client_ip(request):
    return (request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip()
            or request.META.get('REMOTE_ADDR', ''))


def _send_reset_email(to_email, name, code):
    from django.core.mail import send_mail
    from django.conf import settings
    minutes = settings.PASSWORD_RESET_CODE_MINUTES
    body = (
        f"Hello {name},\n\n"
        f"Your password reset code is: {code}\n"
        f"It is valid for {minutes} minutes. If you did not ask for this, ignore this email.\n\n"
        f"مرحباً، رمز إعادة تعيين كلمة المرور هو: {code}\n"
        f"صالح لمدة {minutes} دقيقة.\n\n"
        f"Merhaba, şifre sıfırlama kodunuz: {code}\n"
        f"Kod {minutes} dakika geçerlidir.\n"
    )
    send_mail('Password reset code / رمز إعادة تعيين كلمة المرور / Şifre sıfırlama kodu',
              body, settings.DEFAULT_FROM_EMAIL, [to_email])


@api_view(['POST'])
@permission_classes([AllowAny])
def forgot_password(request):
    import secrets, datetime
    from django.conf import settings
    from django.core.cache import cache
    from django.utils import timezone

    email, e = clean_email(request.data.get('email'))
    if e:
        return Response(error_response_body({'email': e}), status=status.HTTP_400_BAD_REQUEST)

    # حماية من الإزعاج: نفس الإيميل أو نفس الجهاز ما بيقدر يطلب كتير.
    # منعدّ الطلبات حتى لو الإيميل مو موجود، مشان الجواب ما يكشف شي.
    now_ts = timezone.now().timestamp()
    for key in (f'pwreset:email:{email}', f'pwreset:ip:{_client_ip(request)}'):
        recent = [t for t in cache.get(key, []) if now_ts - t < 3600]
        limit = RESET_MAX_PER_HOUR if key.startswith('pwreset:email') else RESET_MAX_PER_HOUR * 4
        if len(recent) >= limit or (key.startswith('pwreset:email') and recent
                                    and now_ts - recent[-1] < RESET_MIN_SECONDS_BETWEEN):
            return Response(error_response_body({'email': [{
                'code': 'too_many_requests',
                'message': 'Too many code requests. Please wait a minute and try again.'}]}),
                status=status.HTTP_429_TOO_MANY_REQUESTS)
        cache.set(key, recent + [now_ts], 3600)

    user = _user_by_email(email)
    if user:
        user_id, name, real_email = user
        code = f'{secrets.randbelow(1_000_000):06d}'
        now = timezone.now()
        with transaction.atomic():
            # أي كود قديم بيبطل
            PasswordResetCode.objects.filter(user_id=user_id, used=False).update(used=True)
            PasswordResetCode.objects.create(
                user_id=user_id, code_hash=make_password(code), created_at=now,
                expires_at=now + datetime.timedelta(minutes=settings.PASSWORD_RESET_CODE_MINUTES))
        try:
            _send_reset_email(real_email, name, code)
        except Exception as exc:
            # ما منقول للمستخدم إنو فشل، بس منطبع الخطأ للمطوّر
            print(f'[forgot_password] could not send email to user {user_id}: {exc}')

    return Response({'message': GENERIC_FORGOT_MESSAGE})


def _check_reset_code(email, code):
    """Returns (reset_row, user_row, errors). Counts wrong attempts."""
    from django.utils import timezone
    bad = [{'code': 'code_invalid', 'message': 'The code is wrong or has expired. Ask for a new code.'}]
    code = str(code or '').strip()
    if not (len(code) == 6 and code.isdigit()):
        return None, None, bad
    user = _user_by_email(email)
    if not user:
        return None, None, bad
    reset = (PasswordResetCode.objects
             .filter(user_id=user[0], used=False, expires_at__gt=timezone.now())
             .order_by('-created_at').first())
    if not reset or reset.attempts >= RESET_MAX_ATTEMPTS:
        return None, None, bad
    if not check_password(code, reset.code_hash):
        reset.attempts += 1
        if reset.attempts >= RESET_MAX_ATTEMPTS:
            reset.used = True
        reset.save(update_fields=['attempts', 'used'])
        return None, None, bad
    return reset, user, []


@api_view(['POST'])
@permission_classes([AllowAny])
def verify_reset_code(request):
    email, e = clean_email(request.data.get('email'))
    if e:
        return Response(error_response_body({'email': e}), status=status.HTTP_400_BAD_REQUEST)
    _, _, errors = _check_reset_code(email, request.data.get('code'))
    if errors:
        return Response(error_response_body({'code': errors}), status=status.HTTP_400_BAD_REQUEST)
    return Response({'valid': True, 'message': 'The code is correct.'})


@api_view(['POST'])
@permission_classes([AllowAny])
def reset_password(request):
    email, e = clean_email(request.data.get('email'))
    if e:
        return Response(error_response_body({'email': e}), status=status.HTTP_400_BAD_REQUEST)

    new_password = request.data.get('new_password') or ''
    confirm = request.data.get('password_confirm')
    errors = {}
    reset, user, code_errors = _check_reset_code(email, request.data.get('code'))
    if code_errors:
        errors['code'] = code_errors
    else:
        pw_errors = validate_password_rules(new_password, name=user[1], email=user[2])
        if pw_errors:
            errors['new_password'] = pw_errors
        if confirm is not None and confirm != new_password:
            errors['password_confirm'] = [{'code': 'password_mismatch',
                                           'message': 'Passwords do not match.'}]
    if errors:
        return Response(error_response_body(errors), status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("UPDATE Users SET password_hash = %s WHERE user_id = %s",
                           [make_password(new_password), user[0]])
        PasswordResetCode.objects.filter(user_id=user[0], used=False).update(used=True)

    return Response({'message': 'Password changed successfully. You can log in with the new password.'})
