"""Autotest de l'application compilée (``--smoke-test``).

Lancé par le workflow de release avant toute publication : les tests unitaires
tournent depuis les sources et simulent Windows, ils ne peuvent donc pas voir
qu'un module manque dans l'exécutable.

Rien n'est affiché ni écrit à côté de l'application : le résultat est le code de
retour, et le détail va dans le fichier ``MUSIC_OVERLAY_SMOKE_LOG`` s'il est
défini (un exécutable sans console n'a pas de sortie standard).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import traceback
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import __version__

LOG_VARIABLE = "MUSIC_OVERLAY_SMOKE_LOG"


def _check_media() -> str:
    from . import media

    if not media.WINRT_AVAILABLE:
        raise RuntimeError(f"winrt indisponible : {media.WINRT_ERROR}")

    async def _open() -> int:
        manager = await asyncio.wait_for(media.MediaManager.request_async(), 20)
        return len(list(manager.get_sessions()))

    try:
        # Dans un thread dedie, comme dans l'application : Windows refuse ces
        # appels depuis un thread deja initialise pour l'interface (COM).
        with ThreadPoolExecutor(max_workers=1) as pool:
            count = pool.submit(lambda: asyncio.run(_open())).result()
        return f"{count} session(s) media"
    except FileNotFoundError:
        raise  # fichier winrt oublie a la compilation
    except OSError as exc:
        # Windows a bien repondu, donc les modules sont charges : c'est la
        # machine (serveur de compilation) qui n'a pas de session media.
        return f"API Windows jointe, mais indisponible ici ({exc!r})"


def _check_interface() -> str:
    import pystray  # noqa: F401
    import win32com.client  # noqa: F401
    from PIL import ImageTk  # noqa: F401

    from .gui import assets, window  # noqa: F401

    assets.create_tray_image()
    return "modules charges"


def _check_server() -> str:
    from . import paths
    from .config import ConfigStore
    from .server import ServerRuntime, os_assigned_port
    from .skins import SkinRepository

    with tempfile.TemporaryDirectory() as folder:
        store = ConfigStore(Path(folder))
        store.save_settings("127.0.0.1", os_assigned_port("127.0.0.1"), 1.0)
        runtime = ServerRuntime(
            store, skins=SkinRepository(paths.skins_dirs(), config_dir=store.directory)
        )
        try:
            settings = runtime.start()
            for route in ("/", "/health", "/api/current-track", "/static/fonts.css"):
                # Leve une erreur pour tout code autre que 2xx.
                with urllib.request.urlopen(settings.url + route, timeout=10) as response:
                    response.read()
            return f"{len(runtime.skins.list_skins())} skins servis"
        finally:
            runtime.stop()


def run() -> int:
    """Exécute les contrôles. Retourne 0 si tout fonctionne, 1 sinon."""
    checks: tuple[tuple[str, Callable[[], str]], ...] = (
        ("media", _check_media),
        ("interface", _check_interface),
        ("serveur", _check_server),
    )
    lines = [f"version {__version__}"]
    failed = False
    for name, check in checks:
        try:
            lines.append(f"[OK] {name} : {check()}")
        except Exception:
            failed = True
            lines.append(f"[ECHEC] {name}\n{traceback.format_exc()}")

    target = os.environ.get(LOG_VARIABLE)
    if target:
        Path(target).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if failed else 0
