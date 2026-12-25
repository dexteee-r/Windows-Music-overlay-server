"""Position de lecture et cohérence des rafraîchissements concurrents.

Aucune dépendance à Windows : de fausses sessions WinRT sont injectées.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from music_overlay import media
from music_overlay.config import ConfigStore
from music_overlay.media import NO_TRACK, MediaWatcher

LECTURE = media.PLAYBACK_STATUS_PLAYING
PAUSE = 5


def il_y_a(secondes: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=secondes)


class Lecteur:
    """Fausse session WinRT dont chaque valeur est pilotable."""

    def __init__(self, titre: str = "Titre", app_id: str = "lecteur.exe"):
        self.source_app_user_model_id = app_id
        self.titre = titre
        self.statut = LECTURE
        self.vitesse = 1.0
        self.publier(10, il_y_a(0))
        self.abonnements: dict[str, object] = {}

    def publier(self, position: float, date: datetime | None, duree: float = 200) -> None:
        self.timeline = SimpleNamespace(
            position=timedelta(seconds=position),
            end_time=timedelta(seconds=duree),
            last_updated_time=date,
        )

    async def try_get_media_properties_async(self):
        return SimpleNamespace(title=self.titre, artist="Artiste", album_title="", thumbnail=None)

    def get_playback_info(self):
        return SimpleNamespace(playback_status=self.statut, playback_rate=self.vitesse)

    def get_timeline_properties(self):
        return self.timeline

    def add_media_properties_changed(self, rappel):
        self.abonnements["proprietes"] = rappel
        return "proprietes"

    def add_playback_info_changed(self, rappel):
        self.abonnements["lecture"] = rappel
        return "lecture"

    def add_timeline_properties_changed(self, rappel):
        self.abonnements["position"] = rappel
        return "position"

    def remove_media_properties_changed(self, jeton):
        self.abonnements.pop(jeton, None)

    remove_playback_info_changed = remove_media_properties_changed
    remove_timeline_properties_changed = remove_media_properties_changed


class LecteurLent(Lecteur):
    """Lecteur dont les métadonnées n'arrivent que lorsqu'on ouvre la porte."""

    def __init__(self, titre: str = "Ancien", app_id: str = "lent.exe"):
        super().__init__(titre, app_id)
        self.porte = asyncio.Event()

    async def try_get_media_properties_async(self):
        proprietes = await super().try_get_media_properties_async()
        await self.porte.wait()
        return proprietes


@pytest.fixture
def watcher(store: ConfigStore) -> MediaWatcher:
    store.save_media_filter("all", [], [])
    return MediaWatcher(store)


@pytest.fixture
def horloge(monkeypatch: pytest.MonkeyPatch):
    """Horloge monotone pilotable, pour simuler le temps sans attendre."""
    temps = SimpleNamespace(valeur=1000.0)
    monkeypatch.setattr(media.time, "monotonic", lambda: temps.valeur)

    def avancer(secondes: float) -> None:
        temps.valeur += secondes

    return avancer


def lire(watcher: MediaWatcher, lecteur: Lecteur) -> int:
    watcher._session = lecteur
    asyncio.run(watcher._refresh_current_session())
    return watcher.current.position


class TestPosition:
    def test_l_age_de_la_mesure_est_compense(self, watcher: MediaWatcher):
        """Windows donne la position ET l'heure de sa mesure."""
        lecteur = Lecteur()
        lecteur.publier(10, il_y_a(60))
        assert lire(watcher, lecteur) == pytest.approx(70, abs=1)

    def test_une_relecture_ne_fait_pas_reculer_la_barre(self, watcher: MediaWatcher, horloge):
        """Regression : le filet de securite ramenait la barre en arriere."""
        lecteur = Lecteur()
        assert lire(watcher, lecteur) == 10
        for attendu in (15, 20, 25):
            horloge(5)
            assert lire(watcher, lecteur) == attendu

    def test_la_vitesse_de_lecture_est_prise_en_compte(self, watcher: MediaWatcher):
        lecteur = Lecteur()
        lecteur.vitesse = 2.0
        lecteur.publier(10, il_y_a(30))
        assert lire(watcher, lecteur) == pytest.approx(70, abs=1)

    def test_en_pause_l_age_est_ignore(self, watcher: MediaWatcher):
        lecteur = Lecteur()
        lecteur.statut = PAUSE
        lecteur.publier(10, il_y_a(60))
        assert lire(watcher, lecteur) == 10

    def test_pause_puis_reprise_sans_nouvelle_mesure(self, watcher: MediaWatcher, horloge):
        lecteur = Lecteur()
        lire(watcher, lecteur)
        horloge(20)
        lecteur.statut = PAUSE
        assert lire(watcher, lecteur) == 30
        horloge(100)
        lecteur.statut = LECTURE
        assert lire(watcher, lecteur) == 30
        horloge(5)
        assert watcher.current.position == 35

    def test_un_deplacement_dans_le_morceau_est_suivi(self, watcher: MediaWatcher, horloge):
        lecteur = Lecteur()
        lire(watcher, lecteur)
        horloge(5)
        lecteur.publier(120, il_y_a(0))
        assert lire(watcher, lecteur) == 120

    @pytest.mark.parametrize(
        "date",
        [
            None,
            datetime(1601, 1, 1, tzinfo=timezone.utc),
            datetime.now(timezone.utc) + timedelta(hours=2),
            datetime(2026, 1, 1),  # sans fuseau : comparaison impossible
        ],
        ids=["absente", "1601", "future", "sans-fuseau"],
    )
    def test_une_date_inutilisable_est_ignoree(self, watcher: MediaWatcher, date):
        lecteur = Lecteur()
        lecteur.publier(10, date)
        assert lire(watcher, lecteur) == 10

    def test_nouveau_morceau_avec_ancienne_mesure(self, watcher: MediaWatcher, horloge):
        """Le titre change avant la position : on repart de zero."""
        lecteur = Lecteur()
        lire(watcher, lecteur)
        horloge(170)
        lecteur.titre = "Morceau suivant"
        assert lire(watcher, lecteur) == 0
        horloge(4)
        assert lire(watcher, lecteur) == 4

    def test_la_position_ne_depasse_pas_la_duree(self, watcher: MediaWatcher, horloge):
        lecteur = Lecteur()
        lire(watcher, lecteur)
        horloge(10_000)
        assert lire(watcher, lecteur) == 200


