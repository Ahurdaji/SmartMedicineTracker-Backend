# Table for "forgot password" codes.
# The 6-digit code itself is never saved, only a hash of it (like passwords).

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0004_ai_and_interaction_tables'),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                CREATE TABLE [Password_Reset_Codes] (
                    [reset_id]   INT IDENTITY(1,1) PRIMARY KEY,
                    [user_id]    INT NOT NULL REFERENCES [Users]([user_id]) ON DELETE CASCADE,
                    [code_hash]  NVARCHAR(255) NOT NULL,
                    [created_at] DATETIME2 NOT NULL,
                    [expires_at] DATETIME2 NOT NULL,
                    [attempts]   INT NOT NULL DEFAULT 0,
                    [used]       BIT NOT NULL DEFAULT 0
                );
                CREATE INDEX [IX_Password_Reset_Codes_user] ON [Password_Reset_Codes]([user_id]);
            """,
            reverse_sql="DROP TABLE [Password_Reset_Codes];",
        ),
    ]
