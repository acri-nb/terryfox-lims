from django import forms
from django.db import transaction
from django.forms import inlineformset_factory
from django.utils.translation import gettext_lazy as _
from django.contrib.auth.models import User, Group
import string
import random

from . import statuses
from .models import Project, Case, Specimen, Comment, Accession, ProjectLead

class ProjectLeadForm(forms.ModelForm):
    """Form for creating and updating project leads."""
    
    class Meta:
        model = ProjectLead
        fields = ['name']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Project Lead Name')}),
        }

    def clean_name(self):
        """Refuse a name that only differs from an existing lead by case or spacing.

        The unique constraint on the column is case-sensitive, so "reiman"
        would otherwise be accepted next to "Reiman".
        """
        name = ProjectLead.normalize_name(self.cleaned_data.get('name'))
        if not name:
            raise forms.ValidationError(_('Enter a name.'))
        clash = ProjectLead.objects.filter(name__iexact=name).exclude(pk=self.instance.pk).first()
        if clash:
            raise forms.ValidationError(
                _('A project lead named "%(name)s" already exists.'),
                params={'name': clash.name},
            )
        return name

class ProjectForm(forms.ModelForm):
    """Form for creating and updating projects."""
    
    class Meta:
        model = Project
        # `phase` ET `kind` sont ici. Les deux etaient autrefois reserves au
        # shell, au motif qu'ils se posent une fois pour toutes. C'etait faux :
        # un projet cree depuis l'interface prenait silencieusement le type
        # « recherche », et il fallait un acces serveur pour le corriger. Deux
        # projets de cas referes se sont retrouves affiches comme projets de
        # recherche sur l'accueil, sans que personne puisse y remedier.
        fields = ['name', 'description', 'project_lead', 'kind', 'phase']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'description': forms.Textarea(attrs={'class': 'form-control', 'rows': 4}),
            'project_lead': forms.Select(attrs={'class': 'form-select'}),
            'kind': forms.Select(attrs={'class': 'form-select'}),
            'phase': forms.Select(attrs={'class': 'form-select'}),
        }

    #: Value of the extra dropdown entry that reveals the free-text field.
    NEW_LEAD = '_new_'

    #: Typed name of a lead that is not in the list yet. Hidden by the template
    #: until "Add a new project lead" is picked in the dropdown.
    custom_project_lead = forms.CharField(
        required=False,
        max_length=255,
        label=_('New project lead'),
        widget=forms.TextInput(attrs={
            'class': 'form-control mt-2',
            'placeholder': _('e.g. Smith/Jones'),
            'autocomplete': 'off',
        }),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)

        # Create blank option for project_lead
        self.fields['project_lead'].empty_label = _('-- Select a Project Lead --')

        # Creating a lead from here must need the same permission as the
        # Project Leads page, otherwise this form would bypass it. Without a
        # user, nobody is allowed.
        self.can_add_lead = bool(user and user.has_perm('core.add_projectlead'))
        self._adding_lead = False

        if not self.can_add_lead:
            # The field disappears and '_new_' is left as an unknown choice,
            # which the model field rejects on its own.
            del self.fields['custom_project_lead']
            return

        # Phase 2 projects have leads that phase 1 never had. Without this
        # entry the dropdown only offered existing leads, and adding one meant
        # leaving the form for the Project Leads page.
        self.fields['project_lead'].widget.choices = list(
            self.fields['project_lead'].choices
        ) + [(self.NEW_LEAD, _('+ Add a new project lead...'))]

        # The model field rejects '_new_' as an unknown id, so the raw value is
        # read here and the field is emptied before validation; clean() then
        # attaches the lead typed in custom_project_lead.
        if self.is_bound and self.data.get(self.add_prefix('project_lead')) == self.NEW_LEAD:
            self._adding_lead = True
            self.data = self.data.copy()
            self.data[self.add_prefix('project_lead')] = ''

    def clean(self):
        cleaned = super().clean()
        if not self._adding_lead:
            return cleaned

        name = ProjectLead.normalize_name(cleaned.get('custom_project_lead'))
        if not name:
            self.add_error('custom_project_lead', _('Enter the name of the new project lead.'))
            return cleaned

        # Reuse an existing lead when the same name is typed with different
        # case, instead of creating a near-duplicate. A new one stays unsaved
        # until save(), so an invalid form writes nothing.
        cleaned['project_lead'] = ProjectLead.find_by_name(name) or ProjectLead(name=name)
        return cleaned

    def save(self, commit=True):
        """Save the project, creating the new lead first when one was typed.

        With commit=False nothing is written, the new lead included: it stays
        attached unsaved, and saving the project without saving the lead first
        raises instead of silently storing a project with no lead. With
        commit=True the lead and the project are written in one transaction,
        so a failed project save leaves no orphan lead behind.
        """
        lead = self.cleaned_data.get('project_lead')
        new_lead = lead is not None and lead.pk is None

        if not commit:
            return super().save(commit=False)

        with transaction.atomic():
            if new_lead:
                # find_or_create rather than lead.save(): someone may have
                # added the same lead since the form was validated.
                self.instance.project_lead, _created = ProjectLead.find_or_create(lead.name)
            return super().save(commit=True)

