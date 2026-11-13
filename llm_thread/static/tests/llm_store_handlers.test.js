/** @odoo-module **/

import { llmStoreService } from "../src/services/llm_store_service";
import { accumulateReasoningText } from "../src/utils/llm_thread_messages";
import { translatedTerms, translationLoaded } from "@web/core/l10n/translation";
import { beforeEach, describe, expect, test } from "@odoo/hoot";
import { runAllTimers } from "@odoo/hoot-dom";

// Hoot does not load the translation cache — ``_t(str)`` would return a
// LazyTranslatedString whose coercion throws "translation error" (OCB
// translation.js:36-62). Mark translations as loaded so ``_t`` returns the
// English term (idempotent one-off setup; matches the production env).
translatedTerms[translationLoaded] = true;

/**
 * FIX-4c/4d/4g (TRACKER_2026-07-25_UI_RESEARCH.md) — handler-level tests for
 * the llm store service's bus/SSE handlers. The real service ``start()`` is
 * invoked with a minimal mock ``mail.store`` (Map-backed records), a
 * subscriber-capturing mock ``bus_service``, and a recording mock
 * ``notification`` — no OWL store mount needed.
 *
 * Covered contracts:
 *  1. FIX-4c: the staleness guard skips the stale "Thinking..." placeholder
 *     while a run is active, but a shorter NON-placeholder body (the legit
 *     final ``_strip_preamble`` + linkify broadcast, V7) is still applied.
 *  2. FIX-4g: a terminal ``run_killed`` event removes the transient
 *     "Analyzing your request…" status line and stops streaming.
 *  3. FIX-4d: ``reasoning_chunk`` events (bus + SSE) accumulate text on
 *     ``body_json.reasoning``, track the active reasoning message, and the
 *     target is cleared on run_done / stopStreaming (thread-scoped).
 *
 * Hoot API notes: no ``.toContain`` / ``.toBeTruthy`` — use
 * ``expect(str.includes(x)).toBe(true)`` / ``expect(Boolean(x)).toBe(true)``.
 */

/**
 * Minimal Map-backed stand-in for the OCB ``mail.store`` service. Mirrors
 * the interface the llm store service touches: ``Message.get``,
 * ``Thread.get``, ``insert`` (merge semantics), ``getLastMessageId``,
 * ``currentUser``, ``isReady`` (never resolves → ``initialize()`` is never
 * called, so no ORM is needed), and ``discuss``.
 */
function makeMockMailStore() {
    const messages = new Map();
    const threads = new Map();
    const key = (model, id) => `${model},${id}`;
    return {
        Message: {
            get: (id) => messages.get(id) || null,
        },
        Thread: {
            get: ({ model, id }) => threads.get(key(model, id)) || null,
        },
        currentUser: { partnerId: 1, name: "AI Tester" },
        // Never-resolving thenable: initialize() (ORM loading) never runs.
        isReady: {
            then() {
                // Intentionally never calls back — initialize() must not run.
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
                    } else if (modelName === "mail.thread") {
                        const k = key(rec.model, rec.id);
                        const existing = threads.get(k) || {};
                        threads.set(k, { ...existing, ...rec });
                    }
                }
            }
        },
        /** Test helper: register a thread with a reactive-style messages collection. */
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
                    delete(m) {
                        const i = arr.findIndex((x) => x.id === m.id);
                        if (i >= 0) {
                            arr.splice(i, 1);
                            return true;
                        }
                        return false;
                    },
                    some(pred) {
                        return arr.some(pred);
                    },
                    // Real RecordList collections are iterable.
                    [Symbol.iterator]() {
                        return arr[Symbol.iterator]();
                    },
                    _arr: arr,
                },
                fetchNewMessages: async () => {
                    // no-op in the mock — the real store fetches via ORM
                },
            };
            threads.set(key("llm.thread", threadId), thread);
            return thread;
        },
        /** Test helper: register a message record directly. */
        _addMessage(msg) {
            messages.set(msg.id, msg);
        },
        _messages: messages,
    };
}

/**
 * Start the real llm store service with mock dependencies.
 * Returns the store plus the captured bus subscribers and notifications.
 */
