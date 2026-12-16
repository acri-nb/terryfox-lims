"""
Suite de tests d'amorce du TerryFox LIMS.

Ces tests tournent sur une base de test creee et detruite par Django : ils ne
touchent jamais db.sqlite3. Lancer avec :

    python manage.py test core
    python manage.py test core.TierCalculationTests

Ils couvrent en priorite ce qui, en cas de regression, fait perdre ou fausser
des donnees : le calcul du tier, la suppression douce, et l'import CSV.
"""

import csv
import io
import re
import zipfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Group, Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.db.utils import IntegrityError
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone

from . import statuses
from .forms import CaseForm, SpecimenForm
from .models import (
    BatchOperation, Case, Comment, Favorite, IdentifierSequence, Project, ProjectLead,
    Specimen, format_acc,
)


def envoi_creation(**champs):
    """Un envoi valide vers case_create ou batch_case_create.

    Les tests ecrivaient ce dictionnaire a la main. Chaque nouveau champ
    obligatoire les cassait alors tous d'un coup, pour une raison sans rapport
    avec ce qu'ils verifient -- ce qui rend le vrai signal difficile a lire.
    Les surcharges passent en arguments nommes.
    """
    envoi = {
        "specimen_types": [Specimen.TYPE_NORMAL_DNA, Specimen.TYPE_TUMOUR_DNA,
                           Specimen.TYPE_TUMOUR_RNA],
        "preservation": Specimen.PRESERVATION_FF,
        "sequencing_centre": Specimen.SEQ_CENTRE_ACRI,
    }
    envoi.update(champs)
    return envoi


def envoi_projet(**champs):
    """Un envoi valide vers project_create / project_update.

    Meme raison que envoi_creation() : ProjectForm porte maintenant deux menus
    obligatoires, kind et phase. Un envoi ecrit a la main se brise des qu'un
    troisieme apparait, pour une raison sans rapport avec ce que le test
    verifie.
    """
    from .models import Project as _P
    envoi = {
        "name": "Projet",
        "description": "",
        "kind": _P.KIND_RESEARCH,
        "phase": _P.PHASE_2,
    }
    envoi.update(champs)
    return envoi


def make_editor(username="editor1"):
    """Un utilisateur du groupe editor, avec les permissions CRUD sur core.

    Les permissions des groupes ne sont pas gerees dans le code (elles sont
    posees en base via l'admin), donc un groupe 'editor' vierge n'a aucun droit
    dans une base de test : on les attribue explicitement ici.
    """
    user = User.objects.create_user(username=username, password="x")
    group, _ = Group.objects.get_or_create(name="editor")
    group.permissions.set(
        Permission.objects.filter(
            content_type__app_label="core",
            codename__in=[
                "add_project", "change_project", "delete_project", "view_project",
                "add_case", "change_case", "delete_case", "view_case",
                "add_projectlead", "change_projectlead", "delete_projectlead", "view_projectlead",
            ],
        )
    )
    user.groups.add(group)
    return user


class TierCalculationTests(TestCase):
    """Le tier est derive des couvertures et jamais saisi.

    Ces valeurs sont le fichier de reference : elles encodent les criteres
    valides par le consortium. Toute modification des seuils doit passer par
    une mise a jour deliberee de ce test, pas par un effet de bord.
    """

    CASES = [
        # (dna_t, dna_n, rna, tier attendu, description)
        (85, 35, 120, "A", "DNA(T)>=80, DNA(N)>=30, RNA>=80"),
        (80, 30, 80, "A", "exactement aux seuils"),
        (75, 35, None, "B", "DNA(T) entre 30 et 80, pas d'ARN"),
        (50, 40, 50, "B", "DNA(T) entre 30 et 80, ARN faible"),
        (30, 30, None, "B", "seuils inferieurs"),
        (85, 35, None, "B", "DNA(T) eleve mais aucune valeur d'ARN"),
        (85, 35, 79, "B", "ARN juste sous le seuil de Tier A"),
        (29, 35, 100, "FAIL", "DNA(T) sous 30"),
        (85, 29, 100, "FAIL", "DNA(N) sous 30"),
        # Missing DNA coverage means not analysed yet: N/A, not FAIL
        # (requested by the consortium, Nov 2026).
        (None, 35, 100, "N/A", "DNA(T) manquant"),
        (85, None, 100, "N/A", "DNA(N) manquant"),
        (None, None, None, "N/A", "aucune couverture"),
        # ...unless the DNA coverage already entered is below 30X.
        (None, 20, None, "FAIL", "DNA(T) manquant, DNA(N) sous 30"),
        (20, None, None, "FAIL", "DNA(N) manquant, DNA(T) sous 30"),
    ]

    def test_tier_reference(self):
        for dna_t, dna_n, rna, expected, label in self.CASES:
            with self.subTest(label=label):
                case = Case(dna_t_coverage=dna_t, dna_n_coverage=dna_n, rna_coverage=rna)
                self.assertEqual(case.calculate_tier(), expected, label)

    def test_tier_is_overwritten_on_save(self):
        """Poser un tier a la main ne doit avoir aucun effet."""
        user = User.objects.create_user("u1", password="x")
        project = Project.objects.create(name="P", created_by=user)
        case = Case.objects.create(
            project=project, name="ACC-0001",
            dna_t_coverage=10, dna_n_coverage=10, tier="A",
        )
        self.assertEqual(case.tier, "FAIL")


class TierNotAnalyzedTests(TestCase):
    """A case whose DNA coverage is not in yet reads N/A, not FAIL."""

    def setUp(self):
        self.admin = User.objects.create_superuser("na_admin", password="x")
        self.project = Project.objects.create(name="P na", created_by=self.admin)
        self.client = Client()
        self.client.force_login(self.admin)

    def test_a_new_case_reads_na_and_moves_once_coverage_arrives(self):
        case = Case.objects.create(project=self.project, biobank_id="NA-001")
        case.ensure_specimens()
        case.refresh_from_db()
        self.assertEqual(case.tier, Case.TIER_NA)
        for specimen in case.specimens.all():
            specimen.coverage = {"normal_dna": 35, "tumour_dna": 85, "tumour_rna": 90}[
                specimen.specimen_type]
            specimen.save()
        case.refresh_from_db()
        self.assertEqual(case.tier, Case.TIER_A)

    def test_pages_render_the_na_badge_with_a_valid_class(self):
        case = Case.objects.create(project=self.project, biobank_id="NA-002")
        case.ensure_specimens()
        urls = [
            reverse("home"),
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            reverse("case_detail", kwargs={"case_id": case.id}),
        ]
        for url in urls:
            page = self.client.get(url).content.decode()
            self.assertIn('badge-NA', page, url)
            self.assertNotIn('badge-N/A', page, url)

    def test_the_tier_filter_offers_na(self):
        Case.objects.create(project=self.project, biobank_id="NA-003").ensure_specimens()
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"tier": "N/A"}).content.decode()
        self.assertIn("NA-003", page)
        page = self.client.get(url, {"tier": "FAIL"}).content.decode()
        self.assertNotIn("NA-003", page)


class TierNotAnalyzedMigrationTests(TransactionTestCase):
    """Migration 0042 turns FAIL into N/A only where a DNA coverage is missing."""

    before = [("core", "0041_case_he_clinical_uploaded")]
    after = [("core", "0042_case_tier_not_analyzed")]

    def setUp(self):
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(self.before)
        old = self.executor.loader.project_state(self.before).apps
        Project_ = old.get_model("core", "Project")
        Case_ = old.get_model("core", "Case")
        User_ = old.get_model("auth", "User")
        owner = User_.objects.create(username="mig_na_owner")
        project = Project_.objects.create(name="P mig na", created_by_id=owner.id)
        rows = {
            "no-coverage": (None, None, "FAIL"),
            "dna-t-missing": (None, 40, "FAIL"),
            "partial-low": (None, 20, "FAIL"),
            "low": (20, 40, "FAIL"),
            "tier-a": (85, 35, "A"),
        }
        for name, (t, n, tier) in rows.items():
            Case_.objects.create(project=project, name=name, dna_t_coverage=t,
                                 dna_n_coverage=n, tier=tier)

    def tearDown(self):
        MigrationExecutor(connection).migrate(
            MigrationExecutor(connection).loader.graph.leaf_nodes())

    def _tiers(self, state):
        apps = MigrationExecutor(connection).loader.project_state(state).apps
        Case_ = apps.get_model("core", "Case")
        return dict(Case_.objects.values_list("name", "tier"))

    def test_forward_and_back(self):
        self.executor.loader.build_graph()
        self.executor.migrate(self.after)
        self.assertEqual(self._tiers(self.after), {
            "no-coverage": "N/A", "dna-t-missing": "N/A",
            "partial-low": "FAIL", "low": "FAIL", "tier-a": "A",
        })
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        tiers = self._tiers(self.before)
        self.assertEqual(tiers["no-coverage"], "FAIL")
        self.assertEqual(tiers["dna-t-missing"], "FAIL")


class ResyncCoverageMigrationTests(TransactionTestCase):
    """Migration 0044 copies specimen coverage back onto stale cases."""

    before = [("core", "0043_specimen_failed_flag")]
    after = [("core", "0044_resync_case_coverage_and_tier")]

    def setUp(self):
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(self.before)
        old = self.executor.loader.project_state(self.before).apps
        Project_ = old.get_model("core", "Project")
        Case_ = old.get_model("core", "Case")
        Specimen_ = old.get_model("core", "Specimen")
        User_ = old.get_model("auth", "User")
        owner = User_.objects.create(username="mig_resync_owner")
        project = Project_.objects.create(name="P mig resync", created_by_id=owner.id)
        # (case columns N, T, R, stored tier) and (specimen N, T, R)
        rows = {
            "stale-na": ((None, None, None, "N/A"), (16.8, 48.8, 129.1)),
            "stale-b": ((40.0, 87.0, None, "B"), (40.0, 87.0, 130.0)),
            "in-sync": ((35.0, 90.0, 100.0, "A"), (35.0, 90.0, 100.0)),
        }
        types = ("normal_dna", "tumour_dna", "tumour_rna")
        for name, ((n, t, r, tier), specimen_cov) in rows.items():
            case = Case_.objects.create(project=project, name=name, dna_n_coverage=n,
                                        dna_t_coverage=t, rna_coverage=r, tier=tier)
            for specimen_type, cov in zip(types, specimen_cov):
                Specimen_.objects.create(case=case, specimen_type=specimen_type,
                                         coverage=cov)
        self.updated_before = dict(Case_.objects.values_list("name", "updated_at"))

    def tearDown(self):
        MigrationExecutor(connection).migrate(
            MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_forward(self):
        self.executor.loader.build_graph()
        self.executor.migrate(self.after)
        apps = MigrationExecutor(connection).loader.project_state(self.after).apps
        Case_ = apps.get_model("core", "Case")
        rows = {c.name: c for c in Case_.objects.all()}
        self.assertEqual(rows["stale-na"].tier, "FAIL")
        self.assertEqual(rows["stale-na"].dna_n_coverage, 16.8)
        self.assertEqual(rows["stale-b"].tier, "A")
        self.assertEqual(rows["in-sync"].tier, "A")
        for name, case in rows.items():
            self.assertEqual(case.updated_at, self.updated_before[name],
                             f"{name}: updated_at must not move")


class SoftDeleteTests(TestCase):
    """Rien ne doit quitter la base par le chemin d'une interface web."""

    def setUp(self):
        self.user = User.objects.create_user("u2", password="x")
        self.project = Project.objects.create(name="Projet test", created_by=self.user)
        for i in range(5):
            case = Case.objects.create(
                project=self.project, name=f"ACC-{i:04d}",
                dna_t_coverage=85, dna_n_coverage=35, rna_coverage=100,
            )
            Comment.objects.create(case=case, text=f"note {i}", user=self.user)

    def test_project_delete_hides_but_keeps_everything(self):
        self.project.soft_delete()

        self.assertEqual(Project.objects.count(), 0)
        self.assertEqual(Case.objects.count(), 0)
        # ... mais tout est toujours la
        self.assertEqual(Project.all_objects.count(), 1)
        self.assertEqual(Case.all_objects.count(), 5)
        self.assertEqual(Comment.objects.count(), 5)

    def test_restore_brings_back_exactly_what_was_removed(self):
        already_gone = Case.objects.first()
        already_gone.soft_delete()

        self.project.soft_delete()
        self.project.restore()

        # Le cas supprime AVANT le projet doit rester supprime.
        self.assertEqual(Case.objects.count(), 4)
        self.assertEqual(Project.objects.count(), 1)

    def test_comment_of_deleted_case_still_resolves(self):
        """base_manager_name : traverser la cle etrangere ne doit pas lever."""
        case = Case.objects.first()
        case.soft_delete()
        comment = Comment.objects.filter(case_id=case.id).first()
        self.assertEqual(comment.case.name, case.name)
        self.assertEqual(comment.case.project.name, "Projet test")

    def test_delete_view_requires_exact_project_name(self):
        editor = make_editor()
        client = Client()
        client.force_login(editor)
        url = reverse("project_delete", kwargs={"project_id": self.project.id})

        client.post(url, {"confirm_name": "mauvais nom"})
        self.assertEqual(Project.objects.count(), 1, "un nom errone ne doit rien supprimer")

        client.post(url, {"confirm_name": self.project.name})
        self.assertEqual(Project.objects.count(), 0)


class CsvImportTests(TestCase):
    """Une cellule vide veut dire 'inchange', jamais 'efface'."""

    def setUp(self):
        self.editor = make_editor("editor2")
        self.project = Project.objects.create(name="P CSV", created_by=self.editor)
        self.case = Case.objects.create(
            project=self.project, name="ACC-0042", biobank_id="N-BBN 440",
            dna_t_coverage=82.46, dna_n_coverage=34.22, rna_coverage=136.3,
        )
        self.client = Client()
        self.client.force_login(self.editor)

    def _import(self, body):
        return self.client.post(
            reverse("csv_case_import", kwargs={"project_id": self.project.id}),
            {"csv_file": SimpleUploadedFile("t.csv", body.encode(), content_type="text/csv")},
            follow=True,
        )

    def test_blank_cells_do_not_erase_coverage(self):
        self.assertEqual(self.case.tier, "A")
        self._import("CaseID,Other_ID,Status,DNAT,DNAN,RNA\nACC-0042,,Completed,,,\n")

        self.case.refresh_from_db()
        self.assertEqual(self.case.dna_t_coverage, 82.46)
        self.assertEqual(self.case.dna_n_coverage, 34.22)
        self.assertEqual(self.case.rna_coverage, 136.3)
        self.assertEqual(self.case.biobank_id, "N-BBN 440")
        self.assertEqual(self.case.tier, "A", "le tier ne doit pas basculer en FAIL")

    def test_supplied_values_still_overwrite(self):
        self._import("CaseID,Other_ID,Status,DNAT,DNAN,RNA\nACC-0042,,Completed,123.4,,\n")

        self.case.refresh_from_db()
        self.assertEqual(self.case.dna_t_coverage, 123.4)
        self.assertEqual(self.case.dna_n_coverage, 34.22, "les cellules vides restent inchangees")

    def test_both_biobank_headers_are_accepted(self):
        """Les equipes ont des fichiers au format Other_ID : ils doivent marcher."""
        for header in ("Biobank_ID", "Other_ID"):
            with self.subTest(header=header):
                self._import(
                    f"CaseID,{header},Status,DNAT,DNAN,RNA\n"
                    f"ACC-0042,VIA-{header},Completed,,,\n"
                )
                self.case.refresh_from_db()
                self.assertEqual(self.case.biobank_id, f"VIA-{header}")

    def test_new_case_is_created_with_blanks_as_null(self):
        self._import("CaseID,Other_ID,Status,DNAT,DNAN,RNA\nACC-9999,,Received,,,\n")

        new = Case.objects.get(name="ACC-9999")
        self.assertIsNone(new.dna_t_coverage)
        self.assertEqual(new.tier, "N/A")


class ProjectListingTests(TestCase):
    """Pagination et absence de N+1 sur la page projet.

    Avant correction : 522 requetes, 1,1 s et 926 Ko pour les 256 cas de P06,
    parce que chaque carte appelait case.accessions.count et case.comments.count.
    """

    PAGE_SIZE = 100

    def setUp(self):
        self.admin = User.objects.create_superuser("admin2", password="x")
        self.project = Project.objects.create(name="P gros", created_by=self.admin)
        for i in range(250):
            case = Case.objects.create(
                project=self.project, name=f"ACC-{i:04d}",
                status=Case.STATUS_COMPLETED,
                dna_t_coverage=85, dna_n_coverage=35, rna_coverage=100,
            )
            if i < 10:
                Comment.objects.create(case=case, text="note", user=self.admin)
        self.client = Client()
        self.client.force_login(self.admin)
        self.url = reverse("project_detail", kwargs={"project_id": self.project.id})

    def test_query_count_does_not_grow_with_case_count(self):
        """L'invariant qui compte n'est pas un chiffre absolu, c'est l'absence de N+1.

        On compare un petit projet a un gros : le nombre de requetes doit etre
        identique. Avec l'ancien code il valait 2xN+10, soit 522 pour 256 cas.
        """
        small = Project.objects.create(name="P petit", created_by=self.admin)
        for i in range(3):
            case = Case.objects.create(project=small, name=f"ACC-9{i:03d}")
            Comment.objects.create(case=case, text="note", user=self.admin)

        small_url = reverse("project_detail", kwargs={"project_id": small.id})
        with CaptureQueriesContext(connection) as few:
            self.client.get(small_url)
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.url)

        self.assertEqual(
            len(few.captured_queries), len(many.captured_queries),
            f"3 cas -> {len(few.captured_queries)} requetes, "
            f"250 cas -> {len(many.captured_queries)} : le nombre de requetes "
            f"depend du nombre de cas, le N+1 est de retour",
        )
        self.assertLess(len(many.captured_queries), 20)

    def test_pages_cover_every_case_exactly_once(self):
        seen = []
        for page in (1, 2, 3):
            response = self.client.get(self.url, {"page": page})
            seen += [c.name for c in response.context["cases"]]
        self.assertEqual(len(seen), 250)
        self.assertEqual(len(set(seen)), 250, "un cas apparait sur deux pages")

    def test_out_of_range_and_invalid_pages_do_not_500(self):
        for page in ("0", "999", "abc", "-1", ""):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(self.url, {"page": page}).status_code, 200)

    def test_filters_survive_pagination(self):
        response = self.client.get(self.url, {"status": Case.STATUS_COMPLETED, "page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"status={Case.STATUS_COMPLETED}", response.context["querystring"])

    def test_statistics_cover_all_cases_not_just_the_page(self):
        response = self.client.get(self.url)
        self.assertEqual(len(response.context["cases"]), self.PAGE_SIZE)
        self.assertEqual(response.context["total_cases"], 250)

    def test_annotated_counts_match_reality(self):
        response = self.client.get(self.url)
        for case in list(response.context["cases"])[:15]:
            with self.subTest(case=case.name):
                self.assertEqual(case.comments_count, case.comments.count())
                self.assertEqual(case.accessions_count, case.accessions.count())

    def test_deleted_cases_never_appear(self):
        Case.objects.filter(name__lt="ACC-0010").update(deleted_at=timezone.now())
        response = self.client.get(self.url)
        self.assertEqual(response.context["filtered_count"], 240)


class IdentifierTests(TestCase):
    """L'ACC est genere par le LIMS ; le Biobank ID est ce par quoi on cherche."""

    def setUp(self):
        self.editor = make_editor("editor4")
        self.project = Project.objects.create(name="P ids", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def test_acc_is_assigned_and_formatted(self):
        case = Case.objects.create(project=self.project, biobank_id="N-BBN 1")
        self.assertIsNotNone(case.acc_number)
        self.assertEqual(case.name, format_acc(case.acc_number))

    def test_acc_numbers_never_repeat(self):
        numbers = {Case.objects.create(project=self.project).acc_number for _ in range(20)}
        self.assertEqual(len(numbers), 20)

    def test_allocation_is_monotonic_and_skips_no_gaps_backwards(self):
        first = IdentifierSequence.allocate(3)
        second = IdentifierSequence.allocate(2)
        self.assertEqual(first, list(range(first[0], first[0] + 3)))
        self.assertGreater(second[0], first[-1], "le compteur ne doit jamais revenir en arriere")

    def test_deleting_a_case_does_not_free_its_number_for_reuse(self):
        case = Case.objects.create(project=self.project)
        taken = case.acc_number
        case.soft_delete()
        self.assertGreater(Case.objects.create(project=self.project).acc_number, taken)

    def test_duplicate_acc_is_refused(self):
        from django.db.utils import IntegrityError
        case = Case.objects.create(project=self.project)
        with self.assertRaises(IntegrityError):
            Case.objects.create(project=self.project, acc_number=case.acc_number)

    def test_biobank_id_is_normalised(self):
        case = Case.objects.create(project=self.project, biobank_id="   N-BBN 9   ")
        self.assertEqual(case.biobank_id, "N-BBN 9")
        self.assertIsNone(Case.objects.create(project=self.project, biobank_id="   ").biobank_id)

    def test_duplicate_biobank_id_names_the_conflicting_case(self):
        existing = Case.objects.create(project=self.project, biobank_id="N-BBN 42")
        response = self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="n-bbn 42"),
        )
        body = response.content.decode()
        self.assertIn(existing.name, body, "le message doit nommer le cas en conflit")
        self.assertIn(self.project.name, body, "et son projet")

    def test_duplicate_biobank_id_can_be_forced(self):
        Case.objects.create(project=self.project, biobank_id="N-BBN 43")
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="N-BBN 43", specimen_types=["normal_dna"],
                           confirm_duplicate="1"),
        )
        self.assertEqual(Case.objects.filter(biobank_id="N-BBN 43").count(), 2)

    def test_project_search_finds_by_acc_and_by_biobank_id(self):
        case = Case.objects.create(project=self.project, biobank_id="N-BBN 77")
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        for term in (case.name, "N-BBN 77", "bbn 77"):
            with self.subTest(term=term):
                found = [c.name for c in self.client.get(url, {"name": term}).context["cases"]]
                self.assertIn(case.name, found)

    def test_global_search_spans_projects(self):
        other = Project.objects.create(name="P autre", created_by=self.editor)
        here = Case.objects.create(project=self.project, biobank_id="SHARED-1")
        there = Case.objects.create(project=other, biobank_id="SHARED-2")
        results = self.client.get(reverse("case_search"), {"q": "SHARED"}).context["results"]
        self.assertEqual({c.name for c in results}, {here.name, there.name})

    def test_batch_paste_creates_one_case_per_line(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="L-1\nL-2\n\n  L-3  ", status=Case.STATUS_CREATED),
        )
        created = Case.objects.filter(biobank_id__startswith="L-").order_by("acc_number")
        self.assertEqual([c.biobank_id for c in created], ["L-1", "L-2", "L-3"])
        numbers = [c.acc_number for c in created]
        self.assertEqual(numbers, list(range(numbers[0], numbers[0] + 3)))

    def test_batch_refuses_a_list_repeating_itself(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="D-1\nD-2\nD-1", status=Case.STATUS_CREATED),
        )
        self.assertEqual(Case.objects.count(), 0, "aucun cas ne doit etre cree")


