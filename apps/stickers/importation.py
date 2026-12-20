"""Téléchargement et conversion des packs de stickers.

Sources acceptées : lien de pack Telegram public (API Bot), fichier
.wastickers et archive ZIP. Chaque sticker est converti en WebP 512 x 512
(100 Ko maximum en statique, 500 Ko en animé) pour WhatsApp.

Règles de sécurité :
- seuls les liens http(s) vers un hôte public sont ouverts (pas d'adresse
  privée, pas de port exotique, redirections revérifiées) ;
- les tailles sont plafonnées avant et pendant la lecture ;
- le jeton du bot Telegram n'apparaît jamais dans un message d'erreur.
"""
import io
import ipaddress
import json
import os
import re
import socket
import tempfile
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from PIL import Image

TAILLE_STICKER = 512
POIDS_STATIQUE_MAX = 100 * 1024
POIDS_ANIME_MAX = 500 * 1024
NOM_MAX = 60
DELAI = 20
OCTETS_JSON_MAX = 2 * 1024 * 1024
OCTETS_STICKER_TELEGRAM_MAX = 5 * 1024 * 1024
OCTETS_ZIP_MAX = 80 * 1024 * 1024
ENTREES_ZIP_MAX = 600
TELEGRAM_HOTE = "api.telegram.org"

MOTIF_TELEGRAM = re.compile(
    r"^https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)"
    r"/addstickers/([A-Za-z0-9_]{1,64})/?(?:\?[^#]*)?$", re.I)

MESSAGE_LIEN = (
    "Lien non reconnu. Colle un lien Telegram (t.me/addstickers/...), "
    "un fichier .wastickers ou un ZIP.")


class ErreurImport(Exception):
    """Erreur lisible par le membre, affichée telle quelle dans le formulaire."""


def normaliser_lien(lien):
    lien = (lien or "").strip()
    if lien and "://" not in lien:
        lien = "https://" + lien
    return lien


def analyser_lien(lien):
    """Renvoie (type, valeur) : ('telegram', nom) ou ('zip'/'wastickers', url)."""
    lien = normaliser_lien(lien)
    trouve = MOTIF_TELEGRAM.match(lien)
    if trouve:
        return "telegram", trouve.group(1)
    parsed = urlparse(lien)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ErreurImport(MESSAGE_LIEN)
    chemin = parsed.path.lower()
    if chemin.endswith(".wastickers"):
        return "wastickers", lien
    if chemin.endswith(".zip"):
        return "zip", lien
    raise ErreurImport(MESSAGE_LIEN)


def _verifier_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ErreurImport("Adresse non autorisée.")
    if parsed.username or parsed.password:
        raise ErreurImport("Adresse non autorisée.")
    try:
        port = parsed.port
    except ValueError:
        raise ErreurImport("Adresse non autorisée.")
    if port not in (None, 80, 443):
        raise ErreurImport("Adresse non autorisée.")
    try:
        infos = socket.getaddrinfo(
            parsed.hostname, port or (443 if parsed.scheme == "https" else 80),
            proto=socket.IPPROTO_TCP)
    except OSError:
        raise ErreurImport("Le site du lien est introuvable.")
    for info in infos:
        try:
            adresse = ipaddress.ip_address(info[4][0])
        except ValueError:
            raise ErreurImport("Adresse non autorisée.")
        if (adresse.is_private or adresse.is_loopback or adresse.is_link_local
                or adresse.is_reserved or adresse.is_multicast
                or adresse.is_unspecified):
            raise ErreurImport("Adresse non autorisée.")


