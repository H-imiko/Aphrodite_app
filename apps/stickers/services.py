import io
import json
import re
import zipfile
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image

from apps.shop.models import Item
from .models import PackStickers, Sticker

PAR_PACK = 30
NOM_MAX = 60
PRIX_MAX = 1_000_000


class ErreurPack(Exception):
    """Erreur lisible par le membre."""


def nom_lisible(nom, defaut="Pack de stickers"):
    nom = re.sub(r"\s+", " ", str(nom or "")).strip()
    nom = "".join(c for c in nom if c.isprintable())
    return nom[:NOM_MAX] or defaut


def nom_decoupe(base, numero, total):
    """« Nom (1/3) » quand un import est découpé en plusieurs packs."""
    if total <= 1:
        return base[:NOM_MAX]
    suffixe = f" ({numero}/{total})"
    return base[:NOM_MAX - len(suffixe)].rstrip() + suffixe


def nom_fichier(nom):
    propre = re.sub(r"[^A-Za-z0-9_-]+", "_", nom or "").strip("_")
    return propre[:50] or "pack"


def _est_anime(donnees):
    try:
        image = Image.open(io.BytesIO(donnees))
        return bool(getattr(image, "is_animated", False))
    except Exception:
        return False


def _tray_png(donnees):
    try:
        image = Image.open(io.BytesIO(donnees))
        image.seek(0)
        image = _sur_canevas(image, 96)
    except Exception:
        image = Image.new("RGBA", (96, 96), (0, 0, 0, 0))
    tampon = io.BytesIO()
    image.save(tampon, "PNG")
    return tampon.getvalue()