class PriorityTests(TestCase):
    """Un cas urgent qui sort de l'ecran par le defilement vide la demande."""

    def setUp(self):
        self.editor = make_editor("editor5")
        self.project = Project.objects.create(name="P prio", created_by=self.editor)
        # Cree dans l'ordre alphabetique inverse de la priorite, pour que seul
        # l'epinglage puisse expliquer l'ordre obtenu.
        self.ordinaire = Case.objects.create(project=self.project, biobank_id="B-1")
        self.urgent = Case.objects.create(project=self.project, biobank_id="B-2", is_priority=True)
        self.client = Client()
        self.client.force_login(self.editor)
        self.url = reverse("project_detail", kwargs={"project_id": self.project.id})

    def test_priority_defaults_to_false(self):
        self.assertFalse(self.ordinaire.is_priority)

    def test_priority_cases_are_pinned_first(self):
        listed = [c.name for c in self.client.get(self.url).context["cases"]]
        self.assertEqual(listed[0], self.urgent.name)
        self.assertLess(self.urgent.acc_number, 10 ** 9)
        self.assertGreater(self.urgent.acc_number, self.ordinaire.acc_number,
                           "l'urgent a pourtant un ACC plus grand")

    def test_priority_filter_narrows_the_list(self):
        response = self.client.get(self.url, {"priority": "on"})
        self.assertEqual([c.name for c in response.context["cases"]], [self.urgent.name])

    def test_priority_is_visible_in_the_list(self):
        body = self.client.get(self.url).content.decode()
        self.assertIn("is-priority", body, "le filet ambre doit etre pose sur la carte")

    def test_batch_can_flag_the_whole_batch(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="U-1\nU-2", status=Case.STATUS_CREATED,
                           is_priority="on", specimen_types=["normal_dna"]),
        )
        created = Case.objects.filter(biobank_id__startswith="U-")
        self.assertEqual(created.count(), 2)
        self.assertTrue(all(c.is_priority for c in created))

    def test_case_form_can_set_and_clear_the_flag(self):
        url = reverse("case_detail", kwargs={"case_id": self.ordinaire.id})
        self.client.post(url, {
            "case_update": "1", "biobank_id": "B-1", "is_priority": "on",
        })
        self.ordinaire.refresh_from_db()
        self.assertTrue(self.ordinaire.is_priority)

        self.client.post(url, {"case_update": "1", "biobank_id": "B-1"})
        self.ordinaire.refresh_from_db()
        self.assertFalse(self.ordinaire.is_priority)


class ReferredProjectTests(TestCase):
    """Les cas referes par un medecin ont leur propre categorie."""

    def test_project_defaults_to_research(self):
        user = User.objects.create_user("u9", password="x")
        self.assertEqual(
            Project.objects.create(name="P", created_by=user).kind,
            Project.KIND_RESEARCH,
        )

    def test_referred_kind_is_available(self):
        user = User.objects.create_user("u10", password="x")
        referred = Project.objects.create(
            name="Referred Cases", kind=Project.KIND_REFERRED, created_by=user)
        self.assertEqual(referred.get_kind_display(), "Referred cases")


class SpecimenTests(TestCase):
    """Tumeur et normal sont des entites distinctes, suivies independamment.

    Le statut du cas en est DERIVE, comme le tier l'est deja des couvertures.
    """

    def setUp(self):
        self.editor = make_editor("editor6")
        self.project = Project.objects.create(name="P spec", created_by=self.editor)
        self.case = Case.objects.create(project=self.project, biobank_id="S-1")
        self.case.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.editor)
        self.url = reverse("case_detail", kwargs={"case_id": self.case.id})

    def _set(self, specimen_type, **kwargs):
        specimen = self.case.specimens.get(specimen_type=specimen_type)
        for key, value in kwargs.items():
            setattr(specimen, key, value)
        specimen.save()
        self.case.refresh_from_db()
        return specimen

    def test_a_case_gets_the_three_specimens_by_default(self):
        self.assertEqual(
            [s.specimen_type for s in self.case.specimens_in_order()],
            Specimen.ORDERED_TYPES,
        )

    def test_a_case_is_never_forced_to_three_specimens(self):
        """Sinon un protocole sans ARN resterait 'en attente' a perpetuite."""
        autre = Case.objects.create(project=self.project, biobank_id="S-2")
        autre.ensure_specimens([Specimen.TYPE_NORMAL_DNA, Specimen.TYPE_TUMOUR_DNA])
        self.assertEqual(autre.specimens.count(), 2)
        self.assertFalse(autre.specimens.filter(specimen_type=Specimen.TYPE_TUMOUR_RNA).exists())

    def test_case_status_is_the_least_advanced_specimen(self):
        self._set(Specimen.TYPE_NORMAL_DNA, status=statuses.ANALYSIS_COMPLETE)
        self._set(Specimen.TYPE_TUMOUR_DNA, status=statuses.ANALYSIS_COMPLETE)
        self._set(Specimen.TYPE_TUMOUR_RNA, status=statuses.RECEIVED)
        self.assertEqual(self.case.status, statuses.RECEIVED)

    def test_a_specimen_to_classify_does_not_drag_the_case_backwards(self):
        """Le point qui evite de faire regresser 855 cas a l'ecran.

        Un cas dont l'ADN est analyse et dont l'ARN reste a classer doit
        continuer d'afficher l'avancee reelle de son ADN.
        """
        self._set(Specimen.TYPE_NORMAL_DNA, status=statuses.ANALYSIS_COMPLETE)
        self._set(Specimen.TYPE_TUMOUR_DNA, status=statuses.ANALYSIS_COMPLETE)
        self._set(Specimen.TYPE_TUMOUR_RNA, status=statuses.UNKNOWN_LEGACY)
        self.assertEqual(self.case.status, statuses.ANALYSIS_COMPLETE)
        self.assertEqual(self.case.specimens_to_classify(), 1)

    def test_everything_to_classify_shows_as_such(self):
        for specimen_type in Specimen.ORDERED_TYPES:
            self._set(specimen_type, status=statuses.UNKNOWN_LEGACY)
        self.assertEqual(self.case.status, statuses.UNKNOWN_LEGACY)

    def test_coverage_mirrors_onto_the_case_and_drives_the_tier(self):
        self._set(Specimen.TYPE_TUMOUR_DNA, coverage=85)
        self._set(Specimen.TYPE_NORMAL_DNA, coverage=35)
        self._set(Specimen.TYPE_TUMOUR_RNA, coverage=120)

        self.assertEqual(self.case.dna_t_coverage, 85)
        self.assertEqual(self.case.dna_n_coverage, 35)
        self.assertEqual(self.case.rna_coverage, 120)
        self.assertEqual(self.case.tier, "A")

        self._set(Specimen.TYPE_TUMOUR_DNA, coverage=12)
        self.assertEqual(self.case.tier, "FAIL", "sous 30X le tier doit tomber")

    def test_one_dropdown_moves_every_specimen(self):
        """L'action la plus frequente du systeme ne doit pas tripler."""
        self.client.post(self.url, {
            "status_update": "1",
            "status": statuses.SEQUENCING_COMPLETE,
            "apply_to": "all",
        })
        self.case.refresh_from_db()
        self.assertTrue(all(s.status == statuses.SEQUENCING_COMPLETE
                            for s in self.case.specimens_in_order()))
        self.assertEqual(self.case.status, statuses.SEQUENCING_COMPLETE)

    def test_a_single_specimen_can_be_targeted(self):
        self.client.post(self.url, {
            "status_update": "1", "status": statuses.ANALYZING, "apply_to": "all"})
        self.client.post(self.url, {
            "status_update": "1", "status": statuses.RECEIVED,
            "apply_to": Specimen.TYPE_TUMOUR_RNA})

        self.case.refresh_from_db()
        par_type = {s.specimen_type: s.status for s in self.case.specimens_in_order()}
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_RNA], statuses.RECEIVED)
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_DNA], statuses.ANALYZING)
        self.assertEqual(self.case.status, statuses.RECEIVED)

    def test_apply_to_only_offers_specimens_that_exist(self):
        autre = Case.objects.create(project=self.project, biobank_id="S-3")
        autre.ensure_specimens([Specimen.TYPE_NORMAL_DNA])
        response = self.client.get(reverse("case_detail", kwargs={"case_id": autre.id}))
        choix = dict(response.context["status_form"].fields["apply_to"].choices)
        self.assertIn(Specimen.TYPE_NORMAL_DNA, choix)
        self.assertNotIn(Specimen.TYPE_TUMOUR_RNA, choix)

    def test_legacy_status_is_never_offered_for_entry(self):
        self.assertNotIn(statuses.UNKNOWN_LEGACY, statuses.SELECTABLE)
        proposables = [
            slug
            for _groupe, options in statuses.GROUPED_CHOICES
            for slug, _label in options
        ]
        self.assertNotIn(statuses.UNKNOWN_LEGACY, proposables)

    def test_legacy_status_stays_findable_in_filters(self):
        """Sinon personne ne peut retrouver les cas qu'on lui demande de reclasser."""
        from .forms import CaseFilterForm
        choix = [slug for slug, _ in CaseFilterForm().fields["status"].choices]
        self.assertIn(statuses.UNKNOWN_LEGACY, choix)


class BulkStatusTests(TestCase):
    """Changement de statut en lot : ce que Mathieu a demande pour tuer l'aller-retour CSV."""

    def setUp(self):
        self.editor = make_editor("editor7")
        self.project = Project.objects.create(name="P lot", created_by=self.editor)
        self.cases = []
        for i in range(40):
            case = Case.objects.create(project=self.project, biobank_id=f"L-{i:03d}")
            case.ensure_specimens()
            self.cases.append(case)
        self.client = Client()
        self.client.force_login(self.editor)
        self.url = reverse("bulk_status_update", kwargs={"project_id": self.project.id})

    def _apply(self, cases, status, apply_to="all"):
        return self.client.post(self.url, {
            "case_ids": [c.id for c in cases],
            "apply_to": apply_to,
            "status": status,
        }, follow=True)

    def test_forty_cases_move_in_one_request(self):
        self._apply(self.cases, statuses.SEQUENCING_COMPLETE)
        moved = Case.objects.filter(
            project=self.project, status=statuses.SEQUENCING_COMPLETE).count()
        self.assertEqual(moved, 40)

    def test_only_selected_cases_move(self):
        self._apply(self.cases[:10], statuses.RECEIVED)
        self.assertEqual(
            Case.objects.filter(project=self.project, status=statuses.RECEIVED).count(), 10)
        self.assertEqual(
            Case.objects.filter(project=self.project, status=statuses.DEFAULT).count(), 30)

    def test_a_single_specimen_type_can_be_targeted(self):
        self._apply(self.cases[:5], statuses.ANALYZING, apply_to=Specimen.TYPE_TUMOUR_RNA)
        case = Case.objects.get(id=self.cases[0].id)
        par_type = {s.specimen_type: s.status for s in case.specimens_in_order()}
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_RNA], statuses.ANALYZING)
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_DNA], statuses.DEFAULT)

    def test_the_operation_is_logged_line_by_line(self):
        self._apply(self.cases[:3], statuses.RECEIVED)
        operation = BatchOperation.objects.get()
        self.assertEqual(operation.case_count, 3)
        self.assertEqual(operation.changes.count(), 9, "3 cas x 3 specimens")
        self.assertEqual(operation.performed_by, self.editor)

    def test_undo_restores_every_specimen(self):
        self._apply(self.cases[:5], statuses.RECEIVED)
        operation = BatchOperation.objects.get()

        self.client.post(reverse("bulk_status_undo", kwargs={"batch_id": operation.id}),
                         follow=True)

        for case in Case.objects.filter(id__in=[c.id for c in self.cases[:5]]):
            self.assertEqual(case.status, statuses.DEFAULT)
        operation.refresh_from_db()
        self.assertTrue(operation.is_undone)

    def test_undo_leaves_alone_what_changed_afterwards(self):
        """Annuler ne doit pas ecraser le travail fait apres l'operation."""
        self._apply(self.cases[:5], statuses.RECEIVED)
        operation = BatchOperation.objects.get()

        touche = Case.objects.get(id=self.cases[0].id)
        specimen = touche.specimens_in_order()[0]
        specimen.status = statuses.ANALYZING
        specimen.save()

        self.client.post(reverse("bulk_status_undo", kwargs={"batch_id": operation.id}),
                         follow=True)

        specimen.refresh_from_db()
        self.assertEqual(specimen.status, statuses.ANALYZING)
        # les autres sont bien revenus
        autre = Case.objects.get(id=self.cases[1].id)
        self.assertEqual(autre.status, statuses.DEFAULT)

    def test_undoing_twice_changes_nothing_more(self):
        self._apply(self.cases[:3], statuses.RECEIVED)
        operation = BatchOperation.objects.get()
        url = reverse("bulk_status_undo", kwargs={"batch_id": operation.id})
        self.client.post(url, follow=True)
        self.assertEqual(operation.undo(), 0)

    def test_an_empty_selection_changes_nothing(self):
        self.client.post(self.url, {"case_ids": [], "apply_to": "all",
                                    "status": statuses.RECEIVED}, follow=True)
        self.assertEqual(BatchOperation.objects.count(), 0)
        self.assertEqual(
            Case.objects.filter(project=self.project, status=statuses.DEFAULT).count(), 40)

    def test_applying_the_status_they_already_have_records_nothing(self):
        self._apply(self.cases[:3], statuses.DEFAULT)
        self.assertEqual(BatchOperation.objects.count(), 0,
                         "une operation sans effet ne doit pas polluer le journal")

    def test_a_viewer_cannot_apply_a_batch(self):
        viewer = User.objects.create_user("viewer2", password="x")
        viewer.groups.add(Group.objects.get_or_create(name="viewer")[0])
        client = Client()
        client.force_login(viewer)
        response = client.post(self.url, {
            "case_ids": [self.cases[0].id], "apply_to": "all",
            "status": statuses.RECEIVED})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Case.objects.get(id=self.cases[0].id).status, statuses.DEFAULT)

    def test_the_table_carries_checkboxes_and_the_action_bar(self):
        body = self.client.get(
            reverse("project_detail", kwargs={"project_id": self.project.id})
        ).content.decode()
        self.assertIn('name="case_ids"', body)
        self.assertIn('id="select-all"', body)
        self.assertIn('id="bulk-bar"', body)


