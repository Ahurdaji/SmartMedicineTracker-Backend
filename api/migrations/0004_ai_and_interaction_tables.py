# Tables the Gemini search / DDInter interaction check and the safety profile need.
# Every step only runs when the table is missing, so it is safe on any copy of the database.
#
# Drug_Interactions layout: names lowercase, drug_a < drug_b, severity High / Medium / Low.
# Fill it with:  python manage.py import_ddinter <folder with the DDInter CSV files>
# An older copy of the table with a "level" column (Major / Moderate / Minor) is converted
# into this layout, and the old table is kept as Drug_Interactions_ddinter_raw.

from django.db import migrations

SQL = """
IF OBJECT_ID('Drug_Interactions') IS NOT NULL AND COL_LENGTH('Drug_Interactions', 'level') IS NOT NULL
    AND OBJECT_ID('Drug_Interactions_ddinter_raw') IS NULL
    EXEC sp_rename 'Drug_Interactions', 'Drug_Interactions_ddinter_raw';

IF OBJECT_ID('Drug_Interactions') IS NULL
    CREATE TABLE Drug_Interactions (
        interaction_id INT IDENTITY(1,1) PRIMARY KEY,
        drug_a NVARCHAR(200) NOT NULL,
        drug_b NVARCHAR(200) NOT NULL,
        severity NVARCHAR(10) NOT NULL
    );

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_Drug_Interactions_pair')
    CREATE INDEX IX_Drug_Interactions_pair ON Drug_Interactions (drug_a, drug_b);

IF OBJECT_ID('Drug_Interactions_ddinter_raw') IS NOT NULL AND NOT EXISTS (SELECT 1 FROM Drug_Interactions)
    EXEC('
    INSERT INTO Drug_Interactions (drug_a, drug_b, severity)
    SELECT a, b, CASE MAX(r) WHEN 3 THEN ''High'' WHEN 2 THEN ''Medium'' ELSE ''Low'' END
    FROM (
        SELECT CASE WHEN LOWER(drug_a) COLLATE Latin1_General_BIN2 < LOWER(drug_b) COLLATE Latin1_General_BIN2
                    THEN LOWER(drug_a) ELSE LOWER(drug_b) END AS a,
               CASE WHEN LOWER(drug_a) COLLATE Latin1_General_BIN2 < LOWER(drug_b) COLLATE Latin1_General_BIN2
                    THEN LOWER(drug_b) ELSE LOWER(drug_a) END AS b,
               CASE level WHEN ''Major'' THEN 3 WHEN ''Moderate'' THEN 2 ELSE 1 END AS r
        FROM Drug_Interactions_ddinter_raw
        WHERE level IN (''Major'', ''Moderate'', ''Minor'') AND LOWER(drug_a) <> LOWER(drug_b)
    ) t
    GROUP BY a, b');

-- Ingredient that is not in DDInter -> closely related ingredient that is (e.g. dexketoprofen -> ketoprofen).
-- related = NULL means "checked, nothing close enough": the app then says there is no verified interaction info.
IF OBJECT_ID('Ingredient_Mapping') IS NULL
    CREATE TABLE Ingredient_Mapping (
        ingredient NVARCHAR(200) NOT NULL PRIMARY KEY,
        related NVARCHAR(200) NULL,
        reason NVARCHAR(400) NULL,
        source NVARCHAR(20) NOT NULL DEFAULT 'gemini'
    );

IF NOT EXISTS (SELECT 1 FROM Ingredient_Mapping WHERE ingredient = 'dexketoprofen')
    INSERT INTO Ingredient_Mapping (ingredient, related, reason, source)
    VALUES ('dexketoprofen', 'ketoprofen', 'Dexketoprofen is the active form (S-enantiomer) of ketoprofen.', 'manual');

-- Chronic diseases / allergies / safety profile (models are managed=False)
IF OBJECT_ID('User_Chronic_Diseases') IS NULL
    CREATE TABLE User_Chronic_Diseases (disease_id INT IDENTITY(1,1) PRIMARY KEY, user_id INT NOT NULL,
                                        disease_name NVARCHAR(100) NOT NULL);
IF OBJECT_ID('User_Drug_Allergies') IS NULL
    CREATE TABLE User_Drug_Allergies (allergy_id INT IDENTITY(1,1) PRIMARY KEY, user_id INT NOT NULL,
                                      allergy_name NVARCHAR(100) NOT NULL);
IF OBJECT_ID('User_Safety_Profile') IS NULL
    CREATE TABLE User_Safety_Profile (user_id INT PRIMARY KEY, is_active BIT NOT NULL DEFAULT 0);
"""


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0003_user_phone'),
    ]

    operations = [
        migrations.RunSQL(sql=SQL, reverse_sql=migrations.RunSQL.noop),
    ]