function startLlmStore(mailStore) {
    const subscribers = {};
    const notifications = [];
    const actions = [];
    const bus_service = {
        subscribe: (type, cb) => {
            subscribers[type] = cb;
        },
        addEventListener: () => {
            // no-op in the mock — only subscribe() is captured
        },
    };
    const notification = {
        add: (message, options) => notifications.push({ message, options }),
    };
    const action = {
        doAction: (tag, options) => actions.push({ tag, options }),
    };
    const orm = { call: async () => [] };
    const llmStore = llmStoreService.start(
        {},
        { orm, "mail.store": mailStore, notification, bus_service, action }
    );
    return { llmStore, subscribers, notifications, actions };
}

let mailStore = null;
let llmStore = null;
let subscribers = null;
let notifications = null;
let actions = null;

beforeEach(() => {
    mailStore = makeMockMailStore();
    ({ llmStore, subscribers, notifications, actions } = startLlmStore(mailStore));
});

// ---------------------------------------------------------------------------
// FIX-4c — staleness guard (browser side, V7 narrowed)
// ---------------------------------------------------------------------------

describe("FIX-4c: llm.thread/new_message staleness guard", () => {
    test("stale placeholder body is skipped while a run is active", () => {
        const thread = mailStore._addThread(1);
        const longBody = `<p>${"Streamed answer content. ".repeat(30)}</p>`;
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: longBody });
        thread.messages.add(mailStore.Message.get(100));
        llmStore.setThreadRunState(1, { state: "running", label: "Working..." });

        subscribers["llm.thread/new_message"]({
            id: 1,
            data: {
                "mail.message": [
                    { id: 100, model: "llm.thread", res_id: 1, body: "<p>Thinking...</p>" },
                ],
            },
        });

        // The placeholder downgrade was filtered out — the streamed body stays.
        expect(mailStore.Message.get(100).body).toBe(longBody);
    });

    test("legacy double-escaped placeholder is also skipped", () => {
        const thread = mailStore._addThread(1);
        const longBody = `<p>${"Streamed answer content. ".repeat(30)}</p>`;
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: longBody });
        thread.messages.add(mailStore.Message.get(100));
        llmStore.setThreadRunState(1, { state: "running", label: "Working..." });

        subscribers["llm.thread/new_message"]({
            id: 1,
            data: {
                "mail.message": [
                    {
                        id: 100,
                        model: "llm.thread",
                        res_id: 1,
                        body: "<p>&lt;p&gt;Thinking...&lt;/p&gt;\n</p>",
                    },
                ],
            },
        });

        expect(mailStore.Message.get(100).body).toBe(longBody);
    });

    test("placeholder body is applied when NO run is active", () => {
        const thread = mailStore._addThread(1);
        const longBody = `<p>${"Old answer. ".repeat(20)}</p>`;
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: longBody });
        thread.messages.add(mailStore.Message.get(100));
        // No run state, no streaming thread → guard inactive.

        subscribers["llm.thread/new_message"]({
            id: 1,
            data: {
                "mail.message": [
                    { id: 100, model: "llm.thread", res_id: 1, body: "<p>Thinking...</p>" },
                ],
            },
        });

        expect(mailStore.Message.get(100).body).toBe("<p>Thinking...</p>");
    });

    test("V7: shorter NON-placeholder final body is applied while running (legit strip/linkify)", () => {
        const thread = mailStore._addThread(1);
        // The streamed body contains a preamble that _strip_preamble removes,
        // so the legitimate final body is SHORTER than the streamed one.
        const streamedBody = `<p>Let me compile the answer…</p><p>${"Final content. ".repeat(
            30
        )}</p>`;
        const finalBody = `<p>${"Final content. ".repeat(30)}</p>`;
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: streamedBody });
        thread.messages.add(mailStore.Message.get(100));
        llmStore.setThreadRunState(1, { state: "running", label: "Working..." });

        subscribers["llm.thread/new_message"]({
            id: 1,
            data: {
                "mail.message": [
                    {
                        id: 100,
                        model: "llm.thread",
                        res_id: 1,
                        body: finalBody,
                        llm_role: "assistant",
                        message_type: "comment",
                    },
                ],
            },
        });

        // The guard must NOT skip the legitimate final message just because
        // it is shorter (V7 false-positive regression).
        expect(mailStore.Message.get(100).body).toBe(finalBody);
    });

    test("SSE message_chunk with placeholder body is skipped while streaming", () => {
        const thread = mailStore._addThread(1);
        const longBody = `<p>${"Streamed answer content. ".repeat(30)}</p>`;
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: longBody });
        thread.messages.add(mailStore.Message.get(100));
        llmStore.streamingThreads.add(1);

        llmStore.handleStreamMessage(1, {
            type: "message_chunk",
            message: { id: 100, model: "llm.thread", res_id: 1, body: "<p>Thinking...</p>" },
        });

        expect(mailStore.Message.get(100).body).toBe(longBody);
    });
});