class ResubmitTests(TestCase):
    """Meme ACC, nouvelle tentative, ancienne archivee avec son historique."""

    def setUp(self):
        self.editor = make_editor("editor8")
        self.project = Project.objects.create(name="P resub", created_by=self.editor)
        self.case = Case.objects.create(project=self.project, biobank_id="R-1")
        self.case.ensure_specimens()
        for specimen in self.case.specimens.all():
            specimen.coverage = 85 if specimen.specimen_type != Specimen.TYPE_TUMOUR_RNA else 120
            specimen.status = statuses.ANALYSIS_COMPLETE
            specimen.save()
        self.case.refresh_from_db()
        Comment.objects.create(case=self.case, text="note d'origine", user=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)
        self.url = reverse("case_resubmit", kwargs={"case_id": self.case.id})

    def _resubmit(self, carry=(), confirm="RESUBMIT"):
        return self.client.post(self.url, {
            "confirm": confirm, "carry_forward": list(carry), "note": "RNA failed QC",
        }, follow=True)

    def test_the_new_attempt_keeps_the_same_acc(self):
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        nouveau = ancien.superseded_by
        self.assertEqual(nouveau.acc_number, ancien.acc_number)
        self.assertEqual(nouveau.name, ancien.name)
        self.assertEqual(nouveau.attempt, 2)

    def test_two_active_cases_can_never_share_an_acc(self):
        """La contrainte porte sur la tentative EN COURS, pas sur l'ACC nu."""
        from django.db.utils import IntegrityError
        with self.assertRaises(IntegrityError):
            Case.objects.create(project=self.project, acc_number=self.case.acc_number)

    def test_the_old_attempt_is_archived_not_deleted(self):
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        self.assertTrue(ancien.is_archived)
        self.assertFalse(Case.objects.filter(id=ancien.id).exists(), "masque des listes")
        self.assertTrue(Case.all_objects.filter(id=ancien.id).exists(), "toujours en base")

    def test_history_and_coverage_stay_with_the_archived_attempt(self):
        """Rien n'est copie, donc rien ne peut se perdre dans la copie."""
        avant = [s.coverage for s in self.case.specimens_in_order()]
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        self.assertEqual([s.coverage for s in ancien.specimens_in_order()], avant)
        self.assertTrue(ancien.comments.filter(text="note d'origine").exists())

    def test_a_carried_forward_specimen_keeps_its_result(self):
        self._resubmit(carry=[Specimen.TYPE_NORMAL_DNA])
        nouveau = Case.all_objects.get(id=self.case.id).superseded_by
        par_type = {s.specimen_type: s for s in nouveau.specimens_in_order()}
        self.assertEqual(par_type[Specimen.TYPE_NORMAL_DNA].coverage, 85)
        self.assertEqual(par_type[Specimen.TYPE_NORMAL_DNA].status, statuses.ANALYSIS_COMPLETE)
        self.assertIsNone(par_type[Specimen.TYPE_TUMOUR_DNA].coverage,
                          "un specimen non reporte repart de zero")

    def test_the_new_attempt_keeps_the_same_specimen_types(self):
        deux = Case.objects.create(project=self.project, biobank_id="R-2")
        deux.ensure_specimens([Specimen.TYPE_NORMAL_DNA, Specimen.TYPE_TUMOUR_DNA])
        self.client.post(reverse("case_resubmit", kwargs={"case_id": deux.id}),
                         {"confirm": "RESUBMIT", "carry_forward": []}, follow=True)
        nouveau = Case.all_objects.get(id=deux.id).superseded_by
        self.assertEqual(nouveau.specimens.count(), 2)

    def test_a_wrong_confirmation_changes_nothing(self):
        avant = Case.all_objects.count()
        self._resubmit(confirm="oui")
        self.assertEqual(Case.all_objects.count(), avant)
        self.case.refresh_from_db()
        self.assertFalse(self.case.is_archived)

    def test_both_attempts_get_a_trace_comment(self):
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        nouveau = ancien.superseded_by
        self.assertTrue(ancien.comments.filter(text__contains="Resubmitted as attempt 2").exists())
        self.assertTrue(nouveau.comments.filter(text__contains="replacing attempt 1").exists())

    def test_an_archived_attempt_is_read_only_but_still_reachable(self):
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        response = self.client.get(reverse("case_detail", kwargs={"case_id": ancien.id}))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_edit"])
        self.assertIn("Archived attempt", response.content.decode())

    def test_the_current_attempt_lists_the_previous_ones(self):
        self._resubmit()
        nouveau = Case.all_objects.get(id=self.case.id).superseded_by
        response = self.client.get(reverse("case_detail", kwargs={"case_id": nouveau.id}))
        precedentes = list(response.context["previous_attempts"])
        self.assertEqual([p.attempt for p in precedentes], [1])
        self.assertEqual(precedentes[0].comment_total, 2)

    def test_resubmitting_an_archived_attempt_is_refused(self):
        self._resubmit()
        ancien = Case.all_objects.get(id=self.case.id)
        response = self.client.get(
            reverse("case_resubmit", kwargs={"case_id": ancien.id}), follow=True)
        self.assertEqual(Case.all_objects.filter(acc_number=ancien.acc_number).count(), 2,
                         "aucune troisieme tentative ne doit avoir ete ouverte")


class ExportTests(TestCase):
    """Deux granularites, et une forme de fichier choisie pour ce qu'on en fait."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin3", password="x")
        self.editor = make_editor("editor9")
        self.project = Project.objects.create(name="P export", created_by=self.admin)
        self.case = Case.objects.create(project=self.project, biobank_id="E-1")
        self.case.ensure_specimens()
        for specimen in self.case.specimens.all():
            specimen.coverage = 85
            specimen.status = statuses.ANALYSIS_COMPLETE
            specimen.save()
        Comment.objects.create(case=self.case, user=self.admin,
                               text='ligne 1\nligne 2, avec virgule et "guillemets"')
        self.client = Client()
        self.client.force_login(self.admin)

    def _zip(self, url):
        import io, zipfile
        return zipfile.ZipFile(io.BytesIO(self.client.get(url).content))

    def _rows(self, texte):
        import csv, io
        return list(csv.reader(io.StringIO(texte)))

    def test_project_csv_is_one_wide_row_per_case(self):
        """Le format large : c'est celui qu'un PI croise par RECHERCHEV."""
        response = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id}))
        rows = self._rows(response.content.decode())
        self.assertEqual(len(rows) - 1, 1, "une ligne par cas, pas par specimen")
        self.assertIn("Normal_DNA_Coverage_X", rows[0])
        self.assertIn("Tumour_RNA_Coverage_M_reads", rows[0])
        self.assertIn("Biobank_ID", rows[0])

    def test_the_bundle_carries_the_four_files_and_a_readme(self):
        archive = self._zip(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))
        self.assertEqual(
            sorted(archive.namelist()),
            ["README.txt", "cases.csv", "cases_archived.csv", "comments.csv", "specimens.csv"],
        )

    def test_the_readme_warns_about_joining_on_acc_alone(self):
        """Le piege de correctitude le plus serieux de ces exports."""
        archive = self._zip(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))
        readme = archive.read("README.txt").decode()
        self.assertIn("never on ACC alone", readme)

    def test_archived_attempts_never_land_in_the_active_file(self):
        """Une erreur de filtre gonflerait un effectif publie."""
        self.case.resubmit(user=self.admin)
        archive = self._zip(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))

        actifs = self._rows(archive.read("cases.csv").decode())
        archives = self._rows(archive.read("cases_archived.csv").decode())
        self.assertEqual(len(actifs) - 1, 1)
        self.assertEqual(len(archives) - 1, 1)
        self.assertEqual(actifs[1][1], "2", "le fichier actif porte la tentative en cours")
        self.assertEqual(archives[1][1], "1")

    def test_child_files_carry_the_join_key(self):
        archive = self._zip(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))
        for nom in ("specimens.csv", "comments.csv"):
            with self.subTest(fichier=nom):
                entete = self._rows(archive.read(nom).decode())[0]
                self.assertIn("ACC", entete)
                self.assertIn("Attempt", entete)

    def test_multiline_comments_survive_the_round_trip(self):
        archive = self._zip(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))
        rows = self._rows(archive.read("comments.csv").decode())
        self.assertEqual(len(rows) - 1, 1, "un commentaire multi-lignes reste UNE ligne CSV")
        self.assertIn('guillemets', rows[1][-1])

    def test_a_missing_specimen_reads_as_not_collected(self):
        autre = Case.objects.create(project=self.project, biobank_id="E-2")
        autre.ensure_specimens([Specimen.TYPE_NORMAL_DNA])
        rows = self._rows(self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode())
        colonne = rows[0].index("Tumour_RNA_Status")
        ligne = next(r for r in rows[1:] if r[2] == "E-2")
        self.assertEqual(ligne[colonne], "not collected",
                         "distinguer 'pas prevu au protocole' de 'en attente'")

    def test_only_an_administrator_gets_the_consortium_export(self):
        client = Client()
        client.force_login(self.editor)
        response = client.get(reverse("consortium_export"), follow=True)
        self.assertNotIn("application/zip", response.get("Content-Type", ""))

    def test_an_editor_keeps_their_own_project_export(self):
        client = Client()
        client.force_login(self.editor)
        response = client.get(
            reverse("project_export_bundle", kwargs={"project_id": self.project.id}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")

    def test_export_query_count_does_not_grow_with_case_count(self):
        for i in range(30):
            case = Case.objects.create(project=self.project, biobank_id=f"E-1{i:02d}")
            case.ensure_specimens()
        with CaptureQueriesContext(connection) as ctx:
            self.client.get(reverse("project_export_bundle",
                                    kwargs={"project_id": self.project.id}))
        self.assertLess(len(ctx.captured_queries), 25,
                        "un N+1 dans l'export ferait exploser le temps sur 1329 cas")


# Reglages statiques de PRODUCTION, reproduits pour les tests.
#
# STATIC_ROOT en fait partie : sans lui le stockage a manifeste ne trouve pas
# staticfiles.json et echoue pour une raison qui n'a rien a voir avec ce qu'on
# veut verifier. Les reglages de developpement ne definissent pas STATIC_ROOT.
MANIFEST_SETTINGS = {
    "STORAGES": {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    },
    "STATIC_ROOT": str(Path(__file__).resolve().parent.parent / "staticfiles"),
}


class StaticAssetTests(TestCase):
    """Les ressources statiques, avec le stockage de PRODUCTION.

    Le reste de la suite tourne avec StaticFilesStorage, qui ne verifie rien :
    un chemin {% static %} inexistant y passe inapercu et ne casse qu'en
    production, sur toutes les pages a la fois. Ces tests activent le stockage a
    manifeste, qui leve au rendu -- exactement comme le serveur.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser("admin4", password="x")
        self.project = Project.objects.create(name="P static", created_by=self.admin)
        self.case = Case.objects.create(project=self.project, biobank_id="ST-1")
        self.case.ensure_specimens()
        self.lead = ProjectLead.objects.create(name="Dr Static")
        self.client = Client()
        self.client.force_login(self.admin)

    def _pages(self):
        return [
            reverse("home"),
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            reverse("case_detail", kwargs={"case_id": self.case.id}),
            reverse("case_search"),
            reverse("case_create", kwargs={"project_id": self.project.id}),
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            reverse("csv_case_import", kwargs={"project_id": self.project.id}),
            reverse("case_resubmit", kwargs={"case_id": self.case.id}),
            reverse("project_lead_list"),
            reverse("project_lead_update", kwargs={"lead_id": self.lead.id}),
            # Ajoutees apres coup : ces trois pages n'etaient rendues par aucun
            # test sous stockage a manifeste, donc un {% static %} casse y
            # serait passe jusqu'en production.
            reverse("project_lead_delete", kwargs={"lead_id": self.lead.id}),
            reverse("user_update", kwargs={"user_id": self.admin.id}),
            reverse("user_delete", kwargs={"user_id": self.admin.id}),
            reverse("user_list"),
            reverse("user_create"),
            reverse("project_update", kwargs={"project_id": self.project.id}),
            reverse("project_delete", kwargs={"project_id": self.project.id}),
            reverse("case_delete", kwargs={"case_id": self.case.id}),
        ]

    def test_every_page_renders_with_the_production_storage(self):
        """Un {% static %} manquant renvoie des 500 sur TOUT le site."""
        with override_settings(**MANIFEST_SETTINGS):
            for url in self._pages():
                with self.subTest(url=url):
                    self.assertIn(self.client.get(url).status_code, (200, 302))

    def test_the_login_page_renders_for_an_anonymous_visitor(self):
        """Si base.html casse, plus personne ne peut meme se connecter."""
        with override_settings(**MANIFEST_SETTINGS):
            response = Client().get(reverse("login"))
            self.assertEqual(response.status_code, 200)

    def test_no_template_syntax_leaks_into_the_page(self):
        """Un commentaire {# ... #} sur PLUSIEURS lignes n'en est pas un.

        Django ne reconnait cette syntaxe que sur une seule ligne : etalee sur
        deux, elle n'est pas interpretee et le texte part tel quel dans la page.
        Le meme piege vaut pour une balise mal fermee.
        """
        for url in self._pages():
            with self.subTest(url=url):
                body = self.client.get(url).content.decode()
                for marqueur in ("{#", "{%", "{{"):
                    self.assertNotIn(
                        marqueur, body,
                        f"syntaxe de gabarit non interpretee servie par {url}")

    def test_templates_have_no_mobile_hostile_patterns(self):
        """L'ecran etroit ne doit pas se degrader a la prochaine modification.

        Les enfants d'un conteneur flex ont min-width:auto : sans flex-wrap,
        une rangee chargee garde sa largeur de contenu et pousse la page. C'est
        ce qui rendait l'en-tete de la page projet large de ~1050 px dans un
        viewport de 360. ops/lint_templates.py attrape cette famille de motifs.
        """
        import subprocess
        import sys

        racine = Path(__file__).resolve().parent.parent
        resultat = subprocess.run(
            [sys.executable, str(racine / "ops" / "lint_templates.py")],
            capture_output=True, text=True,
        )
        self.assertEqual(
            resultat.returncode, 0,
            "motifs hostiles au petit ecran :\n" + resultat.stdout,
        )

    def test_the_stylesheet_adapts_to_narrow_screens(self):
        """La feuille n'avait aucun point de rupture de largeur."""
        css = (Path(__file__).resolve().parent.parent
               / "static" / "css" / "lims.css").read_text()
        for point in ("max-width: 991.98px", "max-width: 767.98px", "max-width: 575.98px"):
            with self.subTest(point=point):
                self.assertIn(point, css)
        # Un jeton insecable ne doit jamais elargir la page.
        self.assertIn("overflow-wrap", css)
        # Les champs sous 16 px declenchent le zoom automatique de Safari iOS.
        self.assertIn("font-size: 16px", css)

    def test_no_asset_is_loaded_from_a_cdn(self):
        """Un serveur de laboratoire interne ne doit pas dependre d'un CDN."""
        body = self.client.get(reverse("home")).content.decode()
        for hote in ("cdn.jsdelivr.net", "cdnjs.cloudflare.com", "fonts.googleapis.com"):
            self.assertNotIn(hote, body)

    def test_the_stylesheet_and_fonts_are_collectible(self):
        from django.contrib.staticfiles import finders
        for chemin in ("css/lims.css", "fonts/plex-sans-400.woff2",
                       "fonts/plex-mono-400.woff2",
                       "vendor/bootstrap/bootstrap.min.css",
                       "vendor/bootstrap/bootstrap.bundle.min.js"):
            with self.subTest(chemin=chemin):
                self.assertIsNotNone(finders.find(chemin), f"{chemin} introuvable")


class SmokeTests(TestCase):
    """Chaque page repond. Le filet minimal avant toute refonte."""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin1", password="x")
        self.lead = ProjectLead.objects.create(name="Dr Test")
        self.project = Project.objects.create(
            name="P smoke", created_by=self.admin, project_lead=self.lead
        )
        self.case = Case.objects.create(
            project=self.project, name="ACC-0001",
            dna_t_coverage=85, dna_n_coverage=35, rna_coverage=100,
        )
        self.client = Client()
        self.client.force_login(self.admin)

    def test_all_pages_respond(self):
        pages = [
            reverse("home"),
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            reverse("project_create"),
            reverse("project_update", kwargs={"project_id": self.project.id}),
            reverse("project_delete", kwargs={"project_id": self.project.id}),
            reverse("case_detail", kwargs={"case_id": self.case.id}),
            reverse("case_create", kwargs={"project_id": self.project.id}),
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            reverse("csv_case_import", kwargs={"project_id": self.project.id}),
            reverse("csv_case_export", kwargs={"project_id": self.project.id}),
            reverse("case_delete", kwargs={"case_id": self.case.id}),
            reverse("project_lead_list"),
            reverse("project_lead_create"),
            reverse("project_lead_update", kwargs={"lead_id": self.lead.id}),
            reverse("user_list"),
            reverse("user_create"),
            reverse("batch_user_create"),
        ]
        for url in pages:
            with self.subTest(url=url):
                self.assertIn(self.client.get(url).status_code, (200, 302))

    def test_anonymous_is_redirected_to_login(self):
        anon = Client()
        response = anon.get(reverse("home"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_viewer_cannot_reach_create_pages(self):
        viewer = User.objects.create_user("viewer1", password="x")
        viewer.groups.add(Group.objects.get_or_create(name="viewer")[0])
        client = Client()
        client.force_login(viewer)
        self.assertEqual(client.get(reverse("project_create")).status_code, 403)
        self.assertEqual(
            client.get(reverse("case_create", kwargs={"project_id": self.project.id})).status_code,
            403,
        )

    def test_non_superuser_cannot_reach_user_management(self):
        editor = make_editor("editor3")
        client = Client()
        client.force_login(editor)
        response = client.get(reverse("user_list"))
        self.assertEqual(response.status_code, 302, "doit etre renvoye vers l'accueil")


class LiveFilterTests(TestCase):
    """Le filtrage en direct.

    Filtrer demandait trois gestes : saisir, cliquer sur "Filter", puis cliquer
    sur "Clear" pour revenir en arriere. Le script rejoue la requete GET et
    remplace les regions marquees `data-live-region`.

    Ces tests portent sur le CONTRAT entre le gabarit et le script, pas sur le
    script lui-meme : le navigateur cherche dans la reponse un element ayant
    l'identifiant de celui qu'il remplace. Si un gabarit perd cet identifiant,
    ou ne le rend que dans certains cas, le filtre cesse silencieusement de
    rafraichir -- l'ecran garde l'ancien resultat sans rien signaler.
    """

    #: gabarit -> (identifiant de region, adresse)
    REGIONS = ("projects-region", "cases-region", "cases-heading", "search-region")

    def setUp(self):
        self.admin = User.objects.create_superuser("admin_lf", password="x")
        self.lead = ProjectLead.objects.create(name="Dr Live")
        self.project = Project.objects.create(
            name="P live", project_lead=self.lead, created_by=self.admin)
        for i in range(30):
            case = Case.objects.create(project=self.project, biobank_id=f"LF-{i:03d}")
            case.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.admin)

    def _home(self, **filtres):
        return self.client.get(reverse("home"), filtres).content.decode()

    def _projet(self, **filtres):
        return self.client.get(
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            filtres,
        ).content.decode()

    def _recherche(self, **filtres):
        return self.client.get(reverse("case_search"), filtres).content.decode()

    # -- le script ---------------------------------------------------------

    def test_the_script_is_loaded_on_every_page(self):
        self.assertIn("js/live-filter.js", self._home())
        self.assertIn("js/live-filter.js", self._projet())

    def test_the_script_file_exists(self):
        chemin = Path(settings.BASE_DIR) / "static" / "js" / "live-filter.js"
        self.assertTrue(chemin.is_file(), "le gabarit reference un fichier absent")

    # -- le contrat gabarit / script ---------------------------------------

    def test_every_filter_form_is_marked_live(self):
        for page in (self._home(), self._projet(), self._recherche()):
            self.assertIn("data-live-filter", page)
            self.assertIn("data-live-submit", page)

    def test_a_region_is_present_on_each_filtered_page(self):
        self.assertIn('id="projects-region"', self._home())
        self.assertIn('id="cases-region"', self._projet())
        self.assertIn('id="cases-heading"', self._projet())
        self.assertIn('id="search-region"', self._recherche(q="LF-000"))

    def test_the_region_survives_a_filter_that_matches_nothing(self):
        """L'invariant dont depend le remplacement.

        Une region rendue seulement quand il y a des resultats disparaitrait de
        la reponse des la premiere recherche infructueuse : le navigateur ne
        trouverait rien a remettre en place et laisserait la liste precedente a
        l'ecran, ce qui se lit comme un filtre sans effet.
        """
        self.assertIn('id="projects-region"', self._home(name="zzz-aucun"))
        self.assertIn('id="cases-region"', self._projet(name="zzz-aucun"))
        self.assertIn('id="cases-heading"', self._projet(name="zzz-aucun"))
        self.assertIn('id="search-region"', self._recherche(q="zzz-aucun"))

    def test_the_region_survives_an_empty_project_and_an_empty_search(self):
        vide = Project.objects.create(name="P vide", created_by=self.admin)
        page = self.client.get(
            reverse("project_detail", kwargs={"project_id": vide.id})).content.decode()
        self.assertIn('id="cases-region"', page)
        self.assertIn('id="search-region"', self._recherche())

    # -- le bouton d'effacement --------------------------------------------

    def test_clear_is_always_rendered_so_the_script_can_reveal_it(self):
        """Rendu sous condition, il n'apparaitrait jamais.

        Le formulaire reste hors de la region remplacee -- c'est ce qui preserve
        le curseur pendant la frappe. Un lien "Clear" conditionne a
        request.GET ne serait donc jamais rendu a nouveau apres un filtre pose
        sans rechargement.
        """
        for page in (self._home(), self._projet()):
            self.assertIn("data-live-clear", page)

    def test_clear_is_hidden_when_no_filter_is_set(self):
        for page in (self._home(), self._projet()):
            debut = page.index("data-live-clear")
            self.assertIn("hidden", page[debut:debut + 400])

    def test_clear_is_visible_once_a_filter_is_set(self):
        for page in (self._home(name="P live"), self._projet(name="LF-000")):
            debut = page.index("data-live-clear")
            self.assertNotIn("hidden", page[debut:page.index(">", debut)])

    # -- le compte annonce --------------------------------------------------

    def test_the_heading_counts_every_match_not_just_the_page(self):
        """`cases` est la page courante, pas l'ensemble des correspondances.

        Le titre annoncait la taille de la page : "100 results" sur un projet
        qui en comptait 200. Le filtre devenant vivant, ce nombre bouge a
        chaque frappe et se lit comme un decompte.
        """
        with mock.patch("core.views.CASES_PER_PAGE", 10):
            page = self._projet(name="LF-")
        self.assertIn("30 results", page)
        self.assertNotIn("10 results", page)

    def test_filtering_actually_narrows_the_result(self):
        self.assertIn("(1 result)", self._projet(name="LF-007"))


class CaseAuthorshipTests(TestCase):
    """Qui a saisi le cas, et depuis quel chemin.

    La demande d'Eric : « est-ce qu'il y a un record du user qui a cree, au
    minimum, comme ca ce serait affiche tout au long de la vie du case ». Il y a
    quatre facons de creer un cas dans ce LIMS ; en couvrir trois laisserait un
    trou qui ne se verrait qu'a l'usage, sur les cas passes par le chemin oublie.
    """

    def setUp(self):
        self.editor = make_editor("saisie1")
        self.project = Project.objects.create(name="P saisie", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def test_a_single_case_records_who_entered_it(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="AU-001", specimen_types=["normal_dna", "tumour_dna"]),
        )
        case = Case.objects.get(biobank_id="AU-001")
        self.assertEqual(case.created_by, self.editor)

    def test_a_batch_records_it_on_every_case(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="AU-010\nAU-011\nAU-012",
                           specimen_types=["normal_dna", "tumour_dna"],
                           status=statuses.CASE_CREATED),
        )
        cases = Case.objects.filter(biobank_id__startswith="AU-01")
        self.assertEqual(cases.count(), 3)
        for case in cases:
            self.assertEqual(case.created_by, self.editor, case.biobank_id)

    def test_a_csv_import_records_it(self):
        contenu = (b"CaseID,Biobank_ID,Status,DNAT,DNAN,RNA\n"
                   b"ACC-9001,AU-020,Received,,,\n")
        self.client.post(
            reverse("csv_case_import", kwargs={"project_id": self.project.id}),
            {"csv_file": SimpleUploadedFile("c.csv", contenu, content_type="text/csv")},
        )
        case = Case.objects.get(biobank_id="AU-020")
        self.assertEqual(case.created_by, self.editor)

    def test_a_resubmit_records_whoever_relaunched_it(self):
        """La nouvelle tentative est un acte distinct de la saisie initiale."""
        case = Case.objects.create(project=self.project, biobank_id="AU-030",
                                   created_by=self.editor)
        case.ensure_specimens()
        autre = make_editor("saisie2")
        suivant = case.resubmit(user=autre)
        self.assertEqual(suivant.created_by, autre)
        case.refresh_from_db()
        self.assertEqual(case.created_by, self.editor,
                         "la tentative archivee garde son auteur d'origine")

    def test_deleting_the_account_leaves_the_case_alone(self):
        """SET_NULL et non CASCADE : un depart ne doit pas effacer la saisie."""
        partant = make_editor("partant")
        case = Case.objects.create(project=self.project, biobank_id="AU-040",
                                   created_by=partant)
        partant.delete()
        case.refresh_from_db()
        self.assertIsNone(case.created_by)
        self.assertEqual(case.biobank_id, "AU-040")

    def test_the_case_page_shows_the_author_all_along(self):
        case = Case.objects.create(project=self.project, biobank_id="AU-050",
                                   created_by=self.editor)
        case.ensure_specimens()
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("saisie1", page)

    def test_a_legacy_case_says_so_rather_than_showing_a_blank(self):
        case = Case.objects.create(project=self.project, biobank_id="AU-060")
        case.ensure_specimens()
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("intake not recorded", page)

    def test_the_export_carries_the_author(self):
        Case.objects.create(project=self.project, biobank_id="AU-070",
                            created_by=self.editor).ensure_specimens()
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        self.assertIn("Created_By", lignes[0])
        self.assertEqual(lignes[1][lignes[0].index("Created_By")], "saisie1")


