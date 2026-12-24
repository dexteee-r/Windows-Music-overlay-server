/*
 * Script commun aux skins (facultatif) :  <script src="/static/overlay.js"></script>
 *
 * - recharge l'overlay quand un autre skin est choisi ou que skin.html change ;
 * - ajoute l'option « ?hidePaused=1 » a l'URL : overlay masque pendant une pause.
 *
 * Un skin qui ne le charge pas fonctionne comme avant.
 */
(() => {
    const POLL_INTERVAL = 1500;
    const root = document.documentElement;
    const hidePaused = ['1', 'true'].includes(
        new URLSearchParams(location.search).get('hidePaused')
    );

    let revision = null;
    let pausedPolls = 0;

    if (hidePaused) root.style.transition = 'opacity 0.5s ease';

    async function poll() {
        try {
            const response = await fetch('/api/state', { cache: 'no-store' });
            if (!response.ok) return;
            const state = await response.json();

            if (revision && state.revision && state.revision !== revision) {
                location.reload();
                return;
            }
            revision = state.revision || revision;

            if (hidePaused) {
                // Deux releves de suite : un changement de morceau provoque
                // souvent une pause tres breve, qui ferait clignoter l'overlay.
                pausedPolls = state.is_playing ? 0 : pausedPolls + 1;
                root.style.opacity = pausedPolls >= 2 ? '0' : '1';
            }
        } catch {
            // Serveur arrete : on garde l'affichage et on reessaie.
        }
    }

    setInterval(poll, POLL_INTERVAL);
    poll();
})();