// ---------------------------------------------------------------------------
// FIX-4g — killed-run transient cleanup
// ---------------------------------------------------------------------------

describe("FIX-4g: terminal run events clean up the transient status line", () => {
    test("run_killed removes the transient status + stops streaming + sets killed state", () => {
        const thread = mailStore._addThread(1);
        llmStore.streamingThreads.add(1);
        llmStore._insertTransientStatusMessage(1);
        const tempId = llmStore._transientStatusMsgIds[1];
        expect(typeof tempId).toBe("number");
        expect(thread.messages.some((m) => m.id === tempId)).toBe(true);

        llmStore._handleOrchestrationBusEvent(1, {
            event: "run_killed",
            message: "Killed",
            run_id: 42,
        });

        // Transient status line removed from the thread + tracking cleared.
        expect(thread.messages.some((m) => m.id === tempId)).toBe(false);
        expect(llmStore._transientStatusMsgIds[1]).toBe(undefined);
        // Streaming stopped + terminal state recorded.
        expect(llmStore.streamingThreads.has(1)).toBe(false);
        expect(llmStore.getThreadRunState(1).state).toBe("killed");
    });

    test("run_failed also removes the transient status line", () => {
        const thread = mailStore._addThread(1);
        llmStore._insertTransientStatusMessage(1);
        const tempId = llmStore._transientStatusMsgIds[1];
        expect(thread.messages.some((m) => m.id === tempId)).toBe(true);

        llmStore._handleOrchestrationBusEvent(1, {
            event: "run_failed",
            message: "Failed",
            run_id: 43,
        });

        expect(thread.messages.some((m) => m.id === tempId)).toBe(false);
        expect(llmStore._transientStatusMsgIds[1]).toBe(undefined);
        expect(llmStore.getThreadRunState(1).state).toBe("failed");
    });
});

// ---------------------------------------------------------------------------
// FIX-4d — reasoning accumulation (bus + SSE) and active-target lifecycle
// ---------------------------------------------------------------------------

