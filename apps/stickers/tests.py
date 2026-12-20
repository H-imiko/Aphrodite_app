import gzip
import io
import json
import shutil
import tempfile
import zipfile
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from apps.accounts.models import User
from apps.inventory.models import InventoryItem
from apps.shop.models import Item
from .importation import (
    ErreurImport, _telecharger, _verifier_url, analyser_lien,
    importer_archive, importer_telegram,
)
from .models import PackStickers
from .services import (
    ErreurPack, enregistrer_pack, enregistrer_packs, publier_pack,
)

MDP = "MotDePasse!2026"


def png(couleur=(200, 80, 140), taille=64):
    image = Image.new("RGBA", (taille, taille), (0, 0, 0, 0))
    for x in range(taille // 4, taille * 3 // 4):
        for y in range(taille // 4, taille * 3 // 4):
            image.putpixel((x, y), couleur + (255,))
    tampon = io.BytesIO()
    image.save(tampon, "PNG")
    return tampon.getvalue()


def webp_sticker(couleur=(200, 80, 140)):
    from .importation import _image_vers_webp
    return _image_vers_webp(png(couleur))


def zip_octets(fichiers):
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as archive:
        for nom, contenu in fichiers.items():
            archive.writestr(nom, contenu)
    return tampon.getvalue()


def webm_alpha():
    """Petit sticker vidéo Telegram : WebM VP9 avec transparence."""
    import av
    taille = 128
    tampon = io.BytesIO()
    with av.open(tampon, mode="w", format="webm") as conteneur:
        flux = conteneur.add_stream("libvpx-vp9", rate=10)
        flux.codec_context.width = taille
        flux.codec_context.height = taille
        flux.codec_context.pix_fmt = "yuva420p"
        flux.codec_context.options = {"lossless": "1"}
        for n in range(3):
            image = Image.new("RGBA", (taille, taille), (0, 0, 0, 0))
            for x in range(40 + n * 8, 88 + n * 8):
                for y in range(40, 88):
                    image.putpixel((x, y), (220, 40, 40, 255))
            cadre = av.VideoFrame(taille, taille, "rgba")
            cadre.planes[0].update(image.tobytes())
            cadre.pts = n
            yuv = cadre.reformat(format="yuva420p", width=taille,
                                 height=taille)
            for paquet in flux.encode(yuv):
                conteneur.mux(paquet)
        for paquet in flux.encode():
            conteneur.mux(paquet)
    return tampon.getvalue()


def tgs_minimal():
    lottie = {
        "v": "5.5.2", "fr": 30, "ip": 0, "op": 30, "w": 512, "h": 512,
        "nm": "s", "ddd": 0, "assets": [],
        "layers": [{
            "ddd": 0, "ind": 1, "ty": 4, "nm": "r", "sr": 1,
            "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0},
                   "p": {"a": 0, "k": [256, 256, 0]},
                   "a": {"a": 0, "k": [0, 0, 0]},
                   "s": {"a": 0, "k": [100, 100, 100]}},
            "ao": 0, "shapes": [{"ty": "gr", "it": [
                {"ty": "rc", "d": 1, "s": {"a": 0, "k": [200, 200]},
                 "p": {"a": 0, "k": [0, 0]}, "r": {"a": 0, "k": 20}},
                {"ty": "fl", "c": {"a": 0, "k": [1, 0.4, 0.6, 1]},
                 "o": {"a": 0, "k": 100}}], "nm": "g"}],
            "ip": 0, "op": 30, "st": 0, "bm": 0,
        }],
    }
    return gzip.compress(json.dumps(lottie).encode())


def compte(email, solde=0, **extra):
    utilisateur = User.objects.create_user(
        email=email, password=MDP, pseudo_whatsapp=email.split("@")[0],
        **extra)
    if solde:
        User.objects.filter(pk=utilisateur.pk).update(solde_cubis=solde)
        utilisateur.refresh_from_db()
    return utilisateur


class MediaTemporaireMixin:
    def setUp(self):
        super().setUp()
        self.media_tmp = tempfile.mkdtemp(prefix="stickers-test-")
        self.addCleanup(shutil.rmtree, self.media_tmp, True)
        self.override = override_settings(PRIVATE_MEDIA_ROOT=self.media_tmp)
        self.override.enable()
        self.addCleanup(self.override.disable)


class ImportArchiveTests(MediaTemporaireMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.membre = compte("membre@test.cg")

    def test_zip_sans_manifeste_cree_un_pack_prive(self):
        contenu = zip_octets({
            "a.png": png((200, 80, 140)),
            "b.png": png((80, 200, 140)),
            "lisezmoi.txt": b"bonjour",
        })

        nom, webps = importer_archive(contenu, "Mon Pack")
        packs = enregistrer_packs(self.membre, nom, webps,
                                  "https://exemple.com/mon-pack.zip", "zip")

        self.assertEqual(len(packs), 1)
        pack = packs[0]
        self.assertEqual(pack.nom, "Mon Pack")
        self.assertEqual(pack.stickers.count(), 2)
        self.assertIsNone(pack.item)
        self.assertFalse(pack.est_publie)
        for sticker in pack.stickers.all():
            image = Image.open(sticker.image.open("rb"))
            self.assertEqual(image.size, (512, 512))
            self.assertEqual(image.format, "WEBP")
        with pack.fichier.open("rb") as fichier:
            archive = zipfile.ZipFile(io.BytesIO(fichier.read()))
        noms = set(archive.namelist())
        self.assertTrue({"title.txt", "author.txt", "tray.png",
                         "contents.json", "sticker_01.webp",
                         "sticker_02.webp"} <= noms)
        self.assertEqual(archive.read("title.txt").decode(), "Mon Pack")

    def test_120_stickers_donnent_4_packs_de_30(self):
        fichiers = {f"s{i:03d}.png": png((i % 255, 80, 140))
                    for i in range(1, 121)}
        nom, webps = importer_archive(zip_octets(fichiers), "Base")

        packs = enregistrer_packs(self.membre, nom, webps,
                                  "https://exemple.com/p.zip", "zip")

        self.assertEqual([p.nom for p in packs],
                         ["Base (1/4)", "Base (2/4)", "Base (3/4)",
                          "Base (4/4)"])
        self.assertEqual([p.stickers.count() for p in packs],
                         [30, 30, 30, 30])

    def test_moins_de_30_stickers_un_seul_pack_sans_numero(self):
        fichiers = {f"s{i:02d}.png": png() for i in range(12)}
        nom, webps = importer_archive(zip_octets(fichiers), "Doux")

        packs = enregistrer_packs(self.membre, nom, webps,
                                  "https://exemple.com/p.zip", "zip")

        self.assertEqual([p.nom for p in packs], ["Doux"])
        self.assertEqual(packs[0].stickers.count(), 12)

    def test_wastickers_manifeste_respecte_l_ordre_et_ignore_le_tray(self):
        manifeste = {"sticker_packs": [{
            "identifier": "demo",
            "name": "Pack Démo",
            "publisher": "Test",
            "stickers": [{"image_file": "b.webp"},
                         {"image_file": "a.webp"}],
            "tray_image_file": "tray.png",
        }]}
        contenu = zip_octets({
            "contents.json": json.dumps(manifeste).encode(),
            "tray.png": png((1, 2, 3)),
            "a.webp": webp_sticker((10, 20, 30)),
            "b.webp": webp_sticker((40, 50, 60)),
            "zzz.png": png((99, 99, 99)),
        })

        nom, webps = importer_archive(contenu, "ignoré")

        self.assertEqual(nom, "Pack Démo")
        self.assertEqual(len(webps), 2)
        premier = Image.open(io.BytesIO(webps[0])).convert("RGB")
        pixel = premier.getpixel((256, 256))
        for obtenu, attendu in zip(pixel, (40, 50, 60)):
            self.assertAlmostEqual(obtenu, attendu, delta=3)

    def test_wastickers_historique_titre_et_cover_ignores(self):
        contenu = zip_octets({
            "title.txt": "Mon titre".encode(),
            "author.txt": b"Auteur",
            "cover.png": png((1, 1, 1)),
            "1700000001.png": png((10, 20, 30)),
            "1700000002.png": png((40, 50, 60)),
        })

        nom, webps = importer_archive(contenu, "défaut")

        self.assertEqual(nom, "Mon titre")
        self.assertEqual(len(webps), 2)

    def test_archive_sans_sticker_refusee(self):
        with self.assertRaisesMessage(ErreurImport, "Aucun sticker"):
            importer_archive(zip_octets({"lisezmoi.txt": b"x"}), "vide")

    def test_fichier_qui_n_est_pas_un_zip_refuse(self):
        with self.assertRaisesMessage(ErreurImport, "archive"):
            importer_archive(b"pas un zip", "x")

    def test_image_illisible_refusee(self):
        contenu = zip_octets({"a.png": b"pas une image"})
        with self.assertRaisesMessage(ErreurImport, "image lisible"):
            importer_archive(contenu, "x")

    @override_settings(STICKERS_MAX_IMPORT=5)
    def test_trop_de_stickers_refuse(self):
        fichiers = {f"s{i}.png": png() for i in range(6)}
        with self.assertRaisesMessage(ErreurImport, "limite est de 5"):
            importer_archive(zip_octets(fichiers), "x")

    def test_liens_reconnus_et_refuses(self):
        self.assertEqual(analyser_lien("t.me/addstickers/MonPack"),
                         ("telegram", "MonPack"))
        self.assertEqual(
            analyser_lien("https://t.me/addstickers/MonPack/?x=1"),
            ("telegram", "MonPack"))
        self.assertEqual(
            analyser_lien("https://exemple.com/a.WASTICKERS?dl=1")[0],
            "wastickers")
        self.assertEqual(
            analyser_lien("https://exemple.com/a.zip")[0], "zip")
        for mauvais in ("https://exemple.com/page.html", "ftp://x/a.zip",
                        "https://t.me/canal/MonPack"):
            with self.assertRaises(ErreurImport):
                analyser_lien(mauvais)

    def test_adresses_privees_refusees(self):
        for url in ("http://127.0.0.1/a.zip",
                    "http://10.0.0.5/a.zip",
                    "http://exemple.com:8080/a.zip",
                    "http://user:mdp@exemple.com/a.zip"):
            with self.assertRaisesMessage(ErreurImport, "non autorisée"):
                _verifier_url(url)

    def test_telechargement_adresse_privee_refuse_sans_reseau(self):
        with self.assertRaisesMessage(ErreurImport, "non autorisée"):
            _telecharger("http://127.0.0.1/a.zip", 1024)


class TelegramTests(MediaTemporaireMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.membre = compte("membre@test.cg")

    def _reponses(self, nb, anime=False, video=False):
        appels = {}

        def appel(methode, params=None):
            appels[methode] = appels.get(methode, 0) + 1
            if methode == "getStickerSet":
                return {
                    "title": "Pack Telegram",
                    "stickers": [{"file_id": f"f{i}",
                                  "is_animated": anime,
                                  "is_video": video}
                                 for i in range(nb)],
                }
            if methode == "getFile":
                return {"file_path": f"stickers/{params['file_id']}.bin"}
            raise AssertionError(methode)

        def fichier(chemin):
            if video:
                return webm_alpha()
            return tgs_minimal() if anime else png((20, 200, 90))

        return appel, fichier, appels

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_statique_importe(self):
        appel, fichier, appels = self._reponses(3)
        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel), \
                patch("apps.stickers.importation._fichier_telegram",
                      side_effect=fichier):
            titre, source, webps = importer_telegram("MonPack")

        self.assertEqual((titre, source), ("Pack Telegram", "telegram"))
        self.assertEqual(len(webps), 3)
        self.assertEqual(appels["getStickerSet"], 1)
        self.assertEqual(appels["getFile"], 3)
        self.assertEqual(Image.open(io.BytesIO(webps[0])).format, "WEBP")

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_decoupe_par_30(self):
        appel, fichier, _ = self._reponses(61)
        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel), \
                patch("apps.stickers.importation._fichier_telegram",
                      side_effect=fichier):
            titre, _, webps = importer_telegram("MonPack")

        packs = enregistrer_packs(self.membre, titre, webps,
                                  "https://t.me/addstickers/MonPack",
                                  "telegram")

        self.assertEqual([p.nom for p in packs],
                         ["Pack Telegram (1/3)", "Pack Telegram (2/3)",
                          "Pack Telegram (3/3)"])
        self.assertEqual([p.stickers.count() for p in packs], [30, 30, 1])

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_anime_converti_en_webp(self):
        appel, fichier, _ = self._reponses(1, anime=True)
        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel), \
                patch("apps.stickers.importation._fichier_telegram",
                      side_effect=fichier):
            _, _, webps = importer_telegram("MonPack")

        image = Image.open(io.BytesIO(webps[0]))
        self.assertEqual(image.format, "WEBP")
        self.assertEqual(image.size, (512, 512))
        self.assertTrue(image.is_animated)
        image.seek(0)
        self.assertEqual(image.convert("RGBA").getpixel((10, 10))[3], 0)

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_video_converti_en_webp_anime(self):
        appel, fichier, _ = self._reponses(1, video=True)
        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel), \
                patch("apps.stickers.importation._fichier_telegram",
                      side_effect=fichier):
            _, _, webps = importer_telegram("MonPack")

        image = Image.open(io.BytesIO(webps[0]))
        self.assertEqual(image.format, "WEBP")
        self.assertEqual(image.size, (512, 512))
        self.assertTrue(image.is_animated)
        self.assertGreaterEqual(image.n_frames, 2)
        image.seek(0)
        frame = image.convert("RGBA")
        self.assertEqual(frame.getpixel((10, 10))[3], 0)
        centre = frame.getpixel((256, 256))
        self.assertGreater(centre[3], 240)
        self.assertGreater(centre[0], 180)

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_video_illisible_message_clair(self):
        appel, _, _ = self._reponses(1, video=True)
        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel), \
                patch("apps.stickers.importation._fichier_telegram",
                      return_value=b"\x1a\x45\xdf\xa3pas une video"):
            with self.assertRaisesMessage(ErreurImport, "vidéo"):
                importer_telegram("MonPack")

    def test_zip_avec_webm_converti(self):
        contenu = zip_octets({"a.webm": webm_alpha(),
                              "b.png": png((80, 200, 140))})
        _, webps = importer_archive(contenu, "Mon Pack")
        self.assertEqual(len(webps), 2)
        image = Image.open(io.BytesIO(webps[0]))
        self.assertEqual(image.format, "WEBP")
        self.assertTrue(image.is_animated)

    @override_settings(TELEGRAM_BOT_TOKEN="")
    def test_pack_telegram_sans_jeton_message_clair(self):
        with self.assertRaisesMessage(ErreurImport, "TELEGRAM_BOT_TOKEN"):
            importer_telegram("MonPack")

    @override_settings(TELEGRAM_BOT_TOKEN="jeton-de-test")
    def test_pack_telegram_introuvable(self):
        def appel(methode, params=None):
            raise ErreurImport("Pack Telegram introuvable ou privé.")

        with patch("apps.stickers.importation._appel_telegram",
                   side_effect=appel):
            with self.assertRaisesMessage(ErreurImport, "introuvable"):
                importer_telegram("MonPack")


