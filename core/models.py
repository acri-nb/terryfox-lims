from django.db import IntegrityError, models, transaction
from django.db.models import F, Max
from django.db.models.functions import Lower
from django.contrib.auth.models import User, Group
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from . import statuses


# ---------------------------------------------------------------------------
# Suppression douce
#
# GARDE-FOU DONNEES : rien ne doit pouvoir quitter la base par le chemin d'une
# interface web. Supprimer un projet effacait jusqu'ici le projet ET ses cas en
# cascade -- mesure sur P06 : 256 cas detruits derriere une simple page de
# confirmation. Les lignes sont desormais marquees, jamais retirees.
# ---------------------------------------------------------------------------

class AliveManager(models.Manager):
    """Gestionnaire par defaut : ne voit que les lignes non supprimees.

    Sur Case, il ecarte aussi les tentatives archivees par une re-soumission :
    l'affichage doit montrer la soumission en cours, pas celle qui a echoue.
    Rien n'est perdu pour autant -- all_objects les voit, et la fiche du cas en
    cours les liste.
    """

    def get_queryset(self):
        queryset = super().get_queryset().filter(deleted_at__isnull=True)
        if any(f.name == 'is_archived' for f in self.model._meta.get_fields()):
            queryset = queryset.filter(is_archived=False)
        return queryset


class SoftDeleteModel(models.Model):
    deleted_at = models.DateTimeField(
        null=True, blank=True, db_index=True, editable=False,
        verbose_name=_('Deleted at'),
    )

    objects = AliveManager()
    all_objects = models.Manager()  # y compris les lignes supprimees

    class Meta:
        abstract = True
        # Le parcours des cles etrangeres passe par ce gestionnaire : sans cela,
        # un commentaire dont le cas est supprime leverait DoesNotExist au lieu
        # de rester consultable.
        base_manager_name = 'all_objects'

    @property
    def is_deleted(self):
        return self.deleted_at is not None

    def soft_delete(self):
        self.deleted_at = timezone.now()
        self.save(update_fields=['deleted_at'])

    def restore(self):
        self.deleted_at = None
        self.save(update_fields=['deleted_at'])


# ---------------------------------------------------------------------------
# Identifiants generes par le LIMS
#
# L'ACC n'est plus saisi a la main : le LIMS l'attribue. Le compteur est
# monotone et ne reutilise jamais un numero libere -- un ACC retire peut deja
# figurer sur une etiquette de congelateur ou un dossier papier, le reattribuer
# ferait silencieusement porter le meme identifiant a deux patients differents.
# ---------------------------------------------------------------------------

ACC_PREFIX = 'ACC'
ACC_SEQUENCE_KEY = 'acc'


def format_acc(number):
    """1499 -> 'ACC-1499'. Les 1329 cas existants suivent deja ce format."""
    return f"{ACC_PREFIX}-{number:04d}"


class IdentifierSequence(models.Model):
    """Compteur monotone, une ligne par famille d'identifiants."""

    key = models.CharField(max_length=32, primary_key=True)
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = _('Identifier sequence')
        verbose_name_plural = _('Identifier sequences')

    def __str__(self):
        return f"{self.key} = {self.last_value}"

    @classmethod
    def allocate(cls, count=1, key=ACC_SEQUENCE_KEY):
        """Reserve `count` numeros consecutifs et les renvoie.

        UPDATE puis SELECT, dans cet ordre : la premiere instruction prend le
        verrou d'ecriture de SQLite et le conserve jusqu'au commit, donc deux
        allocations concurrentes se serialisent au lieu de s'entrelacer. Un
        Max(acc_number) + 1 serait en situation de course avec trois workers
        gunicorn, et select_for_update() n'est pas utilisable : le backend
        SQLite de Django leve NotSupportedError.
        """
        if count < 1:
            raise ValueError("count doit valoir au moins 1")

        with transaction.atomic():
            updated = cls.objects.filter(pk=key).update(last_value=F('last_value') + count)
            if updated:
                last = cls.objects.get(pk=key).last_value
            else:
                # Amorcage : demarrer au-dessus du plus grand numero existant.
                # La migration 0021 seme normalement le compteur ; ce chemin
                # n'est qu'un filet.
                start = Case.all_objects.aggregate(m=Max('acc_number'))['m'] or 0
                cls.objects.create(key=key, last_value=start + count)
                last = start + count

        return list(range(last - count + 1, last + 1))


class ProjectLead(models.Model):
    """Model representing a project lead in the LIMS."""
    name = models.CharField(max_length=255, unique=True)

    def __str__(self):
        return self.name

    @staticmethod
    def normalize_name(name):
        """Trim the name and collapse inner runs of whitespace to one space."""
        return ' '.join((name or '').split())

    @classmethod
    def find_by_name(cls, name):
        """The lead with this name ignoring case and spacing, or None."""
        return cls.objects.filter(name__iexact=cls.normalize_name(name)).first()

    @classmethod
    def find_or_create(cls, name):
        """Return (lead, created), reusing a lead whose name differs only by case.

        "reiman" typed next to an existing "Reiman" must point at the same
        lead, otherwise filtering projects by lead silently splits in two.
        """
        existing = cls.find_by_name(name)
        if existing:
            return existing, False
        try:
            # Savepoint: if another request created the same lead in between,
            # the constraint fires and the surrounding transaction survives.
            with transaction.atomic():
                return cls.objects.create(name=cls.normalize_name(name)), True
        except IntegrityError:
            return cls.find_by_name(name), False

    def save(self, *args, **kwargs):
        # Every creation path (project form, Project Leads page, admin) goes
        # through here, so the spacing rule holds whichever one is used.
        self.name = self.normalize_name(self.name)
        super().save(*args, **kwargs)

    class Meta:
        ordering = ['name']
        verbose_name = _('Project Lead')
        verbose_name_plural = _('Project Leads')
        # The database itself refuses "reiman" next to "Reiman". The form
        # checks give a friendlier message first; this is the guarantee that
        # also covers the admin, the shell and two simultaneous submissions.
        # SQLite's lower() folds ASCII only: "Bélanger" and "BÉLANGER" stay
        # distinct.
        constraints = [
            models.UniqueConstraint(
                Lower('name'),
                name='uniq_projectlead_name_ci',
                violation_error_message=_('A project lead with this name already exists.'),
            ),
        ]