class CaseForm(forms.ModelForm):
    """Identite du cas. Ni le statut ni les couvertures ne sont ici.

    Les couvertures appartiennent desormais aux specimens : les trois colonnes
    de Case n'en sont qu'un miroir, recalcule a chaque ecriture. Les modifier
    ici serait sans effet -- un champ qui ne retient pas ce qu'on y tape est
    pire qu'un champ absent.

    Le statut est derive des specimens ; il se change avec CaseStatusForm.
    """

    class Meta:
        model = Case
        fields = ['biobank_id', 'is_priority', 'report_returned', 'invoicing_complete',
                  'he_clinical_uploaded']
        widgets = {
            'biobank_id': forms.TextInput(attrs={
                'class': 'form-control', 'placeholder': 'e.g. N-BBN 440',
                'autocomplete': 'off', 'autocapitalize': 'off', 'spellcheck': 'false',
            }),
            'is_priority': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'report_returned': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'invoicing_complete': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'he_clinical_uploaded': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }
        help_texts = {
            'biobank_id': _('The identifier the biobank uses. This is what people search by.'),
        }

    #: Quels specimens ce cas comporte-t-il. C'est la « selection parmi les
    #: types 1, 2 ou 3 » de la note de reunion. Les trois par defaut, parce que
    #: c'est le cas courant, mais decochables : forcer un specimen d'ARN sur un
    #: protocole qui n'en a pas le laisserait « en attente » pour toujours.
    specimen_types = forms.MultipleChoiceField(
        label=_('Specimens for this case'),
        choices=Specimen.TYPE_CHOICES,
        initial=[t for t in Specimen.ORDERED_TYPES],
        required=True,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        help_text=_('Uncheck what this protocol does not collect.'),
    )

    #: Un seul menu, applique aux specimens du cas. Le champ vit sur le
    #: specimen, mais en demander trois a la saisie ferait passer la creation
    #: d'un cas de deux gestes a cinq pour une valeur qui, en pratique, est la
    #: meme sur les trois. Le panneau par specimen permet de la corriger.
    preservation = forms.ChoiceField(
        label=_('Preservation'),
        choices=Specimen.PRESERVATION_ENTRY_CHOICES,
        initial=Specimen.PRESERVATION_FF,
        required=True,
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text=_('Applies to every specimen of this case.'),
    )

    #: Une seule case a la saisie, appliquee aux specimens du cas : les trois
    #: proviennent du meme patient sous le meme formulaire de consentement. Le
    #: panneau par specimen permet de corriger celui qui differe.
    consented_generation_all = forms.BooleanField(
        required=False,
        label=_('Has this sample been consented to Generation All?'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    consented_know_my_genes = forms.BooleanField(
        required=False,
        label=_('Has this sample been consented to KnowMyGenes?'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )

    #: Asked once and applied to every specimen, like preservation. Required:
    #: the point is to know where each case goes, and a field left optional
    #: at intake would mostly stay empty.
    sequencing_centre = forms.ChoiceField(
        label=_('Sequencing centre'),
        choices=[('', '---------')] + Specimen.SEQ_CENTRE_CHOICES,
        required=True,
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text=_('Applies to every specimen of this case.'),
    )

    # Case a cocher posee par le bouton "Create anyway" : elle permet de passer
    # outre le controle souple de doublon de Biobank ID.
    confirm_duplicate = forms.BooleanField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            # A l'edition, le panneau des specimens fait foi. Decocher une case
            # ici supprimerait des donnees sans le dire.
            self.fields.pop('specimen_types', None)
            # Meme raison pour la conservation : le menu de saisie l'applique
            # aux trois specimens, ce qui ecraserait celui qu'on aurait
            # justement corrige a la main. Ce formulaire sert aussi a modifier
            # le Biobank ID et le drapeau prioritaire d'un cas existant ; y
            # laisser un champ obligatoire le rendrait invalide.
            self.fields.pop('preservation', None)
            self.fields.pop('consented_generation_all', None)
            self.fields.pop('consented_know_my_genes', None)
            self.fields.pop('sequencing_centre', None)
        else:
            # A la creation, aucun rapport n'a pu etre rendu : le proposer
            # inviterait a cocher une case qui ne peut pas etre vraie.
            self.fields.pop('report_returned', None)
            # Same for invoicing: a case that does not exist yet cannot
            # have been invoiced.
            self.fields.pop('invoicing_complete', None)
            self.fields.pop('he_clinical_uploaded', None)

    def clean_biobank_id(self):
        """Controle souple : nomme le cas en conflit plutot que de bloquer.

        Sans lui, une contrainte de base afficherait a la technicienne un
        message du type 'Constraint "uniq_biobank_id" is violated', et une
        contrainte dure la bloquerait un jour sur le vrai identifiant d'un
        patient, deux projets partageant un espace de numerotation nu.
        """
        value = (self.cleaned_data.get('biobank_id') or '').strip()
        if not value:
            return None

        if self.data.get('confirm_duplicate'):
            return value

        probe = Case(biobank_id=value)
        if self.instance and self.instance.pk:
            probe.pk = self.instance.pk
        conflict = probe.find_biobank_id_conflict()
        if conflict:
            self.biobank_id_conflict = conflict
            raise forms.ValidationError(
                _('Biobank ID "%(value)s" is already used by %(acc)s in %(project)s.'),
                code='duplicate',
                params={
                    'value': value,
                    'acc': conflict.name,
                    'project': conflict.project.name,
                },
            )
        return value


class CaseStatusForm(forms.Form):
    """Un seul menu deroulant pour faire avancer un cas.

    C'est l'action la plus frequente du systeme. Le suivi par specimen est ce
    que demande le TFRI, mais s'y arreter ferait passer ce geste de UN menu a
    TROIS : le chemin par defaut applique donc a tous les specimens, et le
    reglage fin reste possible juste en dessous.
    """

    APPLY_ALL = 'all'

    status = forms.ChoiceField(
        label=_('Move this case to'),
        choices=statuses.GROUPED_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    apply_to = forms.ChoiceField(
        label=_('Apply to'),
        required=False,
        initial=APPLY_ALL,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def __init__(self, *args, case=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.case = case
        # On ne propose que les specimens qui existent reellement : proposer
        # « Tumeur (ARN) » sur un cas qui n'en a pas induirait en erreur.
        presents = case.specimens_in_order() if case else []
        self.fields['apply_to'].choices = (
            [(self.APPLY_ALL, _('All specimens'))]
            + [(s.specimen_type, s.get_specimen_type_display()) for s in presents]
        )

    def apply(self):
        """Ecrit le statut sur les specimens vises. Renvoie le nombre touche."""
        cible = self.cleaned_data.get('apply_to') or self.APPLY_ALL
        nouveau = self.cleaned_data['status']

        specimens = self.case.specimens_in_order()
        if cible != self.APPLY_ALL:
            specimens = [s for s in specimens if s.specimen_type == cible]

        touches = 0
        for specimen in specimens:
            if specimen.status != nouveau:
                specimen.status = nouveau
                specimen.save(update_fields=['status', 'updated_at'])
                touches += 1

        if touches:
            self.case.sync_from_specimens()
        return touches


class BatchCaseForm(forms.Form):
    """Creation en lot : on colle une liste de Biobank ID, un par ligne.

    L'ancien formulaire fabriquait des noms a partir d'un prefixe et d'un
    intervalle numerique ("Lung-5", "Lung-6"...). Ce n'est plus possible :
    l'ACC est desormais attribue par le LIMS. Mais le remplacer par un simple
    champ "nombre de cas" donnerait N cas anonymes, que la technicienne devrait
    ensuite ouvrir un par un pour saisir l'identifiant -- 50 pages pour ce qui
    devrait etre un collage. D'ou la zone de texte.

    Le meme motif existe deja dans ce code : BatchUserCreateForm.
    """

    biobank_ids = forms.CharField(
        label=_('Biobank IDs'),
        widget=forms.Textarea(attrs={
            'class': 'form-control font-monospace',
            'rows': 12,
            'placeholder': 'N-BBN 501\nN-BBN 502\nN-BBN 503',
            'autocomplete': 'off', 'spellcheck': 'false',
        }),
        help_text=_('One per line. The LIMS assigns the ACC identifiers.'),
    )

    specimen_types = forms.MultipleChoiceField(
        label=_('Specimens for every case'),
        choices=Specimen.TYPE_CHOICES,
        initial=[t for t in Specimen.ORDERED_TYPES],
        required=True,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        help_text=_('Uncheck what this protocol does not collect.'),
    )
    #: Un seul menu, applique aux specimens du cas. Le champ vit sur le
    #: specimen, mais en demander trois a la saisie ferait passer la creation
    #: d'un cas de deux gestes a cinq pour une valeur qui, en pratique, est la
    #: meme sur les trois. Le panneau par specimen permet de la corriger.
    preservation = forms.ChoiceField(
        label=_('Preservation'),
        choices=Specimen.PRESERVATION_ENTRY_CHOICES,
        initial=Specimen.PRESERVATION_FF,
        required=True,
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text=_('Applies to every specimen of every case in this batch.'),
    )

    #: Une seule case a la saisie, appliquee aux specimens du cas : les trois
    #: proviennent du meme patient sous le meme formulaire de consentement. Le
    #: panneau par specimen permet de corriger celui qui differe.
    consented_generation_all = forms.BooleanField(
        required=False,
        label=_('Every sample in this batch is consented to Generation All'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    consented_know_my_genes = forms.BooleanField(
        required=False,
        label=_('Every sample in this batch is consented to KnowMyGenes'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )

    sequencing_centre = forms.ChoiceField(
        label=_('Sequencing centre'),
        choices=[('', '---------')] + Specimen.SEQ_CENTRE_CHOICES,
        required=True,
        widget=forms.Select(attrs={'class': 'form-select'}),
        help_text=_('Applies to every specimen of every case in this batch.'),
    )

    is_priority = forms.BooleanField(
        required=False,
        label=_('Mark every case in this batch as priority'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    status = forms.ChoiceField(
        label=_('Status for every specimen'),
        # Groupee par etape : le menu enseigne l'enchainement du travail.
        choices=statuses.GROUPED_CHOICES,
        initial=statuses.DEFAULT,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    rna_coverage = forms.FloatField(
        required=False, label=_('RNA Coverage (M)'),
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        help_text=_('Optional. Applied to every case in the batch.'),
    )
    dna_t_coverage = forms.FloatField(
        required=False, label=_('DNA (T) Coverage (X)'),
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        help_text=_('Optional. Applied to every case in the batch.'),
    )
    dna_n_coverage = forms.FloatField(
        required=False, label=_('DNA (N) Coverage (X)'),
        widget=forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
        help_text=_('Optional. Applied to every case in the batch.'),
    )

    # Posee par le bouton "Create anyway" quand des doublons sont signales.
    confirm_duplicates = forms.BooleanField(required=False, widget=forms.HiddenInput)

    def clean_biobank_ids(self):
        """Renvoie la liste nettoyee, et refuse les doublons internes au collage."""
        lignes = [l.strip() for l in (self.cleaned_data['biobank_ids'] or '').splitlines()]
        lignes = [l for l in lignes if l]

        if not lignes:
            raise forms.ValidationError(_('Paste at least one Biobank ID.'))

        vus, doublons = set(), []
        for ligne in lignes:
            cle = ligne.casefold()
            if cle in vus:
                doublons.append(ligne)
            vus.add(cle)
        if doublons:
            raise forms.ValidationError(
                _('The pasted list repeats: %(ids)s'),
                params={'ids': ', '.join(sorted(set(doublons))[:10])},
            )

        return lignes

    def clean(self):
        """Signale les Biobank ID deja presents ailleurs, sans bloquer definitivement."""
        cleaned = super().clean()
        identifiants = cleaned.get('biobank_ids') or []

        if identifiants and not self.data.get('confirm_duplicates'):
            conflits = list(
                Case.objects
                .filter(biobank_id__in=identifiants)
                .select_related('project')[:10]
            )
            if conflits:
                self.conflits = conflits
                apercu = ', '.join(
                    f'{c.biobank_id} ({c.name} in {c.project.name})' for c in conflits
                )
                raise forms.ValidationError(
                    _('Already in the LIMS: %(list)s. Check these are different '
                      'patients before continuing.'),
                    code='duplicates',
                    params={'list': apercu},
                )
        return cleaned


class CSVImportForm(forms.Form):
    """Form for importing cases from a CSV file."""
    csv_file = forms.FileField(
        label=_('CSV File'),
        help_text=_('Upload a CSV file with case data.'),
        widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.csv'})
    )

class CommentForm(forms.ModelForm):
    """Form for adding comments to a case."""
    
    class Meta:
        model = Comment
        fields = ['text']
        widgets = {
            'text': forms.Textarea(attrs={'class': 'form-control', 'rows': 3, 'placeholder': _('Add a comment...')}),
        }
        labels = {
            'text': '',
        }

class AccessionForm(forms.ModelForm):
    """Form for accession numbers."""
    
    class Meta:
        model = Accession
        fields = ['accession_number']
        widgets = {
            'accession_number': forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Accession number')}),
        }
        labels = {
            'accession_number': '',
        }

# Create a formset for handling multiple accessions for a case
AccessionFormSet = inlineformset_factory(
    Case,
    Accession,
    form=AccessionForm,
    extra=1,
    can_delete=True
)

class ProjectFilterForm(forms.Form):
    """Form for filtering projects on the home page."""
    name = forms.CharField(
        required=False, 
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': _('Search by project name...')
        })
    )
    project_lead = forms.ModelChoiceField(
        queryset=ProjectLead.objects.all(),
        required=False,
        empty_label=_("All Project Leads"),
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Order project leads by name
        self.fields['project_lead'].queryset = ProjectLead.objects.all().order_by('name')

class CaseFilterForm(forms.Form):
    """Filtres de la page projet.

    Le champ conserve le nom `name` : les signets et les liens existants du type
    ?name=ACC-0042 continuent donc de fonctionner. Ce qui change, c'est ce qu'il
    interroge -- l'ACC ET le Biobank ID. Sans cela, la demande "le Biobank ID
    est le champ par lequel on cherche" serait ratee par omission : l'unique
    champ de recherche de la page n'interrogeait que Case.name, devenu une
    chaine generee par le LIMS.
    """

    name = forms.CharField(
        required=False,
        label=_('Search'),
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': _('ACC or Biobank ID...'),
            'autocomplete': 'off',
        })
    )
    status = forms.ChoiceField(
        # Les statuts de transition sont absents des menus de SAISIE mais
        # presents ici : sans cela, personne ne pourrait retrouver les cas
        # herites de la v1 qu'il faut justement reclasser.
        choices=[('', _('All Statuses'))] + list(statuses.ALL_CHOICES),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    tier = forms.ChoiceField(
        choices=[('', _('All Tiers'))] + Case.TIER_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    priority = forms.BooleanField(
        required=False,
        label=_('Priority only'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    to_classify = forms.BooleanField(
        required=False,
        label=_('Needs classification'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    #: Sans filtre, un drapeau qu'on ajoute apres coup est illisible : on ne
    #: peut pas retrouver les cas qui l'attendent encore.
    not_consented = forms.BooleanField(
        required=False,
        label=_('Consent missing'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    failed = forms.BooleanField(
        required=False,
        label=_('Failed specimen'),
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    #: KnowMyGenes is opt-in, so "not consented" is a normal answer rather
    #: than something missing: a yes / no menu instead of a "missing" box.
    know_my_genes = forms.ChoiceField(
        choices=[('', _('KnowMyGenes: any')),
                 ('yes', _('KnowMyGenes consented')),
                 ('no', _('KnowMyGenes not consented'))],
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    #: Matches a case as soon as one of its specimens is at that centre.
    sequencing_centre = forms.ChoiceField(
        choices=([('', _('Seq. centre: any'))] + Specimen.SEQ_CENTRE_CHOICES
                 + [('none', _('Not recorded'))]),
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    report_returned = forms.ChoiceField(
        choices=[('', _('Report: any')), ('yes', _('Report returned')),
                 ('no', _('Report not returned'))],
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    #: Lets the sequencing team list the cases still waiting to be invoiced.
    invoicing = forms.ChoiceField(
        choices=[('', _('Invoicing: any')), ('yes', _('Invoicing complete')),
                 ('no', _('Invoicing not complete'))],
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    he_clinical = forms.ChoiceField(
        choices=[('', _('H&E / clinical: any')),
                 ('yes', _('H&E and clinical uploaded')),
                 ('no', _('H&E and clinical not uploaded'))],
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

class AllCasesFilterForm(CaseFilterForm):
    """Filters of the all-cases table on the home page.

    The same fields as the project page, plus the project, under the prefix
    "c" so they do not collide with the project search box already on the
    home page, which is also called `name`.
    """

    PREFIX = 'c'

    project = forms.ModelChoiceField(
        queryset=Project.objects.order_by('name'),
        required=False,
        empty_label=_('All projects'),
        widget=forms.Select(attrs={'class': 'form-select'}),
    )
    #: Only on the home table: a project page already belongs to one phase.
    phase = forms.TypedChoiceField(
        choices=[('', _('All phases'))] + Project.PHASE_CHOICES,
        coerce=int,
        empty_value=None,
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'}),
    )

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('prefix', self.PREFIX)
        super().__init__(*args, **kwargs)

    @classmethod
    def is_filtering(cls, query):
        """True when the request carries any non-empty filter of this form."""
        debut = f'{cls.PREFIX}-'
        return any(cle.startswith(debut) and valeur for cle, valeur in query.items())


class UserFilterForm(forms.Form):
    """Recherche dans la liste des comptes.

    Un seul champ, qui interroge a la fois l'identifiant, le nom, le prenom et
    l'adresse : on cherche une personne, et on ne sait pas d'avance sous quelle
    forme son nom a ete saisi. Demander a l'utilisateur de choisir la colonne
    avant de taper lui fait faire le travail de la machine.
    """

    q = forms.CharField(
        required=False,
        label=_('Search'),
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'placeholder': _('Name, username, email'),
            'autocomplete': 'off',
        }),
    )


class UserCreateForm(forms.ModelForm):
    """Form for creating a single user."""
    
    USER_ROLE_CHOICES = [
        ('viewer', _('Viewer (Read Only)')),
        ('editor', _('Editor (CRUD)')),
        ('admin', _('Admin (Full Access)')),
    ]
    
    first_name = forms.CharField(
        max_length=30,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('First Name')}),
        label=_('First Name')
    )
    last_name = forms.CharField(
        max_length=30,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Last Name')}),
        label=_('Last Name')
    )
    role = forms.ChoiceField(
        choices=USER_ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label=_('User Role'),
        initial='viewer'
    )
    
    class Meta:
        model = User
        fields = ['first_name', 'last_name']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['first_name'].required = True
        self.fields['last_name'].required = True
    
    def clean(self):
        cleaned_data = super().clean()
        first_name = cleaned_data.get('first_name')
        last_name = cleaned_data.get('last_name')
        
        if first_name and last_name:
            # Generate username
            username = self._generate_username(first_name, last_name)
            
            # Check if username already exists
            if User.objects.filter(username=username).exists():
                raise forms.ValidationError(
                    _('A user with username "{}" already exists. Please use different names.').format(username)
                )
            
            cleaned_data['username'] = username
        
        return cleaned_data
    
    def _generate_username(self, first_name, last_name):
        """Generate username from first name + first letter of last name."""
        return f"{first_name.lower()}{last_name[0].lower()}"
    
    def _generate_password(self, length=12):
        """Generate a random password."""
        chars = string.ascii_letters + string.digits
        return ''.join(random.choices(chars, k=length))

class BatchUserCreateForm(forms.Form):
    """Form for creating multiple users at once."""
    
    USER_ROLE_CHOICES = [
        ('viewer', _('Viewer (Read Only)')),
        ('editor', _('Editor (CRUD)')),
        ('admin', _('Admin (Full Access)')),
    ]
    
    users_data = forms.CharField(
        widget=forms.Textarea(attrs={
            'class': 'form-control', 
            'rows': 10,
            'placeholder': _('Enter users data, one per line:\nFirst Name, Last Name\nExample:\nAlex, Brousseau\nMarie, Dupont\nJohn, Smith')
        }),
        label=_('Users Data'),
        help_text=_('Enter one user per line in the format: First Name, Last Name')
    )
    
    role = forms.ChoiceField(
        choices=USER_ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label=_('User Role (for all users)'),
        initial='viewer',
        help_text=_('All users will be assigned this role')
    )
    
    def clean_users_data(self):
        users_data = self.cleaned_data['users_data']
        parsed_users = []
        existing_usernames = []
        
        lines = [line.strip() for line in users_data.split('\n') if line.strip()]
        
        if not lines:
            raise forms.ValidationError(_('Please enter at least one user.'))
        
        for i, line in enumerate(lines, 1):
            try:
                parts = [part.strip() for part in line.split(',')]
                if len(parts) != 2:
                    raise forms.ValidationError(
                        _('Line {}: Invalid format. Expected "First Name, Last Name"').format(i)
                    )
                
                first_name, last_name = parts
                
                if not first_name or not last_name:
                    raise forms.ValidationError(
                        _('Line {}: First name and last name cannot be empty').format(i)
                    )
                
                # Generate username
                username = f"{first_name.lower()}{last_name[0].lower()}"
                
                # Check for duplicates in the current batch
                if username in [user['username'] for user in parsed_users]:
                    raise forms.ValidationError(
                        _('Line {}: Duplicate username "{}" in the batch').format(i, username)
                    )
                
                # Check if username already exists in database
                if User.objects.filter(username=username).exists():
                    existing_usernames.append(username)
                
                parsed_users.append({
                    'first_name': first_name,
                    'last_name': last_name,
                    'username': username,
                    'line_number': i
                })
                
            except ValueError:
                raise forms.ValidationError(
                    _('Line {}: Invalid format. Expected "First Name, Last Name"').format(i)
                )
        
        if existing_usernames:
            raise forms.ValidationError(
                _('The following usernames already exist: {}').format(', '.join(existing_usernames))
            )
        
        return parsed_users
    
    def _generate_password(self, length=12):
        """Generate a random password."""
        chars = string.ascii_letters + string.digits
        return ''.join(random.choices(chars, k=length))

class UserUpdateForm(forms.ModelForm):
    """Form for updating an existing user."""
    
    USER_ROLE_CHOICES = [
        ('viewer', _('Viewer (Read Only)')),
        ('editor', _('Editor (CRUD)')),
        ('admin', _('Admin (Full Access)')),
    ]
    
    first_name = forms.CharField(
        max_length=30,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('First Name')}),
        label=_('First Name')
    )
    last_name = forms.CharField(
        max_length=30,
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Last Name')}),
        label=_('Last Name')
    )
    role = forms.ChoiceField(
        choices=USER_ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select'}),
        label=_('User Role')
    )
    is_active = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        label=_('Active User'),
        help_text=_('Inactive users cannot log in to the system')
    )
    reset_password = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        label=_('Reset Password'),
        help_text=_('Generate a new temporary password for this user')
    )
    
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'is_active']
    
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['first_name'].required = True
        self.fields['last_name'].required = True
        
        # Set initial role based on user's current role
        if self.instance:
            if self.instance.is_superuser:
                self.fields['role'].initial = 'admin'
            elif self.instance.groups.filter(name='editor').exists():
                self.fields['role'].initial = 'editor'
            elif self.instance.groups.filter(name='viewer').exists():
                self.fields['role'].initial = 'viewer'
    
    def clean(self):
        cleaned_data = super().clean()
        first_name = cleaned_data.get('first_name')
        last_name = cleaned_data.get('last_name')
        
        if first_name and last_name and self.instance:
            # Generate new username
            new_username = f"{first_name.lower()}{last_name[0].lower()}"
            
            # Check if username already exists (excluding current user)
            if User.objects.filter(username=new_username).exclude(id=self.instance.id).exists():
                raise forms.ValidationError(
                    _('A user with username "{}" already exists. Please use different names.').format(new_username)
                )
            
            cleaned_data['username'] = new_username
        
        return cleaned_data
    
    def _generate_password(self, length=12):
        """Generate a random password."""
        chars = string.ascii_letters + string.digits
        return ''.join(random.choices(chars, k=length)) 

class SpecimenForm(forms.ModelForm):
    """Une ligne du panneau des specimens.

    L'unite s'affiche DANS le champ, en suffixe : X pour l'ADN, M reads pour
    l'ARN. Un help_text partage entre trois lignes identiques n'empeche pas de
    taper 80 dans la ligne ARN en pensant 80 X, ce qui produirait un Tier A
    errone.
    """

    class Meta:
        model = Specimen
        fields = ['status', 'preservation', 'sequencing_centre',
                  'consented_generation_all', 'consented_know_my_genes',
                  'coverage', 'external_id']
        widgets = {
            'coverage': forms.NumberInput(attrs={
                'class': 'form-control form-control-sm', 'step': '0.01'}),
            'external_id': forms.TextInput(attrs={
                'class': 'form-control form-control-sm',
                'placeholder': _('optional'), 'autocomplete': 'off'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # On pose la classe sur le widget existant, on ne le REMPLACE pas :
        # un forms.Select() neuf arrive sans choix, et le champ ne les lui
        # repasse pas. Le menu de conservation se rendait ainsi entierement
        # vide -- aucune valeur selectionnable. Le statut y survivait par
        # accident, ses choix etant reaffectes quelques lignes plus bas.
        # Taille reduite : c'est un panneau dense et replie, et a la taille
        # normale « Sent to Sequencing Center » comme « Fresh frozen (FF) »
        # depassaient leur menu. La media query de lims.css ramene ces classes
        # a 16 px sous 768 px, ce qui evite le zoom automatique d'iOS.
        self.fields['status'].widget.attrs['class'] = 'form-select form-select-sm'
        self.fields['preservation'].widget.attrs['class'] = 'form-select form-select-sm'
        self.fields['sequencing_centre'].widget.attrs['class'] = 'form-select form-select-sm'
        self.fields['consented_generation_all'].widget.attrs['class'] = 'form-check-input'
        self.fields['consented_know_my_genes'].widget.attrs['class'] = 'form-check-input'

        # Les statuts de transition ne sont pas proposes... sauf si le specimen
        # en porte deja un, sinon le formulaire refuserait sa propre valeur.
        proposables = list(statuses.GROUPED_CHOICES)
        actuel = getattr(self.instance, 'status', None)
        if actuel and statuses.is_legacy(actuel):
            proposables = [
                (statuses.STAGE_LABELS[statuses.STAGE_LEGACY],
                 [(actuel, statuses.LABEL_OF[actuel])]),
            ] + proposables
        self.fields['status'].choices = proposables

        if self.instance and self.instance.pk:
            self.fields['coverage'].label = _('Coverage (%(unit)s)') % {
                'unit': self.instance.unit}


SpecimenFormSet = forms.inlineformset_factory(
    Case, Specimen, form=SpecimenForm, extra=0, can_delete=False,
)


class SpecimenFailForm(forms.Form):
    """Flag one specimen of a case as failed, or update its flag.

    The specimen menu only lists the specimens of this case, so a tampered
    POST cannot flag a specimen of another case.
    """

    specimen = forms.ModelChoiceField(
        queryset=Specimen.objects.none(), label=_('Specimen'), empty_label=None)
    reason = forms.ChoiceField(
        choices=Specimen.FAILURE_REASON_CHOICES, label=_('Reason'))
    next_step = forms.ChoiceField(
        choices=Specimen.NEXT_STEP_CHOICES, label=_('Next step'))
    note = forms.CharField(
        required=False, label=_('Note'),
        widget=forms.Textarea(attrs={
            'rows': 2, 'placeholder': _('What happened, who was asked...')}))

    def __init__(self, *args, case, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['specimen'].queryset = case.specimens.all()
        # Label with the specimen type, not the model's "ACC · type" __str__.
        self.fields['specimen'].label_from_instance = (
            lambda s: s.get_specimen_type_display())
        for name in ('specimen', 'reason', 'next_step'):
            self.fields[name].widget.attrs['class'] = 'form-select'
        self.fields['note'].widget.attrs['class'] = 'form-control'

    def apply(self, user):
        data = self.cleaned_data
        data['specimen'].mark_failed(
            user, data['reason'], data['next_step'], data['note'])
        return data['specimen']


class SpecimenClearFailForm(forms.Form):
    """Remove the failed flag from one specimen of a case."""

    specimen = forms.ModelChoiceField(queryset=Specimen.objects.none())

    def __init__(self, *args, case, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['specimen'].queryset = case.specimens.filter(failed=True)


class BulkStatusForm(forms.Form):
    """Barre d'action du changement en lot.

    Deux menus, pas un : « passer 40 cas a Sequencing Complete » est ambigu des
    lors que le statut vit sur le specimen. Il faut dire a QUOI on l'applique.
    """

    APPLY_ALL = 'all'

    apply_to = forms.ChoiceField(
        label=_('Apply to'),
        choices=[(APPLY_ALL, _('All specimens'))] + list(Specimen.TYPE_CHOICES),
        initial=APPLY_ALL,
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )
    status = forms.ChoiceField(
        label=_('Set status to'),
        choices=statuses.GROUPED_CHOICES,
        widget=forms.Select(attrs={'class': 'form-select form-select-sm'}),
    )
    case_ids = forms.CharField(widget=forms.HiddenInput, required=False)

    def selected_ids(self):
        """Les identifiants coches, nettoyes."""
        brut = self.data.getlist('case_ids') if hasattr(self.data, 'getlist') else []
        ids = []
        for valeur in brut:
            try:
                ids.append(int(valeur))
            except (TypeError, ValueError):
                continue
        return ids


class ResubmitForm(forms.Form):
    """Re-soumission : nouveau specimen physique pour le meme patient.

    A distinguer du top-up, ou l'on relance le sequencage du MEME specimen :
    celui-la se fait en reculant le statut du specimen concerne, sur le meme
    cas. La re-soumission ouvre une tentative, le top-up non.
    """

    carry_forward = forms.MultipleChoiceField(
        label=_('Specimens still good'),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'form-check-input'}),
        help_text=_('Their coverage and status carry over. Leave unchecked what '
                    'must be sequenced again.'),
    )
    note = forms.CharField(
        label=_('Why is this being resubmitted?'),
        required=False,
        widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 3,
                                     'placeholder': _('e.g. RNA library failed QC')}),
        help_text=_('Recorded on both attempts.'),
    )
    confirm = forms.CharField(
        label=_('Type RESUBMIT to confirm'),
        widget=forms.TextInput(attrs={'class': 'form-control', 'autocomplete': 'off'}),
    )

    def __init__(self, *args, case=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.case = case
        presents = case.specimens_in_order() if case else []
        self.fields['carry_forward'].choices = [
            (s.specimen_type,
             f"{s.get_specimen_type_display()} — {s.get_status_display()}"
             + (f", {s.coverage} {s.unit}" if s.coverage is not None else ", no coverage"))
            for s in presents
        ]

    def clean_confirm(self):
        valeur = (self.cleaned_data.get('confirm') or '').strip()
        if valeur != 'RESUBMIT':
            raise forms.ValidationError(
                _('Type RESUBMIT exactly to confirm. Nothing was changed.'))
        return valeur