class _RedirectionSure(HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _verifier_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _lire_url(url, limite, message_echec):
    requete = Request(url, headers={"User-Agent": "Aphrodite/1.0 (stickers)"})
    try:
        with build_opener(_RedirectionSure()).open(requete, timeout=DELAI) as rep:
            donnees = rep.read(limite + 1)
    except ErreurImport:
        raise
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        raise ErreurImport(message_echec)
    if len(donnees) > limite:
        raise ErreurImport("Le fichier est trop lourd ({} Mo maximum).".format(
            limite // (1024 * 1024)))
    return donnees


def _telecharger(url, limite):
    _verifier_url(url)
    return _lire_url(
        url, limite,
        "Le lien n'a pas pu être téléchargé. Vérifie le lien et réessaie.")


def _jeton_telegram():
    jeton = (getattr(settings, "TELEGRAM_BOT_TOKEN", "") or "").strip()
    if not jeton:
        raise ErreurImport(
            "Le téléchargement Telegram n'est pas configuré : un "
            "administrateur doit ajouter TELEGRAM_BOT_TOKEN.")
    return jeton


def _appel_telegram(methode, params=None):
    """Appelle une méthode de l'API Bot et renvoie le champ « result »."""
    jeton = _jeton_telegram()
    url = f"https://{TELEGRAM_HOTE}/bot{jeton}/{methode}"
    if params:
        url += "?" + urlencode(params)
    requete = Request(url, headers={"User-Agent": "Aphrodite/1.0"})
    contenu = None
    try:
        with build_opener().open(requete, timeout=DELAI) as rep:
            contenu = rep.read(OCTETS_JSON_MAX + 1)
    except HTTPError as e:
        try:
            contenu = e.read(OCTETS_JSON_MAX + 1)
        except Exception:
            contenu = None
    except (URLError, TimeoutError, OSError, ValueError):
        raise ErreurImport(
            "Telegram n'a pas répondu. Vérifie ta connexion et réessaie.")
    if not contenu or len(contenu) > OCTETS_JSON_MAX:
        raise ErreurImport("Telegram n'a pas répondu correctement.")
    try:
        reponse = json.loads(contenu.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ErreurImport("Réponse illisible de Telegram.")
    if not isinstance(reponse, dict) or not reponse.get("ok"):
        raise ErreurImport(
            "Pack Telegram introuvable ou privé. Vérifie le lien.")
    return reponse.get("result") or {}


def _fichier_telegram(chemin):
    jeton = _jeton_telegram()
    url = f"https://{TELEGRAM_HOTE}/file/bot{jeton}/{chemin}"
    return _lire_url(
        url, OCTETS_STICKER_TELEGRAM_MAX,
        "Un sticker Telegram n'a pas pu être téléchargé.")


def _nom_propre(nom, defaut="Pack de stickers"):
    nom = re.sub(r"\s+", " ", str(nom or "")).strip()
    nom = "".join(c for c in nom if c.isprintable())
    return nom[:NOM_MAX] or defaut


def _sur_canevas(image, taille=TAILLE_STICKER):
    image = image.convert("RGBA")
    image.thumbnail((taille, taille), Image.LANCZOS)
    canevas = Image.new("RGBA", (taille, taille), (0, 0, 0, 0))
    canevas.paste(image, ((taille - image.width) // 2,
                          (taille - image.height) // 2), image)
    return canevas


def _statique_vers_webp(image):
    canevas = _sur_canevas(image)
    for qualite in range(90, 4, -5):
        tampon = io.BytesIO()
        canevas.save(tampon, "WEBP", quality=qualite, method=4)
        if len(tampon.getvalue()) <= POIDS_STATIQUE_MAX:
            return tampon.getvalue()
    raise ErreurImport("Un des stickers dépasse 100 Ko même compressé.")


def _anime_vers_webp(image):
    nb_images = getattr(image, "n_frames", 1)
    if nb_images <= 1:
        return _statique_vers_webp(image)
    images, durees, total = [], [], 0
    for i in range(min(nb_images, 300)):
        image.seek(i)
        images.append(_sur_canevas(image.copy()))
        duree = image.info.get("duration", 100) or 100
        duree = max(10, min(500, int(duree)))
        durees.append(duree)
        total += duree
    if total > 10000:
        echelle = 10000 / total
        durees = [max(8, int(d * echelle)) for d in durees]
    for qualite in range(85, 4, -5):
        tampon = io.BytesIO()
        images[0].save(tampon, "WEBP", save_all=True,
                       append_images=images[1:], duration=durees, loop=0,
                       quality=qualite, method=4)
        if len(tampon.getvalue()) <= POIDS_ANIME_MAX:
            return tampon.getvalue()
    raise ErreurImport("Un des stickers animés dépasse 500 Ko même compressé.")


def _tgs_vers_webp(donnees):
    """Convertit un sticker animé Telegram (.tgs, Lottie compressé) en WebP."""
    chemin = None
    animation = None
    try:
        from rlottie_python import LottieAnimation
        with tempfile.NamedTemporaryFile(suffix=".tgs", delete=False) as f:
            f.write(donnees)
            chemin = f.name
        animation = LottieAnimation.from_tgs(chemin)
        nb_images = animation.lottie_animation_get_totalframe()
        images_par_seconde = animation.lottie_animation_get_framerate() or 30
        if nb_images <= 1:
            raise ErreurImport("Un des stickers animés est illisible.")
        pas = max(1, int(round(images_par_seconde / 25)))
        maximum = int(10 * images_par_seconde / pas)
        images, durees = [], []
        i = 0
        while i < nb_images and len(images) < maximum:
            image = animation.render_pillow_frame(
                frame_num=i, width=TAILLE_STICKER, height=TAILLE_STICKER)
            images.append(image.convert("RGBA"))
            durees.append(max(10, min(500,
                        int(round(1000 * pas / images_par_seconde)))))
            i += pas
        if not images:
            raise ErreurImport("Un des stickers animés est illisible.")
        if len(images) == 1:
            return _statique_vers_webp(images[0])
        for qualite in range(80, 4, -5):
            tampon = io.BytesIO()
            images[0].save(tampon, "WEBP", save_all=True,
                           append_images=images[1:], duration=durees, loop=0,
                           quality=qualite, method=4)
            if len(tampon.getvalue()) <= POIDS_ANIME_MAX:
                return tampon.getvalue()
        raise ErreurImport(
            "Un des stickers animés dépasse 500 Ko même compressé.")
    except ErreurImport:
        raise
    except Exception:
        raise ErreurImport(
            "Un des stickers animés Telegram n'a pas pu être converti.")
    finally:
        if animation is not None:
            try:
                animation.lottie_animation_destroy()
            except Exception:
                pass
        if chemin:
            try:
                os.unlink(chemin)
            except OSError:
                pass


def _image_vers_webp(donnees):
    try:
        image = Image.open(io.BytesIO(donnees))
        image.load()
    except Exception:
        raise ErreurImport("Un des stickers n'est pas une image lisible.")
    try:
        if getattr(image, "is_animated", False):
            return _anime_vers_webp(image)
        return _statique_vers_webp(image)
    except ErreurImport:
        raise
    except Exception:
        raise ErreurImport(
            "Un des stickers n'a pas pu être converti au format WhatsApp.")


def _maximum_import():
    return int(getattr(settings, "STICKERS_MAX_IMPORT", 300))


def importer_telegram(nom_set):
    resultat = _appel_telegram("getStickerSet", {"name": nom_set})
    stickers = resultat.get("stickers") or []
    if not stickers:
        raise ErreurImport("Ce pack Telegram est vide ou introuvable.")
    if len(stickers) > _maximum_import():
        raise ErreurImport(
            f"Ce pack contient {len(stickers)} stickers : la limite est de "
            f"{_maximum_import()} par import.")
    titre = resultat.get("title") or nom_set
    webps = []
    for sticker in stickers:
        if sticker.get("is_video"):
            raise ErreurImport(
                "Ce pack Telegram contient des stickers vidéo, pas encore "
                "pris en charge.")
        info = _appel_telegram("getFile", {"file_id": sticker.get("file_id", "")})
        chemin = info.get("file_path")
        if not chemin:
            raise ErreurImport("Un sticker Telegram n'a pas pu être téléchargé.")
        donnees = _fichier_telegram(chemin)
        if sticker.get("is_animated"):
            webps.append(_tgs_vers_webp(donnees))
        else:
            webps.append(_image_vers_webp(donnees))
    return titre, "telegram", webps


def _extension_image(nom):
    return os.path.splitext(nom)[1].lower() in (
        ".webp", ".png", ".jpg", ".jpeg", ".gif")


def _nom_technique(nom):
    base = nom.rsplit("/", 1)[-1].lower()
    tige = os.path.splitext(base)[0]
    return tige in ("tray", "cover", "icon", "thumbnail", "author",
                    "title") or tige.startswith(("tray_", "cover_"))


def _cle_tri(nom):
    morceaux = re.split(r"(\d+)", nom.lower())
    return [(0, int(p)) if p.isdigit() else (1, p) for p in morceaux]


def importer_archive(donnees, nom_defaut=""):
    """Lit un .wastickers ou un ZIP et renvoie (nom, type non défini, webps)."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(donnees))
    except zipfile.BadZipFile:
        raise ErreurImport(
            "Ce fichier n'est pas une archive .wastickers ou ZIP valide.")
    with archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        if len(infos) > ENTREES_ZIP_MAX:
            raise ErreurImport("Cette archive contient trop de fichiers.")
        if sum(i.file_size for i in infos) > OCTETS_ZIP_MAX:
            raise ErreurImport(
                "Cette archive est trop lourde une fois décompressée.")
        manifeste = None
        for info in infos:
            base = info.filename.rsplit("/", 1)[-1].lower()
            if base == "contents.json" or base.endswith(".wasticker"):
                try:
                    manifeste = json.loads(
                        archive.read(info).decode("utf-8-sig"))
                except Exception:
                    manifeste = None
                if manifeste is not None:
                    break
        nom_pack, fichiers = None, []
        if isinstance(manifeste, dict):
            packs = manifeste.get("sticker_packs")
            if isinstance(packs, list):
                for paquet in packs:
                    if not isinstance(paquet, dict):
                        continue
                    nom_pack = nom_pack or paquet.get("name")
                    for sticker in paquet.get("stickers") or []:
                        if isinstance(sticker, dict) and sticker.get("image_file"):
                            fichiers.append(sticker["image_file"])
        if not fichiers:
            for info in infos:
                if info.filename.rsplit("/", 1)[-1].lower() == "title.txt":
                    try:
                        nom_pack = nom_pack or archive.read(info).decode(
                            "utf-8", "replace").strip()
                    except Exception:
                        pass
            fichiers = [i.filename for i in infos
                        if _extension_image(i.filename)
                        and not _nom_technique(i.filename)]
            fichiers.sort(key=_cle_tri)
        if not fichiers:
            raise ErreurImport("Aucun sticker trouvé dans ce fichier.")
        if len(fichiers) > _maximum_import():
            raise ErreurImport(
                f"Ce pack contient {len(fichiers)} stickers : la limite est "
                f"de {_maximum_import()} par import.")
        index = {}
        for info in infos:
            index.setdefault(info.filename.lower(), info.filename)
            index.setdefault(info.filename.rsplit("/", 1)[-1].lower(),
                             info.filename)
        webps = []
        for fichier in fichiers:
            cle = str(fichier).replace("\\", "/").lstrip("/")
            vrai = (index.get(cle.lower())
                    or index.get(cle.rsplit("/", 1)[-1].lower()))
            if vrai is None:
                raise ErreurImport(
                    f"Le sticker « {cle} » annoncé par le pack est absent "
                    "de l'archive.")
            try:
                contenu = archive.read(vrai)
            except Exception:
                raise ErreurImport("Un des stickers n'a pas pu être lu.")
            webps.append(_image_vers_webp(contenu))
        nom = _nom_propre(nom_pack or nom_defaut, "Pack de stickers")
        return nom, webps


def importer_depuis_lien(lien):
    """Renvoie (nom proposé, type de source, stickers WebP, lien propre)."""
    type_source, valeur = analyser_lien(lien)
    lien_propre = normaliser_lien(lien)
    if type_source == "telegram":
        titre, _, webps = importer_telegram(valeur)
        return _nom_propre(titre, valeur), "telegram", webps, lien_propre
    limite = int(getattr(settings, "STICKERS_TAILLE_MAX_SOURCE",
                         40 * 1024 * 1024))
    donnees = _telecharger(valeur, limite)
    nom_defaut = os.path.splitext(os.path.basename(urlparse(valeur).path))[0]
    nom, webps = importer_archive(donnees, nom_defaut)
    return nom, type_source, webps, lien_propre