class Project(SoftDeleteModel):
    """Model representing a research project in the LIMS."""

    # Les cas referes par des medecins n'appartiennent a aucun projet de
    # recherche de la phase 1 : ils ont besoin d'une categorie a part, ou le
    # Biobank ID peut manquer a la creation puisqu'il arrive parfois apres.
    KIND_RESEARCH = 'research'
    KIND_REFERRED = 'referred'
    KIND_CHOICES = [
        (KIND_RESEARCH, _('Research project')),
        (KIND_REFERRED, _('Referred cases')),
    ]

    #: Le consortium travaille par phases : la 1 est close, la 2 commence. Un
    #: entier et non un booleen, pour qu'une phase 3 ne coute rien.
    PHASE_1 = 1
    PHASE_2 = 2
    PHASE_CHOICES = [
        (PHASE_1, _('Phase 1')),
        (PHASE_2, _('Phase 2')),
    ]

    name = models.CharField(max_length=255)
    # Defaut a la phase COURANTE : un projet cree aujourd'hui appartient a la
    # phase en cours, et la migration 0033 est seule a redescendre les anciens
    # en phase 1. Defaut inverse et chaque nouveau projet naitrait dans le
    # repli, invisible sans un clic.
    phase = models.PositiveSmallIntegerField(
        choices=PHASE_CHOICES, default=PHASE_2, db_index=True,
        verbose_name=_('Phase'),
        help_text=_('Phase 1 projects are collapsed on the home page.'),
    )
    kind = models.CharField(
        max_length=16, choices=KIND_CHOICES, default=KIND_RESEARCH,
        verbose_name=_('Project type'),
    )
    description = models.TextField(blank=True)
    project_lead = models.ForeignKey(
        ProjectLead, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True,
        related_name='projects',
        verbose_name=_('Project Lead')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='created_projects')

    def __str__(self):
        return self.name

    def get_cases_count(self):
        """Return the number of cases in this project."""
        return self.cases.count()

    def soft_delete(self):
        """Marque le projet et ses cas encore vivants, en une seule transaction.

        Le meme horodatage est pose partout, ce qui permet a restore() de rendre
        exactement l'ensemble retire -- et pas les cas supprimes anterieurement.
        """
        now = timezone.now()
        with transaction.atomic():
            # .update() volontairement : pas de Case.save(), donc aucun tier recalcule.
            self.cases.update(deleted_at=now)
            self.deleted_at = now
            self.save(update_fields=['deleted_at'])

    def restore(self):
        """Rend le projet et les cas retires lors du meme geste."""
        stamp = self.deleted_at
        with transaction.atomic():
            if stamp is not None:
                Case.all_objects.filter(project=self, deleted_at=stamp).update(deleted_at=None)
            self.deleted_at = None
            self.save(update_fields=['deleted_at'])
    
    @classmethod
    def get_unique_project_leads(cls):
        """Return all unique project leads."""
        return ProjectLead.objects.all().order_by('name')