describe("FIX-4d: reasoning_chunk accumulation", () => {
    test("bus reasoning_chunk accumulates on body_json.reasoning + tracks active target", () => {
        mailStore._addThread(1);
        mailStore._addMessage({
            id: 100,
            model: "llm.thread",
            res_id: 1,
            body: "<p>answer</p>",
            llm_role: "assistant",
        });

        subscribers["llm.thread/reasoning_chunk"]({ message_id: 100, reasoning: "First, " });
        subscribers["llm.thread/reasoning_chunk"]({ message_id: 100, reasoning: "then this." });

        expect(mailStore.Message.get(100).body_json.reasoning).toBe("First, then this.");
        expect(llmStore.activeReasoningMessageId).toBe(100);
    });

    test("reasoning_chunk for an unknown message is a no-op (no throw)", () => {
        mailStore._addThread(1);
        subscribers["llm.thread/reasoning_chunk"]({ message_id: 999, reasoning: "orphan" });
        expect(mailStore.Message.get(999)).toBe(null);
        expect(llmStore.activeReasoningMessageId).toBe(null);
    });

    test("malformed reasoning_chunk payloads are ignored", () => {
        subscribers["llm.thread/reasoning_chunk"](null);
        subscribers["llm.thread/reasoning_chunk"]({ reasoning: "no id" });
        subscribers["llm.thread/reasoning_chunk"]({ message_id: "not-a-number", reasoning: "x" });
        expect(llmStore.activeReasoningMessageId).toBe(null);
    });

    test("SSE reasoning_chunk accumulates via handleStreamMessage (direct-LLM path)", () => {
        mailStore._addThread(1);
        mailStore._addMessage({
            id: 100,
            model: "llm.thread",
            res_id: 1,
            body: "<p>answer</p>",
            llm_role: "assistant",
        });

        llmStore.handleStreamMessage(1, {
            type: "reasoning_chunk",
            message: { id: 100, model: "llm.thread", res_id: 1 },
            reasoning: "SSE thinking…",
        });

        expect(mailStore.Message.get(100).body_json.reasoning).toBe("SSE thinking…");
        expect(llmStore.activeReasoningMessageId).toBe(100);
    });

    test("run_done clears the active reasoning target (block auto-collapses)", () => {
        mailStore._addThread(1);
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 1, body: "<p>a</p>" });
        llmStore.activeReasoningMessageId = 100;

        llmStore._handleOrchestrationBusEvent(1, { event: "run_done", message: "Done" });

        expect(llmStore.activeReasoningMessageId).toBe(null);
    });

    test("stopStreaming clears the target only for the SAME thread", () => {
        mailStore._addThread(1);
        mailStore._addThread(2);
        mailStore._addMessage({ id: 100, model: "llm.thread", res_id: 2, body: "<p>a</p>" });
        llmStore.activeReasoningMessageId = 100;

        // Thread 1's stream stops — the reasoning target belongs to thread 2.
        llmStore.stopStreaming(1);
        expect(llmStore.activeReasoningMessageId).toBe(100);

        // Thread 2's stream stops — now it clears.
        llmStore.stopStreaming(2);
        expect(llmStore.activeReasoningMessageId).toBe(null);
    });

    test("accumulateReasoningText is null-safe and concatenates", () => {
        expect(accumulateReasoningText(undefined, "a")).toBe("a");
        expect(accumulateReasoningText("a", "b")).toBe("ab");
        expect(accumulateReasoningText("a", undefined)).toBe("a");
        expect(accumulateReasoningText(undefined, undefined)).toBe("");
    });
});

// ---------------------------------------------------------------------------
// FREEZE-FIX (TRACKER_2026-07-26_UI_BUS_HARDENING.md) — llmThreadList must
// not rewrite the reactive ``_threadOrderPin`` on every call. The previous
// unconditional write (fresh array identity per call) was a reactive write
// during render → invalidated the observing sidebar → re-render → getter
// again → write again → infinite render loop that pegged the main thread
// (~100% CPU) and froze the whole chat page. These tests pin the stability
// contract: the pin is only replaced when the thread MEMBERSHIP changes.
// ---------------------------------------------------------------------------

describe("FREEZE-FIX: llmThreadList pin is write-stable across calls", () => {
    /**
     * Register three llm threads with ascending write_dates and expose them
     * via the ``Thread.records`` dict the getter reads.
     */
    function addThreadsWithDates() {
        mailStore.Thread.records = {};
        for (const [id, wd] of [
            [1, "2026-07-26 10:00:00"],
            [2, "2026-07-26 11:00:00"],
            [3, "2026-07-26 12:00:00"],
        ]) {
            const thread = mailStore._addThread(id);
            thread.write_date = wd;
            mailStore.Thread.records[`llm.thread,${id}`] = thread;
        }
    }

    test("initial order is write_date DESC and pin identity is stable across calls", () => {
        addThreadsWithDates();
        const first = llmStore.llmThreadList;
        expect(first.map((t) => t.id)).toEqual([3, 2, 1]);
        const pin1 = llmStore._threadOrderPin;
        // Repeated calls (as happens on every render) must NOT replace the
        // pin with a fresh array — identity stability is what stops the
        // reactive render loop.
        llmStore.llmThreadList;
        llmStore.llmThreadList;
        llmStore.llmThreadList;
        expect(llmStore._threadOrderPin).toBe(pin1);
    });

    test("background write_date bump keeps position AND pin identity (FIX-1 contract)", () => {
        addThreadsWithDates();
        llmStore.llmThreadList;
        const pin1 = llmStore._threadOrderPin;
        // A running thread's write_date bumps in the background — the
        // sidebar position must NOT reshuffle (FIX-1) and the pin must not
        // be rewritten (FREEZE-FIX).
        mailStore.Thread.records["llm.thread,1"].write_date = "2026-07-26 13:00:00";
        const order = llmStore.llmThreadList.map((t) => t.id);
        expect(order).toEqual([3, 2, 1]);
        expect(llmStore._threadOrderPin).toBe(pin1);
        // Repeated calls after the bump: still stable.
        llmStore.llmThreadList;
        expect(llmStore._threadOrderPin).toBe(pin1);
    });

    test("new thread goes on top; pin changes exactly once, then is stable again", () => {
        addThreadsWithDates();
        llmStore.llmThreadList;
        const pin1 = llmStore._threadOrderPin;
        const t4 = mailStore._addThread(4);
        t4.write_date = "2026-07-26 12:30:00";
        mailStore.Thread.records["llm.thread,4"] = t4;
        const order = llmStore.llmThreadList.map((t) => t.id);
        expect(order).toEqual([4, 3, 2, 1]);
        const pin2 = llmStore._threadOrderPin;
        expect(pin2 === pin1).toBe(false);
        llmStore.llmThreadList;
        llmStore.llmThreadList;
        expect(llmStore._threadOrderPin).toBe(pin2);
    });

    test("removed thread is dropped from the pin; pin then stable", () => {
        addThreadsWithDates();
        llmStore.llmThreadList;
        delete mailStore.Thread.records["llm.thread,2"];
        const order = llmStore.llmThreadList.map((t) => t.id);
        expect(order).toEqual([3, 1]);
        const pin = llmStore._threadOrderPin;
        llmStore.llmThreadList;
        expect(llmStore._threadOrderPin).toBe(pin);
    });
});