class PreservationTests(TestCase):
    """FF / FFPE / autre, demande par Eric au moment de la saisie.

    Le champ vit sur le SPECIMEN et non sur le cas : le normal est en general
    du sang tandis que la tumeur peut etre FFPE, et une valeur unique par cas
    en enregistrerait donc une fausse pour l'un des deux. La saisie n'en demande
    qu'une, appliquee aux specimens du cas.
    """

    def setUp(self):
        self.editor = make_editor("cons1")
        self.project = Project.objects.create(name="P cons", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def test_the_intake_menu_sets_every_specimen_of_the_case(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            {"biobank_id": "CO-001",
             "specimen_types": ["normal_dna", "tumour_dna", "tumour_rna"],
             "preservation": Specimen.PRESERVATION_FFPE,
             "sequencing_centre": Specimen.SEQ_CENTRE_ACRI},
        )
        case = Case.objects.get(biobank_id="CO-001")
        self.assertEqual(case.specimens.count(), 3)
        for specimen in case.specimens.all():
            self.assertEqual(specimen.preservation, Specimen.PRESERVATION_FFPE)

    def test_a_batch_sets_it_on_every_case(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            {"biobank_ids": "CO-010\nCO-011",
             "specimen_types": ["normal_dna", "tumour_dna"],
             "status": statuses.CASE_CREATED,
             "preservation": Specimen.PRESERVATION_FF,
             "sequencing_centre": Specimen.SEQ_CENTRE_CTG},
        )
        specimens = Specimen.objects.filter(case__biobank_id__startswith="CO-01")
        self.assertEqual(specimens.count(), 4)
        for specimen in specimens:
            self.assertEqual(specimen.preservation, Specimen.PRESERVATION_FF)

    def test_one_specimen_can_differ_from_the_others(self):
        """Le point meme qui justifie de porter le champ par le specimen."""
        case = Case.objects.create(project=self.project, biobank_id="CO-020")
        case.ensure_specimens(preservation=Specimen.PRESERVATION_FFPE)
        normal = case.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        normal.preservation = Specimen.PRESERVATION_OTHER
        normal.save()
        tumeur = case.specimens.get(specimen_type=Specimen.TYPE_TUMOUR_DNA)
        self.assertEqual(tumeur.preservation, Specimen.PRESERVATION_FFPE)
        self.assertEqual(case.specimens.get(pk=normal.pk).preservation,
                         Specimen.PRESERVATION_OTHER)

    def test_existing_specimens_read_as_not_recorded(self):
        """Les 3 955 specimens anterieurs ne doivent pas se declarer 'Other'."""
        case = Case.objects.create(project=self.project, biobank_id="CO-030")
        case.ensure_specimens()
        for specimen in case.specimens.all():
            self.assertEqual(specimen.preservation, Specimen.PRESERVATION_UNKNOWN)

    def test_not_recorded_is_never_offered_at_intake(self):
        form = CaseForm()
        proposes = [v for v, _l in form.fields["preservation"].choices]
        self.assertNotIn(Specimen.PRESERVATION_UNKNOWN, proposes)
        self.assertIn(Specimen.PRESERVATION_FFPE, proposes)

    def test_a_carried_forward_specimen_keeps_its_preservation(self):
        """C'est physiquement le meme echantillon : relancer ne le change pas."""
        case = Case.objects.create(project=self.project, biobank_id="CO-040")
        case.ensure_specimens(preservation=Specimen.PRESERVATION_FFPE)
        suivant = case.resubmit(user=self.editor,
                                carry_forward=[Specimen.TYPE_NORMAL_DNA])
        repris = suivant.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        self.assertEqual(repris.preservation, Specimen.PRESERVATION_FFPE)

    def test_both_export_files_carry_it(self):
        case = Case.objects.create(project=self.project, biobank_id="CO-050")
        case.ensure_specimens(preservation=Specimen.PRESERVATION_FFPE)
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        self.assertIn("Tumour_DNA_Preservation", lignes[0])
        self.assertEqual(lignes[1][lignes[0].index("Tumour_DNA_Preservation")], "FFPE - blanks")

        archive = zipfile.ZipFile(io.BytesIO(self.client.get(
            reverse("project_export_bundle",
                    kwargs={"project_id": self.project.id})).content))
        specimens = list(csv.reader(io.StringIO(
            archive.read("specimens.csv").decode())))
        self.assertIn("Preservation", specimens[0])
        self.assertEqual(specimens[1][specimens[0].index("Preservation")], "FFPE - blanks")


class FormRenderingTests(TestCase):
    """Un formulaire doit rendre TOUT ce qu'il exige.

    specimen_types est devenu obligatoire au chantier des specimens sans etre
    ajoute a batch_case_form.html : le navigateur ne pouvait donc rien envoyer
    de valide et la creation en lot etait inutilisable, sans que rien ne le
    signale. Les tests de l'epoque postaient le champ directement et ne
    pouvaient pas le voir -- ils validaient la vue, jamais la page.

    Ces deux tests ferment la classe entiere : ils lisent les champs
    obligatoires du formulaire tel que la vue le construit, verifient que le
    gabarit les rend, puis postent ce que la page offre reellement.
    """

    #: Les pages de creation, avec les arguments d'URL que chacune demande.
    #: project_create a rejoint la liste apres que `phase`, devenu obligatoire,
    #: ait echappe a son gabarit -- le meme piege que specimen_types, sur un
    #: autre formulaire. Toute nouvelle page de creation a sa place ici.
    PAGES = {
        "case_create": "projet",
        "batch_case_create": "projet",
        "project_create": None,
    }

    def _url(self, nom_page):
        if self.PAGES[nom_page] is None:
            return reverse(nom_page)
        return reverse(nom_page, kwargs={"project_id": self.project.id})

    def setUp(self):
        self.editor = make_editor("rendu1")
        self.project = Project.objects.create(name="P rendu", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def test_every_creation_page_renders_every_required_field(self):
        for nom_page in self.PAGES:
            with self.subTest(page=nom_page):
                page = self.client.get(self._url(nom_page))
                html = page.content.decode()
                for nom, champ in page.context["form"].fields.items():
                    if champ.required:
                        self.assertIn(f'name="{nom}"', html,
                                      f"{nom} est obligatoire mais absent de {nom_page}")

    def test_posting_what_each_page_offers_actually_creates_cases(self):
        """Le seul test qui echouerait si un champ obligatoire n'etait pas rendu."""
        # The sequencing centre has no default on purpose: the person
        # creating the case has to pick one, so it is the one field typed here.
        envois = {
            "case_create": {"biobank_id": "RE-0", "sequencing_centre": "acri"},
            "batch_case_create": {"biobank_ids": "RE-1\nRE-2",
                                  "sequencing_centre": "acri"},
            "project_create": {"name": "P rendu 2"},
        }
        attendus = {"case_create": 1, "batch_case_create": 2}
        for nom_page in self.PAGES:
            if nom_page == "project_create":
                continue  # verifie separement : il ne cree pas de cas
            with self.subTest(page=nom_page):
                Case.all_objects.filter(project=self.project).delete()
                page = self.client.get(self._url(nom_page))
                envoi = dict(envois[nom_page])
                for nom, champ in page.context["form"].fields.items():
                    if not champ.required or nom in envoi:
                        continue
                    # La valeur initiale est celle que le navigateur enverrait
                    # sans que l'utilisateur touche a rien.
                    if champ.initial is not None:
                        envoi[nom] = champ.initial
                    elif hasattr(champ, "choices"):
                        envoi[nom] = list(champ.choices)[0][0]
                    else:
                        envoi[nom] = "x"
                self.client.post(
                    reverse(nom_page, kwargs={"project_id": self.project.id}), envoi)
                self.assertEqual(
                    Case.objects.filter(project=self.project).count(),
                    attendus[nom_page],
                    f"{nom_page} n'a rien cree avec ce que sa page propose")


class FavoriteTests(TestCase):
    """Les favoris, propres a chaque utilisateur.

    Demande d'Eric : « une liste de samples pour lesquels l'utilisateur voudrait
    monitorer regulierement [...] il click add to favorites puis il peut y
    acceder rapidement par apres, peu importe la cohorte ».
    """

    def setUp(self):
        self.editor = make_editor("fav1")
        self.projet_a = Project.objects.create(name="P fav A", created_by=self.editor)
        self.projet_b = Project.objects.create(name="P fav B", created_by=self.editor)
        self.cas_a = Case.objects.create(project=self.projet_a, biobank_id="FA-001")
        self.cas_b = Case.objects.create(project=self.projet_b, biobank_id="FB-001")
        for cas in (self.cas_a, self.cas_b):
            cas.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.editor)

    def _basculer(self, case):
        return self.client.post(
            reverse("favorite_toggle", kwargs={"case_id": case.id}), follow=True)

    def test_adding_then_clicking_again_removes_it(self):
        self._basculer(self.cas_a)
        self.assertTrue(Favorite.objects.filter(user=self.editor, case=self.cas_a).exists())
        self._basculer(self.cas_a)
        self.assertFalse(Favorite.objects.filter(user=self.editor, case=self.cas_a).exists())

    def test_the_list_spans_every_project(self):
        """« peu importe la cohorte » : c'est le point de la fonctionnalite."""
        self._basculer(self.cas_a)
        self._basculer(self.cas_b)
        page = self.client.get(reverse("favorite_list")).content.decode()
        self.assertIn("FA-001", page)
        self.assertIn("FB-001", page)
        self.assertIn("P fav A", page)
        self.assertIn("P fav B", page)

    def test_favorites_are_private_to_each_user(self):
        self._basculer(self.cas_a)
        autre = make_editor("fav2")
        client = Client()
        client.force_login(autre)
        page = client.get(reverse("favorite_list")).content.decode()
        self.assertNotIn("FA-001", page)
        self.assertIn("No favorite yet", page)

    def test_a_double_submit_does_not_create_two_rows(self):
        """Deux onglets, un double clic ou un renvoi de formulaire."""
        Favorite.objects.create(user=self.editor, case=self.cas_a)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Favorite.objects.create(user=self.editor, case=self.cas_a)
        self.assertEqual(Favorite.objects.filter(user=self.editor).count(), 1)

    def test_a_get_never_changes_anything(self):
        """Un prefetch de navigateur ne doit pas modifier les favoris."""
        response = self.client.get(
            reverse("favorite_toggle", kwargs={"case_id": self.cas_a.id}))
        self.assertEqual(response.status_code, 405)
        self.assertFalse(Favorite.objects.exists())

    def test_a_viewer_can_keep_favorites(self):
        """Un favori est un signet, pas une donnee du laboratoire."""
        lecteur = User.objects.create_user("fav_lecteur", password="x")
        lecteur.groups.add(Group.objects.get_or_create(name="viewer")[0])
        client = Client()
        client.force_login(lecteur)
        client.post(reverse("favorite_toggle", kwargs={"case_id": self.cas_a.id}))
        self.assertTrue(Favorite.objects.filter(user=lecteur, case=self.cas_a).exists())

    def test_removing_a_favorite_leaves_the_case_alone(self):
        self._basculer(self.cas_a)
        Favorite.objects.filter(user=self.editor, case=self.cas_a).delete()
        self.cas_a.refresh_from_db()
        self.assertEqual(self.cas_a.biobank_id, "FA-001")
        self.assertEqual(self.cas_a.specimens.count(), 3)

    def test_deleting_the_case_takes_its_favorites_with_it(self):
        """CASCADE : un favori vers un cas efface n'aurait aucun sens."""
        self._basculer(self.cas_a)
        identifiant = self.cas_a.id
        Case.all_objects.filter(id=identifiant).delete()
        self.assertFalse(Favorite.objects.filter(case_id=identifiant).exists())

    def test_a_soft_deleted_case_stays_listed_and_says_so(self):
        """Restaurer un cas retire par erreur doit rendre ses favoris."""
        self._basculer(self.cas_a)
        self.cas_a.deleted_at = timezone.now()
        self.cas_a.save(update_fields=["deleted_at"])
        page = self.client.get(reverse("favorite_list")).content.decode()
        self.assertIn("FA-001", page)
        self.assertIn("deleted", page)

    def test_the_case_page_reflects_the_current_state(self):
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": self.cas_a.id})).content.decode()
        self.assertIn("Add to favorites", page)
        self._basculer(self.cas_a)
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": self.cas_a.id})).content.decode()
        self.assertNotIn("Add to favorites", page)

    def test_the_toggle_returns_where_it_was_clicked(self):
        """Elaguer sa liste ne doit pas renvoyer sur la fiche a chaque retrait."""
        self._basculer(self.cas_a)
        response = self.client.post(
            reverse("favorite_toggle", kwargs={"case_id": self.cas_a.id}),
            {"next": reverse("favorite_list")})
        self.assertEqual(response["Location"], reverse("favorite_list"))

    def test_the_list_is_one_query_whatever_its_size(self):
        for i in range(12):
            cas = Case.objects.create(project=self.projet_a, biobank_id=f"FQ-{i:03d}")
            cas.ensure_specimens()
            Favorite.objects.create(user=self.editor, case=cas)
        with CaptureQueriesContext(connection) as douze:
            self.client.get(reverse("favorite_list"))
        for i in range(12, 30):
            cas = Case.objects.create(project=self.projet_a, biobank_id=f"FQ-{i:03d}")
            cas.ensure_specimens()
            Favorite.objects.create(user=self.editor, case=cas)
        with CaptureQueriesContext(connection) as trente:
            self.client.get(reverse("favorite_list"))
        self.assertEqual(len(douze.captured_queries), len(trente.captured_queries),
                         "la page repart en N+1 quand la liste grandit")


class SpecimenPanelTests(TestCase):
    """Le panneau « Edit each specimen separately ».

    Deux defauts y sont apparus en meme temps, l'un visible et l'autre non.
    """

    def setUp(self):
        self.editor = make_editor("panneau1")
        self.project = Project.objects.create(name="P panneau", created_by=self.editor)
        self.case = Case.objects.create(project=self.project, biobank_id="PA-001")
        self.case.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.editor)

    def test_every_select_offers_its_choices(self):
        """Remplacer field.widget par un Select() neuf en efface les choix.

        Le champ ne les repasse pas au nouveau widget : le menu se rendait
        entierement vide, sans erreur ni message, et aucune conservation
        n'etait selectionnable. Le statut y survivait par accident, ses choix
        etant reaffectes plus bas dans le meme __init__.
        """
        formulaire = SpecimenForm(instance=self.case.specimens.first())
        for nom in ("status", "preservation"):
            with self.subTest(champ=nom):
                rendu = str(formulaire[nom])
                self.assertGreater(rendu.count("<option"), 1,
                                   f"le menu {nom} ne propose aucun choix")

    def test_the_preservation_menu_offers_every_value(self):
        """« Not recorded » y figure, contrairement au menu de saisie.

        Un specimen anterieur au champ porte cette valeur : si le menu ne la
        proposait pas, le formulaire refuserait sa propre donnee.
        """
        rendu = str(SpecimenForm(instance=self.case.specimens.first())["preservation"])
        for valeur, _libelle in Specimen.PRESERVATION_CHOICES:
            self.assertIn(f'value="{valeur}"', rendu)

    def test_the_panel_row_fits_on_one_line(self):
        """Bootstrap renvoie a la ligne des que les colonnes depassent 12.

        Elles en totalisaient 13 depuis l'ajout de la conservation, et le
        dernier champ passait sous le libelle. Rien ne casse, mais la rangee
        devient illisible et le decalage se lit comme un defaut d'alignement.
        """
        gabarit = (Path(settings.BASE_DIR) / "templates" / "core"
                   / "case_detail.html").read_text()
        debut = gabarit.index("specimen-edit-row")
        # La rangee est le corps de la boucle du formset : elle s'arrete a son
        # endfor. Se reperer sur un libelle voisin decoupait trop tot et le
        # test comptait alors une rangee tronquee.
        fin = gabarit.index("{% endfor %}", debut)
        largeurs = [int(n) for n in re.findall(r'class="col-md-(\d+)"',
                                               gabarit[debut:fin])]
        self.assertEqual(len(largeurs), 5, "cinq colonnes attendues dans la rangee")
        self.assertEqual(sum(largeurs), 12,
                         f"les colonnes totalisent {sum(largeurs)} au lieu de 12")

    def test_the_unit_suffix_is_short_enough_to_leave_room_for_the_value(self):
        """« M reads » accole au champ n'y laissait la place que d'un chiffre.

        L'unite complete reste celle du tableau, des exports et des libelles :
        seul le suffixe accole est abrege.
        """
        par_type = {s.specimen_type: s for s in self.case.specimens.all()}
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_RNA].unit, "M reads")
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_RNA].unit_short, "M")
        self.assertEqual(par_type[Specimen.TYPE_NORMAL_DNA].unit_short, "X")

    def test_the_full_unit_still_appears_where_there_is_room(self):
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": self.case.id})).content.decode()
        self.assertIn("M reads", page, "le tableau en lecture garde l'unite complete")

    def test_saving_the_panel_records_the_preservation(self):
        """Le seul test qui echouerait si le menu restait vide en pratique."""
        specimens = list(self.case.specimens_in_order())
        envoi = {
            "specimen_update": "1",
            "specimens-TOTAL_FORMS": str(len(specimens)),
            "specimens-INITIAL_FORMS": str(len(specimens)),
            "specimens-MIN_NUM_FORMS": "0",
            "specimens-MAX_NUM_FORMS": "1000",
        }
        for i, specimen in enumerate(specimens):
            envoi.update({
                f"specimens-{i}-id": str(specimen.id),
                f"specimens-{i}-status": specimen.status,
                f"specimens-{i}-preservation": Specimen.PRESERVATION_FFPE,
                f"specimens-{i}-coverage": "",
                f"specimens-{i}-external_id": "",
            })
        self.client.post(reverse("case_detail", kwargs={"case_id": self.case.id}), envoi)
        for specimen in self.case.specimens.all():
            self.assertEqual(specimen.preservation, Specimen.PRESERVATION_FFPE)

    def test_coverage_entered_in_the_panel_updates_the_tier(self):
        """La page du cas precharge les specimens.

        sync_from_specimens() relisait ce cache et recopiait les anciennes
        couvertures sur le cas : le specimen affichait 16.8 X mais le tier
        restait N/A au lieu de FAIL.
        """
        couvertures = {
            Specimen.TYPE_NORMAL_DNA: "16.8",
            Specimen.TYPE_TUMOUR_DNA: "48.8",
            Specimen.TYPE_TUMOUR_RNA: "129.1",
        }
        specimens = list(self.case.specimens_in_order())
        envoi = {
            "specimen_update": "1",
            "specimens-TOTAL_FORMS": str(len(specimens)),
            "specimens-INITIAL_FORMS": str(len(specimens)),
            "specimens-MIN_NUM_FORMS": "0",
            "specimens-MAX_NUM_FORMS": "1000",
        }
        for i, specimen in enumerate(specimens):
            envoi.update({
                f"specimens-{i}-id": str(specimen.id),
                f"specimens-{i}-status": specimen.status,
                f"specimens-{i}-preservation": specimen.preservation,
                f"specimens-{i}-coverage": couvertures[specimen.specimen_type],
                f"specimens-{i}-external_id": "",
            })
        self.client.post(reverse("case_detail", kwargs={"case_id": self.case.id}), envoi)
        self.case.refresh_from_db()
        self.assertEqual(self.case.dna_n_coverage, 16.8)
        self.assertEqual(self.case.dna_t_coverage, 48.8)
        self.assertEqual(self.case.rna_coverage, 129.1)
        self.assertEqual(self.case.tier, Case.TIER_FA)