class Case(SoftDeleteModel):
    """Model representing a case within a project."""
    
    # Vocabulaire des statuts : voir core/statuses.py. Les constantes ci-dessous
    # sont conservees sous leurs anciens noms pour que le code appelant n'ait pas
    # a changer, mais elles pointent desormais vers les statuts de la v2.
    STATUS_CHOICES = statuses.ALL_CHOICES
    STATUS_CREATED = statuses.CASE_CREATED
    STATUS_RECEIVED = statuses.RECEIVED
    STATUS_COMPLETED = statuses.ANALYSIS_COMPLETE

    # Tier options
    TIER_A = 'A'
    TIER_B = 'B'
    TIER_FA = 'FAIL'
    #: Not analysed yet: a DNA coverage is still missing and nothing entered
    #: so far is below threshold. Before this, such a case read FAIL, which
    #: made every new case look like a failed sequencing run.
    TIER_NA = 'N/A'
    
    TIER_CHOICES = [
        (TIER_A, _('A')),
        (TIER_B, _('B')),
        (TIER_FA, _('FAIL')),
        (TIER_NA, _('N/A')),
    ]
    
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='cases')

    # Valeur numerique de l'ACC : c'est elle qui porte la contrainte d'unicite
    # et le tri. `name` reste la chaine affichee partout ('ACC-0142'), derivee
    # d'acc_number, pour ne rien casser dans les templates ni dans les exports.
    acc_number = models.PositiveIntegerField(
        null=True, blank=True, db_index=True, verbose_name=_('ACC number'))
    name = models.CharField(max_length=255, verbose_name=_('ACC'))

    # Anciennement other_id. C'est l'identifiant par lequel la biobanque
    # recherche reellement ; il est rempli sur les 1329 cas existants.
    # SET_NULL et non CASCADE : supprimer un compte ne doit pas emporter les cas
    # qu'il a saisis. Nullable parce que les 1 329 cas anterieurs n'ont pas de
    # createur connu -- leur en attribuer un serait inventer une trace d'audit.
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='cases_created', verbose_name=_('Created by'),
        help_text=_('The account that entered this case at intake.'),
    )

    biobank_id = models.CharField(
        max_length=255, blank=True, null=True, db_index=True,
        verbose_name=_('Biobank ID'),
        help_text=_('The identifier used by the biobank. Searchable.'))
    # Statut DERIVE des specimens, jamais saisi directement -- exactement le
    # patron deja en place pour `tier`. Il survit comme colonne pour que les
    # listes, les filtres, les statistiques et les exports continuent de
    # fonctionner sans jointure, et pour qu'un technicien garde UNE pastille a
    # lire par cas plutot que trois.
    status = models.CharField(
        max_length=50, choices=statuses.ALL_CHOICES, default=statuses.DEFAULT,
        editable=False, db_index=True, verbose_name=_('Status'))
    
    # Coverage values
    rna_coverage = models.FloatField(null=True, blank=True, verbose_name=_('RNA Coverage (M)'))
    dna_t_coverage = models.FloatField(null=True, blank=True, verbose_name=_('DNA (T) Coverage (X)'))
    dna_n_coverage = models.FloatField(null=True, blank=True, verbose_name=_('DNA (N) Coverage (X)'))
    
    # Re-soumission : quand un sequencage echoue, la biobanque soumet un
    # nouveau specimen pour le MEME patient. La nouvelle tentative reprend le
    # meme ACC ; l'ancienne est archivee, avec son historique, ses notes et ses
    # commentaires, qui restent physiquement attaches a elle.
    attempt = models.PositiveSmallIntegerField(
        default=1, verbose_name=_('Attempt'))
    is_archived = models.BooleanField(
        default=False, db_index=True, verbose_name=_('Superseded'),
        help_text=_('A later attempt replaced this one.'))
    superseded_by = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supersedes', verbose_name=_('Superseded by'))

    # Drapeau pose a la discretion de la biobanque, pour les patients dont le
    # pronostic impose de trouver un traitement ou un test tres vite.
    is_priority = models.BooleanField(
        default=False, db_index=True, verbose_name=_('Priority case'),
        help_text=_('Flags a patient whose prognosis makes this urgent.'),
    )

    # Le rapport a-t-il ete rendu au patient ? Porte par le CAS et non par le
    # specimen : il n'y a qu'un rapport par patient, quel que soit le nombre de
    # specimens sequences.
    report_returned = models.BooleanField(
        default=False, db_index=True, verbose_name=_('Report returned'),
        help_text=_('The report has been returned to the patient.'),
    )
    # Horodate par save(), jamais saisi. Personne ne veut retaper une date, mais
    # « quand » est la premiere question posee apres « est-ce fait », et une
    # remise de resultats est un acte qui se date.
    report_returned_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        verbose_name=_('Report returned on'),
    )

    # Ticked by the sequencing team once the case has been invoiced. On the
    # CASE like report_returned: one invoice per case, whatever the number of
    # specimens. A resubmit starts a new attempt, which is invoiced again.
    invoicing_complete = models.BooleanField(
        default=False, db_index=True, verbose_name=_('Invoicing complete'),
        help_text=_('The sequencing team has completed invoicing for this case.'),
    )
    # Stamped by save(), never typed, and cleared when the box is unticked so
    # a date never sits on a case that was not invoiced.
    invoicing_complete_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        verbose_name=_('Invoicing completed on'),
    )

    # Ticked once the H&E slide and the clinical data are uploaded. One flag
    # for both, as requested: they arrive together. Same pattern as
    # invoicing_complete: the date is stamped by save() and follows the box.
    he_clinical_uploaded = models.BooleanField(
        default=False, db_index=True,
        verbose_name=_('H&E and clinical data uploaded'),
        help_text=_('The H&E and the clinical data for this case have been uploaded.'),
    )
    he_clinical_uploaded_at = models.DateTimeField(
        null=True, blank=True, editable=False,
        verbose_name=_('H&E and clinical data uploaded on'),
    )

    tier = models.CharField(max_length=4, choices=TIER_CHOICES, default=TIER_A)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def save(self, *args, **kwargs):
        """Attribue l'ACC si besoin, normalise le Biobank ID, recalcule le tier."""
        # Un cas cree sans identifiant recoit le prochain numero du compteur.
        # Les cas anterieurs a la v2 portent deja un name et un acc_number : rien
        # n'est reattribue.
        if self.acc_number is None and not self.name:
            self.acc_number = IdentifierSequence.allocate()[0]
        if self.acc_number is not None:
            self.name = format_acc(self.acc_number)

        # Espaces superflus et chaine vide ramenes a NULL : sans cela, ' N-BBN 42'
        # et 'N-BBN 42' seraient deux identifiants differents, et les recherches
        # rateraient l'un des deux.
        if self.biobank_id is not None:
            self.biobank_id = self.biobank_id.strip() or None

        # La date de remise suit le drapeau, dans les deux sens : cocher pose
        # l'horodatage, decocher l'efface. Sans le second, decocher une case
        # posee par erreur laisserait une date de remise sur un rapport jamais
        # rendu -- une trace d'audit fausse est pire qu'absente.
        if self.report_returned and self.report_returned_at is None:
            self.report_returned_at = timezone.now()
        elif not self.report_returned:
            self.report_returned_at = None

        # Same rule for invoicing: the date follows the box both ways.
        if self.invoicing_complete and self.invoicing_complete_at is None:
            self.invoicing_complete_at = timezone.now()
        elif not self.invoicing_complete:
            self.invoicing_complete_at = None

        if self.he_clinical_uploaded and self.he_clinical_uploaded_at is None:
            self.he_clinical_uploaded_at = timezone.now()
        elif not self.he_clinical_uploaded:
            self.he_clinical_uploaded_at = None

        self.tier = self.calculate_tier()
        super().save(*args, **kwargs)

    def sync_from_specimens(self):
        """Remet le cas en phase avec ses specimens.

        Deux choses en une : les trois colonnes de couverture redeviennent le
        miroir exact des specimens -- ce qui laisse calculate_tier() inchange,
        donc la migration ne fait bouger aucun tier -- et le statut du cas
        redevient celui du specimen le moins avance.

        Sans specimen (cas cree avant la v2 et pas encore reparti), on ne touche
        a rien : ecraser les couvertures par NULL serait une perte de donnees.
        """
        # Toujours relire les specimens en base. La page du cas les precharge
        # (prefetch_related) : sans cela, apres une saisie de couverture, on
        # recopiait les ANCIENNES valeurs du cache et le tier restait faux
        # (N/A au lieu de FAIL, B au lieu de A).
        getattr(self, '_prefetched_objects_cache', {}).pop('specimens', None)
        specimens = list(self.specimens.all())
        if not specimens:
            return

        for specimen in specimens:
            setattr(self, Specimen.MIRROR_FIELD[specimen.specimen_type], specimen.coverage)

        self.status = statuses.least_advanced([s.status for s in specimens])

        self.save(update_fields=[
            'status', 'tier', 'rna_coverage', 'dna_t_coverage', 'dna_n_coverage',
            'updated_at',
        ])

    def ensure_specimens(self, types=None, status=None, preservation=None,
                         consented=None, sequencing_centre=None,
                         consented_kmg=None):
        """Cree les specimens manquants pour ce cas. Ne touche pas aux existants.

        `types` par defaut : les trois. Un cas n'est jamais FORCE a trois pour
        autant -- l'appelant choisit. C'est ce qui evite qu'un projet sans ARN
        affiche « en attente de Tumeur (ARN) » a perpetuite : P10_Prostate a
        32 cas sur 32 sans ARN, et son protocole n'en prevoit pas.
        """
        voulus = list(types or Specimen.ORDERED_TYPES)
        existants = set(self.specimens.values_list('specimen_type', flat=True))
        crees = []
        for specimen_type in Specimen.ORDERED_TYPES:
            if specimen_type in voulus and specimen_type not in existants:
                crees.append(Specimen(
                    case=self,
                    specimen_type=specimen_type,
                    status=status or statuses.DEFAULT,
                    preservation=preservation or Specimen.PRESERVATION_UNKNOWN,
                    consented_generation_all=bool(consented),
                    consented_know_my_genes=bool(consented_kmg),
                    sequencing_centre=sequencing_centre or '',
                    coverage=getattr(self, Specimen.MIRROR_FIELD[specimen_type]),
                ))
        if crees:
            Specimen.objects.bulk_create(crees)
            self.sync_from_specimens()
        return crees

    def specimens_in_order(self):
        """Normal, puis Tumeur-ADN, puis Tumeur-ARN. Seuls ceux qui existent."""
        par_type = {s.specimen_type: s for s in self.specimens.all()}
        return [par_type[t] for t in Specimen.ORDERED_TYPES if t in par_type]

    def failed_specimens(self):
        """Flagged specimens, in display order. Reads the prefetched specimens,
        so the case lists that already prefetch them pay no extra query."""
        return [s for s in self.specimens_in_order() if s.failed]

    def blocking_specimen(self):
        """Le specimen qui retient le cas, s'il en reste un en arriere.

        Sert a libeller la pastille « Sequencing Complete · en attente de
        Tumeur (ARN) » plutot que de laisser croire que le cas entier stagne.
        """
        candidats = [s for s in self.specimens.all() if not s.needs_classification]
        if len(candidats) < 2:
            return None
        candidats.sort(key=lambda s: statuses.rank(s.status))
        retard = candidats[0]
        return retard if statuses.rank(retard.status) < statuses.rank(candidats[-1].status) else None

    def specimens_to_classify(self):
        """Nombre de specimens herites de la v1 dont l'etat reste a etablir."""
        return sum(1 for s in self.specimens.all() if s.needs_classification)

    def resubmit(self, user=None, carry_forward=(), note=''):
        """Archive cette tentative et en ouvre une nouvelle, meme ACC.

        L'ordre compte : on archive AVANT de creer. L'unicite de l'ACC ne porte
        que sur les cas actifs, donc creer d'abord ferait exister deux cas
        actifs avec le meme numero, ne serait-ce qu'un instant -- et la
        contrainte tomberait.

        Rien n'est deplace : commentaires, couvertures et statuts restent
        physiquement attaches a la tentative archivee. C'est exactement ce que
        demande « l'historique de l'ancien cas est archive » -- aucune copie,
        donc aucune perte possible dans la copie.

        `carry_forward` liste les types de specimen encore exploitables, dont la
        couverture et le statut sont repris : quand seul l'ARN a echoue, le
        Normal n'a pas a etre reseqUence.
        """
        with transaction.atomic():
            types = [s.specimen_type for s in self.specimens_in_order()]
            # La conservation suit les specimens reportes : ce sont
            # physiquement les MEMES echantillons, dont le mode de conservation
            # ne change pas parce qu'on relance un sequencage.
            repris = {
                s.specimen_type: (s.coverage, s.status, s.external_id,
                                  s.preservation, s.consented_generation_all,
                                  s.consented_know_my_genes)
                for s in self.specimens.all()
                if s.specimen_type in carry_forward
            }

            self.is_archived = True
            self.save(update_fields=['is_archived', 'updated_at'])

            suivant = Case(
                project=self.project,
                acc_number=self.acc_number,
                biobank_id=self.biobank_id,
                is_priority=self.is_priority,
                attempt=self.attempt + 1,
                # Celui qui relance, pas celui qui avait saisi la tentative
                # precedente : la nouvelle tentative est un acte distinct, et
                # c'est lui qu'il faut pouvoir retrouver.
                created_by=user,
            )
            suivant.save()
            suivant.ensure_specimens(types)

            # Unlike consent, the sequencing centre follows every specimen,
            # carried forward or not: a new sample from the biobank goes to
            # the same centre unless someone changes it on the new attempt.
            centres = {s.specimen_type: s.sequencing_centre
                       for s in self.specimens.all() if s.sequencing_centre}
            if centres:
                for specimen in suivant.specimens.all():
                    if specimen.specimen_type in centres:
                        specimen.sequencing_centre = centres[specimen.specimen_type]
                        specimen.save(update_fields=['sequencing_centre', 'updated_at'])

            for specimen in suivant.specimens.all():
                if specimen.specimen_type in repris:
                    (couverture, statut, externe, conservation, consenti,
                     consenti_kmg) = repris[specimen.specimen_type]
                    specimen.coverage = couverture
                    specimen.status = statut
                    specimen.external_id = externe
                    specimen.preservation = conservation
                    # Le consentement porte sur le prelevement, pas sur la
                    # tentative de sequencage : un specimen reporte est
                    # physiquement le meme et reste consenti.
                    specimen.consented_generation_all = consenti
                    specimen.consented_know_my_genes = consenti_kmg
                    specimen.save()

            suivant.sync_from_specimens()

            self.superseded_by = suivant
            self.save(update_fields=['superseded_by', 'updated_at'])

            # Deux commentaires, pour que le lien se lise dans les deux sens :
            # c'est generalement dans le narratif de la tentative echouee que se
            # trouve la raison de la re-soumission.
            if user is not None:
                raison = f" Reason: {note}" if note else ""
                Comment.objects.create(
                    case=self, user=user,
                    text=f"Resubmitted as attempt {suivant.attempt}.{raison}")
                Comment.objects.create(
                    case=suivant, user=user,
                    text=f"Attempt {suivant.attempt}, replacing attempt {self.attempt}.{raison}")

        return suivant

    def previous_attempts(self):
        """Les tentatives archivees portant le meme ACC, de la plus recente."""
        if self.acc_number is None:
            return Case.all_objects.none()
        return (Case.all_objects
                .filter(acc_number=self.acc_number, is_archived=True)
                .exclude(pk=self.pk)
                .annotate(comment_total=models.Count('comments'))
                .order_by('-attempt'))

    def find_biobank_id_conflict(self):
        """Renvoie le cas actif portant deja ce Biobank ID, ou None.

        Controle SOUPLE, volontairement : deux projets partagent aujourd'hui un
        meme espace de numerotation nu (P08_CRC utilise 5..849, P09_BC_EV
        102..850). Une contrainte dure bloquerait un jour une technicienne sur
        le vrai identifiant d'un patient. La demande dit "ne peut plus etre cree
        dans deux projets PAR ERREUR" : c'est une prevention d'erreur, pas un
        axiome d'unicite.
        """
        if not self.biobank_id:
            return None
        qs = Case.objects.filter(biobank_id__iexact=self.biobank_id.strip())
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        return qs.select_related('project').first()
    
    def calculate_tier(self):
        """Calculate tier based on coverage values."""
        # FAIL as soon as an entered DNA coverage is below 30X, even if the
        # other one is still missing: that run has already failed.
        dna = [self.dna_t_coverage, self.dna_n_coverage]
        if any(v is not None and v < 30 for v in dna):
            return self.TIER_FA

        # N/A while a DNA coverage is missing: the bioinformatics team has not
        # analysed the case yet, so there is nothing to call a failure.
        if any(v is None for v in dna):
            return self.TIER_NA
        
        # Tier A: DNA(T) >= 80X, DNA(N) >= 30X, RNA >= 80M reads
        if self.dna_t_coverage >= 80 and self.dna_n_coverage >= 30 and self.rna_coverage is not None and self.rna_coverage >= 80:
            return self.TIER_A
        
        # Tier B: Trois cas possibles
        # 1. 30X <= DNA(T) <= 80X, DNA(N) >= 30X, tout ce qui concerne RNA (y compris l'absence de valeur)
        # 2. DNA(T) >= 80X, DNA(N) >= 30X, pas de valeur de RNA
        # 3. DNA(T) >= 80X, DNA(N) >= 30X, RNA < 80M (pas assez pour Tier A)
        if ((30 <= self.dna_t_coverage <= 80 and self.dna_n_coverage >= 30) or 
            (self.dna_t_coverage >= 80 and self.dna_n_coverage >= 30 and self.rna_coverage is None) or
            (self.dna_t_coverage >= 80 and self.dna_n_coverage >= 30 and self.rna_coverage is not None and self.rna_coverage < 80)):
            return self.TIER_B
        
        # Default to FAIL for any other case
        return self.TIER_FA
    
    def __str__(self):
        return f"{self.project.name} - {self.name}"

    class Meta(SoftDeleteModel.Meta):
        # Les cas prioritaires remontent en tete de toute liste. Un cas urgent
        # sorti de l'ecran par le defilement vide la demande de sa substance.
        ordering = ['-is_priority', 'acc_number', 'name']
        constraints = [
            # Unicite DURE sur l'ACC : il est genere par le LIMS, donc gratuite
            # (0 doublon sur les 1329 cas existants). Conditionnee sur les cas
            # vivants pour qu'un cas retire ne bloque rien.
            models.UniqueConstraint(
                fields=['acc_number'],
                # Resout la contradiction entre « la re-soumission reprend le
                # MEME ACC » et « le LIMS bloque les identifiants dupliques » :
                # l'unicite porte sur la tentative EN COURS. Un seul cas actif
                # par ACC, mais les tentatives archivees le partagent librement.
                condition=models.Q(deleted_at__isnull=True, is_archived=False),
                name='uniq_active_acc_number',
                violation_error_message=_(
                    'This ACC identifier is already used by another case.'),
            ),
        ]