// ---------------------------------------------------------------------------
// P-F1 (TRACKER_2026-07-26_UI_BUS_HARDENING.md §5) — run-finished popup.
// A toast ("like a new message from another user") fires on the transition
// INTO done/failed from a non-terminal state, unless the user is watching
// the thread. The button opens the chat client action on the thread.
// ---------------------------------------------------------------------------

describe("P-F1: run-finished popup notification", () => {
    function addThreadWithName(id, name) {
        const thread = mailStore._addThread(id);
        thread.name = name;
        return thread;
    }

    test("run_done transition shows one success popup with an Open button", async () => {
        addThreadWithName(1, "Sale Orders");
        llmStore.setThreadRunState(1, { state: "running", label: "Working..." });
        llmStore.setThreadRunState(1, { state: "done", label: "Done" });
        await runAllTimers(); // P-F1b debounce window

        expect(notifications.length).toBe(1);
        expect(notifications[0].options.type).toBe("success");
        expect(String(notifications[0].message).includes("Sale Orders")).toBe(true);
        const buttons = notifications[0].options.buttons || [];
        expect(buttons.length).toBe(1);
        // Click the button → opens the chat client action on thread 1.
        buttons[0].onClick();
        expect(actions.length).toBe(1);
        expect(actions[0].tag).toBe("llm_thread.chat_client_action");
        expect(actions[0].options.additionalContext.active_id).toBe("llm.thread_1");
    });

    test("run_failed transition shows a danger popup", async () => {
        addThreadWithName(2, "SAP Analysis");
        llmStore.setThreadRunState(2, { state: "running" });
        llmStore.setThreadRunState(2, { state: "failed", error: true });
        await runAllTimers();

        expect(notifications.length).toBe(1);
        expect(notifications[0].options.type).toBe("danger");
    });

    test("no popup while the user is watching the thread", async () => {
        addThreadWithName(1, "Watched");
        // Thread 1 is the active discuss thread and the tab is visible.
        mailStore.discuss.thread = { model: "llm.thread", id: 1 };
        llmStore.setThreadRunState(1, { state: "running" });
        llmStore.setThreadRunState(1, { state: "done" });
        await runAllTimers();
        expect(notifications.length).toBe(0);
    });

    test("popup fires when ANOTHER thread is active (user is elsewhere)", async () => {
        addThreadWithName(1, "Background thread");
        addThreadWithName(2, "Foreground thread");
        mailStore.discuss.thread = { model: "llm.thread", id: 2 };
        llmStore.setThreadRunState(1, { state: "running" });
        llmStore.setThreadRunState(1, { state: "done" });
        await runAllTimers();
        expect(notifications.length).toBe(1);
    });

    test("same-state reconcile (poll) does NOT re-notify", async () => {
        addThreadWithName(1, "Polled");
        llmStore.setThreadRunState(1, { state: "running" });
        llmStore.setThreadRunState(1, { state: "done" });
        llmStore.setThreadRunState(1, { state: "done" }); // poll reconcile
        llmStore.setThreadRunState(1, { state: "done" });
        await runAllTimers();
        expect(notifications.length).toBe(1);
    });

    test("a NEW run after a finished one notifies again (fresh transition)", async () => {
        addThreadWithName(1, "Re-run");
        llmStore.setThreadRunState(1, { state: "running" });
        llmStore.setThreadRunState(1, { state: "done" });
        await runAllTimers();
        llmStore.setThreadRunState(1, { state: "running", run_id: 99 });
        llmStore.setThreadRunState(1, { state: "done", run_id: 99 });
        await runAllTimers();
        expect(notifications.length).toBe(2);
    });

    test("non-terminal transitions never notify", async () => {
        addThreadWithName(1, "Quiet");
        llmStore.setThreadRunState(1, { state: "running" });
        llmStore.setThreadRunState(1, { state: "paused" });
        llmStore.setThreadRunState(1, { state: "cancelled" });
        await runAllTimers();
        expect(notifications.length).toBe(0);
    });

    test("P-F1b: a burst of terminal transitions becomes ONE summary toast", async () => {
        addThreadWithName(1, "First");
        addThreadWithName(2, "Second");
        addThreadWithName(3, "Third");
        // Simulate a bus-replay burst: three runs finishing in the same tick.
        llmStore.setThreadRunState(1, { state: "done" });
        llmStore.setThreadRunState(2, { state: "done" });
        llmStore.setThreadRunState(3, { state: "failed" });
        await runAllTimers();
        expect(notifications.length).toBe(1);
        expect(notifications[0].options.type).toBe("warning");
        expect(String(notifications[0].options.title).includes("3")).toBe(true);
        // The button opens the LATEST finished thread.
        const buttons = notifications[0].options.buttons || [];
        expect(buttons.length).toBe(1);
        buttons[0].onClick();
        expect(actions.length).toBe(1);
        expect(actions[0].options.additionalContext.active_id).toBe("llm.thread_3");
    });
});

