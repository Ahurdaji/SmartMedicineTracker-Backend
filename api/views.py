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
from .interactions import ingredient_names, find_interaction, RANK as SEVERITY_RANK
from .validators import (clean_name, clean_email, clean_phone,
                         check_password as validate_password_rules, error_response_body)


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


# ─── 3. البحث عن دواء ───────────────────────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def search_medicine(request):
    query = request.GET.get('q', '')
    if not query:
        return Response({'error': 'Please provide a search term'},
                        status=status.HTTP_400_BAD_REQUEST)

    # الكتالوج فيه نفس الدواء بأكثر من صف (صف لكل دواء بيتعارض معه)،
    # فمنرجّع كل دواء مرة وحدة بس (أول صف حسب catalog_id).
    # فحص التعارض عند الإضافة بيدوّر بالاسم على كل الصفوف، فما بيتأثر.
    medicines = Medicine.objects.filter(name__icontains=query).order_by('catalog_id')
    unique_medicines = []
    seen = set()
    for med in medicines:
        key = (
            (med.name or '').strip().lower(),
            (med.strength or '').strip().lower(),
            (med.form or '').strip().lower(),
            (med.active_ingredient or '').strip().lower(),
        )
        if key not in seen:
            seen.add(key)
            unique_medicines.append(med)

    serializer = MedicineSerializer(unique_medicines, many=True)
    return Response(serializer.data)


