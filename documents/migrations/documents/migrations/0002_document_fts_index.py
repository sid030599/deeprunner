from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("documents", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            """
            CREATE INDEX CONCURRENTLY IF NOT EXISTS documents_document_fts_idx
            ON documents_document
            USING GIN (to_tsvector('english', title || ' ' || content));
            """,
            """
            DROP INDEX IF EXISTS documents_document_fts_idx;
            """,
        ),
    ]