/** @odoo-module **/

import { describe, expect, test } from "@odoo/hoot";
import { LLMThreadHud } from "@llm_thread/components/llm_thread_hud/llm_thread_hud";

/**
 * HUD stats on a thread switch (browser re-check 2026-11-12, thread 1999):
 * a new, empty thread showed the previous thread's tokens / context / € until
 * its first run ended. ``onWillUpdateProps`` called ``_loadStats()``, which
 * read ``this.props.threadId`` — still the OLD props inside that hook — so it
 * re-fetched the previous thread. ``_loadStats`` now takes the thread id.
 *
 * The method is exercised on a minimal fake component (``__owl__.status`` 1 =
 * mounted for owl's ``status()``) — no service/store mounting needed.
 */
function makeHud(threadId, calls) {
    return {
        __owl__: { status: 1 },
        props: { threadId },
        state: { stats: { tokens: 81000, model_name: "glm-5.3" }, contextStats: { last_prompt_tokens: 31200 } },
        _lastLoadedThreadId: threadId,
        _lastRunState: "done",
        orm: {
            call: async (model, method, args) => {
                calls.push([method, args[0]]);
                return method === "get_thread_stats" ? { tokens: 0, model_name: "glm-5.3" } : { last_prompt_tokens: 0 };
            },
        },
    };
}

describe("llm_thread — HUD stats on a thread switch", () => {
    test("loads the NEXT thread's stats while the props are still the old ones", async () => {
        const calls = [];
        const hud = makeHud(1997, calls);
        const pending = LLMThreadHud.prototype._loadStats.call(hud, 1999);
        // Cleared at once: the previous thread's numbers never show for 1999.
        expect(hud.state.stats).toBe(null);
        expect(hud.state.contextStats).toBe(null);
        // OWL applies the new props after onWillUpdateProps.
        hud.props = { threadId: 1999 };
        await pending;
        expect(calls).toEqual([
            ["get_thread_stats", 1999],
            ["get_context_stats", 1999],
        ]);
        expect(hud.state.stats).toEqual({ tokens: 0, model_name: "glm-5.3" });
        expect(hud.state.contextStats).toEqual({ last_prompt_tokens: 0 });
    });

    test("a slower answer for a thread the user already left is discarded", async () => {
        const calls = [];
        const hud = makeHud(1997, calls);
        const first = LLMThreadHud.prototype._loadStats.call(hud, 1999);
        const second = LLMThreadHud.prototype._loadStats.call(hud, 2000);
        hud.props = { threadId: 2000 };
        await first;
        await second;
        expect(hud._lastLoadedThreadId).toBe(2000);
        expect(calls.map(([, id]) => id).includes(2000)).toBe(true);
    });
});