class AuditFixTests(TestCase):
    """Les defauts trouves en auditant CLAUDE.md contre le code.

    Aucun n'etait une regression : ce sont des ecarts entre ce que le systeme
    faisait et ce qu'il etait cense faire, restes invisibles faute de test.
    """

    def setUp(self):
        self.editor = make_editor("audit1")
        self.project = Project.objects.create(name="P audit", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    # -- import CSV idempotent -------------------------------------------

    def _importer(self):
        contenu = (b"CaseID,Biobank_ID,Status,DNAT,DNAN,RNA,source_other_comments\n"
                   b"ACC-8001,AU-900,Received,,,,Sample received from the biobank\n")
        return self.client.post(
            reverse("csv_case_import", kwargs={"project_id": self.project.id}),
            {"csv_file": SimpleUploadedFile("c.csv", contenu, content_type="text/csv")},
        )

    def test_reimporting_the_same_file_does_not_stack_comments(self):
        """Reimporter un fichier corrige est le geste normal apres une ligne refusee."""
        self._importer()
        self._importer()
        case = Case.objects.get(biobank_id="AU-900")
        self.assertEqual(case.comments.count(), 1,
                         "le commentaire s'ajoutait a chaque passage")

    def test_a_second_distinct_comment_still_lands(self):
        """L'idempotence ne doit pas avaler un commentaire reellement different."""
        self._importer()
        case = Case.objects.get(biobank_id="AU-900")
        Comment.objects.create(case=case, text="Autre remarque", user=self.editor)
        self.assertEqual(case.comments.count(), 2)

    # -- les cas prioritaires remontent partout ---------------------------

    def test_priority_leads_the_global_search(self):
        for i, prioritaire in ((1, False), (2, True)):
            c = Case.objects.create(project=self.project, biobank_id=f"PR-{i}",
                                    is_priority=prioritaire)
            c.ensure_specimens()
        page = self.client.get(reverse("case_search"), {"q": "PR-"}).content.decode()
        self.assertLess(page.index("PR-2"), page.index("PR-1"),
                        "le cas prioritaire doit sortir en tete")

    def test_priority_leads_the_favorites_list(self):
        for i, prioritaire in ((1, False), (2, True)):
            c = Case.objects.create(project=self.project, biobank_id=f"FV-{i}",
                                    is_priority=prioritaire)
            c.ensure_specimens()
            Favorite.objects.create(user=self.editor, case=c)
        page = self.client.get(reverse("favorite_list")).content.decode()
        self.assertLess(page.index("FV-2"), page.index("FV-1"))

    # -- la selection en lot degrade correctement -------------------------

    def test_the_bulk_bar_is_reachable_without_javascript(self):
        """La barre porte le bouton d'envoi : `hidden` la rendait inatteignable."""
        case = Case.objects.create(project=self.project, biobank_id="BK-1")
        case.ensure_specimens()
        page = self.client.get(
            reverse("project_detail", kwargs={"project_id": self.project.id})
        ).content.decode()
        self.assertIn("<noscript>", page)
        self.assertIn("#bulk-bar[hidden]", page,
                      "sans JavaScript, rien ne devoile la barre d'envoi")

    # -- l'ombre reste la seule autorisee ---------------------------------

    def test_only_the_floating_bar_keeps_a_shadow(self):
        """Bootstrap declare .shadow-sm !important : lims.css ne peut pas le battre.

        La regle « bordures, jamais d'ombre au repos » ne tient donc que si le
        gabarit ne pose pas l'utilitaire. Seule la barre de lot y a droit : elle
        devient position:sticky, donc une couche reellement flottante.
        """
        racine = Path(settings.BASE_DIR) / "templates"
        fautifs = []
        for gabarit in racine.rglob("*.html"):
            for num, ligne in enumerate(gabarit.read_text().split("\n"), 1):
                if "shadow-sm" in ligne and 'id="bulk-bar"' not in ligne:
                    fautifs.append(f"{gabarit.relative_to(racine)}:{num}")
        self.assertEqual(fautifs, [], f"ombres au repos : {fautifs}")

    # -- le zoom iOS ------------------------------------------------------

    def test_the_navbar_search_does_not_trigger_ios_zoom(self):
        """.navbar .form-control a une specificite que la regle generale ne bat pas."""
        css = (Path(settings.BASE_DIR) / "static" / "css" / "lims.css").read_text()
        phone = css[css.index("@media (max-width: 767.98px)"):]
        self.assertIn(".navbar .form-control { font-size: 16px; }", phone)


class ConsentAndReportTests(TestCase):
    """Consentement Generation All (par specimen) et rapport rendu (par cas).

    Deux niveaux differents, deliberement : le consentement porte sur un
    prelevement, le rapport sur un patient. Il n'y a qu'un rapport par cas quel
    que soit le nombre de specimens sequences.
    """

    def setUp(self):
        self.editor = make_editor("consent1")
        self.project = Project.objects.create(name="P consent", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    # -- consentement : saisie ---------------------------------------------

    def test_the_intake_checkbox_consents_every_specimen(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="CN-001", consented_generation_all="on"),
        )
        case = Case.objects.get(biobank_id="CN-001")
        self.assertEqual(case.specimens.count(), 3)
        for specimen in case.specimens.all():
            self.assertTrue(specimen.consented_generation_all)

    def test_leaving_it_unticked_means_not_consented(self):
        """L'absence de reponse ne doit jamais valoir consentement."""
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="CN-002"),
        )
        case = Case.objects.get(biobank_id="CN-002")
        for specimen in case.specimens.all():
            self.assertFalse(specimen.consented_generation_all)

    def test_a_batch_consents_every_case(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="CN-010\nCN-011", status=statuses.CASE_CREATED,
                           consented_generation_all="on"),
        )
        specimens = Specimen.objects.filter(case__biobank_id__startswith="CN-01")
        self.assertEqual(specimens.count(), 6)
        self.assertTrue(all(s.consented_generation_all for s in specimens))

    def test_existing_specimens_can_be_consented_afterwards(self):
        """Le cas d'usage principal : le consentement arrive apres coup."""
        case = Case.objects.create(project=self.project, biobank_id="CN-020")
        case.ensure_specimens()
        self.assertFalse(any(s.consented_generation_all for s in case.specimens.all()))
        for specimen in case.specimens.all():
            specimen.consented_generation_all = True
            specimen.save()
        self.assertTrue(all(s.consented_generation_all for s in case.specimens.all()))

    def test_one_specimen_can_differ(self):
        case = Case.objects.create(project=self.project, biobank_id="CN-030")
        case.ensure_specimens(consented=True)
        normal = case.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        normal.consented_generation_all = False
        normal.save()
        self.assertFalse(case.specimens.get(pk=normal.pk).consented_generation_all)
        self.assertTrue(case.specimens.get(
            specimen_type=Specimen.TYPE_TUMOUR_DNA).consented_generation_all)

    def test_a_carried_forward_specimen_stays_consented(self):
        """Le consentement porte sur le prelevement, pas sur la tentative."""
        case = Case.objects.create(project=self.project, biobank_id="CN-040")
        case.ensure_specimens(consented=True)
        suivant = case.resubmit(user=self.editor,
                                carry_forward=[Specimen.TYPE_NORMAL_DNA])
        repris = suivant.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        self.assertTrue(repris.consented_generation_all)
        neuf = suivant.specimens.get(specimen_type=Specimen.TYPE_TUMOUR_DNA)
        self.assertFalse(neuf.consented_generation_all,
                         "un nouveau prelevement n'herite pas du consentement")

    # -- consentement : affichage et filtre ---------------------------------

    def test_the_case_page_shows_each_specimen_consent(self):
        case = Case.objects.create(project=self.project, biobank_id="CN-050")
        case.ensure_specimens(consented=True)
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("Generation All", page)

    def test_a_missing_consent_says_so_rather_than_showing_a_blank(self):
        case = Case.objects.create(project=self.project, biobank_id="CN-060")
        case.ensure_specimens()
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("Not consented", page)

    def test_the_filter_finds_cases_still_missing_a_consent(self):
        """Un cas partiellement consenti doit remonter : c'est lui qui demande une action."""
        complet = Case.objects.create(project=self.project, biobank_id="CN-070")
        complet.ensure_specimens(consented=True)
        partiel = Case.objects.create(project=self.project, biobank_id="CN-071")
        partiel.ensure_specimens(consented=True)
        manquant = partiel.specimens.first()
        manquant.consented_generation_all = False
        manquant.save()

        page = self.client.get(
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            {"not_consented": "on"}).content.decode()
        self.assertIn("CN-071", page)
        self.assertNotIn("CN-070", page)

    # -- rapport rendu ------------------------------------------------------

    def test_ticking_the_report_stamps_the_date(self):
        case = Case.objects.create(project=self.project, biobank_id="RR-001")
        self.assertIsNone(case.report_returned_at)
        case.report_returned = True
        case.save()
        self.assertIsNotNone(case.report_returned_at)

    def test_unticking_it_clears_the_date(self):
        """Une date de remise sur un rapport jamais rendu est pire qu'aucune date."""
        case = Case.objects.create(project=self.project, biobank_id="RR-002",
                                   report_returned=True)
        self.assertIsNotNone(case.report_returned_at)
        case.report_returned = False
        case.save()
        self.assertIsNone(case.report_returned_at)

    def test_the_date_does_not_move_on_a_later_save(self):
        case = Case.objects.create(project=self.project, biobank_id="RR-003",
                                   report_returned=True)
        pose = case.report_returned_at
        case.biobank_id = "RR-003b"
        case.save()
        self.assertEqual(case.report_returned_at, pose)

    def test_it_is_not_offered_at_creation(self):
        """Aucun rapport n'a pu etre rendu sur un cas qui n'existe pas encore."""
        self.assertNotIn("report_returned", CaseForm().fields)
        case = Case.objects.create(project=self.project, biobank_id="RR-004")
        self.assertIn("report_returned", CaseForm(instance=case).fields)

    def test_the_case_page_announces_a_returned_report(self):
        case = Case.objects.create(project=self.project, biobank_id="RR-005",
                                   report_returned=True)
        case.ensure_specimens()
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("Report returned", page)

    def test_the_filter_separates_returned_from_pending(self):
        rendu = Case.objects.create(project=self.project, biobank_id="RR-010",
                                    report_returned=True)
        attente = Case.objects.create(project=self.project, biobank_id="RR-011")
        for c in (rendu, attente):
            c.ensure_specimens()
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"report_returned": "no"}).content.decode()
        self.assertIn("RR-011", page)
        self.assertNotIn("RR-010", page)
        page = self.client.get(url, {"report_returned": "yes"}).content.decode()
        self.assertIn("RR-010", page)
        self.assertNotIn("RR-011", page)

    # -- exports ------------------------------------------------------------

    def test_the_exports_carry_both_flags(self):
        case = Case.objects.create(project=self.project, biobank_id="EX-001",
                                   report_returned=True)
        case.ensure_specimens(consented=True)
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        for colonne, attendu in (("Consent_Generation_All", "yes"),
                                 ("Report_Returned", "yes"),
                                 ("Tumour_DNA_Consent", "yes")):
            self.assertIn(colonne, lignes[0])
            self.assertEqual(lignes[1][lignes[0].index(colonne)], attendu)
        self.assertNotEqual(lignes[1][lignes[0].index("Report_Returned_On")], "")

    def test_a_partly_consented_case_exports_as_partial(self):
        """Aplatir en oui/non ferait publier un chiffre faux."""
        case = Case.objects.create(project=self.project, biobank_id="EX-002")
        case.ensure_specimens(consented=True)
        s = case.specimens.first()
        s.consented_generation_all = False
        s.save()
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        self.assertEqual(lignes[1][lignes[0].index("Consent_Generation_All")], "partial")


