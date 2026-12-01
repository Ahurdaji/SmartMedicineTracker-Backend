import csv
import glob
import os

from django.core.management.base import BaseCommand, CommandError

from api.models import DrugInteraction

# DDInter level -> our severity. "Unknown" is skipped.
LEVELS = {'major': 'High', 'moderate': 'Medium', 'minor': 'Low'}
RANK = {'Low': 1, 'Medium': 2, 'High': 3}


class Command(BaseCommand):
    help = 'Import DDInter CSV files (ddinter_downloads_code_*.csv) into Drug_Interactions.'

    def add_arguments(self, parser):
        parser.add_argument('folder', help='Folder that contains the DDInter CSV files')

    def handle(self, *args, **opts):
        files = sorted(glob.glob(os.path.join(os.path.expanduser(opts['folder']), '*.csv')))
        if not files:
            raise CommandError('No CSV files found in that folder')

        pairs = {}
        for path in files:
            with open(path, encoding='utf-8-sig', newline='') as f:
                for row in csv.DictReader(f):
                    severity = LEVELS.get((row.get('Level') or '').strip().lower())
                    if not severity:
                        continue  # Unknown
                    a = (row.get('Drug_A') or '').strip().lower()
                    b = (row.get('Drug_B') or '').strip().lower()
                    if not a or not b or a == b:
                        continue
                    key = tuple(sorted((a, b)))
                    if key not in pairs or RANK[severity] > RANK[pairs[key]]:
                        pairs[key] = severity

        self.stdout.write(f'{len(pairs)} unique pairs ready, replacing old data...')
        DrugInteraction.objects.all().delete()
        batch = []
        for (a, b), severity in pairs.items():
            batch.append(DrugInteraction(drug_a=a, drug_b=b, severity=severity))
            if len(batch) == 500:
                DrugInteraction.objects.bulk_create(batch)
                batch = []
        if batch:
            DrugInteraction.objects.bulk_create(batch)
        self.stdout.write(self.style.SUCCESS(f'Done: {DrugInteraction.objects.count()} rows in Drug_Interactions'))