// ---------------------------------------------------------------------------
// UX (c) 2026-11-13 — instant "Analyzing your request…" line on send
// ---------------------------------------------------------------------------

describe("UX (c): the status line appears the moment the user sends", () => {
    function withFakeEventSource(fn) {
        const original = globalThis.EventSource;
        const created = [];
        globalThis.EventSource = class {
            constructor(url) {
                this.url = url;
                created.push(this);
            }
            close() {
                this.closed = true;
            }
        };
        try {
            return fn(created);
        } finally {
            globalThis.EventSource = original;
        }
    }

    test("send inserts the user message AND the status line before any server event", () => {
        const thread = mailStore._addThread(1);
        withFakeEventSource((created) => {
            llmStore.startLLMStreaming(1, "Which modules changed?");
            expect(created.length).toBe(1);
        });
        const tempId = llmStore._transientStatusMsgIds?.[1];
        expect(typeof tempId).toBe("number");
        expect(thread.messages.some((m) => m.id === tempId)).toBe(true);
        expect(thread.messages.some((m) => m.llm_role === "user")).toBe(true);
    });

    test("orchestration_started after send does not add a second status line", () => {
        const thread = mailStore._addThread(1);
        withFakeEventSource(() => llmStore.startLLMStreaming(1, "Hello"));
        const tempId = llmStore._transientStatusMsgIds[1];
        llmStore.handleStreamMessage(1, { type: "orchestration_started", run_id: 7 });
        expect(llmStore._transientStatusMsgIds[1]).toBe(tempId);
        const statusLines = thread.messages._arr.filter((m) => m.id === tempId);
        expect(statusLines.length).toBe(1);
    });

    test("the echo of the user's own message on the bus keeps the status line", () => {
        const thread = mailStore._addThread(1);
        llmStore._insertTransientStatusMessage(1);
        const tempId = llmStore._transientStatusMsgIds[1];
        subscribers["llm.thread/new_message"]({
            id: 1,
            data: { "mail.message": [{ id: 500, model: "llm.thread", res_id: 1, llm_role: "user", body: "<p>Hi</p>" }] },
        });
        expect(thread.messages.some((m) => m.id === tempId)).toBe(true);
        subscribers["llm.thread/new_message"]({
            id: 1,
            data: {
                "mail.message": [
                    { id: 501, model: "llm.thread", res_id: 1, message_type: "notification", body: "<p>🔎 Searching…</p>" },
                ],
            },
        });
        expect(thread.messages.some((m) => m.id === tempId)).toBe(false);
        expect(llmStore._transientStatusMsgIds[1]).toBe(undefined);
    });

    test("direct streaming: the assistant's first message replaces the status line, the user echo does not", () => {
        const thread = mailStore._addThread(1);
        llmStore._insertTransientStatusMessage(1);
        const tempId = llmStore._transientStatusMsgIds[1];
        llmStore.handleStreamMessage(1, {
            type: "message_create",
            message: { id: 600, model: "llm.thread", res_id: 1, llm_role: "user", body: "<p>Hi</p>" },
        });
        expect(thread.messages.some((m) => m.id === tempId)).toBe(true);
        llmStore.handleStreamMessage(1, {
            type: "message_create",
            message: { id: 601, model: "llm.thread", res_id: 1, llm_role: "assistant", body: "<p>Hello</p>" },
        });
        expect(thread.messages.some((m) => m.id === tempId)).toBe(false);
    });

    test("direct streaming: done removes a status line that is still there", () => {
        const thread = mailStore._addThread(1);
        llmStore._insertTransientStatusMessage(1);
        const tempId = llmStore._transientStatusMsgIds[1];
        llmStore.handleStreamMessage(1, { type: "done" });
        expect(thread.messages.some((m) => m.id === tempId)).toBe(false);
    });
});

