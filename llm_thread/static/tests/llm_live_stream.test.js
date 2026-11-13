/** @odoo-module **/

import { llmStoreService } from "../src/services/llm_store_service";
import { wrapStreamDelta } from "../src/utils/llm_thread_messages";
import { translatedTerms, translationLoaded } from "@web/core/l10n/translation";
import { beforeEach, describe, expect, test } from "@odoo/hoot";
import { advanceTime } from "@odoo/hoot-dom";

translatedTerms[translationLoaded] = true;

/**
 * Live stream contract (koenig_ai TRACKER 2026-11-12 §C — user directive
 * "threads must feel modern, fluid and responsive; a conversation must never
 * stop without an error").
 *
 *  1. ``wrapStreamDelta`` wraps ONLY the newly arrived text of a growing
 *     answer in ``span.o-llm-stream-new`` (CSS fades it in); the text that was
 *     already visible stays plain, so nothing re-animates.
 *  2. A streamed answer delivered on ``llm.thread/new_message`` is linked into
 *     the thread while it grows, carries the fade span on the delta, and is
 *     marked live (caret) until the run ends.
 *  3. Liveness watchdog: while a run is active and no event arrived for the
 *     quiet window, the store asks the server for the run status and applies
 *     a terminal state (+ reloads the messages) instead of waiting silently.
 */

function makeMockMailStore() {
    const messages = new Map();
    const threads = new Map();
    const key = (model, id) => `${model},${id}`;
    return {
        Message: { get: (id) => messages.get(id) || null },
        Thread: { get: ({ model, id }) => threads.get(key(model, id)) || null },
        currentUser: { partnerId: 1, name: "AI Tester" },
        isReady: {
            then() {
                // Never resolves — initialize() (ORM loading) must not run
            },
        },
        discuss: {},
        getLastMessageId: () => (messages.size ? Math.max(...messages.keys()) : 0),
        insert(data) {
            for (const [modelName, records] of Object.entries(data)) {
                for (const rec of records) {
                    if (modelName === "mail.message") {
                        const existing = messages.get(rec.id) || {};
                        messages.set(rec.id, { ...existing, ...rec });
                    }
                }
            }
        },
        _addThread(threadId) {
            const arr = [];
            const thread = {
                model: "llm.thread",
                id: threadId,
                messages: {
                    add(m) {
                        if (!arr.some((x) => x.id === m.id)) {
                            arr.push(m);
                        }
                    },
                    some(pred) {
                        return arr.some(pred);
                    },
                    delete(m) {
                        const i = arr.findIndex((x) => x.id === m.id);
                        if (i >= 0) {
                            arr.splice(i, 1);
                        }
                    },
                    // Real RecordList collections are iterable.
                    [Symbol.iterator]() {
                        return arr[Symbol.iterator]();
                    },
                    _arr: arr,
                },
                fetchCount: 0,
                async fetchNewMessages() {
                    this.fetchCount++;
                },
            };
            threads.set(key("llm.thread", threadId), thread);
            return thread;
        },
    };
}

function startLlmStore(mailStore, ormCall) {
    const subscribers = {};
    const bus_service = {
        subscribe: (type, cb) => {
            subscribers[type] = cb;
        },
        addEventListener: () => {
            // Not needed here
        },
    };
    const notification = {
        add: () => {
            // Toasts are not under test here
        },
    };
    const action = {
        doAction: () => {
            // Navigation is not under test here
        },
    };
    const orm = { call: ormCall || (async () => []) };
    const llmStore = llmStoreService.start(
        {},
        { orm, "mail.store": mailStore, notification, bus_service, action }
    );
    return { llmStore, subscribers };
}

const textOf = (html) => {
    const div = document.createElement("div");
    div.innerHTML = html;
    return div.textContent;
};

