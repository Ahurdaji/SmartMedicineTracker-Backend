# Make text columns that users type into able to store Arabic.
#
# In SQL Server, VARCHAR / TEXT columns cannot hold Arabic letters: anything
# Arabic is saved as "???". NVARCHAR stores any language (Unicode).
# Example of the bug: typing the dose "حبة" showed "???" in the app.
#
# Note: text that was already saved as "???" cannot be recovered;
# it has to be typed again after this migration.

from django.db import migrations

# (table, column, new type, old type, nullable)
COLUMNS = [
    ('Medicines', 'dosage', 'NVARCHAR(50)', 'VARCHAR(50)', True),
    ('Medicines', 'instructions', 'NVARCHAR(150)', 'VARCHAR(150)', True),
    ('Medicine_Catalog', 'name', 'NVARCHAR(150)', 'VARCHAR(150)', False),
    ('Medicine_Catalog', 'active_ingredient', 'NVARCHAR(200)', 'VARCHAR(200)', False),
    ('Medicine_Catalog', 'strength', 'NVARCHAR(50)', 'VARCHAR(50)', True),
    ('Medicine_Catalog', 'form', 'NVARCHAR(50)', 'VARCHAR(50)', True),
    ('Medicine_Catalog', 'description', 'NVARCHAR(MAX)', 'TEXT', True),
    ('Users', 'name', 'NVARCHAR(100)', 'VARCHAR(100)', False),
]


def _alter(new):
    sql = []
    for table, column, new_type, old_type, nullable in COLUMNS:
        col_type = new_type if new else old_type
        null_sql = 'NULL' if nullable else 'NOT NULL'
        sql.append(f'ALTER TABLE [{table}] ALTER COLUMN [{column}] {col_type} {null_sql};')
    return '\n'.join(sql)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0001_initial'),
    ]

    operations = [
        migrations.RunSQL(sql=_alter(new=True), reverse_sql=_alter(new=False)),
    ]
