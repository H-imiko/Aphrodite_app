from django import forms

from .importation import ErreurImport, analyser_lien, normaliser_lien
from .models import PackStickers
from .services import PRIX_MAX, nom_lisible


class ImporterForm(forms.Form):
    url = forms.CharField(
        label="Lien du pack",
        max_length=500,
        widget=forms.URLInput(attrs={
            "placeholder": "https://t.me/addstickers/... ou "
                           "https://.../pack.wastickers",
            "autocomplete": "off",
            "inputmode": "url",
        }),
        help_text="Lien Telegram public (t.me/addstickers/...), fichier "
                  ".wastickers ou ZIP.")

    def clean_url(self):
        lien = normaliser_lien(self.cleaned_data["url"])
        try:
            analyser_lien(lien)
        except ErreurImport as e:
            raise forms.ValidationError(str(e))
        return lien


class PackForm(forms.ModelForm):
    prix_cubis = forms.IntegerField(
        label="Prix en Cubis (pour publier)",
        min_value=0, max_value=PRIX_MAX, required=False, initial=0,
        help_text="0 = pas encore en vente. Un pack publié est en vente "
                  "librement dans la boutique.")

    class Meta:
        model = PackStickers
        fields = ("nom", "prix_cubis")
        labels = {"nom": "Nom du pack"}
        widgets = {
            "nom": forms.TextInput(attrs={"maxlength": 60}),
            "prix_cubis": forms.NumberInput(attrs={"min": 0,
                                                  "max": PRIX_MAX}),
        }

    def clean_nom(self):
        nom = nom_lisible(self.cleaned_data["nom"])
        if not nom:
            raise forms.ValidationError("Le nom ne peut pas être vide.")
        return nom

    def clean_prix_cubis(self):
        return self.cleaned_data.get("prix_cubis") or 0
