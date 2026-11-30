import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

BASE_DIR = Path(__file__).resolve().parent.parent

# Variables qui faussent la lecture des reglages : on les retire puis on pose
# celles du cas teste.
_VARIABLES = {
    "DJANGO_DEBUG",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_SECRET_KEY",
    "EMAIL_HOST",
}


class HotesAutorisesTests(SimpleTestCase):
    """DJANGO_ALLOWED_HOSTS ne doit pas couper l'acces local."""

    def _hotes(self, **env):
        """Lit ALLOWED_HOSTS dans un processus neuf, avec l'environnement voulu."""
        environnement = {c: v for c, v in os.environ.items()
                         if c not in _VARIABLES}
        environnement.update(env)
        sortie = subprocess.run(
            [sys.executable, "-c",
             "from config.settings import ALLOWED_HOSTS; "
             "print(','.join(ALLOWED_HOSTS))"],
            cwd=BASE_DIR, env=environnement, capture_output=True,
            text=True, check=True)
        return [hote for hote in sortie.stdout.strip().split(",") if hote]

    def test_ip_du_telephone_garde_localhost_joignable(self):
        hotes = self._hotes(DJANGO_DEBUG="1",
                            DJANGO_ALLOWED_HOSTS="192.168.1.20")
        self.assertIn("192.168.1.20", hotes)
        self.assertIn("127.0.0.1", hotes)
        self.assertIn("localhost", hotes)

    def test_production_n_ajoute_aucun_hote(self):
        hotes = self._hotes(
            DJANGO_DEBUG="0",
            DJANGO_ALLOWED_HOSTS="aphrodite.example.com",
            DJANGO_SECRET_KEY="cle-de-test-uniquement",
            EMAIL_HOST="smtp.example.com")
        self.assertEqual(hotes, ["aphrodite.example.com"])