# ─── 4. فحص التضارب ─────────────────────────────────
@api_view(['GET'])
@permission_classes([IsAuthenticated])
def check_interaction(request):
    drug1 = request.GET.get('drug1', '')
    drug2 = request.GET.get('drug2', '')

    result = Medicine.objects.raw(
        """
        SELECT TOP 1 * FROM Medicine_Catalog 
        WHERE name LIKE %s 
        AND conflicts_with LIKE %s
        """,
        [f'%{drug1}%', f'%{drug2}%']
    )

    result_list = list(result)

    if result_list:
        r = result_list[0]
        return Response({
            'has_conflict': True,
            'severity': r.interaction_severity,
            'description': r.interaction_description
        })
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

    # فحص التضارب مع كل دواء موجود
    highest_severity = None
    conflict_description = ''

    print(f"\n=== INTERACTION CHECK ===")
    print(f"New medicine: {new_medicine.name} | active: {new_medicine.active_ingredient} | conflicts_with: {new_medicine.conflicts_with}")

    for um in user_medicines:
        print(f"Checking against: {um.catalog.name} | active: {um.catalog.active_ingredient} | conflicts_with: {um.catalog.conflicts_with}")

        # Get all conflict entries for existing medicine
        existing_conflicts = Medicine.objects.filter(
            name__icontains=um.catalog.name
        )

        conflict = None
        for ec in existing_conflicts:
            if ec.conflicts_with:
                cw = ec.conflicts_with.lower()
                new_active = new_medicine.active_ingredient.lower()
                new_name   = new_medicine.name.lower()
                print(f"  [DIR1] conflicts_with={cw!r} | new_active={new_active!r} | new_name={new_name!r}")
                if cw in new_active or cw in new_name:
                    conflict = ec
                    print(f"  [DIR1] MATCH!")
                    break

        # Check reverse direction
        if not conflict:
            new_conflicts = Medicine.objects.filter(
                name__icontains=new_medicine.name
            )
            for nc in new_conflicts:
                if nc.conflicts_with:
                    cw = nc.conflicts_with.lower()
                    ex_active = um.catalog.active_ingredient.lower()
                    ex_name   = um.catalog.name.lower()
                    print(f"  [DIR2] conflicts_with={cw!r} | ex_active={ex_active!r} | ex_name={ex_name!r}")
                    if cw in ex_active or cw in ex_name:
                        conflict = nc
                        print(f"  [DIR2] MATCH!")
                        break

        if conflict:
            sev = (conflict.interaction_severity or '').strip().capitalize()
            print(f"  CONFLICT FOUND! severity raw={conflict.interaction_severity!r} -> normalized={sev}")
            if sev == 'High':
                highest_severity = 'High'
                conflict_description = conflict.interaction_description
                break
            elif sev == 'Medium':
                highest_severity = 'Medium'
                conflict_description = conflict.interaction_description
            elif sev == 'Low' and highest_severity is None:
                highest_severity = 'Low'
                conflict_description = conflict.interaction_description

    # فحص التداخل حسب المواد الفعالة (بيانات DDInter)
    new_ingredients = ingredient_names(new_medicine.active_ingredient)
    for um in user_medicines:
        found = find_interaction(new_ingredients, ingredient_names(um.catalog.active_ingredient))
        if found and SEVERITY_RANK[found[0]] > SEVERITY_RANK.get(highest_severity, 0):
            highest_severity = found[0]
            conflict_description = f'Interaction between {found[1]} (DDInter data)'
            print(f"  [DDInter] {found[1]} -> {found[0]}")

    print(f"=== RESULT: highest_severity={highest_severity!r} ===\n")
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
            'description': conflict_description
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

            # فحص الاتجاه الأول
            found = False
            for ec in Medicine.objects.filter(name__icontains=um1.catalog.name):
                if ec.conflicts_with:
                    cw = ec.conflicts_with.lower()
                    if cw in um2.catalog.active_ingredient.lower() or cw in um2.catalog.name.lower():
                        count += 1
                        found = True
                        break
            if found:
                continue

            # فحص الاتجاه العكسي
            for ec in Medicine.objects.filter(name__icontains=um2.catalog.name):
                if ec.conflicts_with:
                    cw = ec.conflicts_with.lower()
                    if cw in um1.catalog.active_ingredient.lower() or cw in um1.catalog.name.lower():
                        count += 1
                        break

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

    # Update allowed fields
    medicine.dosage = request.data.get('dosage', medicine.dosage)
    medicine.instructions = request.data.get('instructions', medicine.instructions)
    medicine.start_date = request.data.get('start_date', medicine.start_date)
    medicine.end_date = request.data.get('end_date', medicine.end_date)
    medicine.duration_type = request.data.get('duration_type', medicine.duration_type)
    medicine.save()

    serializer = UserMedicineSerializer(medicine)
    return Response({
        'message': 'Medicine updated successfully',
        'data': serializer.data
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
        return Response({'error': 'name is required'},
                        status=status.HTTP_400_BAD_REQUEST)

    # المواد الفعالة: قائمة (active_ingredients) أو نص واحد (active_ingredient)
    ingredients = request.data.get('active_ingredients')
    if isinstance(ingredients, list):
        active = ', '.join(str(i).strip() for i in ingredients if str(i).strip())
    else:
        active = (request.data.get('active_ingredient') or '').strip()
    if not active:
        return Response({'error': 'active_ingredient is required'},
                        status=status.HTTP_400_BAD_REQUEST)

    # إذا الدواء موجود بالكتالوج بنفس الاسم، نرجّع الموجود ولا نكرره
    existing = Medicine.objects.filter(name__iexact=name).first()
    if existing:
        return Response({'catalog_id': existing.catalog_id,
                         'name': existing.name,
                         'created': False}, status=status.HTTP_200_OK)

    med = Medicine.objects.create(
        name=name[:150],
        active_ingredient=active[:200],
        strength=(request.data.get('strength') or None),
        form=(request.data.get('form') or None),
        description=(request.data.get('description') or None),
    )
    return Response({'catalog_id': med.catalog_id,
                     'name': med.name,
                     'created': True}, status=status.HTTP_201_CREATED)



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
    scanned_text = request.data.get('scanned_text', '').strip()
    if not scanned_text:
        return Response({'error': 'scanned_text is required'},
                        status=status.HTTP_400_BAD_REQUEST)

    try:
        from .gemini_service import identify_medicine as gemini_identify
        result = gemini_identify(scanned_text)
        return Response(result, status=status.HTTP_200_OK)
    except Exception as e:
        return Response({'error': 'AI service failed', 'detail': str(e)},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)
