"""Stage status fetching and coalescing for passive timers."""

STAGE_REFRESH_JS = """
    async function refreshStage() {
      const res = await fetch('/internal/v1/appliance/living/state');
      if (res.status === 401) { location.href = '/pair'; return null; }
      if (!res.ok) return null;
      const d = await res.json();
      applyStageState(d, { preserveDrawerInputs: !!activeDrawer });
      return d;
    }

    // Only the periodic refreshes share a request. Explicit refreshes after
    // actions still fetch independently instead of using a pre-action result.
    let passiveStageRefresh = null;
    function pollStage() {
      if (!passiveStageRefresh) {
        passiveStageRefresh = refreshStage().finally(() => { passiveStageRefresh = null; });
      }
      return passiveStageRefresh;
    }
"""
