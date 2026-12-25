"""Lecture de la session média Windows (API ``GlobalSystemMediaTransportControls``).

Le module s'importe même sans les paquets ``winrt`` : ``WINRT_AVAILABLE`` passe
simplement à ``False``. Cela permet de lancer les tests, la GUI et le
diagnostic sur une installation incomplète et d'afficher un message utile au
lieu d'un ``ImportError`` brut.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import Any

from .config import ConfigStore, MediaFilter

logger = logging.getLogger(__name__)

try:  # pragma: no cover - dépend de l'environnement Windows
    from winrt.windows.media.control import (
        GlobalSystemMediaTransportControlsSessionManager as MediaManager,
    )
    from winrt.windows.storage.streams import Buffer, DataReader, InputStreamOptions

    WINRT_AVAILABLE = True
    WINRT_ERROR: str | None = None
except ImportError as exc:  # pragma: no cover - dépend de l'environnement Windows
    MediaManager = None  # type: ignore[assignment]
    Buffer = DataReader = InputStreamOptions = None  # type: ignore[assignment]
    WINRT_AVAILABLE = False
    WINRT_ERROR = str(exc)

PLAYBACK_STATUS_PLAYING = 4

# Un lecteur qui ne repond plus ne doit pas geler les rafraichissements suivants.
WINRT_TIMEOUT = 5.0

# Au-dela, la date d'une mesure de position est consideree comme fantaisiste.
MAX_POSITION_AGE = 24 * 3600.0

# Un titre et sa position arrivent dans deux evenements separes. Une mesure plus
# recente que ce delai est supposee appartenir au nouveau morceau.
FRESH_TIMELINE_SECONDS = 3.0


@dataclass(frozen=True)
class Track:
    """Instantané de la piste en cours."""

    title: str = "No track playing"
    artist: str = "Unknown"
    album: str = ""
    thumbnail: str = ""
    is_playing: bool = False
    position: int = 0
    duration: int = 0
    source_app: str = ""
    has_track: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def key(self) -> tuple[str, str, str]:
        """Identité de la piste, utilisée pour le cache de pochette."""
        return (self.title, self.artist, self.album)


NO_TRACK = Track()


@dataclass
class MediaSource:
    """Application média détectée, qu'elle soit filtrée ou non."""

    app_id: str
    title: str = ""
    artist: str = ""
    is_playing: bool = False
    allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MediaUnavailableError(RuntimeError):
    """Les API média Windows ne sont pas utilisables."""


def display_name(app_id: str) -> str:
    """Nom lisible d'un identifiant d'application Windows.

    ``Spotify.exe`` devient ``Spotify``, et
    ``AppleInc.AppleMusicWin_nzyj5cx40ttqa!App`` devient ``AppleMusicWin``.
    """
    package, _, entry = app_id.partition("!")
    if entry and entry.lower() != "app":
        return entry
    if package.lower().endswith(".exe"):
        return package[:-4]
    return package.split("_")[0].rsplit(".", 1)[-1]


def _require_winrt() -> None:
    if not WINRT_AVAILABLE:
        raise MediaUnavailableError(
            "Les paquets winrt ne sont pas installes. "
            "Relancez scripts\\install.bat pour reparer l'installation."
        )


async def _read_thumbnail(properties: Any) -> str:
    """Encode la pochette en data-URI base64, ou chaîne vide si indisponible."""
    reference = getattr(properties, "thumbnail", None)
    if reference is None:
        return ""
    try:
        stream = await reference.open_read_async()
        buffer = Buffer(stream.size)
        await stream.read_async(buffer, buffer.capacity, InputStreamOptions.READ_AHEAD)
        reader = DataReader.from_buffer(buffer)
        payload = bytearray(buffer.length)
        reader.read_bytes(payload)
    except Exception as exc:
        logger.debug("Pochette illisible : %s", exc)
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")