class VuesStickersTests(MediaTemporaireMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.vendeur = compte("vendeur@test.cg")  # pas Créateur validé
        self.acheteur = compte("acheteur@test.cg", solde=100)
        self.autre = compte("autre@test.cg")
        self.divinite = compte("divinite@test.cg", est_divinite=True)
        self.pack = enregistrer_packs(
            self.vendeur, "Pack Rose",
            [webp_sticker(), webp_sticker((20, 200, 90))],
            "https://exemple.com/rose.zip", "zip")[0]

    def _publier(self, prix=35, nom="Pack Rose"):
        enregistrer_pack(self.pack, nom, prix)
        publier_pack(self.pack)
        self.pack.refresh_from_db()

    def _acheter(self):
        # Pas de bonus de connexion : le solde reste exact pour le test.
        User.objects.filter(pk=self.acheteur.pk).update(
            derniere_connexion_bonus=timezone.localdate())
        self.acheteur.refresh_from_db()
        self.client.force_login(self.acheteur)
        return self.client.post(
            reverse("acheter", args=[self.pack.item_id]),
            {"prix": self.pack.prix_cubis})

    def test_import_necessite_connexion(self):
        reponse = self.client.get(reverse("importer_pack"))
        self.assertEqual(reponse.status_code, 302)
        self.assertIn(reverse("connexion"), reponse["Location"])

    def test_import_zip_par_le_formulaire(self):
        self.client.force_login(self.vendeur)
        webps = [webp_sticker()] * 3
        with patch("apps.stickers.views.importer_depuis_lien",
                   return_value=("Depuis le web", "zip", webps,
                                 "https://exemple.com/a.zip")):
            reponse = self.client.post(reverse("importer_pack"),
                                       {"url": "https://exemple.com/a.zip"})
        pack = PackStickers.objects.exclude(pk=self.pack.pk).get()
        self.assertRedirects(reponse, reverse("pack_detail", args=[pack.pk]))
        self.assertEqual(pack.nom, "Depuis le web")
        self.assertEqual(pack.stickers.count(), 3)
        self.assertEqual(pack.type_source, "zip")

    def test_import_decoupe_redirige_vers_mes_packs(self):
        self.client.force_login(self.vendeur)
        with patch("apps.stickers.views.importer_depuis_lien",
                   return_value=("Long", "zip", [webp_sticker()] * 61,
                                 "https://exemple.com/a.zip")):
            reponse = self.client.post(reverse("importer_pack"),
                                       {"url": "https://exemple.com/a.zip"})
        self.assertRedirects(reponse, reverse("mes_packs"))
        self.assertEqual(
            PackStickers.objects.filter(proprietaire=self.vendeur,
                                        nom__startswith="Long (").count(), 3)

    def test_import_erreur_affichee_sans_pack(self):
        self.client.force_login(self.vendeur)
        with patch("apps.stickers.views.importer_depuis_lien",
                   side_effect=ErreurImport("Pack Telegram introuvable.")):
            reponse = self.client.post(reverse("importer_pack"),
                                       {"url": "https://t.me/addstickers/X"})
        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "Pack Telegram introuvable.")
        self.assertEqual(PackStickers.objects.count(), 1)

    def test_lien_invalide_refuse_par_le_formulaire(self):
        self.client.force_login(self.vendeur)
        reponse = self.client.post(reverse("importer_pack"),
                                   {"url": "https://exemple.com/page.html"})
        self.assertContains(reponse, "Lien non reconnu")
        self.assertEqual(PackStickers.objects.count(), 1)

    def test_publier_sans_prix_refuse(self):
        self.client.force_login(self.vendeur)
        reponse = self.client.post(reverse("pack_publier", args=[self.pack.pk]),
                                   follow=True)
        self.assertContains(reponse, "Fixe un prix")
        self.pack.refresh_from_db()
        self.assertIsNone(self.pack.item_id)

    def test_vente_libre_puis_article_affiche_tous_les_stickers(self):
        self._publier(prix=35, nom="Pack Renommé")
        self.assertEqual(self.pack.item.categorie, "stickers")
        self.assertEqual(self.pack.item.prix_cubis, 35)
        self.assertEqual(self.pack.item.titre, "Pack Renommé")
        self.assertTrue(self.pack.item.est_actif)

        self.client.force_login(self.autre)
        reponse = self.client.get(reverse("article", args=[self.pack.item_id]))
        self.assertEqual(reponse.status_code, 200)
        for sticker in self.pack.stickers.all():
            self.assertContains(
                reponse, reverse("sticker_image", args=[sticker.pk]))
        self.assertContains(reponse, "Tous les stickers sont visibles")
        self.assertNotContains(
            reponse, reverse("pack_telecharger", args=[self.pack.pk]))
        boutique = self.client.get(reverse("boutique") + "?categorie=stickers")
        self.assertContains(boutique, "Pack Renommé")

    def test_achat_donne_le_telechargement_whatsapp(self):
        self._publier()
        reponse = self._acheter()
        self.assertEqual(reponse.status_code, 302)
        self.assertTrue(InventoryItem.objects.filter(
            proprietaire=self.acheteur, item_id=self.pack.item_id).exists())
        self.acheteur.refresh_from_db()
        self.vendeur.refresh_from_db()
        self.assertEqual(self.acheteur.solde_cubis, 65)
        self.assertEqual(self.vendeur.solde_cubis, 35)

        article = self.client.get(reverse("article", args=[self.pack.item_id]))
        self.assertContains(
            article, reverse("pack_telecharger", args=[self.pack.pk]))
        telechargement = self.client.get(
            reverse("pack_telecharger", args=[self.pack.pk]))
        self.assertEqual(telechargement.status_code, 200)
        self.assertIn("attachment", telechargement["Content-Disposition"])
        self.assertIn(".wastickers", telechargement["Content-Disposition"])
        contenu = b"".join(telechargement.streaming_content)
        archive = zipfile.ZipFile(io.BytesIO(contenu))
        self.assertEqual(sum(1 for n in archive.namelist()
                             if n.startswith("sticker_")), 2)
        image = self.client.get(
            reverse("sticker_image", args=[self.pack.stickers.first().pk]))
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/webp")

    def test_non_acheteur_ne_peut_pas_telecharger(self):
        self._publier()
        self.client.force_login(self.autre)
        reponse = self.client.get(
            reverse("pack_telecharger", args=[self.pack.pk]))
        self.assertEqual(reponse.status_code, 403)

    def test_pack_prive_invisible_pour_les_autres(self):
        self.client.force_login(self.autre)
        self.assertEqual(self.client.get(
            reverse("pack_detail", args=[self.pack.pk])).status_code, 404)
        self.assertEqual(self.client.get(
            reverse("pack_telecharger", args=[self.pack.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse(
            "sticker_image", args=[self.pack.stickers.first().pk])
        ).status_code, 404)

    def test_pack_publie_renvoie_vers_l_article(self):
        self._publier()
        self.client.force_login(self.autre)
        reponse = self.client.get(reverse("pack_detail", args=[self.pack.pk]))
        self.assertRedirects(reponse,
                             reverse("article", args=[self.pack.item_id]))

    def test_depublier_garde_l_acces_des_acheteurs(self):
        self._publier()
        self._acheter()
        self.client.force_login(self.vendeur)
        self.client.post(reverse("pack_depublier", args=[self.pack.pk]))
        self.pack.refresh_from_db()
        self.assertFalse(self.pack.item.est_actif)

        self.client.force_login(self.acheteur)
        self.assertEqual(self.client.get(
            reverse("pack_telecharger", args=[self.pack.pk])).status_code, 200)
        self.assertEqual(self.client.get(
            reverse("pack_detail", args=[self.pack.pk])).status_code, 200)

        self.client.force_login(self.autre)
        self.assertEqual(self.client.get(
            reverse("article", args=[self.pack.item_id])).status_code, 404)

    def test_renommer_met_a_jour_l_article(self):
        self._publier(prix=35, nom="Ancien")
        self.client.force_login(self.vendeur)
        reponse = self.client.post(
            reverse("pack_enregistrer", args=[self.pack.pk]),
            {"nom": "Nouveau nom", "prix_cubis": 50})
        self.assertRedirects(reponse, reverse("pack_detail",
                                              args=[self.pack.pk]))
        self.pack.refresh_from_db()
        self.pack.item.refresh_from_db()
        self.assertEqual(self.pack.nom, "Nouveau nom")
        self.assertEqual(self.pack.prix_cubis, 50)
        self.assertEqual(self.pack.item.titre, "Nouveau nom")
        self.assertEqual(self.pack.item.prix_cubis, 50)

    def test_un_autre_membre_ne_gere_pas_le_pack(self):
        self.client.force_login(self.autre)
        self.assertEqual(self.client.post(
            reverse("pack_publier", args=[self.pack.pk])).status_code, 404)
        self.assertEqual(self.client.post(
            reverse("pack_enregistrer", args=[self.pack.pk]),
            {"nom": "Vol", "prix_cubis": 1}).status_code, 404)
        self.assertEqual(self.client.get(
            reverse("pack_supprimer", args=[self.pack.pk])).status_code, 404)
        self.pack.refresh_from_db()
        self.assertEqual(self.pack.nom, "Pack Rose")

    def test_supprimer_sans_vente(self):
        self._publier()
        item_id = self.pack.item_id
        self.client.force_login(self.vendeur)
        reponse = self.client.post(
            reverse("pack_supprimer", args=[self.pack.pk]))
        self.assertRedirects(reponse, reverse("mes_packs"))
        self.assertFalse(PackStickers.objects.filter(pk=self.pack.pk).exists())
        self.assertFalse(Item.objects.filter(pk=item_id).exists())

    def test_supprimer_avec_vente_refuse(self):
        self._publier()
        self._acheter()
        self.client.force_login(self.vendeur)
        reponse = self.client.post(
            reverse("pack_supprimer", args=[self.pack.pk]))
        self.assertRedirects(reponse, reverse("pack_detail",
                                              args=[self.pack.pk]))
        self.assertTrue(PackStickers.objects.filter(pk=self.pack.pk).exists())
        confirmation = self.client.get(
            reverse("pack_supprimer", args=[self.pack.pk]))
        self.assertContains(confirmation, "ne peut pas être supprimé")

    def test_divinite_voit_et_telecharge_un_pack_prive(self):
        self.client.force_login(self.divinite)
        self.assertEqual(self.client.get(
            reverse("pack_detail", args=[self.pack.pk])).status_code, 200)
        self.assertEqual(self.client.get(
            reverse("pack_telecharger", args=[self.pack.pk])).status_code, 200)

    def test_telechargement_et_image_exigent_la_connexion(self):
        for nom, args in (("pack_telecharger", [self.pack.pk]),
                          ("sticker_image",
                           [self.pack.stickers.first().pk])):
            reponse = self.client.get(reverse(nom, args=args))
            self.assertEqual(reponse.status_code, 302)
            self.assertIn(reverse("connexion"), reponse["Location"])

    def test_mes_packs_et_page_pack_du_vendeur(self):
        self.client.force_login(self.vendeur)
        liste = self.client.get(reverse("mes_packs"))
        self.assertContains(liste, "Pack Rose")
        page = self.client.get(reverse("pack_detail", args=[self.pack.pk]))
        self.assertContains(page, "Gérer le pack")
        self.assertContains(page, "Publier dans la boutique")

    def test_publier_refuse_si_masque_par_la_moderation(self):
        self._publier()
        Item.objects.filter(pk=self.pack.item_id).update(est_actif=False,
                                                         masque_moderation=True)
        self.pack.refresh_from_db()
        with self.assertRaisesMessage(ErreurPack, "modération"):
            publier_pack(self.pack)

    def test_supprimer_un_pack_deja_vendu_refuse_par_le_service(self):
        self._publier()
        self._acheter()
        self.pack.refresh_from_db()
        with self.assertRaisesMessage(ErreurPack, "dépublie-le"):
            from .services import supprimer_pack
            supprimer_pack(self.pack)
