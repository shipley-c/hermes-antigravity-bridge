// Hermes Desktop / Webapp plugin for local Google Antigravity (agy --hub) and Kanban MCP setup.
import { useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'
import * as pluginSdk from '@hermes/plugin-sdk'

const { ROUTES_AREA, SIDEBAR_NAV_AREA } = pluginSdk

const POLL_MS = 30_000
const GREEN = '#22c55e'
const GRAY = '#71717a'
const RED = '#ef4444'

const BTN_PRIMARY = {
  background: '#3b82f6',
  border: 0,
  borderRadius: 8,
  color: '#fff',
  cursor: 'pointer',
  fontSize: 13,
  fontWeight: 600,
  minHeight: 38,
  padding: '8px 16px'
}

const BTN_SECONDARY = {
  background: 'rgba(255,255,255,0.08)',
  border: '1px solid rgba(255,255,255,0.14)',
  borderRadius: 8,
  color: 'inherit',
  cursor: 'pointer',
  fontSize: 12,
  fontWeight: 500,
  minHeight: 34,
  padding: '6px 12px'
}

function withDarkHostTheme(url) {
  if (!url) return url
  const hashIdx = url.indexOf('#')
  const main = hashIdx === -1 ? url : url.slice(0, hashIdx)
  const hash = hashIdx === -1 ? '' : url.slice(hashIdx)
  if (main.includes('hostTheme=')) return url
  const sep = main.includes('?') ? '&' : '?'
  return `${main}${sep}hostTheme=dark${hash}`
}

function pickHubIframeUrl(data) {
  if (!data) return ''
  const isHttpPage =
    typeof window !== 'undefined' &&
    (window.location?.protocol === 'http:' || window.location?.protocol === 'https:')
  // Behind Hermes's gated auth (cookie-authenticated HTTPS), iframe requests automatically
  // carry the session cookie and work same-origin via /api/plugins/hermes-antigravity-bridge/hub/.
  // In loopback Webapp mode (session token in header only) or Electron Desktop, use direct_url.
  if (isHttpPage && data.auth_mode === 'gated' && data.hub_url) {
    return withDarkHostTheme(data.hub_url)
  }
  return withDarkHostTheme(data.direct_url || data.hub_url || '')
}

async function callPluginApi(ctx, path, opts = {}) {
  const isHttpPage =
    typeof window !== 'undefined' &&
    (window.location?.protocol === 'http:' || window.location?.protocol === 'https:')
  if (!isHttpPage) {
    return ctx.rest(path, opts)
  }
  const suffix = path.startsWith('/') ? path : `/${path}`
  const rawBasePath = typeof window.__HERMES_BASE_PATH__ === 'string' ? window.__HERMES_BASE_PATH__ : ''
  const basePath = /^\/(?!\/|\\)/.test(rawBasePath) ? rawBasePath.replace(/\/+$/, '') : ''
  const headers = {}
  try {
    const key = `hermes.webapp.session.v1:${JSON.stringify([window.location.origin, basePath])}`
    const tok = window.sessionStorage.getItem(key)
    if (tok) headers['X-Hermes-Session-Token'] = tok
  } catch {}
  let body
  if (opts.body !== undefined) {
    headers['content-type'] = 'application/json'
    body = JSON.stringify(opts.body)
  }
  // Call the launch profile's mounted plugin router directly without ?profile= so selecting
  // a secondary agent in the sidebar does not trigger Hermes's per-profile 404 refusal.
  const res = await fetch(`${basePath}/api/plugins/hermes-antigravity-bridge${suffix}`, {
    method: opts.method || 'GET',
    credentials: 'same-origin',
    cache: 'no-store',
    headers,
    body
  })
  if (res.status === 401) {
    return ctx.rest(path, opts)
  }
  if (!res.ok) {
    const text = await res.text().catch(() => '')
    let detail = text || res.statusText || 'Request failed'
    try {
      const parsed = JSON.parse(text)
      if (parsed && typeof parsed.detail === 'string') detail = parsed.detail
      else if (parsed && typeof parsed.error === 'string') detail = parsed.error
    } catch {}
    throw new Error(`${res.status}: ${detail}`)
  }
  return res.json()
}

function AgyHubPage({ ctx }) {
  const [phase, setPhase] = useState('checking') // checking | starting | ready | stopped | error
  const [hubUrl, setHubUrl] = useState('')
  const [statusData, setStatusData] = useState(null)
  const [error, setError] = useState('')
  const [kanbanMsg, setKanbanMsg] = useState('')
  const [busyKanban, setBusyKanban] = useState(false)
  const mountedRef = useRef(true)
  const pollRef = useRef(null)
  const reqSeqRef = useRef(0)

  const clearPoll = () => {
    if (pollRef.current) {
      clearTimeout(pollRef.current)
      pollRef.current = null
    }
  }

  const startHub = async () => {
    clearPoll()
    const seq = ++reqSeqRef.current
    setError('')
    setPhase('starting')
    setHubUrl('')
    try {
      const data = await callPluginApi(ctx, '/start', { method: 'POST' })
      if (!mountedRef.current || seq !== reqSeqRef.current) return
      setStatusData(data)
      const target = pickHubIframeUrl(data)
      if (!data?.running || !target) {
        setHubUrl('')
        setError((data && data.error) || 'Google Antigravity did not return a hub URL.')
        setPhase('error')
        return
      }
      setHubUrl(target)
      setPhase('ready')
    } catch (err) {
      if (!mountedRef.current || seq !== reqSeqRef.current) return
      setHubUrl('')
      setError(err?.message || 'Failed to start agy --hub.')
      setPhase('error')
    }
  }

  const setupKanban = async () => {
    setBusyKanban(true)
    setKanbanMsg('')
    try {
      const kb = await callPluginApi(ctx, '/kanban/setup', { method: 'POST' })
      if (!mountedRef.current) return
      setStatusData(prev => (prev ? { ...prev, kanban: kb } : prev))
      setKanbanMsg(
        kb?.gateway_sock_found
          ? 'Kanban MCP configured (gateway.sock ready).'
          : 'Kanban MCP configured (start `hermes gateway` to expose gateway.sock).'
      )
    } catch (err) {
      if (!mountedRef.current) return
      setKanbanMsg(err?.message || 'Failed to configure Kanban MCP.')
    } finally {
      if (mountedRef.current) setBusyKanban(false)
    }
  }

  useEffect(() => {
    mountedRef.current = true
    let active = true

    const pollStatus = async () => {
      if (!active) return
      const seq = ++reqSeqRef.current
      try {
        const data = await callPluginApi(ctx, '/status')
        if (!active || seq !== reqSeqRef.current) return
        setStatusData(data)
        if (data?.running) {
          const target = pickHubIframeUrl(data)
          if (target) {
            setHubUrl(prev => (prev === target ? prev : target))
            setPhase(prev => (prev === 'starting' ? prev : 'ready'))
          }
        } else {
          setHubUrl('')
          setPhase(prev => (prev === 'starting' || prev === 'error' ? prev : 'stopped'))
        }
      } catch {}
      if (active) pollRef.current = setTimeout(pollStatus, POLL_MS)
    }

    const init = async () => {
      try {
        const data = await callPluginApi(ctx, '/status')
        if (!active) return
        setStatusData(data)
        if (data?.running) {
          const target = pickHubIframeUrl(data)
          if (target) {
            setHubUrl(target)
            setPhase('ready')
          } else {
            setPhase('stopped')
          }
        } else if (data?.auto_start !== false) {
          await startHub()
        } else {
          setPhase('stopped')
        }
        if (active) pollRef.current = setTimeout(pollStatus, POLL_MS)
      } catch (err) {
        if (!active) return
        setError(err?.message || 'Could not reach hermes-antigravity-bridge plugin backend.')
        setPhase('error')
      }
    }

    init()
    return () => {
      active = false
      mountedRef.current = false
      clearPoll()
    }
  }, [])

  const overlayStyle = {
    alignItems: 'center',
    background: '#0d1015',
    boxSizing: 'border-box',
    color: '#ececf0',
    display: 'flex',
    flexDirection: 'column',
    fontFamily: 'system-ui, -apple-system, BlinkMacSystemFont, sans-serif',
    gap: 12,
    height: '100%',
    justifyContent: 'center',
    padding: 24,
    textAlign: 'center',
    width: '100%'
  }

  if (phase === 'ready' && hubUrl) {
    return jsx('iframe', {
      allow: 'clipboard-read; clipboard-write',
      referrerPolicy: 'no-referrer',
      src: hubUrl,
      style: { border: 0, display: 'block', height: '100%', width: '100%' },
      title: 'Google Antigravity'
    })
  }

  const kanbanReady = Boolean(statusData?.kanban?.mcp_configured && statusData?.kanban?.skill_installed)

  if (phase === 'stopped') {
    return jsxs('div', {
      style: overlayStyle,
      children: [
        jsx('h2', { children: 'Google Antigravity is stopped', style: { fontSize: 20, fontWeight: 600, margin: 0 } }),
        jsx('p', {
          children: `Start local agy --hub${statusData?.port ? ` on 127.0.0.1:${statusData.port}` : ''} to open your workspace.`,
          style: { color: '#9ca3af', fontSize: 13, margin: '0 0 6px', maxWidth: 440 }
        }),
        jsxs('div', {
          style: { display: 'flex', flexWrap: 'wrap', gap: 10, justifyContent: 'center' },
          children: [
            jsx('button', { children: 'Start Google Antigravity', onClick: startHub, style: BTN_PRIMARY, type: 'button' }),
            jsx('button', {
              children: busyKanban
                ? 'Configuring Kanban MCP…'
                : kanbanReady
                  ? 'Reinstall Kanban MCP'
                  : 'Setup Kanban MCP',
              disabled: busyKanban,
              onClick: setupKanban,
              style: BTN_SECONDARY,
              type: 'button'
            })
          ]
        }),
        kanbanMsg ? jsx('p', { children: kanbanMsg, style: { color: '#93c5fd', fontSize: 12, margin: 0 } }) : null
      ]
    })
  }

  if (phase === 'error') {
    return jsxs('div', {
      style: overlayStyle,
      children: [
        jsx('h2', { children: 'Google Antigravity could not start', style: { fontSize: 18, fontWeight: 600, margin: 0 } }),
        jsx('p', {
          children: error || 'Unexpected error.',
          style: { color: '#fca5a5', fontSize: 13, margin: '0 0 6px', maxWidth: 500, whiteSpace: 'pre-wrap' }
        }),
        jsx('button', { children: 'Try again', onClick: startHub, style: BTN_PRIMARY, type: 'button' })
      ]
    })
  }

  return jsxs('div', {
    style: overlayStyle,
    children: [
      jsx('h2', {
        children: phase === 'checking' ? 'Loading Google Antigravity…' : 'Starting Google Antigravity…',
        style: { fontSize: 18, fontWeight: 600, margin: 0 }
      }),
      jsx('p', {
        children: 'Launching local agy --hub on this machine.',
        style: { color: '#9ca3af', fontSize: 13, margin: 0, maxWidth: 420 }
      })
    ]
  })
}

const MENU_ROW = {
  background: 'none',
  border: 0,
  color: 'inherit',
  cursor: 'pointer',
  display: 'block',
  font: 'inherit',
  fontSize: 12,
  minHeight: 36,
  padding: '6px 12px',
  textAlign: 'left',
  width: '100%'
}

function StatusChip({ ctx }) {
  const [status, setStatus] = useState(null)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const rootRef = useRef(null)
  const mountedRef = useRef(true)
  const seqRef = useRef(0)

  const refresh = async () => {
    const seq = ++seqRef.current
    try {
      const data = await callPluginApi(ctx, '/status')
      if (!mountedRef.current || seq !== seqRef.current) return
      setStatus(data)
    } catch {
      if (!mountedRef.current || seq !== seqRef.current) return
      setStatus(null)
    }
  }

  useEffect(() => {
    mountedRef.current = true
    refresh()
    const timer = setInterval(refresh, POLL_MS)
    return () => {
      mountedRef.current = false
      clearInterval(timer)
    }
  }, [])

  useEffect(() => {
    if (!open) return
    const onDocDown = ev => {
      if (rootRef.current && !rootRef.current.contains(ev.target)) setOpen(false)
    }
    document.addEventListener('pointerdown', onDocDown)
    return () => document.removeEventListener('pointerdown', onDocDown)
  }, [open])

  const act = async (path, label) => {
    setBusy(true)
    setNotice('')
    try {
      const data = await callPluginApi(ctx, path, { method: 'POST' })
      if (path === '/kanban/setup') {
        setStatus(prev => (prev ? { ...prev, kanban: data } : prev))
        setNotice('Kanban MCP configured.')
      } else {
        setStatus(data)
        setNotice(`${label} succeeded.`)
      }
    } catch (err) {
      setNotice(err?.message || `${label} failed.`)
    } finally {
      setBusy(false)
    }
  }

  const running = Boolean(status?.running)
  const kanbanReady = Boolean(status?.kanban?.mcp_configured && status?.kanban?.skill_installed)
  const dotColor = status === null ? RED : running ? GREEN : GRAY

  return jsxs('div', {
    ref: rootRef,
    style: { display: 'inline-flex', position: 'relative' },
    children: [
      jsxs('button', {
        'aria-expanded': open,
        'aria-label': `Antigravity: ${running ? 'Running' : 'Stopped'}`,
        onClick: () => {
          setOpen(v => !v)
          refresh()
        },
        style: {
          alignItems: 'center',
          background: 'transparent',
          border: 0,
          color: 'inherit',
          cursor: 'pointer',
          display: 'inline-flex',
          font: 'inherit',
          fontSize: 12,
          gap: 6,
          padding: '2px 6px'
        },
        type: 'button',
        children: [
          jsx('span', {
            style: {
              background: dotColor,
              borderRadius: '50%',
              display: 'inline-block',
              height: 7,
              width: 7
            }
          }),
          jsx('span', { children: 'Antigravity' })
        ]
      }),
      open
        ? jsxs('div', {
            style: {
              background: '#18181b',
              border: '1px solid rgba(255,255,255,0.12)',
              borderRadius: 8,
              bottom: '100%',
              boxShadow: '0 8px 24px rgba(0,0,0,0.4)',
              color: '#f4f4f5',
              marginBottom: 8,
              minWidth: 230,
              padding: '6px 0',
              position: 'absolute',
              right: 0,
              zIndex: 50
            },
            children: [
              jsxs('div', {
                style: { borderBottom: '1px solid rgba(255,255,255,0.08)', fontSize: 11, padding: '6px 12px 8px' },
                children: [
                  jsx('div', {
                    children: running ? `agy --hub running (:${status.port})` : 'agy --hub stopped',
                    style: { fontWeight: 600 }
                  }),
                  jsx('div', {
                    children: `Kanban MCP: ${kanbanReady ? 'configured' : 'not configured'}`,
                    style: { color: '#a1a1aa', marginTop: 2 }
                  })
                ]
              }),
              !running
                ? jsx('button', {
                    children: 'Start agy --hub',
                    disabled: busy,
                    onClick: () => act('/start', 'Start'),
                    style: MENU_ROW,
                    type: 'button'
                  })
                : jsxs('div', {
                    children: [
                      jsx('button', {
                        children: 'Restart agy --hub',
                        disabled: busy,
                        onClick: () => act('/restart', 'Restart'),
                        style: MENU_ROW,
                        type: 'button'
                      }),
                      jsx('button', {
                        children: 'Stop agy --hub',
                        disabled: busy,
                        onClick: () => act('/stop', 'Stop'),
                        style: MENU_ROW,
                        type: 'button'
                      })
                    ]
                  }),
              jsx('button', {
                children: kanbanReady ? 'Re-sync Kanban MCP' : 'Setup Kanban MCP',
                disabled: busy,
                onClick: () => act('/kanban/setup', 'Kanban setup'),
                style: MENU_ROW,
                type: 'button'
              }),
              notice
                ? jsx('div', {
                    children: notice,
                    style: { color: '#93c5fd', fontSize: 11, padding: '4px 12px' }
                  })
                : null
            ]
          })
        : null
    ]
  })
}

export default {
  id: 'hermes-antigravity-bridge',
  name: 'Google Antigravity',
  register(ctx) {
    ctx.register({
      area: 'statusBar.right',
      id: 'hermes-antigravity-status',
      order: -80,
      render: () => jsx(StatusChip, { ctx })
    })
    if (SIDEBAR_NAV_AREA && ROUTES_AREA) {
      ctx.register({
        area: ROUTES_AREA,
        id: 'hermes-antigravity-page',
        data: { path: '/antigravity' },
        render: () => jsx(AgyHubPage, { ctx })
      })
      ctx.register({
        area: SIDEBAR_NAV_AREA,
        id: 'hermes-antigravity-nav',
        order: 55,
        data: { codicon: 'sparkle', label: 'Google Antigravity', path: '/antigravity' }
      })
    }
  }
}
