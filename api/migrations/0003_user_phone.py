# Add an optional phone number to Users, stored in two parts:
#   phone_country_code  -> "+90"
#   phone_number        -> "5313792686"  (digits only, no country code, no leading 0)

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0002_arabic_text_columns'),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                ALTER TABLE [Users] ADD [phone_country_code] NVARCHAR(5) NULL;
                ALTER TABLE [Users] ADD [phone_number] NVARCHAR(15) NULL;
            """,
            reverse_sql="""
                ALTER TABLE [Users] DROP COLUMN [phone_country_code];
                ALTER TABLE [Users] DROP COLUMN [phone_number];
            """,
        ),
    ]