class TestConcurrence:
    def test_lecteur_ferme_pendant_une_lecture(self, watcher: MediaWatcher):
        """Regression : le morceau du lecteur ferme restait affiche."""

        async def scenario() -> None:
            lent = LecteurLent()
            watcher._session = lent
            tache = asyncio.create_task(watcher._refresh_current_session())
            await asyncio.sleep(0)
            await watcher._attach_session(None)
            lent.porte.set()
            await tache

        asyncio.run(scenario())
        assert watcher.current == NO_TRACK

    def test_changement_de_lecteur_pendant_une_lecture(self, watcher: MediaWatcher):
        async def scenario() -> None:
            lent = LecteurLent()
            watcher._session = lent
            premiere = asyncio.create_task(watcher._refresh_current_session())
            await asyncio.sleep(0)
            seconde = asyncio.create_task(watcher._attach_session(Lecteur("Nouveau")))
            await asyncio.sleep(0)
            lent.porte.set()
            await asyncio.gather(premiere, seconde)

        asyncio.run(scenario())
        assert watcher.current.title == "Nouveau"

    def test_changement_de_titre_pendant_une_lecture(self, watcher: MediaWatcher):
        """La lecture la plus lente ne doit pas ecraser la plus recente."""

        class PremiereLectureLente(LecteurLent):
            """Seul le premier appel attend la porte ; les suivants sont immediats."""

            appels = 0

            async def try_get_media_properties_async(self):
                self.appels += 1
                if self.appels == 1:
                    return await super().try_get_media_properties_async()
                return await Lecteur.try_get_media_properties_async(self)

        async def scenario() -> None:
            lent = PremiereLectureLente()
            watcher._session = lent
            premiere = asyncio.create_task(watcher._refresh_current_session())
            await asyncio.sleep(0.01)
            lent.titre = "Recent"
            seconde = asyncio.create_task(watcher._refresh_current_session())
            await asyncio.sleep(0.01)
            lent.porte.set()
            await asyncio.gather(premiere, seconde)

        asyncio.run(scenario())
        assert watcher.current.title == "Recent"

    def test_un_lecteur_bloque_ne_gele_pas_la_suite(
        self, watcher: MediaWatcher, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(media, "WINRT_TIMEOUT", 0.05, raising=False)

        async def scenario() -> None:
            watcher._session = LecteurLent()  # la porte ne s'ouvre jamais
            await asyncio.wait_for(watcher._refresh_current_session(), timeout=2)
            await watcher._attach_session(Lecteur("Nouveau"))

        asyncio.run(scenario())
        assert watcher.current.title == "Nouveau"

    def test_redemarrage_apres_un_arret_en_pleine_lecture(
        self, watcher: MediaWatcher, monkeypatch: pytest.MonkeyPatch
    ):
        """Un arret brutal ne doit pas laisser le watcher bloque."""
        import time

        session = {"courante": None}

        class Manager:
            @staticmethod
            async def request_async():
                if session["courante"] is None:
                    session["courante"] = LecteurLent()
                return Manager()

            def get_current_session(self):
                return session["courante"]

            def add_current_session_changed(self, _rappel):
                return "jeton"

            def remove_current_session_changed(self, _jeton):
                pass

            add_sessions_changed = add_current_session_changed
            remove_sessions_changed = remove_current_session_changed

        monkeypatch.setattr(media, "MediaManager", Manager)
        monkeypatch.setattr(media, "WINRT_AVAILABLE", True)
        watcher.start()
        time.sleep(0.2)
        watcher.stop()

        session["courante"] = Lecteur("Apres redemarrage")
        watcher.start()
        limite = time.time() + 3
        while time.time() < limite and watcher.current == NO_TRACK:
            time.sleep(0.02)
        titre = watcher.current.title
        watcher.stop()
        assert titre == "Apres redemarrage"


class TestEvenements:
    def test_l_evenement_windows_force_la_relecture_de_la_pochette(
        self, watcher: MediaWatcher, monkeypatch: pytest.MonkeyPatch
    ):
        """Complete la regression ed60aef : le branchement lui-meme est verifie."""
        lectures: list[int] = []

        async def _fausse_lecture(_proprietes):
            lectures.append(1)
            return f"pochette-{len(lectures)}"

        monkeypatch.setattr(media, "_read_thumbnail", _fausse_lecture)

        async def scenario() -> None:
            watcher._loop = asyncio.get_running_loop()
            lecteur = Lecteur()
            await watcher._attach_session(lecteur)
            for evenement in ("lecture", "position", "proprietes"):
                lecteur.abonnements[evenement](lecteur, None)
                await asyncio.sleep(0.02)

        asyncio.run(scenario())
        assert watcher.current.thumbnail == "pochette-2", "seul « proprietes » doit relire l'image"