describe("UX (e): reasoning timing for 'Thought for N s'", () => {
    test("accumulation records first/last chunk times and keeps other body_json keys", () => {
        const thread = mailStore._addThread(1);
        mailStore._addMessage({ id: 700, model: "llm.thread", res_id: 1, body_json: { markdown: "# A" } });
        thread.messages.add(mailStore.Message.get(700));
        llmStore._accumulateReasoning(700, "First ");
        const first = mailStore.Message.get(700).body_json;
        expect(typeof first.reasoning_started_ms).toBe("number");
        expect(first.reasoning_ended_ms >= first.reasoning_started_ms).toBe(true);
        llmStore._accumulateReasoning(700, "second");
        const second = mailStore.Message.get(700).body_json;
        expect(second.reasoning).toBe("First second");
        expect(second.reasoning_started_ms).toBe(first.reasoning_started_ms);
        expect(second.markdown).toBe("# A");
    });
});

// ---------------------------------------------------------------------------
// UX (d2)/(d3) 2026-11-13 — regenerate / edit the last question
// ---------------------------------------------------------------------------

describe("UX (d2)/(d3): regenerate and edit the last question", () => {
    function startWithRpc(result) {
        const calls = [];
        const mock = makeMockMailStore();
        const subs = {};
        const notes = [];
        const store = llmStoreService.start(
            {},
            {
                orm: {
                    call: async (model, method, args, kwargs) => {
                        calls.push({ model, method, args, kwargs });
                        if (result instanceof Error) {
                            throw result;
                        }
                        return result;
                    },
                },
                "mail.store": mock,
                notification: { add: (message, options) => notes.push({ message, options }) },
                bus_service: { subscribe: (t, cb) => (subs[t] = cb), addEventListener: () => {} },
                action: { doAction: () => {} },
            }
        );
        return { store, mock, calls, notes };
    }

    async function withFakeEventSource(fn) {
        const original = globalThis.EventSource;
        const created = [];
        globalThis.EventSource = class {
            constructor(url) {
                this.url = url;
                created.push(this);
            }
            close() {}
        };
        try {
            await fn(created);
        } finally {
            globalThis.EventSource = original;
        }
        return created;
    }

    test("regenerate removes the old answer and streams the same question again", async () => {
        const { store, mock, calls } = startWithRpc({ message_id: 10, deleted_ids: [11, 12], message: { id: 10 } });
        const thread = mock._addThread(1);
        for (const m of [
            { id: 10, model: "llm.thread", res_id: 1, llm_role: "user" },
            { id: 11, model: "llm.thread", res_id: 1, llm_role: "tool" },
            { id: 12, model: "llm.thread", res_id: 1, llm_role: "assistant" },
        ]) {
            mock._addMessage(m);
            thread.messages.add(mock.Message.get(m.id));
        }
        const created = await withFakeEventSource(() => store.regenerateLast(1));
        expect(calls[0].method).toBe("llm_prepare_regenerate");
        expect(calls[0].args).toEqual([[1]]);
        expect(calls[0].kwargs).toEqual({});
        expect(thread.messages._arr.map((m) => m.id)).toEqual([10, store._transientStatusMsgIds[1]]);
        expect(created.length).toBe(1);
        expect(created[0].url.includes("regenerate_message_id=10")).toBe(true);
        expect(created[0].url.includes("message=")).toBe(false);
    });

    test("edit sends the new text and updates the question in the store", async () => {
        const { store, mock, calls } = startWithRpc({
            message_id: 10,
            deleted_ids: [12],
            message: { id: 10, model: "llm.thread", res_id: 1, llm_role: "user", body: "<p>Edited</p>" },
        });
        const thread = mock._addThread(1);
        mock._addMessage({ id: 10, model: "llm.thread", res_id: 1, llm_role: "user", body: "<p>Old</p>" });
        thread.messages.add(mock.Message.get(10));
        await withFakeEventSource(() => store.regenerateLast(1, "Edited"));
        expect(calls[0].kwargs).toEqual({ new_body: "Edited" });
        expect(mock.Message.get(10).body).toBe("<p>Edited</p>");
    });

    test("a refused regenerate shows the server's reason and streams nothing", async () => {
        const error = new Error("rpc");
        error.data = { message: "This conversation is still answering." };
        const { store, mock, notes } = startWithRpc(error);
        mock._addThread(1);
        const created = await withFakeEventSource(() => store.regenerateLast(1));
        expect(created.length).toBe(0);
        expect(notes.length).toBe(1);
        expect(notes[0].message).toBe("This conversation is still answering.");
        expect(notes[0].options.type).toBe("danger");
    });
});