class PhaseTests(TestCase):
    """Le decoupage Phase 1 / Phase 2 de l'accueil.

    Le consortium clot sa phase 1 et en ouvre une seconde. L'accueil montre la
    phase en cours ; la phase 1 reste consultable derriere un repli plutot que
    de noyer le travail courant sous seize projets clos.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser("admin_ph", password="x")
        self.ancien = Project.objects.create(
            name="P01_Ancien", created_by=self.admin, phase=Project.PHASE_1)
        self.neuf = Project.objects.create(
            name="PanCancer-EV", created_by=self.admin, phase=Project.PHASE_2)
        for i in range(3):
            Case.objects.create(project=self.ancien, biobank_id=f"PH-A{i}").ensure_specimens()
        Case.objects.create(project=self.neuf, biobank_id="PH-N0").ensure_specimens()
        self.client = Client()
        self.client.force_login(self.admin)

    def _accueil(self, **filtres):
        return self.client.get(reverse("home"), filtres)

    # -- le modele ---------------------------------------------------------

    def test_a_new_project_belongs_to_the_current_phase(self):
        """Le defaut est la phase 2 : un projet cree aujourd'hui y appartient.

        Defaut inverse et chaque nouveau projet naitrait dans le repli,
        invisible sans un clic.
        """
        self.assertEqual(
            Project.objects.create(name="P neuf", created_by=self.admin).phase,
            Project.PHASE_2)

    # -- la separation sur l'accueil ---------------------------------------

    def test_the_main_table_holds_only_phase_2(self):
        r = self._accueil()
        self.assertEqual([p.name for p in r.context["projets_phase2"]], ["PanCancer-EV"])
        self.assertEqual([p.name for p in r.context["projets_phase1"]], ["P01_Ancien"])

    def test_phase_1_is_present_in_the_page_not_hidden_from_it(self):
        """<details> garde le contenu dans le document : Ctrl+F le trouve."""
        page = self._accueil().content.decode()
        self.assertIn("P01_Ancien", page)
        self.assertIn("<details", page)

    def test_the_headline_figures_count_the_current_phase_only(self):
        r = self._accueil()
        self.assertEqual(r.context["total_projects"], 1)
        self.assertEqual(r.context["total_cases"], 1, "les 3 cas de phase 1 sont hors compte")

    def test_the_fold_announces_the_whole_of_phase_1(self):
        r = self._accueil()
        self.assertEqual(r.context["phase1_projets"], 1)
        self.assertEqual(r.context["phase1_cases"], 3)

    def test_those_totals_do_not_move_with_a_filter(self):
        """« 3 cas en phase 1 » doit rester vrai pendant une recherche.

        Les faire suivre le filtre ferait bouger un chiffre de reference sans
        raison lisible pour qui tape dans le champ.
        """
        r = self._accueil(name="PanCancer")
        self.assertEqual(r.context["phase1_cases"], 3)
        self.assertEqual(r.context["phase1_projets"], 1)

    # -- la recherche traverse les deux phases ------------------------------

    def test_a_search_reaches_into_phase_1(self):
        """Sinon la recherche repond « rien » alors que le projet existe."""
        r = self._accueil(name="Ancien")
        self.assertEqual([p.name for p in r.context["projets_phase1"]], ["P01_Ancien"])
        self.assertEqual(list(r.context["projets_phase2"]), [])

    def test_the_fold_opens_itself_when_a_search_matches_inside_it(self):
        page = self._accueil(name="Ancien").content.decode()
        debut = page.index("<details")
        self.assertIn("open", page[debut:page.index(">", debut)])

    def test_the_fold_stays_shut_when_nothing_is_searched(self):
        page = self._accueil().content.decode()
        debut = page.index("<details")
        self.assertNotIn("open", page[debut:page.index(">", debut)])

    # -- la phase se change depuis l'ecran ----------------------------------

    def test_the_phase_can_be_changed_from_the_project_form(self):
        """Eric reorganisera les autres projets lui-meme : le champ doit etre la."""
        self.client.post(
            reverse("project_update", kwargs={"project_id": self.ancien.id}),
            envoi_projet(name=self.ancien.name, kind=self.ancien.kind,
                         phase=Project.PHASE_2),
        )
        self.ancien.refresh_from_db()
        self.assertEqual(self.ancien.phase, Project.PHASE_2)

    def test_the_kind_can_be_changed_from_the_project_form(self):
        """Deux projets de cas referes s'affichaient comme projets de recherche.

        Le type n'etait pas sur le formulaire : un projet cree depuis
        l'interface prenait silencieusement « recherche » et seul un acces au
        serveur permettait de le corriger.
        """
        self.assertEqual(self.ancien.kind, Project.KIND_RESEARCH)
        self.client.post(
            reverse("project_update", kwargs={"project_id": self.ancien.id}),
            envoi_projet(name=self.ancien.name, kind=Project.KIND_REFERRED,
                         phase=self.ancien.phase),
        )
        self.ancien.refresh_from_db()
        self.assertEqual(self.ancien.kind, Project.KIND_REFERRED)

    def test_two_referred_projects_look_alike_on_the_home_page(self):
        """« Uniformiser les trois » : meme type, donc meme pastille."""
        autre = Project.objects.create(
            name="Referred 2", created_by=self.admin,
            kind=Project.KIND_REFERRED, phase=Project.PHASE_2)
        Project.objects.filter(pk=self.neuf.pk).update(kind=Project.KIND_REFERRED)
        page = self._accueil().content.decode()
        self.assertIn(autre.name, page)
        self.assertEqual(
            page.count('class="badge badge-unknown_legacy">Referred'), 2,
            "les deux projets referes doivent porter la meme pastille")

    def test_the_project_page_offers_the_kind(self):
        page = self.client.get(
            reverse("project_update", kwargs={"project_id": self.ancien.id})).content.decode()
        self.assertIn('name="kind"', page)

    def test_the_project_page_offers_the_phase(self):
        page = self.client.get(
            reverse("project_update", kwargs={"project_id": self.ancien.id})).content.decode()
        self.assertIn('name="phase"', page)


class CaseRelocationTests(TestCase):
    """Deplacer un cas d'un projet a l'autre, sans le recreer.

    Eric : « on ne veut pas deleter et re-creer car les specimens ont deja ete
    etiquetes avec le ACC du LIMS ». Un tube au congelateur porte un numero
    imprime ; recreer le cas lui en attribuerait un autre et rendrait
    l'etiquette fausse. Changer le projet ne touche a rien d'autre, et ces
    tests tiennent cette garantie.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser("admin_rl", password="x")
        self.source = Project.objects.create(
            name="P12_Source", created_by=self.admin, phase=Project.PHASE_1)
        self.cible = Project.objects.create(
            name="PanCancer-EV", created_by=self.admin, phase=Project.PHASE_2)
        self.case = Case.objects.create(project=self.source, biobank_id="RL-001")
        self.case.ensure_specimens()
        Comment.objects.create(case=self.case, text="une remarque", user=self.admin)

    def test_moving_a_case_keeps_its_acc(self):
        acc, nom = self.case.acc_number, self.case.name
        Case.all_objects.filter(pk=self.case.pk).update(project=self.cible)
        self.case.refresh_from_db()
        self.assertEqual(self.case.project, self.cible)
        self.assertEqual(self.case.acc_number, acc)
        self.assertEqual(self.case.name, nom)

    def test_moving_a_case_keeps_everything_hanging_off_it(self):
        Case.all_objects.filter(pk=self.case.pk).update(project=self.cible)
        self.case.refresh_from_db()
        self.assertEqual(self.case.specimens.count(), 3)
        self.assertEqual(self.case.comments.count(), 1)

    def test_recreating_instead_would_hand_out_a_new_acc(self):
        """La demonstration de ce qu'il ne faut pas faire.

        Le compteur ne reutilise jamais un numero libere : supprimer puis
        recreer ne rend pas l'ancien ACC, il en consomme un neuf.
        """
        ancien = self.case.acc_number
        self.case.delete()
        neuf = Case.objects.create(project=self.cible, biobank_id="RL-001")
        self.assertNotEqual(neuf.acc_number, ancien)
        self.assertGreater(neuf.acc_number, ancien)

    def test_an_archived_attempt_must_travel_with_its_acc(self):
        """Separer les tentatives couperait l'historique d'un patient en deux."""
        suivant = self.case.resubmit(user=self.admin)
        self.case.refresh_from_db()
        self.assertTrue(self.case.is_archived)
        self.assertEqual(self.case.acc_number, suivant.acc_number)

        # Le filtre de la migration : par projet et par ACC, sans exclure les
        # tentatives archivees.
        bouges = Case.all_objects.filter(
            project=self.source, acc_number__gte=suivant.acc_number
        ).update(project=self.cible)
        self.assertEqual(bouges, 2, "la tentative archivee doit suivre")
        self.assertEqual(
            Case.all_objects.filter(project=self.cible).count(), 2)

    def test_a_case_below_the_threshold_stays_put(self):
        bas = Case.objects.create(project=self.source, biobank_id="RL-bas")
        haut = Case.objects.create(project=self.source, biobank_id="RL-haut")
        Case.all_objects.filter(
            project=self.source, acc_number__gte=haut.acc_number
        ).update(project=self.cible)
        bas.refresh_from_db(); haut.refresh_from_db()
        self.assertEqual(bas.project, self.source)
        self.assertEqual(haut.project, self.cible)


class HstsTests(TestCase):
    """HSTS ne doit pas etre envoye tant que la VM sert un certificat auto-signe.

    Un seul nom est servi par deux chemins : le proxy MUN avec un certificat
    Sectigo, et cette VM en direct avec un auto-signe. Sur le second, l'en-tete
    ne protege rien -- la connexion n'est deja pas authentifiee -- mais il
    verrouille le navigateur pour un an et interdit tout contournement. Le
    piege se refermait a chaque page : supprimer le verrou, cliquer
    « Continuer », et la reponse reposait le verrou.
    """

    def test_production_sends_no_hsts_header(self):
        with override_settings(
            SECURE_HSTS_SECONDS=0, ALLOWED_HOSTS=["testserver"],
        ):
            reponse = Client(secure=True).get("/")
        self.assertNotIn("Strict-Transport-Security", reponse.headers)

    def test_the_production_settings_keep_it_off(self):
        """Le reglage lui-meme, pas seulement son effet.

        Remettre SECURE_HSTS_SECONDS a une valeur non nulle sans donner a la VM
        un certificat de confiance rejouerait exactement la panne du 14 octobre.
        """
        reglages = (Path(settings.BASE_DIR) / "terryfox_lims" / "settings_prod.py").read_text()
        self.assertIn("SECURE_HSTS_SECONDS = 0", reglages)
        self.assertIn("A REACTIVER", reglages,
                      "la condition de reactivation doit rester ecrite a cote")


class UserSearchTests(TestCase):
    """La recherche dans la liste des comptes.

    Quarante-cinq comptes sans moyen d'en trouver un : la page obligeait a
    parcourir le tableau a l'oeil.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser("admin_us", password="x")
        User.objects.create_user("adrienne", email="aweeks@acri.ca",
                                 first_name="Adrienne", last_name="Weeks")
        User.objects.create_user("akinolaa", email="akin@acri.ca",
                                 first_name="Akinola", last_name="Alafiatayo")
        User.objects.create_user("amy", email="atrottier@acri.ca",
                                 first_name="Amy", last_name="Trottier")
        self.client = Client()
        self.client.force_login(self.admin)

    def _chercher(self, terme=None):
        return self.client.get(reverse("user_list"), {"q": terme} if terme else {})

    def _noms(self, reponse):
        return sorted(u["user"].username for u in reponse.context["users_with_roles"])

    def test_the_whole_list_shows_without_a_search(self):
        self.assertEqual(len(self._noms(self._chercher())), 4)

    def test_searching_by_username(self):
        self.assertEqual(self._noms(self._chercher("adrienne")), ["adrienne"])

    def test_searching_by_first_or_last_name(self):
        """On cherche une personne sans savoir sous quelle forme elle est saisie."""
        self.assertEqual(self._noms(self._chercher("Trottier")), ["amy"])
        self.assertEqual(self._noms(self._chercher("Akinola")), ["akinolaa"])

    def test_searching_by_email(self):
        self.assertEqual(self._noms(self._chercher("aweeks")), ["adrienne"])

    def test_the_search_is_case_insensitive(self):
        self.assertEqual(self._noms(self._chercher("TROTTIER")), ["amy"])

    def test_a_fruitless_search_says_so(self):
        page = self._chercher("zzz-personne").content.decode()
        self.assertIn("No user matches", page)

    def test_the_region_survives_a_fruitless_search(self):
        """Sans elle, le filtre en direct n'aurait rien a remettre en place."""
        self.assertIn('id="users-region"', self._chercher("zzz-personne").content.decode())
        self.assertIn('id="users-region"', self._chercher().content.decode())

    def test_the_role_totals_ignore_the_search(self):
        """Des chiffres de reference ne doivent pas bouger pendant qu'on tape."""
        tous = self._chercher()
        filtre = self._chercher("adrienne")
        for cle in ("total_admins", "total_editors", "total_viewers", "total_comptes"):
            self.assertEqual(filtre.context[cle], tous.context[cle], cle)

    def test_the_heading_follows_the_search(self):
        """Il est sa propre region : sinon il annonce 45 au-dessus d'une ligne."""
        page = self._chercher("Trottier").content.decode()
        self.assertIn('id="users-heading"', page)
        self.assertIn("1 of 4 users", page)

    def test_the_form_is_wired_for_live_filtering(self):
        page = self._chercher().content.decode()
        self.assertIn("data-live-filter", page)
        self.assertIn("data-live-submit", page)
        self.assertIn("data-live-clear", page)

    def test_the_page_does_not_query_once_per_user(self):
        """Le role se lisait avec deux requetes par ligne, soit ~100 a 45 comptes."""
        with CaptureQueriesContext(connection) as quatre:
            self._chercher()
        for i in range(12):
            User.objects.create_user(f"compte{i}")
        with CaptureQueriesContext(connection) as seize:
            self._chercher()
        self.assertEqual(len(quatre.captured_queries), len(seize.captured_queries),
                         "le nombre de requetes grandit avec le nombre de comptes")


class ProjectLeadEntryTests(TestCase):
    """Adding a new project lead straight from the project form.

    The form used to offer only leads already in the database, so a phase 2
    project with a new lead could not be created without first going to the
    Project Leads page.
    """

    def setUp(self):
        self.admin = User.objects.create_superuser("lead_admin", password="x")
        self.client = Client()
        self.client.force_login(self.admin)
        self.existing = ProjectLead.objects.create(name="Reiman")

    def test_form_offers_add_new_lead_option(self):
        page = self.client.get(reverse("project_create")).content.decode()
        self.assertIn('value="_new_"', page)
        self.assertIn('id="id_custom_project_lead"', page)

    def test_creating_project_with_new_lead_creates_the_lead(self):
        response = self.client.post(reverse("project_create"), envoi_projet(
            name="Phase2-New", project_lead="_new_",
            custom_project_lead="  Smith/Jones ",
        ))
        self.assertEqual(response.status_code, 302)
        lead = ProjectLead.objects.get(name="Smith/Jones")
        self.assertEqual(Project.objects.get(name="Phase2-New").project_lead, lead)

    def test_same_name_different_case_reuses_existing_lead(self):
        self.client.post(reverse("project_create"), envoi_projet(
            name="Phase2-Reuse", project_lead="_new_", custom_project_lead="reiman",
        ))
        self.assertEqual(ProjectLead.objects.count(), 1)
        self.assertEqual(Project.objects.get(name="Phase2-Reuse").project_lead, self.existing)

    def test_new_lead_without_a_name_is_rejected(self):
        response = self.client.post(reverse("project_create"), envoi_projet(
            name="Phase2-Blank", project_lead="_new_", custom_project_lead="  ",
        ))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the name of the new project lead.")
        self.assertFalse(Project.objects.filter(name="Phase2-Blank").exists())
        self.assertEqual(ProjectLead.objects.count(), 1)

    def test_existing_lead_still_works(self):
        self.client.post(reverse("project_create"), envoi_projet(
            name="Phase2-Existing", project_lead=str(self.existing.id),
        ))
        self.assertEqual(Project.objects.get(name="Phase2-Existing").project_lead, self.existing)

    def test_updating_project_to_new_lead(self):
        project = Project.objects.create(
            name="Phase2-Update", project_lead=self.existing, created_by=self.admin)
        self.client.post(
            reverse("project_update", kwargs={"project_id": project.id}),
            envoi_projet(name="Phase2-Update", project_lead="_new_",
                         custom_project_lead="Xu"))
        project.refresh_from_db()
        self.assertEqual(project.project_lead, ProjectLead.objects.get(name="Xu"))

    def test_commit_false_writes_nothing(self):
        from .forms import ProjectForm
        form = ProjectForm(user=self.admin, data=envoi_projet(
            name="Phase2-Deferred", project_lead="_new_", custom_project_lead="Deferred"))
        self.assertTrue(form.is_valid(), form.errors)
        project = form.save(commit=False)
        self.assertIsNone(project.pk)
        self.assertFalse(ProjectLead.objects.filter(name="Deferred").exists())

    def test_failed_project_save_leaves_no_orphan_lead(self):
        with mock.patch.object(Project, "save", side_effect=IntegrityError("boom")):
            with self.assertRaises(IntegrityError):
                self.client.post(reverse("project_create"), envoi_projet(
                    name="Phase2-Fails", project_lead="_new_",
                    custom_project_lead="Orphan"))
        self.assertFalse(ProjectLead.objects.filter(name="Orphan").exists())

    def test_new_lead_name_spacing_is_normalized(self):
        self.client.post(reverse("project_create"), envoi_projet(
            name="Phase2-Spaces", project_lead="_new_",
            custom_project_lead="  Weeks   /  Roy  "))
        self.assertTrue(ProjectLead.objects.filter(name="Weeks / Roy").exists())


