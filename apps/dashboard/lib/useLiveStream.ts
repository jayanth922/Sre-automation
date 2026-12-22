"use client"

import { useSyncExternalStore } from "react"

import { api, onSessionEnd } from "./auth-context"

// Live incident/insight stream over WebSocket — the push replacement for polling.
// Connects to the agent runtime's /ws endpoints (see src/sre_agent/agent_runtime.py)
// on the browser's own origin: Helm's ingress routes /ws straight to the API,
// and everywhere else proxy.ts forwards it there.
//
// One socket per stream path, shared by every component that subscribes to it:
// the cluster layout, the toasts and the page underneath all read the same
// incidents feed. Reconnects pass the last durable cursor so the server replays
// only what was missed.

export interface LiveEvent {
    type: string
    payload: Record<string, unknown>
    incident_id?: string | null
    ts: string
    v?: number
    org_id?: string | null
    id?: string
    cursor?: string | null
    // Set by the server on the history it backfills to a connection that
    // arrived without a cursor: already true when the page loaded its data,
    // so it is shown but never announced or refetched for.
    replay?: boolean
}

export type LiveChannel = "insights" | "incidents"

export interface LiveSnapshot {
    // Rolling window of events, newest last.
    events: LiveEvent[]
    // Live (non-backfill) events accepted since the stream opened. It only
    // grows, so compare it — not events.length, which stops changing once the
    // window is full — to notice that something new arrived.
    received: number
    connected: boolean
}

interface WsTicketResponse {
    ticket: string
    expires_in: number
}

const MAX_EVENTS = 200
// A stream outlives its last subscriber briefly, so a remount (a navigation
// that swaps pages, React's dev double-mount) keeps the open socket.
const IDLE_CLOSE_MS = 2000
const EMPTY: LiveSnapshot = { events: [], received: 0, connected: false }

// One stream per path. A stream registers itself while running and leaves when
// it stops, so the next subscriber to that path starts a fresh one.
const streams = new Map<string, LiveStream>()

// Without this a stream outlives sign-out by its idle grace, and the server
// closing it sends it back for a ticket the ended session cannot have.
onSessionEnd(() => [...streams.values()].forEach((stream) => stream.stop()))

function wsUrl(path: string): string {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:"
    return `${proto}//${window.location.host}${path}`
}

class LiveStream {
    private snapshot: LiveSnapshot = EMPTY
    private readonly listeners = new Set<() => void>()
    private ws: WebSocket | null = null
    private cursor: string | null = null
    private retry = 0
    private connecting = false
    private retryTimer: ReturnType<typeof setTimeout> | undefined
    private idleTimer: ReturnType<typeof setTimeout> | undefined
    // Bumped on every start and stop; async work from an older generation
    // (a ticket request in flight, a socket closing) must not touch this one.
    private generation = 0

    constructor(private readonly path: string) {}

    getSnapshot = (): LiveSnapshot => this.snapshot

    subscribe = (listener: () => void): (() => void) => {
        this.listeners.add(listener)
        if (this.idleTimer) {
            clearTimeout(this.idleTimer)
            this.idleTimer = undefined
        } else if (this.listeners.size === 1 && !this.running()) {
            this.start()
        }
        return () => {
            this.listeners.delete(listener)
            if (this.listeners.size === 0) {
                this.idleTimer = setTimeout(() => this.stop(), IDLE_CLOSE_MS)
            }
        }
    }

    private running(): boolean {
        return this.ws !== null || this.retryTimer !== undefined || this.connecting
    }

    private start() {
        if (!streams.has(this.path)) streams.set(this.path, this)
        this.generation += 1
        this.retry = 0
        void this.connect(this.generation)
    }

    stop() {
        if (this.idleTimer) clearTimeout(this.idleTimer)
        this.idleTimer = undefined
        this.generation += 1
        if (this.retryTimer) clearTimeout(this.retryTimer)
        this.retryTimer = undefined
        this.connecting = false
        const ws = this.ws
        this.ws = null
        ws?.close()
        // The next subscriber starts from a clean history, as the page that
        // mounts it fetches its own current state.
        this.cursor = null
        this.snapshot = EMPTY
        if (streams.get(this.path) === this) streams.delete(this.path)
    }

