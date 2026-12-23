"""Qui a le droit d'interroger le serveur local depuis un navigateur."""

from __future__ import annotations

import pytest

SITE = "https://site-etranger.example"


class TestSiteEtranger:
    @pytest.mark.parametrize("route", ["/api/current-track", "/api/sources", "/api/skins"])
    def test_lecture_refusee(self, client, route):
        response = client.get(route, headers={"Origin": SITE})
        assert response.status_code == 403
        assert "Access-Control-Allow-Origin" not in response.headers

    def test_changement_de_skin_par_une_balise_image(self, client):
        """Une balise <img> n'envoie pas d'Origin, mais bien Sec-Fetch-Site."""
        avant = client.get("/api/skins").get_json()["active_skin"]
        response = client.get(
            "/api/set-skin/neon_cyberpunk", headers={"Sec-Fetch-Site": "cross-site"}
        )
        assert response.status_code == 403
        assert client.get("/api/skins").get_json()["active_skin"] == avant

    def test_formulaire_refuse(self, client):
        response = client.post(
            "/api/set-skin", data={"skin_id": "neon_cyberpunk"}, headers={"Origin": SITE}
        )
        assert response.status_code == 403

    def test_origine_opaque_refusee(self, client):
        assert client.get("/api/current-track", headers={"Origin": "null"}).status_code == 403

    @pytest.mark.parametrize("route", ["/", "/health", "/api/current-track"])
    def test_nom_de_domaine_etranger_refuse(self, client, route):
        """DNS rebinding : un domaine externe qui pointe vers 127.0.0.1."""
        response = client.get(route, headers={"Host": "site-etranger.example:49450"})
        assert response.status_code == 403


class TestUsagesLegitimes:
    @pytest.mark.parametrize(
        "host", ["127.0.0.1:49450", "localhost:49450", "192.168.1.20:49450", "[::1]:49450"]
    )
    def test_acces_par_ip_ou_localhost(self, client, host):
        assert client.get("/api/current-track", headers={"Host": host}).status_code == 200

    def test_nom_de_la_machine(self, client, monkeypatch):
        monkeypatch.setattr("music_overlay.server.socket.gethostname", lambda: "PC-Stream")
        assert client.get("/", headers={"Host": "pc-stream:49450"}).status_code == 200

    def test_stream_deck_sans_en_tete_navigateur(self, client):
        assert client.get("/api/set-skin/neon_cyberpunk").status_code == 200

    def test_adresse_tapee_dans_le_navigateur(self, client):
        response = client.get("/api/current-track", headers={"Sec-Fetch-Site": "none"})
        assert response.status_code == 200

    def test_le_skin_lui_meme(self, client):
        response = client.post(
            "/api/set-skin/neon_cyberpunk",
            headers={
                "Host": "192.168.1.20:49450",
                "Origin": "http://192.168.1.20:49450",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert response.status_code == 200

    def test_page_de_developpement_locale(self, client):
        origine = "http://localhost:5173"
        response = client.get(
            "/api/current-track", headers={"Origin": origine, "Sec-Fetch-Site": "cross-site"}
        )
        assert response.status_code == 200
        assert response.headers["Access-Control-Allow-Origin"] == origine