class ProjectLeadRulesTests(TestCase):
    """The lead naming rules live on the model, so every creation path shares them."""

    def setUp(self):
        self.admin = User.objects.create_superuser("rules_admin", password="x")
        self.client = Client()
        self.client.force_login(self.admin)
        self.reiman = ProjectLead.objects.create(name="Reiman")

    def test_save_normalizes_spacing(self):
        lead = ProjectLead.objects.create(name="  Xu  ")
        self.assertEqual(lead.name, "Xu")

    def test_find_or_create_reuses_case_variant(self):
        lead, created = ProjectLead.find_or_create(" REIMAN ")
        self.assertFalse(created)
        self.assertEqual(lead, self.reiman)

    def test_find_or_create_creates_when_missing(self):
        lead, created = ProjectLead.find_or_create("Boudreau")
        self.assertTrue(created)
        self.assertEqual(lead.name, "Boudreau")

    def test_leads_page_rejects_case_duplicate(self):
        response = self.client.post(reverse("project_lead_create"), {"name": "reiman"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")
        self.assertEqual(ProjectLead.objects.count(), 1)

    def test_leads_page_allows_renaming_own_case(self):
        response = self.client.post(
            reverse("project_lead_update", kwargs={"lead_id": self.reiman.id}),
            {"name": "REIMAN"})
        self.assertEqual(response.status_code, 302)
        self.reiman.refresh_from_db()
        self.assertEqual(self.reiman.name, "REIMAN")

    def test_leads_page_rejects_rename_onto_another_lead(self):
        xu = ProjectLead.objects.create(name="Xu")
        response = self.client.post(
            reverse("project_lead_update", kwargs={"lead_id": xu.id}), {"name": "reiman"})
        self.assertEqual(response.status_code, 200)
        xu.refresh_from_db()
        self.assertEqual(xu.name, "Xu")

    def test_database_rejects_case_duplicate(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ProjectLead.objects.create(name="reiman")

    def test_find_or_create_survives_a_concurrent_insert(self):
        # Simulates another request creating "Reiman" between the lookup and
        # the insert: the first lookup misses, the insert hits the constraint.
        real = ProjectLead.find_by_name
        calls = []

        def miss_once(name):
            calls.append(name)
            return None if len(calls) == 1 else real(name)

        with mock.patch.object(ProjectLead, "find_by_name", side_effect=miss_once):
            lead, created = ProjectLead.find_or_create("REIMAN")
        self.assertFalse(created)
        self.assertEqual(lead, self.reiman)
        self.assertEqual(ProjectLead.objects.count(), 1)


class ProjectLeadPermissionTests(TestCase):
    """Adding a lead from the project form needs core.add_projectlead.

    Without this check, anyone allowed to create or edit projects could create
    leads through the form even when the Project Leads page refuses them.
    """

    def setUp(self):
        self.user = User.objects.create_user("project_only", password="x")
        self.user.user_permissions.add(
            Permission.objects.get(codename="add_project", content_type__app_label="core"),
            Permission.objects.get(codename="change_project", content_type__app_label="core"),
        )
        self.client = Client()
        self.client.force_login(self.user)
        self.lead = ProjectLead.objects.create(name="Lead Alpha")

    def test_option_hidden_without_lead_permission(self):
        page = self.client.get(reverse("project_create")).content.decode()
        self.assertNotIn('value="_new_"', page)
        self.assertNotIn('id="id_custom_project_lead"', page)

    def test_existing_lead_still_selectable_without_lead_permission(self):
        response = self.client.post(reverse("project_create"), envoi_projet(
            name="Perm-Existing", project_lead=str(self.lead.id)))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Project.objects.get(name="Perm-Existing").project_lead, self.lead)

    def test_forged_new_lead_post_is_rejected(self):
        response = self.client.post(reverse("project_create"), envoi_projet(
            name="Perm-Forged", project_lead="_new_", custom_project_lead="Lead Beta"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Project.objects.filter(name="Perm-Forged").exists())
        self.assertFalse(ProjectLead.objects.filter(name="Lead Beta").exists())

    def test_option_shown_with_lead_permission(self):
        self.user.user_permissions.add(
            Permission.objects.get(codename="add_projectlead", content_type__app_label="core"))
        self.user = User.objects.get(pk=self.user.pk)  # drop the cached permissions
        self.client.force_login(self.user)
        page = self.client.get(reverse("project_create")).content.decode()
        self.assertIn('value="_new_"', page)


class InvoicingCompleteTests(TestCase):
    """The sequencing team ticks 'Invoicing complete' on a case when it is invoiced."""

    def setUp(self):
        self.editor = make_editor("invoicing1")
        self.project = Project.objects.create(name="P invoicing", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def _case(self, biobank_id, **champs):
        case = Case.objects.create(project=self.project, biobank_id=biobank_id, **champs)
        case.ensure_specimens()
        return case

    def test_ticking_stamps_the_date_and_unticking_clears_it(self):
        case = self._case("IN-001")
        self.assertIsNone(case.invoicing_complete_at)
        case.invoicing_complete = True
        case.save()
        self.assertIsNotNone(case.invoicing_complete_at)
        case.invoicing_complete = False
        case.save()
        self.assertIsNone(case.invoicing_complete_at)

    def test_saving_again_keeps_the_first_date(self):
        case = self._case("IN-002", invoicing_complete=True)
        first = case.invoicing_complete_at
        case.save()
        case.refresh_from_db()
        self.assertEqual(case.invoicing_complete_at, first)

    def test_not_offered_at_creation_but_offered_on_an_existing_case(self):
        self.assertNotIn("invoicing_complete", CaseForm().fields)
        case = self._case("IN-003")
        self.assertIn("invoicing_complete", CaseForm(instance=case).fields)

    def test_the_case_page_saves_the_checkbox(self):
        case = self._case("IN-004")
        url = reverse("case_detail", kwargs={"case_id": case.id})
        self.client.post(url, {"case_update": "1", "biobank_id": "IN-004",
                               "invoicing_complete": "on"})
        case.refresh_from_db()
        self.assertTrue(case.invoicing_complete)
        page = self.client.get(url).content.decode()
        self.assertIn("Invoicing complete", page)

    def test_the_filter_separates_invoiced_from_pending(self):
        self._case("IN-010", invoicing_complete=True)
        self._case("IN-011")
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"invoicing": "no"}).content.decode()
        self.assertIn("IN-011", page)
        self.assertNotIn("IN-010", page)
        page = self.client.get(url, {"invoicing": "yes"}).content.decode()
        self.assertIn("IN-010", page)
        self.assertNotIn("IN-011", page)

    def test_the_export_carries_the_flag_and_its_date(self):
        self._case("IN-020", invoicing_complete=True)
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        entete = lignes[0]
        self.assertEqual(lignes[1][entete.index("Invoicing_Complete")], "yes")
        self.assertNotEqual(lignes[1][entete.index("Invoicing_Complete_On")], "")
        self.assertEqual(len(lignes[1]), len(entete))

    def test_a_resubmitted_attempt_starts_not_invoiced(self):
        case = self._case("IN-030", invoicing_complete=True)
        suivant = case.resubmit(user=self.editor)
        self.assertFalse(suivant.invoicing_complete)
        self.assertIsNone(suivant.invoicing_complete_at)


class ReceivedStatusSplitTests(TestCase):
    """'Received' became 'Received Specimen' then 'Received Nucl. Acid'."""

    def test_both_statuses_sit_in_the_sequencing_stage_in_order(self):
        groupe = dict(statuses.GROUPED_CHOICES)[statuses.STAGE_LABELS[statuses.STAGE_SEQUENCING]]
        slugs = [slug for slug, _label in groupe]
        self.assertEqual(slugs[:3], [statuses.RECEIVED, statuses.RECEIVED_NUCLEIC_ACID,
                                     statuses.QC_COMPLETE])

    def test_labels(self):
        self.assertEqual(str(statuses.LABEL_OF[statuses.RECEIVED]), "Received Specimen")
        self.assertEqual(str(statuses.LABEL_OF[statuses.RECEIVED_NUCLEIC_ACID]),
                         "Received Nucl. Acid")

    def test_nucleic_acid_ranks_between_specimen_and_qc(self):
        self.assertLess(statuses.rank(statuses.RECEIVED),
                        statuses.rank(statuses.RECEIVED_NUCLEIC_ACID))
        self.assertLess(statuses.rank(statuses.RECEIVED_NUCLEIC_ACID),
                        statuses.rank(statuses.QC_COMPLETE))

    def test_case_status_is_the_least_advanced(self):
        self.assertEqual(
            statuses.least_advanced([statuses.RECEIVED_NUCLEIC_ACID, statuses.QC_COMPLETE]),
            statuses.RECEIVED_NUCLEIC_ACID)

    def test_existing_and_new_csv_labels_still_import(self):
        self.assertEqual(statuses.from_any("Received"), statuses.RECEIVED)
        self.assertEqual(statuses.from_any("Received Specimen"), statuses.RECEIVED)
        self.assertEqual(statuses.from_any("Received Nucl. Acid"),
                         statuses.RECEIVED_NUCLEIC_ACID)
        self.assertEqual(statuses.from_any("received_nucleic_acid"),
                         statuses.RECEIVED_NUCLEIC_ACID)

    def test_a_specimen_can_be_set_to_the_new_status(self):
        admin = User.objects.create_superuser("recv_admin", password="x")
        project = Project.objects.create(name="P recv", created_by=admin)
        case = Case.objects.create(project=project, biobank_id="RC-001")
        case.ensure_specimens()
        for specimen in case.specimens.all():
            specimen.status = statuses.RECEIVED_NUCLEIC_ACID
            specimen.save()
        case.refresh_from_db()
        self.assertEqual(case.status, statuses.RECEIVED_NUCLEIC_ACID)


class PreservationOptionsTests(TestCase):
    """The preservation list requested by the lab, and what happens to old values."""

    def setUp(self):
        self.editor = make_editor("preserve1")
        self.project = Project.objects.create(name="P preserve", created_by=self.editor)

    def test_intake_offers_exactly_the_requested_list_in_order(self):
        from .forms import BatchCaseForm
        attendu = ["Fresh frozen", "Frozen in RNA later", "FFPE - blanks", "FFPE - scrolls",
                   "FFPE - punch", "Whole blood", "PBMCs", "DNA from blood", "Buffy coat",
                   "CD138+ cells", "CD138- cells", "Whole bone marrow aspirate",
                   "Mononuclear cells from bone marrow aspirate"]
        for form in (CaseForm(), BatchCaseForm()):
            libelles = [str(l) for _v, l in form.fields["preservation"].choices]
            self.assertEqual(libelles, attendu)

    def test_other_and_not_recorded_are_not_offered_at_intake(self):
        valeurs = [v for v, _l in CaseForm().fields["preservation"].choices]
        self.assertNotIn(Specimen.PRESERVATION_OTHER, valeurs)
        self.assertNotIn(Specimen.PRESERVATION_UNKNOWN, valeurs)

    def test_existing_values_read_with_the_new_labels(self):
        case = Case.objects.create(project=self.project, biobank_id="PV-001")
        case.ensure_specimens(preservation=Specimen.PRESERVATION_FF)
        self.assertEqual(case.specimens.first().get_preservation_display(), "Fresh frozen")
        case.specimens.update(preservation=Specimen.PRESERVATION_FFPE)
        self.assertEqual(case.specimens.first().get_preservation_display(), "FFPE - blanks")

    def test_a_specimen_already_marked_other_keeps_its_value(self):
        case = Case.objects.create(project=self.project, biobank_id="PV-002")
        case.ensure_specimens(preservation=Specimen.PRESERVATION_OTHER)
        specimen = case.specimens.first()
        form = SpecimenForm(instance=specimen)
        self.assertIn(Specimen.PRESERVATION_OTHER,
                      [v for v, _l in form.fields["preservation"].choices])
        self.assertEqual(specimen.get_preservation_display(), "Other")

    def test_every_new_code_fits_the_column(self):
        longueur = Specimen._meta.get_field("preservation").max_length
        for valeur, _l in Specimen.PRESERVATION_CHOICES:
            self.assertLessEqual(len(valeur), longueur)

    def test_a_new_value_can_be_chosen_at_intake(self):
        client = Client()
        client.force_login(self.editor)
        client.post(reverse("case_create", kwargs={"project_id": self.project.id}),
                    envoi_creation(biobank_id="PV-003",
                                   preservation=Specimen.PRESERVATION_BUFFY_COAT))
        case = Case.objects.get(biobank_id="PV-003")
        for specimen in case.specimens.all():
            self.assertEqual(specimen.preservation, Specimen.PRESERVATION_BUFFY_COAT)

    def test_bone_marrow_values_can_be_chosen_at_intake(self):
        client = Client()
        client.force_login(self.editor)
        for i, valeur in enumerate((Specimen.PRESERVATION_CD138_POS,
                                    Specimen.PRESERVATION_CD138_NEG,
                                    Specimen.PRESERVATION_BM_ASPIRATE,
                                    Specimen.PRESERVATION_BM_MNC)):
            biobank_id = f"PV-BM{i}"
            client.post(reverse("case_create", kwargs={"project_id": self.project.id}),
                        envoi_creation(biobank_id=biobank_id, preservation=valeur))
            case = Case.objects.get(biobank_id=biobank_id)
            for specimen in case.specimens.all():
                self.assertEqual(specimen.preservation, valeur)


class SpecimenTypeLabelTests(TestCase):
    """Case pages show the assay (WGS / WTS) instead of DNA / RNA."""

    def setUp(self):
        self.admin = User.objects.create_superuser("labels_admin", password="x")
        self.project = Project.objects.create(name="P labels", created_by=self.admin)
        self.case = Case.objects.create(project=self.project, biobank_id="LB-001")
        self.case.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.admin)

    def test_labels(self):
        self.assertEqual([str(l) for _v, l in Specimen.TYPE_CHOICES],
                         ["Normal (WGS)", "Tumour (WGS)", "Tumour (WTS)"])

    def test_the_case_page_uses_the_new_labels(self):
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": self.case.id})).content.decode()
        for libelle in ("Normal (WGS)", "Tumour (WGS)", "Tumour (WTS)"):
            self.assertIn(libelle, page)
        self.assertNotIn("Tumour (RNA)", page)

    def test_export_column_names_are_unchanged(self):
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        entete = next(csv.reader(io.StringIO(texte)))
        for colonne in ("Normal_DNA_Status", "Tumour_DNA_Status", "Tumour_RNA_Status"):
            self.assertIn(colonne, entete)


class AllCasesTableTests(TestCase):
    """The home page lists every case of every project, filtered like a project page."""

    def setUp(self):
        self.admin = User.objects.create_superuser("allcases_admin", password="x")
        self.alpha = Project.objects.create(name="Alpha", created_by=self.admin)
        self.beta = Project.objects.create(name="Beta", created_by=self.admin)
        self.a1 = self._case(self.alpha, "AC-A1")
        self.b1 = self._case(self.beta, "AC-B1", invoicing_complete=True)
        self.client = Client()
        self.client.force_login(self.admin)

    def _case(self, project, biobank_id, **champs):
        case = Case.objects.create(project=project, biobank_id=biobank_id, **champs)
        case.ensure_specimens()
        return case

    def _home(self, **params):
        return self.client.get(reverse("home"), params).content.decode()

    def test_cases_of_every_project_are_listed(self):
        page = self._home()
        self.assertIn('id="all-cases-table"', page)
        self.assertIn("AC-A1", page)
        self.assertIn("AC-B1", page)

    def test_filters_by_name_project_and_invoicing(self):
        page = self._home(**{"c-name": "AC-A"})
        self.assertIn("AC-A1", page)
        self.assertNotIn("AC-B1", page)
        page = self._home(**{"c-project": self.beta.id})
        self.assertIn("AC-B1", page)
        self.assertNotIn("AC-A1", page)
        page = self._home(**{"c-invoicing": "no"})
        self.assertIn("AC-A1", page)
        self.assertNotIn("AC-B1", page)

    def test_phase_filter(self):
        self.alpha.phase = Project.PHASE_1
        self.alpha.save()
        page = self._home(**{"c-phase": Project.PHASE_2})
        self.assertIn("AC-B1", page)
        self.assertNotIn("AC-A1", page)
        page = self._home(**{"c-phase": Project.PHASE_1})
        self.assertIn("AC-A1", page)
        self.assertNotIn("AC-B1", page)

    def test_no_phase_selected_lists_both_phases(self):
        self.alpha.phase = Project.PHASE_1
        self.alpha.save()
        page = self._home()
        self.assertIn("AC-A1", page)
        self.assertIn("AC-B1", page)

    def test_an_unknown_phase_is_ignored(self):
        page = self._home(**{"c-phase": "9"})
        self.assertIn("AC-A1", page)
        self.assertIn("AC-B1", page)

    def test_status_filter(self):
        for specimen in self.b1.specimens.all():
            specimen.status = statuses.QC_COMPLETE
            specimen.save()
        page = self._home(**{"c-status": statuses.QC_COMPLETE})
        self.assertIn("AC-B1", page)
        self.assertNotIn("AC-A1", page)

    def test_the_project_search_does_not_filter_the_cases(self):
        """Both forms use a `name` field; the prefix keeps them apart."""
        page = self._home(name="Alpha")
        self.assertIn("AC-B1", page)

    def test_an_empty_result_keeps_both_regions(self):
        page = self._home(**{"c-name": "nothing-matches"})
        self.assertIn('id="all-cases-region"', page)
        self.assertIn('id="all-cases-heading"', page)
        self.assertIn("No case matches these filters", page)

    def test_priority_cases_come_first(self):
        self._case(self.beta, "AC-ZZ-PRIORITY", is_priority=True)
        page = self._home()
        self.assertLess(page.index("AC-ZZ-PRIORITY"), page.index("AC-A1"))

    def test_query_count_does_not_grow_with_case_count(self):
        with CaptureQueriesContext(connection) as avant:
            self._home()
        for i in range(10):
            self._case(self.alpha, f"AC-N{i}")
        with CaptureQueriesContext(connection) as apres:
            self._home()
        self.assertEqual(len(avant.captured_queries), len(apres.captured_queries))


class AllCasesExportTests(TestCase):
    """Export the all-cases table, whole or as the filtered snapshot."""

    def setUp(self):
        self.admin = User.objects.create_superuser("export_all_admin", password="x")
        self.alpha = Project.objects.create(name="Alpha", created_by=self.admin)
        self.beta = Project.objects.create(name="Beta", created_by=self.admin)
        for project, biobank_id in ((self.alpha, "EA-A1"), (self.beta, "EA-B1")):
            Case.objects.create(project=project, biobank_id=biobank_id).ensure_specimens()
        self.client = Client()
        self.client.force_login(self.admin)

    def _rows(self, **params):
        response = self.client.get(reverse("all_cases_export"), params)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        return response, list(csv.reader(io.StringIO(response.content.decode())))

    def test_export_all_covers_every_project(self):
        response, lignes = self._rows()
        self.assertIn("terryfox_cases_all_", response["Content-Disposition"])
        biobank = [l[lignes[0].index("Biobank_ID")] for l in lignes[1:]]
        self.assertEqual(sorted(biobank), ["EA-A1", "EA-B1"])

    def test_filtered_export_is_the_snapshot(self):
        response, lignes = self._rows(**{"c-project": self.beta.id})
        self.assertIn("terryfox_cases_filtered_", response["Content-Disposition"])
        self.assertEqual(len(lignes), 2)
        self.assertEqual(lignes[1][lignes[0].index("Biobank_ID")], "EA-B1")

    def test_filtered_export_honours_the_phase(self):
        self.alpha.phase = Project.PHASE_1
        self.alpha.save()
        _r, lignes = self._rows(**{"c-phase": Project.PHASE_2})
        biobank = [l[lignes[0].index("Biobank_ID")] for l in lignes[1:]]
        self.assertEqual(biobank, ["EA-B1"])

    def test_same_columns_as_the_project_export(self):
        _r, lignes = self._rows()
        from .exports import ENTETE_CAS
        self.assertEqual(lignes[0], ENTETE_CAS)

    def test_editors_can_export(self):
        editor = make_editor("export_all_editor")
        client = Client()
        client.force_login(editor)
        response = client.get(reverse("all_cases_export"))
        self.assertEqual(response.status_code, 200)
        page = client.get(reverse("home"), {"c-name": "EA-B"}).content.decode()
        self.assertIn("Export filtered", page)

    def test_plain_users_cannot_export(self):
        user = User.objects.create_user("export_all_viewer", password="x")
        client = Client()
        client.force_login(user)
        response = client.get(reverse("all_cases_export"))
        self.assertEqual(response.status_code, 302)
        page = client.get(reverse("home")).content.decode()
        self.assertNotIn(reverse("all_cases_export"), page)

    def test_the_filtered_button_carries_the_current_filter(self):
        page = self.client.get(reverse("home"), {"c-name": "EA-B"}).content.decode()
        self.assertIn("Export filtered", page)
        self.assertIn("c-name=EA-B", page)
        page = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("Export filtered", page)

    def test_query_count_does_not_grow_with_case_count(self):
        with CaptureQueriesContext(connection) as avant:
            self._rows()
        for i in range(10):
            Case.objects.create(project=self.alpha, biobank_id=f"EA-N{i}").ensure_specimens()
        with CaptureQueriesContext(connection) as apres:
            self._rows()
        self.assertEqual(len(avant.captured_queries), len(apres.captured_queries))


class HEClinicalUploadedTests(TestCase):
    """'H&E and clinical data uploaded' is ticked on a case, like invoicing."""

    def setUp(self):
        self.editor = make_editor("heclin1")
        self.project = Project.objects.create(name="P he clinical", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def _case(self, biobank_id, **champs):
        case = Case.objects.create(project=self.project, biobank_id=biobank_id, **champs)
        case.ensure_specimens()
        return case

    def test_ticking_stamps_the_date_and_unticking_clears_it(self):
        case = self._case("HE-001")
        self.assertIsNone(case.he_clinical_uploaded_at)
        case.he_clinical_uploaded = True
        case.save()
        self.assertIsNotNone(case.he_clinical_uploaded_at)
        case.he_clinical_uploaded = False
        case.save()
        self.assertIsNone(case.he_clinical_uploaded_at)

    def test_saving_again_keeps_the_first_date(self):
        case = self._case("HE-002", he_clinical_uploaded=True)
        first = case.he_clinical_uploaded_at
        case.save()
        case.refresh_from_db()
        self.assertEqual(case.he_clinical_uploaded_at, first)

    def test_not_offered_at_creation_but_offered_on_an_existing_case(self):
        self.assertNotIn("he_clinical_uploaded", CaseForm().fields)
        case = self._case("HE-003")
        self.assertIn("he_clinical_uploaded", CaseForm(instance=case).fields)

    def test_the_case_page_saves_the_checkbox(self):
        case = self._case("HE-004")
        url = reverse("case_detail", kwargs={"case_id": case.id})
        self.client.post(url, {"case_update": "1", "biobank_id": "HE-004",
                               "he_clinical_uploaded": "on"})
        case.refresh_from_db()
        self.assertTrue(case.he_clinical_uploaded)
        self.assertFalse(case.invoicing_complete)
        page = self.client.get(url).content.decode()
        self.assertIn("H&amp;E and clinical data uploaded", page)

    def test_the_project_filter_separates_uploaded_from_pending(self):
        self._case("HE-010", he_clinical_uploaded=True)
        self._case("HE-011")
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"he_clinical": "no"}).content.decode()
        self.assertIn("HE-011", page)
        self.assertNotIn("HE-010", page)
        page = self.client.get(url, {"he_clinical": "yes"}).content.decode()
        self.assertIn("HE-010", page)
        self.assertNotIn("HE-011", page)

    def test_the_home_table_filter(self):
        self._case("HE-012", he_clinical_uploaded=True)
        self._case("HE-013")
        page = self.client.get(reverse("home"), {"c-he_clinical": "yes"}).content.decode()
        self.assertIn("HE-012", page)
        self.assertNotIn("HE-013", page)

    def test_the_export_carries_the_flag_and_its_date(self):
        self._case("HE-020", he_clinical_uploaded=True)
        texte = self.client.get(
            reverse("csv_case_export", kwargs={"project_id": self.project.id})
        ).content.decode()
        lignes = list(csv.reader(io.StringIO(texte)))
        entete = lignes[0]
        self.assertEqual(lignes[1][entete.index("HE_Clinical_Uploaded")], "yes")
        self.assertNotEqual(lignes[1][entete.index("HE_Clinical_Uploaded_On")], "")
        self.assertEqual(len(lignes[1]), len(entete))

    def test_a_resubmitted_attempt_starts_not_uploaded(self):
        case = self._case("HE-030", he_clinical_uploaded=True)
        suivant = case.resubmit(user=self.editor)
        self.assertFalse(suivant.he_clinical_uploaded)
        self.assertIsNone(suivant.he_clinical_uploaded_at)