    private update(next: Partial<LiveSnapshot>) {
        const current = this.snapshot
        const keys = Object.keys(next) as (keyof LiveSnapshot)[]
        if (keys.every((key) => current[key] === next[key])) return
        this.snapshot = { ...current, ...next }
        this.listeners.forEach((listener) => listener())
    }

    private scheduleReconnect(gen: number) {
        if (gen !== this.generation) return
        this.retry += 1
        const ceiling = Math.min(1000 * 2 ** this.retry, 15000)
        // Jitter, so every open console does not reconnect to a restarted API
        // in the same instant.
        const delay = ceiling / 2 + Math.random() * (ceiling / 2)
        this.retryTimer = setTimeout(() => {
            this.retryTimer = undefined
            void this.connect(gen)
        }, delay)
    }

    private async connect(gen: number) {
        if (gen !== this.generation) return
        this.connecting = true
        // A ticket is intentionally minted for every connection attempt,
        // including reconnects, so an expired ticket is never reused.
        let ticket: string
        try {
            const response = await api.post<WsTicketResponse>("/ws-tickets")
            ticket = response.data.ticket
        } catch {
            if (gen !== this.generation) return
            this.connecting = false
            this.update({ connected: false })
            this.scheduleReconnect(gen)
            return
        }
        if (gen !== this.generation) return
        this.connecting = false

        const params = new URLSearchParams()
        params.set("ticket", ticket)
        if (this.cursor) params.set("cursor", this.cursor)
        const ws = new WebSocket(`${wsUrl(this.path)}?${params.toString()}`)
        this.ws = ws

        ws.onopen = () => {
            if (ws !== this.ws) return
            this.retry = 0
            this.update({ connected: true })
        }
        ws.onmessage = (msg) => {
            if (ws !== this.ws) return
            this.accept(msg.data)
        }
        ws.onclose = () => {
            if (ws !== this.ws) return
            this.ws = null
            this.update({ connected: false })
            this.scheduleReconnect(gen)
        }
        ws.onerror = () => ws.close()
    }

    private accept(raw: unknown) {
        let event: LiveEvent
        try {
            event = JSON.parse(String(raw)) as LiveEvent
        } catch {
            return // ignore malformed frames
        }
        if (event.cursor) this.cursor = event.cursor
        const { events, received } = this.snapshot
        if (event.id && events.some((existing) => existing.id === event.id)) return
        this.update({
            events: [...events.slice(-(MAX_EVENTS - 1)), event],
            received: event.replay ? received : received + 1,
        })
    }
}

function streamFor(path: string): LiveStream {
    let stream = streams.get(path)
    if (!stream) {
        stream = new LiveStream(path)
        streams.set(path, stream)
    }
    return stream
}

const noSubscription = () => () => {}
const emptySnapshot = () => EMPTY

/**
 * Subscribe to a live stream. Pass an incident id for that incident's conversation,
 * a channel ("incidents" for the org-wide incident lifecycle feed, "insights" for
 * health insights), or nothing (defaults to insights). Returns the rolling event
 * window (newest last), the count of live events received, and the connection
 * state. Reconnects with jittered backoff and resumes from the last event cursor.
 */
export function useLiveStream(incidentId?: string, opts?: { channel?: LiveChannel }): LiveSnapshot {
    const path = incidentId
        ? `/ws/incidents/${encodeURIComponent(incidentId)}`
        : opts?.channel === "incidents"
            ? "/ws/incidents"
            : "/ws/insights"
    // Server rendering never opens sockets; the client hydrates from the same
    // empty snapshot and connects after mount.
    const stream = typeof window === "undefined" ? null : streamFor(path)
    return useSyncExternalStore(
        stream ? stream.subscribe : noSubscription,
        stream ? stream.getSnapshot : emptySnapshot,
        emptySnapshot,
    )
}