// ---------------------------------------------------------------------------
// Browser check 2026-11-13 07:32Z: the server's "🤔 Analyzing your request…"
// progress note stayed visible after the answer until a reload (reload hides
// every message without llm_role — mail_message._message_fetch).
// ---------------------------------------------------------------------------

describe("run end clears this turn's progress notes", () => {
    function start() {
        const mock = makeMockMailStore();
        const store = llmStoreService.start(
            {},
            {
                orm: { call: async () => ({}) },
                "mail.store": mock,
                notification: { add: () => {} },
                bus_service: { subscribe: () => {}, addEventListener: () => {} },
                action: { doAction: () => {} },
            }
        );
        return { store, mock };
    }

    function seed(mock, msgs) {
        const thread = mock._addThread(1);
        for (const m of msgs) {
            mock._addMessage({ model: "llm.thread", res_id: 1, ...m });
            thread.messages.add(mock.Message.get(m.id));
        }
        return thread;
    }

    test("a terminal run state removes role-less notifications after the last question", () => {
        const { store, mock } = start();
        const thread = seed(mock, [
            { id: 9, message_type: "notification" }, // creation note, before the question
            { id: 10, llm_role: "user", message_type: "comment" },
            { id: 11, message_type: "notification" }, // 🤔 progress note
            { id: 12, llm_role: "tool", message_type: "comment" },
            { id: 13, llm_role: "assistant", message_type: "comment" },
        ]);
        store.setThreadRunState(1, { state: "running" });
        expect(thread.messages._arr.map((m) => m.id)).toEqual([9, 10, 11, 12, 13]);
        store.setThreadRunState(1, { state: "done" });
        expect(thread.messages._arr.map((m) => m.id)).toEqual([9, 10, 12, 13]);
    });

    test("failed runs clear progress notes too; messages with a role stay", () => {
        const { store, mock } = start();
        const thread = seed(mock, [
            { id: 10, llm_role: "user", message_type: "comment" },
            { id: 11, message_type: "notification" },
            { id: 12, llm_role: "assistant", message_type: "notification", is_error: true },
        ]);
        store.setThreadRunState(1, { state: "failed" });
        expect(thread.messages._arr.map((m) => m.id)).toEqual([10, 12]);
    });
});