def _sur_canevas(image, taille):
    image = image.convert("RGBA")
    image.thumbnail((taille, taille), Image.LANCZOS)
    canevas = Image.new("RGBA", (taille, taille), (0, 0, 0, 0))
    canevas.paste(image, ((taille - image.width) // 2,
                          (taille - image.height) // 2), image)
    return canevas


def construire_wastickers(pack, stickers):
    """Construit le fichier .wastickers (ZIP) d'un pack.

    Le fichier contient à la fois le format historique de Sticker Maker
    (author.txt, title.txt, tray.png, stickers WebP) et le manifeste
    contents.json lu par les applications de stickers Android récentes.
    """
    stickers = list(stickers)
    if not stickers:
        raise ErreurPack("Ce pack est vide.")
    tampon = io.BytesIO()
    manifeste_stickers = []
    anime = False
    tray = None
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("author.txt", "Aphrodite")
        archive.writestr("title.txt", pack.nom)
        for numero, sticker in enumerate(stickers, 1):
            with sticker.image.open("rb") as fichier:
                donnees = fichier.read()
            nom = f"sticker_{numero:02d}.webp"
            archive.writestr(nom, donnees)
            manifeste_stickers.append({"image_file": nom,
                                       "emojis": ["\U0001F642"]})
            if numero == 1:
                tray = _tray_png(donnees)
                anime = _est_anime(donnees)
        archive.writestr("tray.png", tray)
        manifeste = {
            "sticker_packs": [{
                "identifier": f"aphrodite_{pack.pk}",
                "name": pack.nom,
                "publisher": "Aphrodite",
                "animated_sticker_pack": anime,
                "tray_image_file": "tray.png",
                "stickers": manifeste_stickers,
            }]
        }
        archive.writestr("contents.json",
                         json.dumps(manifeste, ensure_ascii=False))
    return tampon.getvalue()


def enregistrer_packs(proprietaire, nom, stickers, source_url, type_source):
    """Découpe les stickers par 30 et crée les packs (privés au départ)."""
    stickers = list(stickers)
    if not stickers:
        raise ErreurPack("Aucun sticker à enregistrer.")
    base = nom_lisible(nom)
    par_pack = int(getattr(settings, "STICKERS_PAR_PACK", PAR_PACK))
    lots = [stickers[i:i + par_pack]
            for i in range(0, len(stickers), par_pack)]
    packs = []
    with transaction.atomic():
        for numero, lot in enumerate(lots, 1):
            pack = PackStickers.objects.create(
                proprietaire=proprietaire,
                nom=nom_decoupe(base, numero, len(lots)),
                source_url=(source_url or "")[:500],
                type_source=type_source)
            for ordre, donnees in enumerate(lot, 1):
                sticker = Sticker(pack=pack, ordre=ordre)
                sticker.image.save(f"sticker_{uuid4().hex}.webp",
                                   ContentFile(donnees), save=True)
            stickers_pack = list(pack.stickers.all())
            pack.fichier.save(f"pack_{uuid4().hex}.wastickers",
                              ContentFile(construire_wastickers(
                                  pack, stickers_pack)),
                              save=True)
            packs.append(pack)
    return packs


def enregistrer_pack(pack, nom, prix_cubis):
    """Renomme le pack et met à jour son article s'il est publié."""
    nom = nom_lisible(nom)
    if prix_cubis < 0 or prix_cubis > PRIX_MAX:
        raise ErreurPack(f"Le prix doit être entre 0 et {PRIX_MAX} Cubis.")
    with transaction.atomic():
        pack.nom = nom
        pack.prix_cubis = prix_cubis
        pack.save(update_fields=["nom", "prix_cubis"])
        if pack.item_id:
            item = pack.item
            item.titre = nom
            item.prix_cubis = prix_cubis
            item.save(update_fields=["titre", "prix_cubis"])
    return pack


def publier_pack(pack):
    """Publie le pack dans la boutique (article stickers, vente libre)."""
    with transaction.atomic():
        pack = PackStickers.objects.select_for_update().select_related(
            "item", "proprietaire").get(pk=pack.pk)
        if pack.item_id and pack.item.masque_moderation:
            raise ErreurPack(
                "Ce pack a été masqué par la modération. Contacte une Divinité.")
        if pack.prix_cubis < 1:
            raise ErreurPack(
                "Fixe un prix d'au moins 1 Cubis avant de publier.")
        premier = pack.stickers.order_by("ordre").first()
        if premier is None:
            raise ErreurPack("Ce pack est vide.")
        if pack.item_id is None:
            item = Item(titre=pack.nom, description="", prix_cubis=pack.prix_cubis,
                        categorie=Item.Categorie.STICKERS,
                        createur=pack.proprietaire, est_officiel=False)
            with premier.image.open("rb") as fichier:
                contenu = fichier.read()
            item.image.save(f"pack_{uuid4().hex}.webp",
                            ContentFile(contenu), save=True)
            pack.item = item
            pack.save(update_fields=["item"])
        else:
            item = pack.item
            item.titre = pack.nom
            item.prix_cubis = pack.prix_cubis
            item.est_actif = True
            item.save(update_fields=["titre", "prix_cubis", "est_actif"])
    return pack


def depublier_pack(pack):
    with transaction.atomic():
        pack = PackStickers.objects.select_related("item").get(pk=pack.pk)
        if pack.item_id:
            pack.item.est_actif = False
            pack.item.save(update_fields=["est_actif"])
    return pack


def supprimer_pack(pack):
    """Supprime un pack invendu (les packs achetés sont seulement dépubliés)."""
    pack = PackStickers.objects.select_related("item").get(pk=pack.pk)
    item = pack.item
    if item_id_a_garder(item):
        raise ErreurPack(
            "Des membres ont acheté ce pack (ou il est signalé) : "
            "dépublie-le au lieu de le supprimer.")
    noms = [pack.fichier.name] if pack.fichier else []
    noms += [s.image.name for s in pack.stickers.all() if s.image]
    noms += [item.image.name] if item and item.image else []
    if item and item.apercu:
        noms.append(item.apercu.name)
    with transaction.atomic():
        if item:
            item.delete()
        pack.delete()
    from .models import stockage_prive
    panier = stockage_prive()
    for nom in noms:
        try:
            panier.delete(nom)
        except Exception:
            pass


def item_id_a_garder(item):
    if item is None:
        return False
    return item.possessions.exists() or item.signalements.exists()
