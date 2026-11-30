/** @odoo-module **/

import { advanceTime, animationFrame } from "@odoo/hoot-mock";
import { describe, expect, test } from "@odoo/hoot";
import { mountWithCleanup, patchWithCleanup } from "@web/../tests/web_test_helpers";
import { translatedTerms, translationLoaded } from "@web/core/l10n/translation";
import { LLMSidebar } from "@llm_thread/components/llm_sidebar/llm_sidebar";
import { localization } from "@web/core/l10n/localization";
import { reactive } from "@odoo/owl";

// Same as llm_live_stream.test.js: the minimal env loads no translations, so
// mark them loaded to let the sidebar's lazy _t() labels render.
translatedTerms[translationLoaded] = true;

/**
 * B1 (machine-knowledge round 2, 2026-11-30): the König AI chat page froze
 * after a follow-up message. The sidebar started its 1 s elapsed-time interval
 * from template helpers called inside ``t-foreach``; OWL binds ``this`` to the
 * loop scope there, so the ``_elapsedTimer`` guard never saw the component's
 * timer and every render started another interval that nothing cleared.
 * Measured on intranettest: 12 interval starts and 13–19 sidebar renders per
 * second while a run was active, renderer at 100 % CPU. The tick is now owned
 * by one effect keyed on ``hasRunningThread``.
 */

function makeStores() {
    const writeDate = luxon.DateTime.utc().toFormat("yyyy-MM-dd HH:mm:ss");
    const threads = [1, 2, 3].map((id) => ({
        id,
        name: `Thread ${id}`,
        model: "llm.thread",
        write_date: writeDate,
        create_date: writeDate,
        active: true,
    }));
    const llmStore = reactive({
        threadRunState: { 1: { state: "running", startedAt: Date.now() } },
        streamingThreads: new Set(),
        get llmThreadList() {
            return threads;
        },
        getThreadRunState(threadId) {
            return this.threadRunState[threadId] || null;
        },
        isStreamingThread(threadId) {
            return this.threadRunState[threadId]?.state === "running";
        },
    });
    // A minimal env with only the services LLMSidebar uses: the full mock env
    // starts the mail services, which need the mail test models (p2pService).
    const env = {
        services: {
            "llm.store": llmStore,
            "mail.store": reactive({ discuss: { thread: null } }),
            orm: {},
            dialog: {},
            notification: {},
        },
    };
    return { llmStore, env };
}

async function tick(sidebar, seconds) {
    for (let i = 0; i < seconds; i++) {
        await advanceTime(1000);
        await animationFrame();
    }
    return sidebar.state.elapsedTick;
}

describe("llm_thread — sidebar elapsed tick (B1)", () => {
    test("one tick per second while a run is active, however often it renders", async () => {
        const { llmStore, env } = makeStores();
        // The minimal env loads no localization; the row tooltips format dates
        patchWithCleanup(localization, {
            dateFormat: "MM/dd/yyyy",
            timeFormat: "HH:mm:ss",
            dateTimeFormat: "MM/dd/yyyy HH:mm:ss",
        });
        const sidebar = await mountWithCleanup(LLMSidebar, {
            env,
            props: {},
            noMainContainer: true,
        });
        await animationFrame();
        expect(".o-llm-thread-item").toHaveCount(3);
        const start = sidebar.state.elapsedTick;
        const after = await tick(sidebar, 5);
        // Five seconds → exactly 5 ticks; the leak added one interval per render
        expect(after - start).toBe(5);

        // The run ends: no tick any more
        llmStore.threadRunState[1] = { state: "done", finishedAt: Date.now() };
        await animationFrame();
        const idle = sidebar.state.elapsedTick;
        expect(await tick(sidebar, 5)).toBe(idle);

        // A new run starts: the tick resumes at 1/s
        llmStore.threadRunState[2] = { state: "running", startedAt: Date.now() };
        await animationFrame();
        const resumed = sidebar.state.elapsedTick;
        expect((await tick(sidebar, 3)) - resumed).toBe(3);
    });
});
