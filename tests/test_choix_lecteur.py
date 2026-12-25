"""Choix du lecteur quand plusieurs applications jouent, et lecteur bloqué.

Aucune dépendance à Windows : un faux gestionnaire de sessions est injecté.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from music_overlay import media
from music_overlay.config import ConfigStore
from music_overlay.media import MediaWatcher, display_name

LECTURE = media.PLAYBACK_STATUS_PLAYING
PAUSE = 5


class Session:
    def __init__(self, app_id: str, statut: int = LECTURE, titre: str | None = None):
        self.source_app_user_model_id = app_id
        self.statut = statut
        self.titre = app_id if titre is None else titre
        self.abonnements = 0
        self.rappels: list = []
        self.pannes_abonnement = 0

    async def try_get_media_properties_async(self):
        return SimpleNamespace(title=self.titre, artist="", album_title="", thumbnail=None)

    def get_playback_info(self):
        return SimpleNamespace(playback_status=self.statut, playback_rate=1.0)

    def get_timeline_properties(self):
        return SimpleNamespace(position=None, end_time=None, last_updated_time=None)

    def _abonner(self, rappel):
        if self.pannes_abonnement:
            self.pannes_abonnement -= 1
            raise OSError("abonnement refuse")
        self.abonnements += 1
        self.rappels.append(rappel)
        return self.abonnements

    def _desabonner(self, _jeton):
        self.abonnements -= 1

    add_media_properties_changed = add_playback_info_changed = _abonner
    add_timeline_properties_changed = _abonner
    remove_media_properties_changed = remove_playback_info_changed = _desabonner
    remove_timeline_properties_changed = _desabonner


class Gestionnaire:
    def __init__(self, *sessions: Session, courante: Session | None = None):
        self.sessions = list(sessions)
        self.courante = courante

    def get_sessions(self):
        return self.sessions

    def get_current_session(self):
        return self.courante


@pytest.fixture
def watcher(store: ConfigStore) -> MediaWatcher:
    store.save_media_filter("whitelist", ["musique.exe", "radio.exe"], [])
    return MediaWatcher(store)


def choisir(watcher: MediaWatcher, *sessions: Session, courante: Session | None = None) -> str:
    watcher._manager = Gestionnaire(*sessions, courante=courante)
    asyncio.run(watcher._select_session())
    return watcher.current.source_app


class TestChoix:
    def test_navigateur_bloque_ne_masque_pas_la_musique(self, watcher: MediaWatcher):
        """Windows designe le navigateur : la musique autorisee doit rester affichee."""
        navigateur = Session("navigateur.exe")
        musique = Session("musique.exe")
        assert choisir(watcher, navigateur, musique, courante=navigateur) == "musique.exe"
        assert watcher.blocked_app == ""

    def test_lecteur_qui_joue_prefere_a_celui_en_pause(self, watcher: MediaWatcher):
        pause = Session("musique.exe", PAUSE)
        joue = Session("radio.exe")
        assert choisir(watcher, pause, joue, courante=pause) == "radio.exe"

    def test_deux_lecteurs_jouent_celui_de_windows_gagne(self, watcher: MediaWatcher):
        a, b = Session("musique.exe"), Session("radio.exe")
        assert choisir(watcher, a, b, courante=b) == "radio.exe"
        assert choisir(watcher, a, b, courante=a) == "musique.exe"

    def test_sans_avis_de_windows_on_garde_le_lecteur_affiche(self, watcher: MediaWatcher):
        a, b = Session("musique.exe"), Session("radio.exe")
        navigateur = Session("navigateur.exe")
        choisir(watcher, a, b, courante=b)
        assert choisir(watcher, a, b, navigateur, courante=navigateur) == "radio.exe"

    def test_tout_en_pause_on_garde_le_lecteur_affiche(self, watcher: MediaWatcher):
        a, b = Session("musique.exe"), Session("radio.exe")
        choisir(watcher, a, b, courante=b)
        a.statut = b.statut = PAUSE
        assert choisir(watcher, a, b, courante=a) == "radio.exe"

    def test_lecteur_ferme_vide_l_affichage(self, watcher: MediaWatcher):
        musique = Session("musique.exe")
        assert choisir(watcher, musique) == "musique.exe"
        assert choisir(watcher) == ""
        assert watcher.current.has_track is False
        assert musique.abonnements == 0

    def test_lecteur_illisible_ignore(self, watcher: MediaWatcher):
        casse = Session("radio.exe")
        casse.get_playback_info = None
        assert choisir(watcher, casse, Session("musique.exe")) == "musique.exe"


class TestAbonnements:
    def test_meme_lecteur_pas_reabonne(self, watcher: MediaWatcher):
        musique = Session("musique.exe")
        choisir(watcher, musique)
        attache = []
        original = watcher._attach_session

        async def _espion(session):
            attache.append(session)
            await original(session)

        watcher._attach_session = _espion
        choisir(watcher, musique)
        assert attache == []
        assert musique.abonnements == 3

    def test_lecteur_relance_est_reabonne(self, watcher: MediaWatcher):
        """Meme identifiant, mais nouvelle session : l'ancienne n'emet plus rien."""
        ancienne, nouvelle = Session("musique.exe"), Session("musique.exe")
        choisir(watcher, ancienne)
        choisir(watcher, nouvelle)
        assert (ancienne.abonnements, nouvelle.abonnements) == (0, 3)

    def test_abonnement_echoue_puis_repare(self, watcher: MediaWatcher):
        musique = Session("musique.exe")
        musique.pannes_abonnement = 1
        assert choisir(watcher, musique) == "musique.exe"
        assert musique.abonnements < 3
        choisir(watcher, musique)
        assert musique.abonnements == 3

    def test_pause_bascule_aussitot_sur_un_autre_lecteur(self, watcher: MediaWatcher):
        a, b = Session("musique.exe"), Session("radio.exe")
        watcher._manager = Gestionnaire(a, b, courante=a)

        async def scenario() -> None:
            watcher._loop = asyncio.get_running_loop()
            await watcher._select_session()
            assert watcher.current.source_app == "musique.exe"
            a.statut = PAUSE
            evenement_lecture = a.rappels[1]
            evenement_lecture(a, None)
            await asyncio.sleep(0.05)

        asyncio.run(scenario())
        assert watcher.current.source_app == "radio.exe"


class TestLecteurBloque:
    def test_signale_quand_rien_d_autre_ne_joue(self, watcher: MediaWatcher):
        assert choisir(watcher, Session("Spotify.exe")) == ""
        assert watcher.blocked_app == "Spotify.exe"

    def test_pas_signale_en_pause(self, watcher: MediaWatcher):
        choisir(watcher, Session("Spotify.exe", PAUSE))
        assert watcher.blocked_app == ""

    def test_autoriser_l_affiche_et_efface_le_signalement(self, watcher: MediaWatcher):
        spotify = Session("Spotify.exe")
        choisir(watcher, spotify)
        watcher._config.allow_app("Spotify.exe")
        assert choisir(watcher, spotify) == "Spotify.exe"
        assert watcher.blocked_app == ""

    def test_arret_efface_le_signalement(self, watcher: MediaWatcher):
        choisir(watcher, Session("Spotify.exe"))
        watcher.stop()
        assert watcher.blocked_app == ""


class TestAutoriser:
    @pytest.mark.parametrize("mode", ["whitelist", "blacklist", "all"])
    def test_autorise_dans_tous_les_modes(self, store: ConfigStore, mode: str):
        store.save_media_filter(mode, [], ["SPOTIFY.exe", "autre.exe"])
        store.allow_app("Spotify.exe")
        store.reload()
        resultat = store.media_filter
        assert resultat.mode == mode
        assert resultat.allows("Spotify.exe")
        if mode != "whitelist":
            assert not resultat.allows("autre.exe")

    def test_spotify_du_site_officiel_autorise_par_defaut(self, store: ConfigStore):
        assert store.media_filter.allows("Spotify.exe")


class TestHasTrack:
    def test_vrai_avec_une_piste(self, watcher: MediaWatcher):
        choisir(watcher, Session("musique.exe"))
        assert watcher.current.to_dict()["has_track"] is True

    def test_session_vide_en_pause_n_est_pas_une_piste(self, watcher: MediaWatcher):
        choisir(watcher, Session("musique.exe", PAUSE, titre=""))
        assert watcher.current.has_track is False


def test_refresh_sans_surveillance_est_sans_effet(watcher: MediaWatcher):
    watcher.refresh()


@pytest.mark.parametrize(
    ("app_id", "attendu"),
    [
        ("Spotify.exe", "Spotify"),
        ("SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify", "Spotify"),
        ("AppleInc.AppleMusicWin_nzyj5cx40ttqa!App", "AppleMusicWin"),
        ("Brave", "Brave"),
        ("", ""),
    ],
)
def test_nom_affichable(app_id: str, attendu: str):
    assert display_name(app_id) == attendu
