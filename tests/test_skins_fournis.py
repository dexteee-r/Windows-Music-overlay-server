"""Contrat respecté par les skins fournis, et script commun ``overlay.js``."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from music_overlay.skins import SkinRepository

RACINE = Path(__file__).resolve().parent.parent
SKINS = sorted((RACINE / "skins").glob("*/skin.html"))


@pytest.fixture(params=SKINS, ids=lambda chemin: chemin.parent.name)
def html(request) -> str:
    return request.param.read_text(encoding="utf-8")


def test_les_dix_skins_sont_la():
    assert len(SKINS) == 10


def test_se_masque_sans_musique(html: str):
    assert "has_track" in html


def test_charge_le_script_commun(html: str):
    assert '<script src="/static/overlay.js"></script>' in html


def test_efface_la_pochette_precedente(html: str):
    """`if (data.thumbnail && ...)` gardait l'image du morceau precedent."""
    assert not re.search(r"if \(data\.thumbnail &&|newImg !== ''", html)


def test_script_commun_servi(client):
    reponse = client.get("/static/overlay.js")
    assert reponse.status_code == 200
    assert "javascript" in reponse.content_type


class TestEtat:
    def test_contenu(self, client):
        etat = client.get("/api/state").get_json()
        assert set(etat) == {"has_track", "is_playing", "revision"}
        assert etat["has_track"] is False

    def test_revision_stable_puis_differente_apres_changement(self, client):
        avant = client.get("/api/state").get_json()["revision"]
        assert client.get("/api/state").get_json()["revision"] == avant
        client.post("/api/set-skin/neon_cyberpunk")
        assert client.get("/api/state").get_json()["revision"] != avant

    def test_revision_change_quand_le_skin_est_modifie(
        self, repository: SkinRepository, skins_dir: Path
    ):
        avant = repository.active_revision()
        fichier = skins_dir / "zen_minimalist" / "skin.html"
        os.utime(fichier, (0, fichier.stat().st_mtime + 10))
        assert repository.active_revision() != avant

    def test_aucun_skin(self, client, skins_dir: Path, repository: SkinRepository):
        for fichier in skins_dir.glob("*/skin.html"):
            fichier.unlink()
        repository.invalidate()
        assert client.get("/api/state").status_code == 200


class TestPolices:
    def test_aucun_site_externe(self, html: str):
        """Sans reponse de Google Fonts, le skin entier restait vide."""
        adresses = re.findall(r"(?:https?:)?//[\w-]+\.[\w.-]+", html)
        assert [a for a in adresses if "www.w3.org" not in a] == []

    def test_chaque_police_embarquee_utilisee_par_un_skin_est_chargee(self, html: str):
        css = (RACINE / "music_overlay" / "static" / "fonts.css").read_text(encoding="utf-8")
        embarquees = set(re.findall(r"font-family: '([^']+)'", css))
        assert len(embarquees) == 8
        if any(f"'{police}'" in html for police in embarquees):
            assert '<link rel="stylesheet" href="/static/fonts.css">' in html

    def test_fichiers_servis_et_licences_presentes(self, client):
        css = client.get("/static/fonts.css").get_data(as_text=True)
        fichiers = re.findall(r"url\('([^']+)'\)", css)
        assert len(fichiers) == 14
        for fichier in fichiers:
            assert client.get(f"/static/{fichier}").data[:4] == b"wOF2", fichier
            famille = re.sub(r"-latin(-ext)?\.woff2$", "", fichier)
            assert client.get(f"/static/{famille}-LICENSE.txt").status_code == 200, famille