def _seconds(value: Any) -> float:
    try:
        return float(value.total_seconds()) if value else 0.0
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _position_age(updated_at: Any) -> float:
    """Ancienneté d'une mesure de position, ou 0 si sa date est inutilisable.

    Certains lecteurs ne renseignent pas la date (Windows renvoie alors l'an
    1601) ou en donnent une dans le futur : mieux vaut l'ignorer que d'afficher
    une position absurde.
    """
    try:
        age = (datetime.now(timezone.utc) - updated_at).total_seconds()
    except (TypeError, OverflowError):
        return 0.0
    return age if 0.0 <= age <= MAX_POSITION_AGE else 0.0


class MediaWatcher:
    """Publie la piste courante à partir des évènements WinRT de la session média.

    Le thread est démarré/arrêté avec le serveur et fait tourner une boucle
    asyncio dédiée. Au lieu de sonder Windows en continu, on s'abonne aux
    évènements de la session (``MediaPropertiesChanged``, etc.) : le coût
    WinRT/NPSMSvc n'est payé que quand quelque chose change réellement, plus
    jamais à un rythme fixe. ``refresh_interval`` ne sert plus que de filet de
    sécurité (certains lecteurs ne déclenchent pas ces évènements de façon
    fiable) et de base au recalcul de la position pendant la lecture.

    ``current`` reste lisible à tout moment depuis n'importe quel thread.
    """

    def __init__(self, config: ConfigStore, on_error: Callable[[Exception], None] | None = None):
        self._config = config
        self._on_error = on_error
        self._lock = threading.Lock()
        self._track: Track = NO_TRACK
        self._thumbnail_cache: tuple[tuple[str, str, str] | None, str] = (None, "")
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: str | None = None
        self._blocked_app = ""

        # Etat interne au thread media-watcher uniquement (pas de verrou requis).
        self._loop: asyncio.AbstractEventLoop | None = None
        self._manager: Any = None
        self._session: Any = None
        self._session_tokens: list[Any] = []
        self._session_changed_token: Any = None
        self._sessions_changed_token: Any = None
        self._background_tasks: set[asyncio.Task[None]] = set()

        # Anchre pour interpoler la position de lecture sans repoller WinRT :
        # position = _position_anchor + ecoule_depuis_anchor * _playback_rate.
        self._position_anchor = 0.0
        self._position_anchor_time = 0.0
        self._playback_rate = 0.0
        self._duration = 0

        # Derniere mesure de position publiee par le lecteur, et quand on l'a vue.
        self._timeline: tuple[Any, Any, Any] | None = None
        self._timeline_seen_at = 0.0

        # Un seul rafraichissement a la fois ; les demandes recues entre-temps
        # sont fusionnees en un passage supplementaire.
        self._refreshing = False
        self._refresh_requested = False
        self._force_requested = False

    # ------------------------------------------------------------------
    # État
    # ------------------------------------------------------------------
    @property
    def current(self) -> Track:
        with self._lock:
            track = self._track
            if self._playback_rate == 0.0:
                return track
            position = self._clamped(self._estimated_position(time.monotonic()))
        if position == track.position:
            return track
        return replace(track, position=position)

    def _estimated_position(self, now: float) -> float:
        elapsed = now - self._position_anchor_time
        return self._position_anchor + elapsed * self._playback_rate

    def _clamped(self, position: float) -> int:
        return max(0, min(self._duration, int(position)))

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    @property
    def blocked_app(self) -> str:
        """Application en lecture que le filtre empêche de s'afficher, ou ``""``."""
        with self._lock:
            return self._blocked_app

    def refresh(self) -> None:
        """Réévalue tout de suite le lecteur affiché (filtre modifié)."""
        loop = self._loop
        if loop is None:
            return
        # La boucle peut se fermer entre les deux lignes, a l'arret du serveur.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(lambda: self._spawn(self._select_session()))

    # ------------------------------------------------------------------
    # Cycle de vie
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Démarre le thread de rafraîchissement (sans effet s'il tourne déjà)."""
        if self.running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="media-watcher", daemon=True)
        self._thread.start()
        logger.info("Surveillance media demarree")

    def stop(self, timeout: float = 3.0) -> None:
        """Demande l'arrêt du thread et attend sa fin."""
        self._stop_event.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
        with self._lock:
            self._track = NO_TRACK
            self._playback_rate = 0.0
            self._blocked_app = ""
        logger.info("Surveillance media arretee")

    # ------------------------------------------------------------------
    # Boucle interne
    # ------------------------------------------------------------------
    def _run(self) -> None:
        if not WINRT_AVAILABLE:
            message = "winrt indisponible : la piste en cours ne sera pas detectee"
            logger.error(message)
            with self._lock:
                self._last_error = message
            return

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            while not self._stop_event.is_set():
                # Un arret en pleine lecture abandonne la tache en cours : sans
                # cette remise a zero, plus aucun rafraichissement ne partirait.
                self._refreshing = False
                try:
                    loop.run_until_complete(self._setup())
                    loop.run_forever()
                except Exception as exc:
                    with self._lock:
                        self._last_error = str(exc)
                    logger.debug("Surveillance media interrompue : %s", exc)
                    if self._on_error is not None:
                        self._on_error(exc)
                    self._detach_session()
                    # `_setup()` a echoue avant tout abonnement (WinRT
                    # temporairement indisponible) : on retente au lieu de
                    # laisser le thread mourir definitivement.
                    self._stop_event.wait(self._config.settings.refresh_interval)
        finally:
            self._detach_session()
            for remover, token in (
                ("remove_current_session_changed", self._session_changed_token),
                ("remove_sessions_changed", self._sessions_changed_token),
            ):
                if self._manager is None or token is None:
                    continue
                try:
                    getattr(self._manager, remover)(token)
                except Exception as exc:
                    logger.debug("Desabonnement manager echoue : %s", exc)
            self._manager = None
            self._session_changed_token = None
            self._sessions_changed_token = None
            self._loop = None
            loop.close()

    async def _setup(self) -> None:
        self._manager = await MediaManager.request_async()
        self._session_changed_token = self._manager.add_current_session_changed(
            self._on_sessions_event
        )
        self._sessions_changed_token = self._manager.add_sessions_changed(self._on_sessions_event)
        await self._select_session()
        self._schedule_safety_tick()

    def _spawn(self, coro: Any) -> None:
        """Lance une coroutine en tâche de fond sans perdre sa référence.

        ``asyncio`` ne garantit pas qu'une tâche créée sans réference reste en
        vie jusqu'à son terme (RUF006) : on la garde dans un set le temps
        qu'elle s'exécute.
        """
        task = self._loop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # Multiplicateur appliqué a ``refresh_interval`` pour l'intervalle du
    # filet de securite. Les evenements WinRT font le travail reactif ; ce
    # tick ne sert qu'a rattraper un evenement manque ou un lecteur qui n'en
    # emet pas. Le decoupler ainsi de ``refresh_interval`` evite de retomber
    # dans un sondage continu au meme rythme que l'ancienne boucle.
    _SAFETY_TICK_FACTOR = 5.0
    _SAFETY_TICK_MIN = 2.0

    def _schedule_safety_tick(self) -> None:
        if self._stop_event.is_set() or self._loop is None:
            return
        delay = max(
            self._SAFETY_TICK_MIN, self._config.settings.refresh_interval * self._SAFETY_TICK_FACTOR
        )
        self._loop.call_later(delay, self._safety_tick)

    def _safety_tick(self) -> None:
        """Filet de sécurité : rattrape un évènement manqué ou un lecteur muet."""
        if self._stop_event.is_set() or self._loop is None:
            return
        self._spawn(self._select_session())
        self._schedule_safety_tick()

    def _choose_session(self) -> tuple[Any, str]:
        """Choisit le lecteur à afficher parmi tous ceux ouverts.

        Windows désigne une session « courante », mais ce peut être un
        navigateur que le filtre refuse : s'y limiter viderait l'overlay alors
        que la musique joue toujours. Ordre retenu, parmi les autorisés :
        ce qui joue avant ce qui est en pause ; puis, en lecture, l'avis de
        Windows avant le lecteur déjà affiché (l'inverse en pause, pour ne pas
        changer d'affichage sans raison).

        Returns:
            La session (ou ``None``) et l'application en lecture que le filtre
            écarte alors que rien d'autre ne joue (ou ``""``).
        """
        media_filter = self._config.media_filter
        preferred = getattr(self._manager.get_current_session(), "source_app_user_model_id", None)

        candidates: list[tuple[tuple[bool, int, int], Any]] = []
        blocked: list[str] = []
        for session in _all_sessions(self._manager):
            try:
                app_id = session.source_app_user_model_id or ""
                playing = session.get_playback_info().playback_status == PLAYBACK_STATUS_PLAYING
            except Exception as exc:  # lecteur en train de se fermer
                logger.debug("Session media illisible : %s", exc)
                continue
            if not media_filter.allows(app_id):
                if playing and app_id:
                    blocked.append(app_id)
                continue
            is_preferred, is_attached = app_id == preferred, session == self._session
            choices = (is_preferred, is_attached) if playing else (is_attached, is_preferred)
            candidates.append(((playing, *map(int, choices)), session))

        if not candidates:
            return None, blocked[0] if blocked else ""
        rank, session = max(candidates, key=lambda candidate: candidate[0])
        return session, blocked[0] if blocked and not rank[0] else ""

    async def _select_session(self) -> None:
        """Bascule sur le lecteur à afficher, ou relit celui qui l'est déjà."""
        if self._manager is None:
            await self._refresh_current_session()
            return
        try:
            chosen, blocked = self._choose_session()
        except Exception as exc:
            logger.debug("Choix du lecteur impossible : %s", exc)
            return

        with self._lock:
            newly_blocked = blocked and blocked != self._blocked_app
            self._blocked_app = blocked
        if newly_blocked:
            logger.info("%s joue, mais le filtre l'empeche de s'afficher", display_name(blocked))

        # Un abonnement incomplet (refus passager de Windows) est refait.
        complete = len(self._session_tokens) == 3
        if chosen is not None and chosen == self._session and complete:
            await self._refresh_current_session()
        elif chosen is not None or self._session is not None:
            await self._attach_session(chosen)

    # ------------------------------------------------------------------
    # Session courante : abonnement et lecture
    # ------------------------------------------------------------------
    def _on_sessions_event(self, sender: Any, args: Any) -> None:
        """Lecteur ouvert, fermé, désigné par Windows, mis en lecture ou en pause."""
        self.refresh()

    def _on_media_properties_changed(self, sender: Any, args: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        # `force_thumbnail=True` : cet evenement precis signifie que Windows a
        # rafraichi les proprietes (donc potentiellement la pochette). Sur
        # certaines apps, le titre/artiste se met a jour un instant avant que
        # la reference de pochette ne pointe vers la bonne image ; se fier a
        # l'egalite de la cle (titre, artiste, album) laisserait alors la
        # pochette du morceau precedent figee jusqu'au changement suivant.
        loop.call_soon_threadsafe(
            lambda: self._spawn(self._refresh_current_session(force_thumbnail=True))
        )

    def _on_session_event(self, sender: Any, args: Any) -> None:
        loop = self._loop
        if loop is None:
            return
        loop.call_soon_threadsafe(lambda: self._spawn(self._refresh_current_session()))

    def _detach_session(self) -> None:
        session = self._session
        if session is not None:
            removers = (
                (session.remove_media_properties_changed, self._session_tokens[0])
                if len(self._session_tokens) > 0
                else None,
                (session.remove_playback_info_changed, self._session_tokens[1])
                if len(self._session_tokens) > 1
                else None,
                (session.remove_timeline_properties_changed, self._session_tokens[2])
                if len(self._session_tokens) > 2
                else None,
            )
            for entry in removers:
                if entry is None:
                    continue
                remover, token = entry
                try:
                    remover(token)
                except Exception as exc:
                    logger.debug("Desabonnement session echoue : %s", exc)
        self._session = None
        self._session_tokens = []

    async def _attach_session(self, session: Any) -> None:
        self._detach_session()
        self._session = session
        self._timeline = None
        if session is None:
            with self._lock:
                self._track = NO_TRACK
                self._playback_rate = 0.0
                self._last_error = None
            return

        try:
            # Un par un : `_detach_session` retire ainsi ceux deja obtenus.
            for subscribe, callback in (
                (session.add_media_properties_changed, self._on_media_properties_changed),
                (session.add_playback_info_changed, self._on_sessions_event),
                (session.add_timeline_properties_changed, self._on_session_event),
            ):
                self._session_tokens.append(subscribe(callback))
        except Exception as exc:
            # La piste est lue quand meme ; le filet de securite retentera.
            logger.debug("Abonnement au lecteur echoue : %s", exc)
        await self._refresh_current_session(force_thumbnail=True)

    async def _refresh_current_session(self, force_thumbnail: bool = False) -> None:
        """Relit la session courante, un seul rafraîchissement à la fois.

        Deux lectures simultanées pouvaient se terminer dans le désordre et
        republier l'ancien morceau. Une demande reçue pendant une lecture est
        donc mémorisée, puis traitée juste après par la lecture en cours.
        """
        self._refresh_requested = True
        self._force_requested = self._force_requested or force_thumbnail
        if self._refreshing:
            return

        self._refreshing = True
        try:
            while self._refresh_requested:
                force = self._force_requested
                self._refresh_requested = self._force_requested = False
                await self._read_session(force)
        finally:
            self._refreshing = False

    async def _read_session(self, force_thumbnail: bool) -> None:
        session = self._session
        if session is None:
            return

        try:
            app_id = session.source_app_user_model_id or ""
            media_filter: MediaFilter = self._config.media_filter
            if not media_filter.allows(app_id):
                logger.debug("Application filtree : %s", app_id)
                self._timeline = None
                with self._lock:
                    self._track = NO_TRACK
                    self._playback_rate = 0.0
                    self._last_error = None
                return

            properties = await asyncio.wait_for(
                session.try_get_media_properties_async(), WINRT_TIMEOUT
            )
            if session is not self._session:
                return  # lecteur ferme ou remplace pendant l'attente
            playback = session.get_playback_info()
            timeline = session.get_timeline_properties()

            raw_title = getattr(properties, "title", "")
            title = raw_title or "Unknown Title"
            artist = getattr(properties, "artist", "") or "Unknown Artist"
            album = getattr(properties, "album_title", "") or ""
            key = (title, artist, album)

            cached_key, cached_thumbnail = self._thumbnail_cache
            if not force_thumbnail and cached_key == key:
                thumbnail = cached_thumbnail
            else:
                thumbnail = await asyncio.wait_for(_read_thumbnail(properties), WINRT_TIMEOUT)
                if session is not self._session:
                    return
                self._thumbnail_cache = (key, thumbnail)

            is_playing = getattr(playback, "playback_status", 0) == PLAYBACK_STATUS_PLAYING
            duration = int(_seconds(getattr(timeline, "end_time", None)))
            rate = (getattr(playback, "playback_rate", None) or 1.0) if is_playing else 0.0
            now = time.monotonic()
            position = self._resolve_position(timeline, key, rate, now)

            track = Track(
                title=title,
                artist=artist,
                album=album,
                thumbnail=thumbnail,
                is_playing=is_playing,
                position=max(0, min(duration, int(position))),
                duration=duration,
                source_app=app_id,
                # Un lecteur ouvert sans rien dedans publie une session vide.
                has_track=bool(raw_title) or is_playing,
            )
            with self._lock:
                self._track = track
                self._duration = duration
                self._position_anchor = position
                self._position_anchor_time = now
                self._playback_rate = rate
                self._last_error = None
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            logger.debug("Lecture media echouee : %s", exc)
            if self._on_error is not None:
                self._on_error(exc)

    def _resolve_position(
        self, timeline: Any, key: tuple[str, str, str], rate: float, now: float
    ) -> float:
        """Position actuelle, à partir de la dernière mesure du lecteur.

        Windows ne donne pas la position « maintenant » mais celle d'une mesure
        datée, que beaucoup de lecteurs ne renouvellent qu'en cas de pause ou de
        déplacement. Relire la même mesure ne doit donc pas ramener la barre en
        arrière : on poursuit alors l'estimation locale.
        """
        measured = getattr(timeline, "position", None)
        updated_at = getattr(timeline, "last_updated_time", None)
        end_time = getattr(timeline, "end_time", None)
        measure = (measured, updated_at, end_time)

        if measure == self._timeline:
            same_track = key == self._track.key
            if same_track or now - self._timeline_seen_at < FRESH_TIMELINE_SECONDS:
                return self._estimated_position(now)
            return 0.0  # nouveau morceau, mais mesure de l'ancien

        self._timeline = measure
        self._timeline_seen_at = now
        position = _seconds(measured)
        caught_up = position + _position_age(updated_at) * rate
        duration = _seconds(end_time)
        if duration and caught_up > duration:
            return position  # date incoherente avec la duree du morceau
        return caught_up


def _all_sessions(manager: Any) -> list[Any]:
    """Toutes les sessions média, avec repli sur la session courante.

    ``get_sessions()`` a besoin du paquet ``winrt-Windows.Foundation.Collections``
    (il retourne une collection WinRT). S'il manque, on se rabat sur la seule
    session active plutôt que d'échouer : l'utilisateur voit au moins
    l'application qu'il est en train d'écouter.
    """
    try:
        return list(manager.get_sessions())
    except (ModuleNotFoundError, AttributeError, OSError) as exc:
        logger.debug("Enumeration des sessions indisponible (%s), repli sur la session active", exc)
        session = manager.get_current_session()
        return [session] if session is not None else []


async def _collect_sources(media_filter: MediaFilter) -> list[MediaSource]:
    manager = await MediaManager.request_async()
    sources: list[MediaSource] = []
    seen: set[str] = set()

    for session in _all_sessions(manager):
        app_id = session.source_app_user_model_id or ""
        if not app_id or app_id in seen:
            continue
        seen.add(app_id)

        title = artist = ""
        try:
            properties = await session.try_get_media_properties_async()
            title = getattr(properties, "title", "") or ""
            artist = getattr(properties, "artist", "") or ""
        except Exception as exc:
            logger.debug("Metadonnees indisponibles pour %s : %s", app_id, exc)

        playing = False
        try:
            playing = session.get_playback_info().playback_status == PLAYBACK_STATUS_PLAYING
        except Exception as exc:
            logger.debug("Statut de lecture indisponible pour %s : %s", app_id, exc)

        sources.append(
            MediaSource(
                app_id=app_id,
                title=title,
                artist=artist,
                is_playing=playing,
                allowed=media_filter.allows(app_id),
            )
        )

    sources.sort(key=lambda source: (not source.is_playing, source.app_id.lower()))
    return sources


def list_sources(media_filter: MediaFilter) -> list[MediaSource]:
    """Liste toutes les applications média actives, filtre ignoré.

    C'est ce qui alimente le bouton « Détecter les applications » de la GUI :
    l'utilisateur n'a plus à aller lire un JSON pour trouver l'identifiant
    exact de Spotify ou d'Apple Music.

    Raises:
        MediaUnavailableError: si les paquets ``winrt`` manquent.
    """
    _require_winrt()
    return asyncio.run(_collect_sources(media_filter))
