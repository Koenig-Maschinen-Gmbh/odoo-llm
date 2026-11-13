/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";

/**
 * UI-09 H1/H2 — Pure helpers for the HUD live phase indicator + run-summary chip.
 *
 * Extracted from ``llm_store_service.js`` (phase mapping) and
 * ``llm_thread_hud.js`` (label formatting) so the logic can be Hoot-tested
 * without mounting services. The store and HUD import these helpers; the
 * tests exercise them directly.
 *
 * Hoot API notes: ``_t()`` returns a ``LazyTranslatedString`` when the
 * translation cache is not loaded — do NOT coerce it (no ``String(s)``,
 * no ``s + ""``, no template literal). The tests assert on the *key*
 * (which phase), not the translated text.
 */

/**
 * Map a normalized orchestration bus event to a canonical phase string.
 *
 * The phase is an additive field on ``threadRunState`` — existing consumers
 * (sidebar) ignore it; the HUD reads it. The phases form a linear progression:
 *   analyzing → dispatching → gathering → synthesizing → done
 *
 * @param {string} normalizedEvent - The event name (run_started, expert_dispatched, etc.)
 * @returns {string|null} The phase string, or null for unrecognized events.
 */
export function eventToPhase(normalizedEvent) {
    const map = {
        run_started: "analyzing",
        expert_dispatched: "dispatching",
        expert_completed: "gathering",
        expert_failed: "gathering",
        run_done: "done",
        run_failed: "failed",
        run_cancelled: "cancelled",
        run_killed: "killed",
        run_timed_out: "timed_out",
        run_paused: "paused",
    };
    return map[normalizedEvent] || null;
}

/**
 * The canonical phase labels shown in the HUD.
 *
 * Returns ``_t()`` lazy strings — callers must use ``t-out`` in templates
 * (NOT string comparison). For boolean checks, use ``phaseIsDone`` /
 * ``phaseIsFailed`` getters instead of comparing the label.
 */
export const PHASE_LABELS = {
    analyzing: _t("Analyzing…"),
    dispatching: _t("Dispatching expert…"),
    gathering: _t("Gathering results…"),
    synthesizing: _t("Synthesizing answer…"),
    done: _t("Done"),
    failed: _t("Failed"),
    cancelled: _t("Cancelled"),
    paused: _t("Awaiting approval"),
    killed: _t("Killed"),
    timed_out: _t("Timed out"),
};

/**
 * Get the phase label for a phase string. Returns "Idle" for null/undefined.
 *
 * @param {string|null|undefined} phase - The phase string.
 * @returns {string} The translated label (a ``_t()`` lazy string).
 */
export function getPhaseLabel(phase) {
    if (!phase) {
        return _t("Idle");
    }
    return PHASE_LABELS[phase] || _t("Idle");
}

/**
 * Format the run-summary chip text: "✓ 3 tools · 2 experts · 4.2s".
 *
 * Uses plain English strings (NOT ``_t()``) so the utility is pure and
 * testable in Hoot without the translation cache. The HUD component wraps
 * the result in ``t-out`` — if German translations are needed for the
 * "tool"/"expert"/"s" labels later, they can be added at the component
 * level via a label map. For now the chip is short enough that English
 * labels are acceptable (the ✓ and numbers are language-neutral).
 *
 * @param {Object|null} summary - The run summary object from ``getRunSummary``.
 *   { durationSec, expertCount, toolCount, shownAt }
 * @returns {string} The formatted chip text, or "" if summary is null/empty.
 */
export function formatRunSummary(summary) {
    if (!summary) {
        return "";
    }
    const parts = [];
    if (summary.toolCount > 0) {
        const suffix = summary.toolCount === 1 ? " tool" : " tools";
        parts.push(`${summary.toolCount}${suffix}`);
    }
    if (summary.expertCount > 0) {
        const suffix = summary.expertCount === 1 ? " expert" : " experts";
        parts.push(`${summary.expertCount}${suffix}`);
    }
    if (summary.durationSec > 0) {
        parts.push(`${summary.durationSec}s`);
    }
    if (!parts.length) {
        return "";
    }
    return `✓ ${parts.join(" · ")}`;
}

/**
 * UI-12 — normalize the HUD run-health indicators from a threadRunState.
 *
 * Returns three counts rendered as subtle HUD spans (only non-zero values
 * are shown — same pattern as the existing tokens/cost spans):
 *   - ``experts``: live "N experts running" (dispatched minus completed/
 *     failed) — only meaningful while the run is active.
 *   - ``tools``: cumulative tool calls for the current run — live during
 *     the run; after completion the run-summary chip covers this.
 *   - ``errors``: expert/tool failures for the current/last run — persists
 *     after a failed run until the next ``run_started`` resets it.
 *
 * These are NOT debug-only: every user gets a "system health" sense while
 * waiting for the answer.
 *
 * @param {Object|null} threadRunState - The thread's run state object.
 * @returns {{experts: number, tools: number, errors: number}}
 */
export function getRunHealth(threadRunState) {
    if (!threadRunState) {
        return { experts: 0, tools: 0, errors: 0 };
    }
    const running = threadRunState.state === "running";
    return {
        experts: running ? threadRunState.expertsRunning || 0 : 0,
        tools: running ? threadRunState.toolCount || 0 : 0,
        errors: threadRunState.errorCount || 0,
    };
}