describe("wrapStreamDelta", () => {
    test("wraps only the new tail of a growing paragraph", () => {
        const out = wrapStreamDelta("<p>Hello</p>", "<p>Hello world</p>");
        const div = document.createElement("div");
        div.innerHTML = out;
        const spans = div.querySelectorAll("span.o-llm-stream-new");
        expect(spans.length).toBe(1);
        expect(spans[0].textContent).toBe(" world");
        expect(div.textContent).toBe("Hello world");
    });

    test("new block elements after the old text are wrapped too", () => {
        const out = wrapStreamDelta("<p>One</p>", "<p>One</p><ul><li>two</li><li>three</li></ul>");
        const div = document.createElement("div");
        div.innerHTML = out;
        const wrapped = [...div.querySelectorAll("span.o-llm-stream-new")]
            .map((s) => s.textContent)
            .join("");
        expect(wrapped).toBe("twothree");
        expect(div.querySelector("p").innerHTML).toBe("One");
    });

    test("table structure whitespace is never wrapped (judge F9)", () => {
        const prev = "<table>\n<tr><td>a</td></tr>\n</table>";
        const next = "<table>\n<tr><td>a</td></tr>\n<tr><td>b</td></tr>\n</table>";
        const div = document.createElement("div");
        div.innerHTML = wrapStreamDelta(prev, next);
        const spans = [...div.querySelectorAll("span.o-llm-stream-new")];
        expect(spans.map((sp) => sp.textContent).join("")).toBe("b");
        expect(spans.every((sp) => sp.parentNode.nodeName === "TD")).toBe(true);
        expect(div.firstElementChild.nodeName).toBe("TABLE");
    });

    test("entities count as one visible character (judge F9)", () => {
        const div = document.createElement("div");
        div.innerHTML = wrapStreamDelta("<p>A &amp; B</p>", "<p>A &amp; B and C</p>");
        expect(div.querySelector("span.o-llm-stream-new").textContent).toBe(" and C");
        expect(div.textContent).toBe("A & B and C");
    });

    test("a paused status from the watchdog is applied, not shown as running (judge F7)", async () => {
        const mailStore = makeMockMailStore();
        const ormCall = async () => ({ state: "paused", label: "Waiting for approval" });
        const { llmStore } = startLlmStore(mailStore, ormCall);
        llmStore.registerLiveStatusProvider((threadId, runState) =>
            ormCall("koenig.ai.task", "get_live_status", [[runState.run_id]])
        );
        mailStore._addThread(1);
        llmStore._handleOrchestrationBusEvent(1, { event: "run_started", run_id: 9 });
        await advanceTime(llmStore.LIVENESS_QUIET_MS + 1500);
        expect(llmStore.getThreadRunState(1).state).toBe("paused");
    });

    test("no growth (or a shorter final body) returns the body unchanged", () => {
        expect(wrapStreamDelta("<p>abc</p>", "<p>abc</p>")).toBe("<p>abc</p>");
        expect(wrapStreamDelta("<p>abcdef</p>", "<p>abc</p>")).toBe("<p>abc</p>");
    });

    test("old fade spans in the previous body do not count twice", () => {
        const prev = wrapStreamDelta("<p>A</p>", "<p>AB</p>");
        const out = wrapStreamDelta(prev, "<p>ABC</p>");
        const div = document.createElement("div");
        div.innerHTML = out;
        const spans = div.querySelectorAll("span.o-llm-stream-new");
        expect(spans.length).toBe(1);
        expect(spans[0].textContent).toBe("C");
    });
});

describe("streamed answer on llm.thread/new_message", () => {
    let mailStore = null;
    let llmStore = null;
    let subscribers = null;
    beforeEach(() => {
        mailStore = makeMockMailStore();
        ({ llmStore, subscribers } = startLlmStore(mailStore));
    });

    test("grows visibly: linked, delta wrapped, marked live until the run ends", () => {
        const thread = mailStore._addThread(1);
        llmStore.setThreadRunState(1, { state: "running", run_id: 9 });
        const push = (body) =>
            subscribers["llm.thread/new_message"]({
                id: 1,
                data: {
                    "mail.message": [
                        { id: 200, model: "llm.thread", res_id: 1, llm_role: "assistant", body },
                    ],
                },
            });
        push("<p>The install base</p>");
        expect(thread.messages._arr.map((m) => m.id)).toEqual([200]);
        expect(llmStore.isMessageLive(200)).toBe(true);

        push("<p>The install base is the customer fleet.</p>");
        const body = mailStore.Message.get(200).body;
        expect(textOf(body)).toBe("The install base is the customer fleet.");
        const div = document.createElement("div");
        div.innerHTML = body;
        expect(div.querySelector("span.o-llm-stream-new").textContent).toBe(
            " is the customer fleet."
        );

        llmStore._handleOrchestrationBusEvent(1, { event: "run_done", run_id: 9 });
        expect(llmStore.isMessageLive(200)).toBe(false);
    });
});

describe("liveness watchdog", () => {
    test("quiet running run → status RPC → terminal state applied + messages reloaded", async () => {
        const mailStore = makeMockMailStore();
        const calls = [];
        const ormCall = async (model, method, args) => {
            calls.push([model, method, args]);
            if (method === "get_live_status") {
                return { state: "failed", label: "Failed", notice_message_id: 301 };
            }
            return [];
        };
        const { llmStore } = startLlmStore(mailStore, ormCall);
        // The fork stays backend-agnostic: the addon that owns the run model
        // registers how to read a run's live status.
        llmStore.registerLiveStatusProvider((threadId, runState) =>
            ormCall("koenig.ai.task", "get_live_status", [[runState.run_id]])
        );
        const thread = mailStore._addThread(1);
        llmStore._handleOrchestrationBusEvent(1, { event: "run_started", run_id: 9 });
        expect(llmStore.getThreadRunState(1).state).toBe("running");

        await advanceTime(llmStore.LIVENESS_QUIET_MS + 1500);

        expect(
            calls.some(([, method, args]) => method === "get_live_status" && args[0][0] === 9)
        ).toBe(true);
        expect(llmStore.getThreadRunState(1).state).toBe("failed");
        expect(thread.fetchCount > 0).toBe(true);
    });

    test("events keep the watchdog quiet", async () => {
        const mailStore = makeMockMailStore();
        const calls = [];
        const ormCall = async (model, method) => {
            calls.push(method);
            return [];
        };
        const { llmStore } = startLlmStore(mailStore, ormCall);
        llmStore.registerLiveStatusProvider((threadId, runState) =>
            ormCall("koenig.ai.task", "get_live_status", [[runState.run_id]])
        );
        mailStore._addThread(1);
        llmStore._handleOrchestrationBusEvent(1, { event: "run_started", run_id: 9 });
        for (let i = 0; i < 4; i++) {
            await advanceTime(llmStore.LIVENESS_QUIET_MS / 2);
            llmStore._handleOrchestrationBusEvent(1, { event: "expert_dispatched", run_id: 9 });
        }
        expect(calls.includes("get_live_status")).toBe(false);
    });
});
