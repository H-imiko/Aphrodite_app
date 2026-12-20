import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.commun.limites import depasse
from apps.inventory.models import InventoryItem
from .forms import ImporterForm, PackForm
from .importation import ErreurImport, importer_depuis_lien
from .models import PackStickers, Sticker
from .services import (
    ErreurPack, depublier_pack, enregistrer_pack, enregistrer_packs,
    item_id_a_garder, nom_fichier, publier_pack, supprimer_pack,
)


def _est_acheteur(user, pack):
    if not pack.item_id:
        return False
    return InventoryItem.objects.filter(
        proprietaire=user, item_id=pack.item_id).exists()


def _pack_a_moi(request, pk):
    return get_object_or_404(
        PackStickers.objects.select_related("item", "proprietaire")
        .prefetch_related("stickers"),
        pk=pk, proprietaire=request.user)


def _contexte_pack(pack, form=None, **extra):
    contexte = {
        "pack": pack,
        "form": form,
        "proprietaire": True,
        "nb_achats": (pack.item.possessions.count()
                      if pack.item_id else 0),
        "achete": False,
    }
    contexte.update(extra)
    return contexte


@login_required
def mes_packs(request):
    packs = list(
        PackStickers.objects.filter(proprietaire=request.user)
        .select_related("item").prefetch_related("stickers"))
    for pack in packs:
        pack.premier = next(iter(pack.stickers.all()), None)
    return render(request, "stickers/mes_packs.html", {"packs": packs})


@login_required
def importer(request):
    form = ImporterForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if request.user.est_suspendu:
            form.add_error(None, "Ton compte est suspendu.")
        elif depasse("stickers_import", request):
            form.add_error(
                None, "Trop d'imports en peu de temps. Réessaie dans "
                      "quelques minutes.")
        else:
            lien = form.cleaned_data["url"]
            try:
                nom, type_source, stickers, lien_propre = (
                    importer_depuis_lien(lien))
                packs = enregistrer_packs(
                    request.user, nom, stickers, lien_propre, type_source)
            except (ErreurImport, ErreurPack) as e:
                form.add_error("url", str(e))
            else:
                if len(packs) == 1:
                    messages.success(
                        request,
                        "Pack téléchargé. Renomme-le si tu veux, fixe son "
                        "prix, puis publie-le ou garde-le privé.")
                    return redirect("pack_detail", pk=packs[0].pk)
                messages.success(
                    request,
                    f"{len(packs)} packs créés (30 stickers chacun au plus). "
                    "Chacun peut être renommé et publié séparément.")
                return redirect("mes_packs")
    return render(request, "stickers/importer.html", {"form": form})


@login_required
def pack_detail(request, pk):
    pack = get_object_or_404(
        PackStickers.objects.select_related("item", "proprietaire")
        .prefetch_related("stickers"), pk=pk)
    utilisateur = request.user
    proprietaire = pack.proprietaire_id == utilisateur.pk
    achete = _est_acheteur(utilisateur, pack)
    if not proprietaire:
        if pack.item_id and pack.item.est_actif and not achete:
            return redirect("article", pk=pack.item_id)
        if not (utilisateur.est_divinite or achete):
            raise Http404
    form = PackForm(instance=pack) if proprietaire else None
    return render(request, "stickers/pack.html",
                  _contexte_pack(pack, form=form, proprietaire=proprietaire,
                                 achete=achete))


@login_required
@require_POST
def pack_enregistrer(request, pk):
    pack = _pack_a_moi(request, pk)
    form = PackForm(request.POST, instance=pack)
    if form.is_valid():
        enregistrer_pack(pack, form.cleaned_data["nom"],
                         form.cleaned_data["prix_cubis"])
        messages.success(request, "Pack enregistré.")
        return redirect("pack_detail", pk=pack.pk)
    return render(request, "stickers/pack.html", _contexte_pack(pack, form=form))


@login_required
@require_POST
def pack_publier(request, pk):
    pack = _pack_a_moi(request, pk)
    try:
        publier_pack(pack)
        messages.success(request, "Pack publié dans la boutique.")
    except ErreurPack as e:
        messages.error(request, str(e))
    return redirect("pack_detail", pk=pack.pk)


@login_required
@require_POST
def pack_depublier(request, pk):
    pack = _pack_a_moi(request, pk)
    depublier_pack(pack)
    messages.success(request, "Pack dépublié. Les acheteurs gardent accès "
                              "à leur téléchargement.")
    return redirect("pack_detail", pk=pack.pk)


@login_required
def pack_supprimer(request, pk):
    pack = _pack_a_moi(request, pk)
    a_garder = item_id_a_garder(pack.item)
    if request.method == "POST":
        try:
            supprimer_pack(pack)
        except ErreurPack as e:
            messages.error(request, str(e))
            return redirect("pack_detail", pk=pack.pk)
        messages.success(request, "Pack supprimé.")
        return redirect("mes_packs")
    return render(request, "stickers/pack_supprimer.html", {
        "pack": pack, "a_garder": a_garder,
        "nb_achats": pack.item.possessions.count() if pack.item_id else 0,
    })


@login_required
def pack_telecharger(request, pk):
    pack = get_object_or_404(
        PackStickers.objects.select_related("item"), pk=pk)
    utilisateur = request.user
    autorise = (utilisateur.est_divinite
                or pack.proprietaire_id == utilisateur.pk
                or _est_acheteur(utilisateur, pack))
    if not autorise:
        raise PermissionDenied
    if not pack.fichier:
        raise Http404
    reponse = FileResponse(
        pack.fichier.storage.open(pack.fichier.name, "rb"),
        as_attachment=True,
        filename=nom_fichier(pack.nom) + ".wastickers")
    reponse["X-Content-Type-Options"] = "nosniff"
    return reponse


@login_required
def sticker_image(request, pk):
    sticker = get_object_or_404(
        Sticker.objects.select_related("pack", "pack__item"), pk=pk)
    pack = sticker.pack
    utilisateur = request.user
    visible = (utilisateur.est_divinite
               or pack.proprietaire_id == utilisateur.pk
               or (pack.item_id and pack.item.est_actif)
               or _est_acheteur(utilisateur, pack))
    if not visible:
        raise Http404
    reponse = FileResponse(
        sticker.image.storage.open(sticker.image.name, "rb"),
        content_type="image/webp")
    reponse["X-Content-Type-Options"] = "nosniff"
    reponse["Cache-Control"] = "private, max-age=3600"
    return reponse