class Accession(models.Model):
    """Model to store accession numbers for a case."""
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name='accessions')
    accession_number = models.CharField(max_length=255)
    
    def __str__(self):
        return self.accession_number

class Comment(models.Model):
    """Model to store comments for a case."""
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name='comments')
    text = models.TextField()
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    
    def __str__(self):
        return f"Comment by {self.user.username} on {self.case}"

# Create groups for different user roles
def create_groups():
    """Create viewer and editor groups if they don't exist."""
    Group.objects.get_or_create(name='viewer')
    Group.objects.get_or_create(name='editor')

# Create a signal to automatically create groups when Django starts
class Favorite(models.Model):
    """Un cas qu'un utilisateur veut retrouver vite, toutes cohortes confondues.

    Demande d'Eric : « une liste de samples pour lesquels l'utilisateur voudrait
    monitorer regulierement [...] peu importe la cohorte ».

    La table est volontairement minuscule et ne porte AUCUNE donnee metier :
    supprimer un favori ne doit jamais pouvoir toucher au cas. Le cas, lui,
    tombe en CASCADE -- un favori qui pointe vers un cas disparu n'aurait aucun
    sens, et il n'y a rien a conserver.

    La suppression douce complique une chose : Case.objects masque les cas
    retires, mais la ligne de favori subsiste. C'est voulu. Restaurer un cas
    supprime par erreur rend ses favoris, ce qu'un nettoyage automatique aurait
    detruit sans retour.
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='favorites')
    case = models.ForeignKey(
        Case, on_delete=models.CASCADE, related_name='favorited_by')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _('Favorite')
        verbose_name_plural = _('Favorites')
        # Deux clics sur l'etoile ne doivent pas creer deux lignes. La
        # contrainte porte la garantie, pas la vue : un double envoi, un
        # rechargement ou deux onglets passeraient a travers un simple test
        # d'existence en Python.
        constraints = [
            models.UniqueConstraint(fields=['user', 'case'],
                                    name='favori_unique_par_utilisateur'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user.get_username()} -> {self.case.name}'


from django.db.models.signals import post_migrate
from django.dispatch import receiver

@receiver(post_migrate)
def init_groups(sender, **kwargs):
    """Initialize groups after migration."""
    if sender.name == 'core':
        create_groups()


# ---------------------------------------------------------------------------
# Specimens
#
# « Things should be organized by case but tumours and normals should be
#   separate entities inside a case. And the tumour needs to be split into the
#   DNA and the RNA. » -- Daniel, TFRI
#
# Les trois entites correspondent une pour une aux trois colonnes de couverture
# qui existaient sur Case : dna_n -> Normal-ADN, dna_t -> Tumeur-ADN,
# rna -> Tumeur-ARN. La migration est donc sans perte, et les seuils de tier se
# transposent sans changer une valeur.
#
# Ce sont aussi les « types 1, 2 ou 3 » de la note de reunion : un seul concept
# nouveau a introduire dans l'interface, pas deux.
# ---------------------------------------------------------------------------

class Specimen(models.Model):
    TYPE_NORMAL_DNA = 'normal_dna'
    TYPE_TUMOUR_DNA = 'tumour_dna'
    TYPE_TUMOUR_RNA = 'tumour_rna'

    #: Labels show the assay (WGS = whole genome, WTS = whole transcriptome)
    #: instead of DNA/RNA. Only the labels changed: the stored codes and the
    #: Normal_DNA / Tumour_DNA / Tumour_RNA export column names stay the same.
    TYPE_CHOICES = [
        (TYPE_NORMAL_DNA, _('Normal (WGS)')),
        (TYPE_TUMOUR_DNA, _('Tumour (WGS)')),
        (TYPE_TUMOUR_RNA, _('Tumour (WTS)')),
    ]

    #: Ordre d'affichage : normal, puis tumeur ADN, puis tumeur ARN.
    ORDERED_TYPES = [TYPE_NORMAL_DNA, TYPE_TUMOUR_DNA, TYPE_TUMOUR_RNA]

    #: Colonne miroir sur Case. Ces trois colonnes restent la source du calcul
    #: du tier, ce qui laisse calculate_tier() inchange.
    MIRROR_FIELD = {
        TYPE_NORMAL_DNA: 'dna_n_coverage',
        TYPE_TUMOUR_DNA: 'dna_t_coverage',
        TYPE_TUMOUR_RNA: 'rna_coverage',
    }

    #: L'unite depend du type. Elle s'affiche DANS le champ de saisie : un
    #: help_text partage entre trois lignes identiques de formulaire n'empeche
    #: pas de taper 80 pour 80 X dans la ligne ARN, ce qui produirait un Tier A
    #: errone.
    UNIT = {
        TYPE_NORMAL_DNA: 'X',
        TYPE_TUMOUR_DNA: 'X',
        TYPE_TUMOUR_RNA: 'M reads',
    }

    #: Abreviation d'une lettre, pour les colonnes etroites.
    SHORT = {TYPE_NORMAL_DNA: 'N', TYPE_TUMOUR_DNA: 'D', TYPE_TUMOUR_RNA: 'R'}

    #: Mode de conservation. « unknown » n'est pas un choix qu'on fait, c'est
    #: l'etat des 3 955 specimens anterieurs a ce champ : les afficher comme
    #: « Other » les aurait declares renseignes alors qu'ils ne le sont pas.
    #: The codes 'ff' and 'ffpe' are kept and only relabelled: every existing
    #: "Fresh frozen (FF)" now reads "Fresh frozen" and every "FFPE" reads
    #: "FFPE - blanks", as requested, with no data migration. "(FF)" was
    #: dropped because it was being confused with FFPE.
    PRESERVATION_FF = 'ff'
    PRESERVATION_FROZEN_RNALATER = 'frozen_rnalater'
    PRESERVATION_FFPE = 'ffpe'
    PRESERVATION_FFPE_SCROLLS = 'ffpe_scrolls'
    PRESERVATION_FFPE_PUNCH = 'ffpe_punch'
    PRESERVATION_WHOLE_BLOOD = 'whole_blood'
    PRESERVATION_PBMC = 'pbmc'
    PRESERVATION_DNA_FROM_BLOOD = 'dna_from_blood'
    PRESERVATION_BUFFY_COAT = 'buffy_coat'
    PRESERVATION_CD138_POS = 'cd138_pos'
    PRESERVATION_CD138_NEG = 'cd138_neg'
    PRESERVATION_BM_ASPIRATE = 'bm_aspirate'
    PRESERVATION_BM_MNC = 'bm_mnc'
    PRESERVATION_OTHER = 'other'
    PRESERVATION_UNKNOWN = 'unknown'

    #: What intake offers, in the order the lab asked for.
    PRESERVATION_ENTRY_CHOICES = [
        (PRESERVATION_FF, _('Fresh frozen')),
        (PRESERVATION_FROZEN_RNALATER, _('Frozen in RNA later')),
        (PRESERVATION_FFPE, _('FFPE - blanks')),
        (PRESERVATION_FFPE_SCROLLS, _('FFPE - scrolls')),
        (PRESERVATION_FFPE_PUNCH, _('FFPE - punch')),
        (PRESERVATION_WHOLE_BLOOD, _('Whole blood')),
        (PRESERVATION_PBMC, _('PBMCs')),
        (PRESERVATION_DNA_FROM_BLOOD, _('DNA from blood')),
        (PRESERVATION_BUFFY_COAT, _('Buffy coat')),
        (PRESERVATION_CD138_POS, _('CD138+ cells')),
        (PRESERVATION_CD138_NEG, _('CD138- cells')),
        (PRESERVATION_BM_ASPIRATE, _('Whole bone marrow aspirate')),
        (PRESERVATION_BM_MNC, _('Mononuclear cells from bone marrow aspirate')),
    ]
    #: "Other" is no longer offered at intake but stays valid so specimens
    #: already recorded as Other keep their value. « Not recorded » est un
    #: constat, pas une reponse : jamais propose a la saisie.
    PRESERVATION_CHOICES = PRESERVATION_ENTRY_CHOICES + [
        (PRESERVATION_OTHER, _('Other')),
        (PRESERVATION_UNKNOWN, _('Not recorded')),
    ]

    #: Where the specimen is sequenced. Both ACRI and CTG sequence Phase 2
    #: cases, so it has to be recorded rather than guessed from the project.
    #: Blank means not recorded: every specimen created before this field.
    SEQ_CENTRE_ACRI = 'acri'
    SEQ_CENTRE_CTG = 'ctg'
    SEQ_CENTRE_OTHER = 'other'
    SEQ_CENTRE_CHOICES = [
        (SEQ_CENTRE_ACRI, _('ACRI')),
        (SEQ_CENTRE_CTG, _('CTG')),
        (SEQ_CENTRE_OTHER, _('Other')),
    ]

    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name='specimens')
    specimen_type = models.CharField(
        max_length=16, choices=TYPE_CHOICES, verbose_name=_('Specimen type'))
    status = models.CharField(
        max_length=32, choices=statuses.ALL_CHOICES, default=statuses.DEFAULT,
        db_index=True, verbose_name=_('Status'))
    coverage = models.FloatField(
        null=True, blank=True, verbose_name=_('Coverage'),
        help_text=_('X for DNA, million reads for RNA.'))
    external_id = models.CharField(
        max_length=255, blank=True, null=True,
        verbose_name=_('Sequencing centre ID'),
        help_text=_('Identifier issued by the sequencing centre, if any.'))

    # Sur le SPECIMEN et non sur le cas : le normal est en general du sang
    # tandis que la tumeur peut etre FFPE. Un champ unique par cas enregistrerait
    # donc une valeur fausse pour l'un des deux. La saisie n'en demande qu'une,
    # appliquee aux trois, et le panneau par specimen permet de la corriger.
    preservation = models.CharField(
        max_length=16, choices=PRESERVATION_CHOICES, default=PRESERVATION_UNKNOWN,
        verbose_name=_('Preservation'),
    )

    # On the specimen, like preservation: the tumour and the normal of one
    # case can be sequenced at different centres.
    sequencing_centre = models.CharField(
        max_length=8, choices=SEQ_CENTRE_CHOICES, blank=True, default='',
        db_index=True, verbose_name=_('Sequencing centre'),
    )

    # Booleen et non tri-etat, contrairement a preservation : pour un
    # consentement, « pas encore enregistre » et « non » doivent se comporter
    # pareil. Un specimen dont on ignore le statut ne doit jamais etre traite
    # comme consenti, donc l'absence vaut refus et le defaut est False.
    consented_generation_all = models.BooleanField(
        default=False, db_index=True,
        verbose_name=_('Consented to Generation All'),
        help_text=_('Has this sample been consented to Generation All?'),
    )

    # KnowMyGenes returns germline results to the patient. People opt in or
    # out of it separately from Generation All, so it is its own flag rather
    # than a second value of the same field. Same rule as above: no answer
    # is never read as consent.
    consented_know_my_genes = models.BooleanField(
        default=False, db_index=True,
        verbose_name=_('Consented to KnowMyGenes'),
        help_text=_('Has this sample been consented to KnowMyGenes?'),
    )

    # Failed flag. Before this, a failure (library prep failed, failed QC, no
    # material left) lived only in a free-text comment, so it could not be
    # filtered on and was easy to miss. The flag sits on the SPECIMEN because
    # one case can lose its RNA while its DNA is fine. It does not change the
    # status: the status says how far the specimen got, the flag says that it
    # stopped there.
    FAILURE_LIBRARY_PREP = 'library_prep'
    FAILURE_QC = 'qc'
    FAILURE_LOW_YIELD = 'low_yield'
    FAILURE_NOT_SHIPPED = 'not_shipped'
    FAILURE_OTHER = 'other'
    FAILURE_REASON_CHOICES = [
        (FAILURE_LIBRARY_PREP, _('Library prep failed')),
        (FAILURE_QC, _('Failed QC')),
        (FAILURE_LOW_YIELD, _('Low yield / not enough material')),
        (FAILURE_NOT_SHIPPED, _('Sample not shipped')),
        (FAILURE_OTHER, _('Other')),
    ]

    NEXT_WAITING = 'waiting'
    NEXT_REPEAT = 'repeat'
    NEXT_NEW_SAMPLE = 'new_sample'
    NEXT_PROCEED_WITHOUT = 'proceed_without'
    NEXT_STEP_CHOICES = [
        (NEXT_WAITING, _('Waiting for decision')),
        (NEXT_REPEAT, _('Repeat at sequencing centre')),
        (NEXT_NEW_SAMPLE, _('New sample from biobank')),
        (NEXT_PROCEED_WITHOUT, _('Go ahead without this specimen')),
    ]

    failed = models.BooleanField(
        default=False, db_index=True, verbose_name=_('Failed'))
    failure_reason = models.CharField(
        max_length=16, choices=FAILURE_REASON_CHOICES, blank=True,
        verbose_name=_('Failure reason'))
    failure_next_step = models.CharField(
        max_length=16, choices=NEXT_STEP_CHOICES, blank=True,
        verbose_name=_('Next step'))
    failure_note = models.TextField(blank=True, verbose_name=_('Failure note'))
    # SET_NULL, like Case.created_by: someone leaving must not erase the flag.
    failed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', editable=False)
    failed_at = models.DateTimeField(null=True, blank=True, editable=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _('Specimen')
        verbose_name_plural = _('Specimens')
        constraints = [
            models.UniqueConstraint(
                fields=['case', 'specimen_type'], name='uniq_specimen_per_case'),
        ]

    def __str__(self):
        return f"{self.case.name} · {self.get_specimen_type_display()}"

    @property
    def unit(self):
        return self.UNIT.get(self.specimen_type, '')

    @property
    def unit_short(self):
        """L'unite en une lettre, pour les suffixes de champ etroits.

        « M reads » accole a un champ de saisie en occupe l'essentiel de la
        largeur : la couverture ARN 90.9 s'y affichait « 9 ». L'unite complete
        reste celle des tableaux, des exports et des libelles de formulaire ;
        seul le suffixe accole est abrege, a cote d'un « X » deja d'une lettre.
        """
        return {'M reads': 'M'}.get(self.unit, self.unit)

    @property
    def short_code(self):
        return self.SHORT.get(self.specimen_type, '?')

    @property
    def stage_index(self):
        """0, 1 ou 2 : nombre de segments pleins dans la barre de progression."""
        return statuses.stage_index(self.status)

    @property
    def progress_percent(self):
        """Percentage shown next to the bar; None while the status is unknown."""
        return statuses.progress_percent(self.status)

    @property
    def needs_classification(self):
        return statuses.is_legacy(self.status)

    def failure_summary(self):
        """One line used in the automatic comment and the case list tooltip."""
        parts = [self.get_failure_reason_display() or str(_('Failed'))]
        if self.failure_next_step:
            parts.append(_('next step: {step}').format(
                step=self.get_failure_next_step_display()))
        return ' · '.join(str(p) for p in parts)

    @transaction.atomic
    def mark_failed(self, user, reason, next_step, note=''):
        """Flag this specimen as failed (or update its flag) and log a comment.

        The comment keeps the history: the flag itself only shows the current
        state, so without it an edited or cleared flag would leave no trace.
        """
        was_failed = self.failed
        self.failed = True
        self.failure_reason = reason
        self.failure_next_step = next_step
        self.failure_note = (note or '').strip()
        if not was_failed:
            self.failed_by = user
            self.failed_at = timezone.now()
        self.save()

        verb = _('Failed flag updated') if was_failed else _('Flagged as failed')
        text = f"{verb}: {self.get_specimen_type_display()}. {self.failure_summary()}."
        if self.failure_note:
            text += f"\n{self.failure_note}"
        Comment.objects.create(case=self.case, user=user, text=text)

    @transaction.atomic
    def clear_failed(self, user, note=''):
        """Remove the flag (resolved or set by mistake) and log a comment."""
        if not self.failed:
            return False
        self.failed = False
        self.failure_reason = ''
        self.failure_next_step = ''
        self.failure_note = ''
        self.failed_by = None
        self.failed_at = None
        self.save()

        text = f"{_('Failed flag cleared')}: {self.get_specimen_type_display()}."
        note = (note or '').strip()
        if note:
            text += f"\n{note}"
        Comment.objects.create(case=self.case, user=user, text=text)
        return True

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Le cas reste la source de verite affichee dans les listes : on le
        # remet en phase des qu'un specimen bouge.
        self.case.sync_from_specimens()


# ---------------------------------------------------------------------------
# Changement de statut en lot
#
# Remplace l'aller-retour CSV : cases a cocher dans la liste, un statut, un
# bouton. Chaque application est journalisee ligne par ligne -- c'est ce qui
# rend l'annulation possible. Sans trace, « annuler » ne pourrait que deviner.
# ---------------------------------------------------------------------------

class BatchOperation(models.Model):
    """Une application de statut en lot, annulable."""

    APPLY_ALL = 'all'

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='batch_operations')
    performed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='batch_operations')
    performed_at = models.DateTimeField(auto_now_add=True, db_index=True)

    status_set = models.CharField(max_length=32, choices=statuses.ALL_CHOICES)
    applied_to = models.CharField(max_length=16, default=APPLY_ALL)
    case_count = models.PositiveIntegerField(default=0)

    undone_at = models.DateTimeField(null=True, blank=True)
    undone_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='batch_undos')

    class Meta:
        ordering = ['-performed_at']
        verbose_name = _('Batch operation')
        verbose_name_plural = _('Batch operations')

    def __str__(self):
        return f"{self.case_count} cases -> {self.status_set}"

    @property
    def is_undone(self):
        return self.undone_at is not None

    @property
    def target_label(self):
        if self.applied_to == self.APPLY_ALL:
            return _('all specimens')
        return dict(Specimen.TYPE_CHOICES).get(self.applied_to, self.applied_to)

    def undo(self, user=None):
        """Remet chaque specimen a sa valeur d'avant -- s'il n'a pas rebouge.

        Un specimen modifie depuis n'est PAS touche : annuler une operation ne
        doit pas ecraser le travail fait apres elle. C'est la difference entre
        une annulation et un retour en arriere aveugle.
        """
        if self.is_undone:
            return 0

        rendus = 0
        with transaction.atomic():
            cas_touches = set()
            for change in self.changes.select_related('specimen'):
                specimen = change.specimen
                if specimen.status != change.new_status:
                    continue  # a rebouge depuis : on n'y touche pas
                specimen.status = change.old_status
                specimen.save(update_fields=['status', 'updated_at'])
                cas_touches.add(specimen.case_id)
                rendus += 1

            for case in Case.objects.filter(id__in=cas_touches):
                case.sync_from_specimens()

            self.undone_at = timezone.now()
            self.undone_by = user
            self.save(update_fields=['undone_at', 'undone_by'])

        return rendus


class SpecimenStatusChange(models.Model):
    """Une ligne de journal : ce specimen, de cet etat vers celui-la."""

    batch = models.ForeignKey(
        BatchOperation, on_delete=models.CASCADE, related_name='changes')
    specimen = models.ForeignKey(
        Specimen, on_delete=models.CASCADE, related_name='status_changes')
    old_status = models.CharField(max_length=32)
    new_status = models.CharField(max_length=32)

    class Meta:
        verbose_name = _('Specimen status change')
        verbose_name_plural = _('Specimen status changes')

    def __str__(self):
        return f"{self.specimen_id}: {self.old_status} -> {self.new_status}"
