from django.db import migrations


# Before the fix in Case.sync_from_specimens(), a coverage entered from the
# case page was saved on the specimen but the case kept its OLD coverage
# columns (read from the prefetched specimens), so its tier was computed from
# stale values: N/A instead of FAIL, B instead of A.
#
# This puts the three coverage columns back in step with the specimens and
# recomputes the tier, for those rows only. Done with .update() on purpose:
# updated_at is left alone, so the case lists do not show every case as
# "updated today".

MIRROR_FIELD = {
    'normal_dna': 'dna_n_coverage',
    'tumour_dna': 'dna_t_coverage',
    'tumour_rna': 'rna_coverage',
}


def tier_for(dna_t, dna_n, rna):
    """Same rule as Case.calculate_tier()."""
    dna = [dna_t, dna_n]
    if any(v is not None and v < 30 for v in dna):
        return 'FAIL'
    if any(v is None for v in dna):
        return 'N/A'
    if dna_t >= 80 and dna_n >= 30 and rna is not None and rna >= 80:
        return 'A'
    if ((30 <= dna_t <= 80 and dna_n >= 30)
            or (dna_t >= 80 and dna_n >= 30 and rna is None)
            or (dna_t >= 80 and dna_n >= 30 and rna is not None and rna < 80)):
        return 'B'
    return 'FAIL'


def resync(apps, schema_editor):
    Case = apps.get_model('core', 'Case')
    Specimen = apps.get_model('core', 'Specimen')

    by_case = {}
    for case_id, specimen_type, coverage in Specimen.objects.values_list(
            'case_id', 'specimen_type', 'coverage'):
        field = MIRROR_FIELD.get(specimen_type)
        if field:
            by_case.setdefault(case_id, {})[field] = coverage

    for case in Case._base_manager.filter(id__in=by_case):
        values = {
            'dna_n_coverage': case.dna_n_coverage,
            'dna_t_coverage': case.dna_t_coverage,
            'rna_coverage': case.rna_coverage,
        }
        values.update(by_case[case.id])
        values['tier'] = tier_for(
            values['dna_t_coverage'], values['dna_n_coverage'], values['rna_coverage'])

        current = {name: getattr(case, name) for name in values}
        if current != values:
            Case._base_manager.filter(pk=case.pk).update(**values)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0043_specimen_failed_flag"),
    ]

    operations = [
        # Nothing to undo: the previous values were wrong.
        migrations.RunPython(resync, migrations.RunPython.noop),
    ]