/**
 * Whether ``message`` is the last message of ``messages`` that carries an
 * ``llm_role`` (or, with ``role``, the last one of that role) — the answer
 * that gets "Regenerate", the question that gets "Edit" (UX (d2)/(d3)).
 *
 * @param {Array|null} messages - The thread's messages, oldest first.
 * @param {Object|null} message
 * @param {string|null} role - "user" for the last question; null = any llm role.
 * @returns {boolean}
 */
export function isLastLlmMessage(messages, message, role = null) {
    if (!messages || !message) {
        return false;
    }
    for (let i = messages.length - 1; i >= 0; i--) {
        const candidate = messages[i];
        if (role ? candidate.llm_role === role : Boolean(candidate.llm_role)) {
            return candidate.id === message.id;
        }
    }
    return false;
}

/**
 * Whether an answer shows its action row (thumbs, regenerate). The LAST
 * answer hides it while a run is active — the streamed answer is not final
 * yet (browser re-check 2026-11-13 09:57Z: the row came back 12.7 s before
 * the run ended). Older answers keep theirs.
 *
 * @param {boolean} isLast - The message is the thread's last llm message.
 * @param {string|undefined} runState - The thread's run state.
 * @returns {boolean}
 */
export function answerActionsVisible(isLast, runState) {
    return !(isLast && (runState === "running" || runState === "pending"));
}

/**
 * The vote after a thumbs click (UX (d4)): clicking the active thumb clears
 * the vote, clicking the other one switches it.
 *
 * @param {number|undefined} current - The stored vote (1, -1 or 0).
 * @param {number} clicked - 1 (up) or -1 (down).
 * @returns {number}
 */
export function nextVote(current, clicked) {
    return (current || 0) === clicked ? 0 : clicked;
}

/**
 * Whole seconds the model spent reasoning (first → last reasoning chunk),
 * at least 1 — for the "Thought for N s" label (UX (e), 2026-11-13). The
 * timing lives in the message's client-side ``body_json`` (set by the store
 * while chunks stream); null when it is missing (reloaded message).
 *
 * @param {Object|null} bodyJson - The message's ``body_json``.
 * @returns {number|null}
 */
export function reasoningSeconds(bodyJson) {
    const started = bodyJson?.reasoning_started_ms;
    const ended = bodyJson?.reasoning_ended_ms;
    if (typeof started !== "number" || typeof ended !== "number" || ended < started) {
        return null;
    }
    return Math.max(1, Math.round((ended - started) / 1000));
}

/**
 * True when a thread's run went from active (pending/running) to anything
 * else (done, failed, cancelled, cleared). The HUD reloads its thread stats
 * (model, tokens, cost, context) at that moment — before, it loaded them
 * only on mount / thread switch and showed stale values after every run
 * (browser check 2026-11-12).
 *
 * @param {string|undefined} previousState - The run state seen last.
 * @param {string|undefined} nextState - The current run state.
 * @returns {boolean}
 */
export function runJustEnded(previousState, nextState) {
    const isActive = (state) => state === "running" || state === "pending";
    return isActive(previousState) && !isActive(nextState);
}

/**
 * Check if the run-summary should be visible (30s auto-dismiss).
 *
 * @param {Object} threadRunState - The thread's run state object.
 * @param {number} now - Current timestamp (epoch ms). Defaults to Date.now().
 * @returns {Object|null} The summary object if visible, null otherwise.
 */
export function getVisibleRunSummary(threadRunState, now = Date.now()) {
    if (!threadRunState || !threadRunState.lastRunSummary) {
        return null;
    }
    // Hide if a new run has started.
    if (threadRunState.state === "running") {
        return null;
    }
    // Auto-dismiss after 30s.
    const elapsed = now - (threadRunState.lastRunSummary.shownAt || 0);
    if (elapsed > 30000) {
        return null;
    }
    return threadRunState.lastRunSummary;
}

/**
 * UI-13 — the running tool step of a payload of bus messages.
 *
 * Returns ``{toolName, title}`` of the LAST tool message (``llm_role ===
 * 'tool'``) in ``messages``, or ``null`` when there is none. ``title`` is the
 * server-sent ``llm_tool_title`` (``llm.tool.title``, serialized by
 * ``mail.message._extras_to_store``) or ``""``.
 *
 * @param {Array|null} messages - ``mail.message`` store payload entries.
 * @returns {Object|null} ``{toolName, title}`` or ``null``.
 */
export function lastToolStep(messages) {
    let step = null;
    for (const m of messages || []) {
        if (m?.llm_role === "tool") {
            step = {
                toolName: m.body_json?.tool_name || "",
                title: m.llm_tool_title || "",
            };
        }
    }
    return step;
}

/**
 * UI-13 — the readable name of a tool step: the tool title, else the
 * technical name with underscores as spaces. Pure (no ``_t``); the HUD wraps
 * it in its translated "Using %s…" label.
 *
 * @param {Object|null} step - ``{toolName, title}`` from ``lastToolStep``.
 * @returns {String} The readable step name, or ``""``.
 */
export function toolStepTitle(step) {
    if (!step) {
        return "";
    }
    if (step.title) {
        return step.title;
    }
    return (step.toolName || "").replace(/_/g, " ").trim();
}
