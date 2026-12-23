"""Fichiers modifiés à la main : un encodage inattendu ne doit rien bloquer."""

from __future__ import annotations

import json
from pathlib import Path

from music_overlay.config import ConfigStore
from music_overlay.skins import SkinRepository


def test_info_json_en_ansi_ne_bloque_pas_l_overlay(client, skins_dir: Path):
    (skins_dir / "neon_cyberpunk" / "info.json").write_bytes('{"name": "Été"}'.encode("cp1252"))
    for route in ("/", "/health", "/api/skins"):
        assert client.get(route).status_code == 200, route
    assert client.get("/api/skins").get_json()["count"] == 2


def test_skin_html_en_ansi_reste_affichable(repository: SkinRepository, skins_dir: Path):
    (skins_dir / "neon_cyberpunk" / "skin.html").write_bytes("<p>Été ok</p>".encode("cp1252"))
    assert "ok" in repository.read_html("neon_cyberpunk")


def test_active_skin_en_ansi(repository: SkinRepository):
    repository.active_skin_file.write_bytes('{"active_skin": "été"}'.encode("cp1252"))
    assert repository.active_id == "zen_minimalist"


def test_reglages_en_ansi_retombent_sur_les_defauts(config_dir: Path):
    (config_dir / "settings.json").write_bytes('{"_note": "é", "port": 50000}'.encode("cp1252"))
    assert ConfigStore(config_dir).settings.port == 49450


def test_reglages_enregistres_avec_le_bloc_notes(config_dir: Path):
    """Un BOM UTF-8 ne doit pas faire perdre les reglages."""
    (config_dir / "settings.json").write_text(json.dumps({"port": 50000}), encoding="utf-8-sig")
    assert ConfigStore(config_dir).settings.port == 50000