class ProgressPercentTests(TestCase):
    """A percentage is shown next to the three-segment progress bar."""

    def setUp(self):
        self.admin = User.objects.create_superuser("pct_admin", password="x")
        self.project = Project.objects.create(name="P pct", created_by=self.admin)
        self.case = Case.objects.create(project=self.project, biobank_id="PCT-001")
        self.case.ensure_specimens()
        self.client = Client()
        self.client.force_login(self.admin)

    def test_first_and_last_status(self):
        self.assertEqual(statuses.progress_percent(statuses.ANALYSIS_COMPLETE), 100)
        self.assertEqual(statuses.progress_percent(statuses.CASE_CREATED),
                         round(100 / len(statuses.SELECTABLE)))

    def test_percent_grows_with_the_workflow(self):
        valeurs = [statuses.progress_percent(s) for s in statuses.SELECTABLE]
        self.assertEqual(valeurs, sorted(valeurs))
        self.assertEqual(len(set(valeurs)), len(valeurs))

    def test_a_status_to_classify_has_no_percent(self):
        self.assertIsNone(statuses.progress_percent(statuses.UNKNOWN_LEGACY))
        self.assertIsNone(statuses.progress_percent("not-a-status"))

    def test_the_pages_show_the_percent(self):
        for specimen in self.case.specimens.all():
            specimen.status = statuses.ANALYSIS_COMPLETE
            specimen.save()
        urls = [
            reverse("home"),
            reverse("project_detail", kwargs={"project_id": self.project.id}),
            reverse("case_detail", kwargs={"case_id": self.case.id}),
        ]
        for url in urls:
            page = self.client.get(url).content.decode()
            self.assertIn('<span class="track-pct">100%</span>', page, url)

    def test_the_favorites_page_shows_the_percent(self):
        Favorite.objects.create(user=self.admin, case=self.case)
        page = self.client.get(reverse("favorite_list")).content.decode()
        self.assertIn('class="track-pct"', page)

    def test_no_percent_for_a_specimen_to_classify(self):
        specimen = self.case.specimens.first()
        specimen.status = statuses.UNKNOWN_LEGACY
        specimen.save()
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": self.case.id})).content.decode()
        self.assertEqual(page.count('class="track-pct"'), 2)


class SpecimenFailedFlagTests(TestCase):
    """A specimen can be flagged failed with a reason and a next step.

    Before, a failure only lived in a free-text comment: it could not be
    filtered on and was easy to miss.
    """

    def setUp(self):
        self.editor = make_editor("failflag1")
        self.project = Project.objects.create(name="P fail", created_by=self.editor)
        self.case = Case.objects.create(project=self.project, biobank_id="FF-001")
        self.case.ensure_specimens()
        self.rna = self.case.specimens.get(specimen_type=Specimen.TYPE_TUMOUR_RNA)
        self.client = Client()
        self.client.force_login(self.editor)

    def _url(self, case=None):
        return reverse("case_detail", kwargs={"case_id": (case or self.case).id})

    def _flag(self, specimen=None, **champs):
        envoi = {
            "specimen_fail": "1",
            "specimen": (specimen or self.rna).id,
            "reason": Specimen.FAILURE_LIBRARY_PREP,
            "next_step": Specimen.NEXT_WAITING,
            "note": "No RNA left.",
        }
        envoi.update(champs)
        return self.client.post(self._url(), envoi)

    def test_flagging_sets_the_fields_and_logs_a_comment(self):
        reponse = self._flag()
        self.assertEqual(reponse.status_code, 302)
        self.rna.refresh_from_db()
        self.assertTrue(self.rna.failed)
        self.assertEqual(self.rna.failure_reason, Specimen.FAILURE_LIBRARY_PREP)
        self.assertEqual(self.rna.failure_next_step, Specimen.NEXT_WAITING)
        self.assertEqual(self.rna.failure_note, "No RNA left.")
        self.assertEqual(self.rna.failed_by, self.editor)
        self.assertIsNotNone(self.rna.failed_at)
        comment = Comment.objects.get(case=self.case)
        self.assertIn("Flagged as failed", comment.text)
        self.assertIn("Tumour (WTS)", comment.text)
        self.assertIn("Library prep failed", comment.text)

    def test_the_flag_does_not_change_the_status(self):
        avant = self.rna.status
        self._flag()
        self.rna.refresh_from_db()
        self.assertEqual(self.rna.status, avant)

    def test_updating_keeps_who_flagged_it_first(self):
        self._flag()
        self.rna.refresh_from_db()
        premier = self.rna.failed_at
        other = make_editor("failflag2")
        self.client.force_login(other)
        self._flag(next_step=Specimen.NEXT_NEW_SAMPLE)
        self.rna.refresh_from_db()
        self.assertEqual(self.rna.failure_next_step, Specimen.NEXT_NEW_SAMPLE)
        self.assertEqual(self.rna.failed_by, self.editor)
        self.assertEqual(self.rna.failed_at, premier)
        self.assertEqual(self.case.comments.count(), 2)
        self.assertTrue(self.case.comments.filter(text__contains="Failed flag updated").exists())

    def test_clearing_resets_the_flag_and_logs_a_comment(self):
        self._flag()
        self.client.post(self._url(), {"specimen_clear_fail": "1", "specimen": self.rna.id})
        self.rna.refresh_from_db()
        self.assertFalse(self.rna.failed)
        self.assertEqual(self.rna.failure_reason, "")
        self.assertIsNone(self.rna.failed_by)
        self.assertTrue(self.case.comments.filter(text__contains="Failed flag cleared").exists())

    def test_a_specimen_of_another_case_cannot_be_flagged(self):
        autre = Case.objects.create(project=self.project, biobank_id="FF-002")
        autre.ensure_specimens()
        etranger = autre.specimens.first()
        reponse = self._flag(specimen=etranger)
        self.assertEqual(reponse.status_code, 200)
        etranger.refresh_from_db()
        self.assertFalse(etranger.failed)
        self.assertFalse(Comment.objects.exists())

    def test_a_viewer_cannot_flag(self):
        viewer = User.objects.create_user("failviewer", password="x")
        self.client.force_login(viewer)
        self._flag()
        self.rna.refresh_from_db()
        self.assertFalse(self.rna.failed)

    def test_the_case_page_shows_the_flag_and_the_form(self):
        page = self.client.get(self._url()).content.decode()
        self.assertIn("Flag a specimen as failed", page)
        self.assertNotIn("badge-failed", page)
        self._flag()
        page = self.client.get(self._url()).content.decode()
        self.assertIn("badge-failed", page)
        self.assertIn("Tumour (WTS) failed:", page)
        self.assertIn("Clear flag", page)

    def test_the_lists_show_and_filter_failed_cases(self):
        sain = Case.objects.create(project=self.project, biobank_id="FF-OK")
        sain.ensure_specimens()
        self._flag()
        projet = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(projet).content.decode()
        self.assertIn("FAILED: R", page)
        page = self.client.get(projet, {"failed": "on"}).content.decode()
        self.assertIn("FF-001", page)
        self.assertNotIn("FF-OK", page)
        page = self.client.get(reverse("home"), {"c-failed": "on"}).content.decode()
        self.assertIn("FF-001", page)
        self.assertNotIn("FF-OK", page)

    def test_the_specimens_export_carries_the_flag(self):
        from .exports import ENTETE_SPECIMENS, ecrire_specimens
        self._flag()
        flux = io.StringIO()
        ecrire_specimens(flux, self.project)
        lignes = list(csv.DictReader(io.StringIO(flux.getvalue())))
        debut = ENTETE_SPECIMENS.index("Failed")
        self.assertEqual(ENTETE_SPECIMENS[debut:debut + 3],
                         ["Failed", "Failure_Reason", "Next_Step"])
        rna = [l for l in lignes if l["Specimen_Type"] == "Tumour (WTS)"][0]
        self.assertEqual(rna["Failed"], "yes")
        self.assertEqual(rna["Failure_Reason"], "Library prep failed")
        self.assertEqual(rna["Next_Step"], "Waiting for decision")
        autres = [l for l in lignes if l["Specimen_Type"] != "Tumour (WTS)"]
        self.assertTrue(all(l["Failed"] == "no" for l in autres))


class WhatsNewBannerTests(TestCase):
    """The banner at the top of every page announcing a new feature."""

    def setUp(self):
        self.user = make_editor("whatsnew1")
        self.client = Client()

    def test_signed_in_users_see_it(self):
        from .announcements import ANNOUNCEMENT
        self.client.force_login(self.user)
        page = self.client.get(reverse("home")).content.decode()
        self.assertIn(f'data-announcement-id="{ANNOUNCEMENT["id"]}"', page)
        self.assertIn(ANNOUNCEMENT["title"], page)
        self.assertIn("js/whats-new.js", page)

    def test_the_login_page_does_not_show_it(self):
        page = self.client.get(reverse("login")).content.decode()
        self.assertNotIn("data-announcement-id", page)

    def test_it_stops_after_its_end_date(self):
        import datetime
        from .announcements import ANNOUNCEMENT, current_announcement
        self.assertIsNotNone(current_announcement(ANNOUNCEMENT["until"]))
        lendemain = ANNOUNCEMENT["until"] + datetime.timedelta(days=1)
        self.assertIsNone(current_announcement(lendemain))

    def test_no_announcement_means_no_banner(self):
        self.client.force_login(self.user)
        with mock.patch("core.announcements.ANNOUNCEMENT", None):
            page = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("data-announcement-id", page)


class SequencingCentreTests(TestCase):
    """Where each specimen is sequenced (ACRI, CTG or other).

    On the specimen, not the case: the tumour and the normal of one case can
    go to different centres. Intake asks once and applies it to all.
    """

    def setUp(self):
        self.editor = make_editor("centre1")
        self.project = Project.objects.create(name="P centre", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def _case(self, biobank_id, centre=None):
        case = Case.objects.create(project=self.project, biobank_id=biobank_id)
        case.ensure_specimens(sequencing_centre=centre)
        return case

    def test_intake_sets_every_specimen_of_the_case(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="SC-001", sequencing_centre="ctg"),
        )
        case = Case.objects.get(biobank_id="SC-001")
        self.assertEqual(case.specimens.count(), 3)
        for specimen in case.specimens.all():
            self.assertEqual(specimen.sequencing_centre, Specimen.SEQ_CENTRE_CTG)

    def test_intake_refuses_a_case_without_a_centre(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="SC-002", sequencing_centre=""),
        )
        self.assertFalse(Case.objects.filter(biobank_id="SC-002").exists())

    def test_a_batch_sets_it_on_every_case(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="SC-010\nSC-011", status=statuses.CASE_CREATED,
                           sequencing_centre="acri"),
        )
        specimens = Specimen.objects.filter(case__biobank_id__startswith="SC-01")
        self.assertEqual(specimens.count(), 6)
        self.assertTrue(all(s.sequencing_centre == "acri" for s in specimens))

    def test_editing_an_existing_case_does_not_ask_for_it(self):
        """The case edit form must stay valid without the intake-only menu."""
        self.assertNotIn("sequencing_centre",
                         CaseForm(instance=self._case("SC-015")).fields)

    def test_older_specimens_read_as_not_recorded(self):
        case = self._case("SC-020")
        self.assertTrue(all(s.sequencing_centre == "" for s in case.specimens.all()))
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("Seq. centre", page)

    def test_the_panel_can_set_one_specimen_differently(self):
        case = self._case("SC-030", centre="acri")
        specimens = list(case.specimens_in_order())
        envoi = {
            "specimen_update": "1",
            "specimens-TOTAL_FORMS": str(len(specimens)),
            "specimens-INITIAL_FORMS": str(len(specimens)),
            "specimens-MIN_NUM_FORMS": "0",
            "specimens-MAX_NUM_FORMS": "1000",
        }
        for i, specimen in enumerate(specimens):
            envoi.update({
                f"specimens-{i}-id": str(specimen.id),
                f"specimens-{i}-status": specimen.status,
                f"specimens-{i}-preservation": specimen.preservation,
                f"specimens-{i}-sequencing_centre": (
                    "ctg" if specimen.specimen_type == Specimen.TYPE_NORMAL_DNA
                    else "acri"),
                f"specimens-{i}-coverage": "",
                f"specimens-{i}-external_id": "",
            })
        self.client.post(reverse("case_detail", kwargs={"case_id": case.id}), envoi)
        par_type = {s.specimen_type: s.sequencing_centre for s in case.specimens.all()}
        self.assertEqual(par_type[Specimen.TYPE_NORMAL_DNA], "ctg")
        self.assertEqual(par_type[Specimen.TYPE_TUMOUR_DNA], "acri")

    def test_a_resubmit_keeps_the_centre_on_every_specimen(self):
        case = self._case("SC-040", centre="ctg")
        suivant = case.resubmit(user=self.editor,
                                carry_forward=[Specimen.TYPE_NORMAL_DNA])
        self.assertTrue(all(s.sequencing_centre == "ctg"
                            for s in suivant.specimens.all()))

    def test_the_filter_finds_cases_by_centre(self):
        self._case("SC-050", centre="acri")
        self._case("SC-051", centre="ctg")
        self._case("SC-052")
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"sequencing_centre": "ctg"}).content.decode()
        self.assertIn("SC-051", page)
        self.assertNotIn("SC-050", page)
        page = self.client.get(url, {"sequencing_centre": "none"}).content.decode()
        self.assertIn("SC-052", page)
        self.assertNotIn("SC-051", page)

    def test_exports_carry_the_centre(self):
        from .exports import ENTETE_CAS, ecrire_cas, ecrire_specimens
        self._case("SC-060", centre="acri")
        mixte = self._case("SC-061", centre="acri")
        normal = mixte.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        normal.sequencing_centre = "ctg"
        normal.save()
        self._case("SC-062")
        self.assertEqual(ENTETE_CAS[-2], "Sequencing_Centre")

        flux = io.StringIO()
        ecrire_cas(flux, self.project)
        cas = {l["Biobank_ID"]: l["Sequencing_Centre"]
               for l in csv.DictReader(io.StringIO(flux.getvalue()))}
        self.assertEqual(cas, {"SC-060": "ACRI", "SC-061": "mixed", "SC-062": ""})

        flux = io.StringIO()
        ecrire_specimens(flux, self.project)
        lignes = [l for l in csv.DictReader(io.StringIO(flux.getvalue()))
                  if l["Biobank_ID"] == "SC-061"]
        self.assertEqual(sorted(l["Sequencing_Centre"] for l in lignes),
                         ["ACRI", "ACRI", "CTG"])


class KnowMyGenesConsentTests(TestCase):
    """KnowMyGenes consent, next to Generation All and independent of it.

    People opt in or out of KnowMyGenes separately, so a specimen can have
    either, both or neither.
    """

    def setUp(self):
        self.editor = make_editor("kmg1")
        self.project = Project.objects.create(name="P kmg", created_by=self.editor)
        self.client = Client()
        self.client.force_login(self.editor)

    def test_intake_sets_it_on_every_specimen_without_touching_generation_all(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="KG-001", consented_know_my_genes="on"),
        )
        case = Case.objects.get(biobank_id="KG-001")
        self.assertEqual(case.specimens.count(), 3)
        for specimen in case.specimens.all():
            self.assertTrue(specimen.consented_know_my_genes)
            self.assertFalse(specimen.consented_generation_all)

    def test_leaving_it_unticked_means_not_consented(self):
        self.client.post(
            reverse("case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_id="KG-002", consented_generation_all="on"),
        )
        case = Case.objects.get(biobank_id="KG-002")
        self.assertFalse(any(s.consented_know_my_genes for s in case.specimens.all()))

    def test_a_batch_sets_it_on_every_case(self):
        self.client.post(
            reverse("batch_case_create", kwargs={"project_id": self.project.id}),
            envoi_creation(biobank_ids="KG-010\nKG-011", status=statuses.CASE_CREATED,
                           consented_know_my_genes="on"),
        )
        specimens = Specimen.objects.filter(case__biobank_id__startswith="KG-01")
        self.assertEqual(specimens.count(), 6)
        self.assertTrue(all(s.consented_know_my_genes for s in specimens))

    def test_the_panel_can_consent_it_afterwards(self):
        case = Case.objects.create(project=self.project, biobank_id="KG-020")
        case.ensure_specimens()
        specimens = list(case.specimens_in_order())
        envoi = {
            "specimen_update": "1",
            "specimens-TOTAL_FORMS": str(len(specimens)),
            "specimens-INITIAL_FORMS": str(len(specimens)),
            "specimens-MIN_NUM_FORMS": "0",
            "specimens-MAX_NUM_FORMS": "1000",
        }
        for i, specimen in enumerate(specimens):
            envoi.update({
                f"specimens-{i}-id": str(specimen.id),
                f"specimens-{i}-status": specimen.status,
                f"specimens-{i}-preservation": specimen.preservation,
                f"specimens-{i}-consented_know_my_genes": "on",
                f"specimens-{i}-coverage": "",
                f"specimens-{i}-external_id": "",
            })
        self.client.post(reverse("case_detail", kwargs={"case_id": case.id}), envoi)
        self.assertTrue(all(s.consented_know_my_genes for s in case.specimens.all()))
        page = self.client.get(
            reverse("case_detail", kwargs={"case_id": case.id})).content.decode()
        self.assertIn("KnowMyGenes", page)

    def test_a_carried_forward_specimen_keeps_it_and_a_new_one_does_not(self):
        case = Case.objects.create(project=self.project, biobank_id="KG-030")
        case.ensure_specimens(consented_kmg=True)
        suivant = case.resubmit(user=self.editor,
                                carry_forward=[Specimen.TYPE_NORMAL_DNA])
        self.assertTrue(suivant.specimens.get(
            specimen_type=Specimen.TYPE_NORMAL_DNA).consented_know_my_genes)
        self.assertFalse(suivant.specimens.get(
            specimen_type=Specimen.TYPE_TUMOUR_DNA).consented_know_my_genes)

    def test_the_filter(self):
        oui = Case.objects.create(project=self.project, biobank_id="KG-040")
        oui.ensure_specimens(consented_kmg=True)
        non = Case.objects.create(project=self.project, biobank_id="KG-041")
        non.ensure_specimens()
        url = reverse("project_detail", kwargs={"project_id": self.project.id})
        page = self.client.get(url, {"know_my_genes": "yes"}).content.decode()
        self.assertIn("KG-040", page)
        self.assertNotIn("KG-041", page)
        page = self.client.get(url, {"know_my_genes": "no"}).content.decode()
        self.assertIn("KG-041", page)
        self.assertNotIn("KG-040", page)

    def test_exports(self):
        from .exports import ENTETE_CAS, ENTETE_SPECIMENS, ecrire_cas, ecrire_specimens
        self.assertEqual(ENTETE_CAS[-1], "Consent_KnowMyGenes")
        self.assertEqual(ENTETE_SPECIMENS[-1], "Consent_KnowMyGenes")
        complet = Case.objects.create(project=self.project, biobank_id="KG-050")
        complet.ensure_specimens(consented_kmg=True)
        partiel = Case.objects.create(project=self.project, biobank_id="KG-051")
        partiel.ensure_specimens(consented_kmg=True)
        normal = partiel.specimens.get(specimen_type=Specimen.TYPE_NORMAL_DNA)
        normal.consented_know_my_genes = False
        normal.save()

        flux = io.StringIO()
        ecrire_cas(flux, self.project)
        cas = {l["Biobank_ID"]: l["Consent_KnowMyGenes"]
               for l in csv.DictReader(io.StringIO(flux.getvalue()))}
        self.assertEqual(cas, {"KG-050": "yes", "KG-051": "partial"})

        flux = io.StringIO()
        ecrire_specimens(flux, self.project)
        valeurs = sorted(l["Consent_KnowMyGenes"]
                         for l in csv.DictReader(io.StringIO(flux.getvalue()))
                         if l["Biobank_ID"] == "KG-051")
        self.assertEqual(valeurs, ["no", "yes", "yes"])
