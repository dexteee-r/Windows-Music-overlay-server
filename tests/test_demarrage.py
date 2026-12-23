"""Démarrage avec Windows et autotest de l'exécutable."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import music_overlay.__main__ as point_d_entree
from music_overlay import selftest
from music_overlay.startup import AUTOSTART_ARGUMENT, StartupManager


@pytest.fixture
def raccourcis(monkeypatch: pytest.MonkeyPatch) -> dict[str, SimpleNamespace]:
    """Remplace le shell Windows : les raccourcis vivent en mémoire."""
    connus: dict[str, SimpleNamespace] = {}

    class Shell:
        def CreateShortCut(self, chemin: str):
            if chemin not in connus:
                raccourci = SimpleNamespace(TargetPath="", Arguments="")
                raccourci.save = lambda: Path(chemin).write_text("lnk", encoding="utf-8")
                connus[chemin] = raccourci
            return connus[chemin]

    # Module entierement factice : charger le vrai initialiserait COM pour tout
    # le processus de test.
    client = SimpleNamespace(Dispatch=lambda _nom: Shell())
    monkeypatch.setitem(sys.modules, "win32com", SimpleNamespace(client=client))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    return connus


def test_le_raccourci_demande_le_demarrage_du_serveur(tmp_path: Path, raccourcis):
    manager = StartupManager(tmp_path)
    ok, message = manager.enable()
    assert ok, message
    assert raccourcis[str(manager.shortcut_path)].Arguments == AUTOSTART_ARGUMENT


def test_un_ancien_raccourci_est_mis_a_jour(tmp_path: Path, raccourcis):
    manager = StartupManager(tmp_path)
    manager.enable()
    raccourcis[str(manager.shortcut_path)].Arguments = ""
    assert manager.upgrade() is True
    assert raccourcis[str(manager.shortcut_path)].Arguments == AUTOSTART_ARGUMENT
    assert manager.upgrade() is False


def test_le_raccourci_d_une_autre_installation_est_laisse_tranquille(tmp_path: Path, raccourcis):
    manager = StartupManager(tmp_path)
    manager.enable()
    raccourci = raccourcis[str(manager.shortcut_path)]
    raccourci.Arguments, raccourci.TargetPath = "", r"C:\Ailleurs\MusicOverlayServer.exe"
    assert manager.upgrade() is False
    assert raccourci.Arguments == ""


def test_sans_raccourci_rien_n_est_cree(tmp_path: Path, raccourcis):
    manager = StartupManager(tmp_path)
    assert manager.upgrade() is False
    assert not manager.is_enabled()


@pytest.mark.parametrize(("arguments", "attendu"), [([], False), ([AUTOSTART_ARGUMENT], True)])
def test_l_option_atteint_l_interface(monkeypatch: pytest.MonkeyPatch, arguments, attendu):
    recu = {}
    monkeypatch.setattr("music_overlay.gui.main", lambda **options: recu.update(options) or 0)
    assert point_d_entree.main(arguments) == 0
    assert recu == {"autostart": attendu}


def test_autotest_reussi(tmp_path: Path):
    """Dans un processus a part : il appelle le vrai Windows, comme l'executable."""
    journal = tmp_path / "smoke.log"
    resultat = subprocess.run(
        [sys.executable, "-m", "music_overlay", "--smoke-test"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, selftest.LOG_VARIABLE: str(journal)},
        capture_output=True,
        timeout=60,
    )
    assert resultat.returncode == 0, journal.read_text(encoding="utf-8")


def test_autotest_echoue_sans_winrt(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(selftest, "_check_interface", lambda: "non teste ici")
    monkeypatch.setattr("music_overlay.media.WINRT_AVAILABLE", False)
    assert selftest.run() == 1


def test_autotest_echoue_sans_skin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setattr(selftest, "_check_media", lambda: "non teste ici")
    monkeypatch.setattr(selftest, "_check_interface", lambda: "non teste ici")
    monkeypatch.setattr("music_overlay.paths.skins_dirs", lambda: [tmp_path])
    assert selftest.run() == 1
