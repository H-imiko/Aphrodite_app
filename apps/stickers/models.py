from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import models


def stockage_prive():
    return FileSystemStorage(location=settings.PRIVATE_MEDIA_ROOT)


class PackStickers(models.Model):
    """Un pack de stickers (30 stickers au plus), privé ou vendu en boutique.

    La vente passe par un article de la boutique (Item, catégorie stickers) :
    l'achat, l'inventaire, les signalements et la modération sont ainsi les
    mêmes que pour le reste de la boutique.
    """

    class Source(models.TextChoices):
        TELEGRAM = "telegram", "Telegram"
        WASTICKERS = "wastickers", ".wastickers"
        ZIP = "zip", "ZIP"

    proprietaire = models.ForeignKey(settings.AUTH_USER_MODEL,
                                     on_delete=models.CASCADE,
                                     related_name="packs_stickers")
    nom = models.CharField(max_length=60)
    prix_cubis = models.PositiveIntegerField(default=0)
    source_url = models.CharField(max_length=500, blank=True)
    type_source = models.CharField(max_length=12, choices=Source.choices)
    # Fichier .wastickers prêt à ouvrir avec une application de stickers.
    fichier = models.FileField(upload_to="stickers/packs/",
                               storage=stockage_prive, blank=True)
    item = models.OneToOneField("shop.Item", null=True, blank=True,
                                on_delete=models.SET_NULL,
                                related_name="pack_stickers")
    date_creation = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date_creation"]

    def __str__(self):
        return self.nom

    @property
    def est_publie(self):
        return bool(self.item_id and self.item.est_actif)


class Sticker(models.Model):
    pack = models.ForeignKey(PackStickers, on_delete=models.CASCADE,
                             related_name="stickers")
    ordre = models.PositiveSmallIntegerField()
    image = models.FileField(upload_to="stickers/images/",
                             storage=stockage_prive)

    class Meta:
        ordering = ["ordre"]
        constraints = [
            models.UniqueConstraint(fields=["pack", "ordre"],
                                    name="unique_sticker_ordre_par_pack")
        ]

    def __str__(self):
        return f"{self.pack.nom} #{self.ordre}"
