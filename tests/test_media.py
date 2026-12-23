"""Lecture de la session média : cache de pochette et filtrage.

Aucune dépendance à Windows : une fausse session WinRT est injectée dans le
``MediaWatcher``, et ``_read_thumbnail`` est remplacé.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from music_overlay import media
from music_overlay.config import ConfigStore
from music_overlay.media import NO_TRACK, MediaWatcher


class FakeProperties:
    """Métadonnées renvoyées par la fausse session."""

    def __init__(self, title: str, artist: str, album: str = ""):
        self.title = title
        self.artist = artist
        self.album_title = album
        self.thumbnail = object()  # la vraie valeur n'est jamais lue : _read_thumbnail est remplace


class FakePlayback:
    playback_status = media.PLAYBACK_STATUS_PLAYING
    playback_rate = 1.0


class FakeTimeline:
    position = timedelta(seconds=30)
    end_time = timedelta(seconds=180)


class FakeSession:
    """Session WinRT minimale, pilotable depuis les tests."""

    def __init__(self, app_id: str = "Spotify.exe"):
        self.source_app_user_model_id = app_id
        self.properties = FakeProperties("Titre", "Artiste", "Album")

    async def try_get_media_properties_async(self) -> FakeProperties:
        return self.properties

    def get_playback_info(self) -> FakePlayback:
        return FakePlayback()

    def get_timeline_properties(self) -> FakeTimeline:
        return FakeTimeline()


@pytest.fixture
def watcher(store: ConfigStore) -> MediaWatcher:
    store.save_media_filter("all", [], [])
    return MediaWatcher(store)


@pytest.fixture
def session(watcher: MediaWatcher) -> FakeSession:
    fake = FakeSession()
    watcher._session = fake
    return fake


@pytest.fixture
def pochettes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Remplace la lecture de pochette : une image différente à chaque appel."""
    lectures: list[str] = []

    async def _fausse_lecture(_properties: Any) -> str:
        lectures.append(f"pochette-{len(lectures) + 1}")
        return lectures[-1]

    monkeypatch.setattr(media, "_read_thumbnail", _fausse_lecture)
    return lectures


def rafraichir(watcher: MediaWatcher, *, force_thumbnail: bool = False) -> None:
    asyncio.run(watcher._refresh_current_session(force_thumbnail=force_thumbnail))


class TestCachePochette:
    def test_cache_utilise_quand_la_piste_ne_change_pas(
        self, watcher: MediaWatcher, session: FakeSession, pochettes: list[str]
    ):
        """Lecture/pause et progression ne doivent pas relire la pochette."""
        rafraichir(watcher)
        rafraichir(watcher)
        rafraichir(watcher)

        assert len(pochettes) == 1
        assert watcher.current.thumbnail == "pochette-1"

    def test_nouvelle_piste_relit_la_pochette(
        self, watcher: MediaWatcher, session: FakeSession, pochettes: list[str]
    ):
        rafraichir(watcher)
        session.properties = FakeProperties("Autre titre", "Autre artiste")
        rafraichir(watcher)

        assert watcher.current.thumbnail == "pochette-2"

    def test_forcage_relit_la_pochette_meme_a_cle_identique(
        self, watcher: MediaWatcher, session: FakeSession, pochettes: list[str]
    ):
        """Regression : pochette figee sur le morceau precedent (commit ed60aef).

        Certains lecteurs emettent MediaPropertiesChanged avec le nouveau
        titre deja en place mais une reference de pochette encore ancienne.
        Au rafraichissement suivant, la cle (titre, artiste, album) est
        identique : sans forcage, le cache renvoyait l'image perimee et la
        pochette restait figee jusqu'au changement de piste suivant.
        """
        rafraichir(watcher)
        assert watcher.current.thumbnail == "pochette-1"

        rafraichir(watcher, force_thumbnail=True)

        assert len(pochettes) == 2, "la pochette doit etre relue malgre la cle identique"
        assert watcher.current.thumbnail == "pochette-2"


class TestFiltre:
    def test_application_filtree_vide_la_piste(
        self, watcher: MediaWatcher, session: FakeSession, pochettes: list[str]
    ):
        rafraichir(watcher)
        assert watcher.current.title == "Titre"

        watcher._config.save_media_filter("whitelist", ["AutreApp.exe"], [])
        rafraichir(watcher)

        assert watcher.current == NO_TRACK

    def test_sans_session_rien_ne_change(self, watcher: MediaWatcher):
        rafraichir(watcher)
        assert watcher.current == NO_TRACK
