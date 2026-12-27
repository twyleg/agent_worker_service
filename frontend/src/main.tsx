import { createRoot } from 'react-dom/client'
import { BrowserRouter, Link, NavLink, Route, Routes, useLocation } from 'react-router-dom'
import { useEffect, useState } from 'react'
import 'bootstrap/dist/css/bootstrap.min.css'
import 'bootstrap-icons/font/bootstrap-icons.css'
import './style.css'
import { useConnection, useResource } from './api/live'
import { CodexUsageSummary, useCodexUsage } from './components/CodexUsage'
import { stamp } from './components/Common'
import { Dashboard } from './pages/Dashboard'
import { Jobs, JobDetails } from './pages/Jobs'
import { Repositories } from './pages/Repositories'
import { SettingsPage } from './pages/Settings'

const themeModes = [
  { value: 'light', label: 'Light', icon: 'sun' },
  { value: 'system', label: 'System', icon: 'display' },
  { value: 'dark', label: 'Dark', icon: 'moon-stars' },
]

function Theme() {
  const root = document.documentElement
  const [mode, setMode] = useState(root.dataset.preference ?? 'system')

  function changeTheme(next: string) {
    setMode(next)
    root.dataset.preference = next
    window.dispatchEvent(new Event('themechange'))
    try {
      localStorage.setItem('agent-worker-theme', next)
    } catch {}
  }

  return (
    <div className="btn-group btn-group-sm" role="radiogroup" aria-label="Theme">
      {themeModes.map(({ value, label, icon }) => (
        <div className="btn-group" key={value}>
          <input
            className="btn-check"
            type="radio"
            name="theme"
            id={'theme-' + value}
            checked={mode === value}
            onChange={() => changeTheme(value)}
          />
          <label className="btn btn-sm btn-outline-secondary" htmlFor={'theme-' + value} title={label}>
            <i className={'bi bi-' + icon} aria-hidden="true" />
            <span className="visually-hidden">{label}</span>
          </label>
        </div>
      ))}
    </div>
  )
}
const pages = {
  '/': 'Dashboard',
  '/jobs': 'Job history',
  '/repositories': 'Repositories',
  '/settings': 'Settings',
}
function App() {
  const status = useConnection()
  const version = useResource<{ version: string; commit?: string | null; build_time?: string | null }>(
    'version',
  )
  const usage = useCodexUsage()
  const buildTime = version.data?.build_time
  const commit = version.data?.commit
  const connected = status === 'Connected'
  const { pathname } = useLocation()
  useEffect(() => {
    const title =
      pages[pathname as keyof typeof pages] ??
      (pathname.startsWith('/jobs/') ? 'Job #' + pathname.slice(6) : 'Page not found')
    document.title = title + ' · Agent Worker Service'
  }, [pathname])
  return (
    <>
      <header className="sticky-top border-bottom">
        <div className="container d-flex align-items-center flex-wrap">
          <Link className="brand" to="/">
            Agent Worker <span>Service</span>
          </Link>
          <nav className="d-flex flex-wrap gap-3" aria-label="Main navigation">
            {Object.entries(pages).map(([url, name]) => (
              <NavLink key={url} to={url}>
                {name}
              </NavLink>
            ))}
          </nav>
          <div className="header-controls d-flex align-items-center gap-3 ms-lg-auto">
            <span
              role="status"
              title={status}
              className={connected ? 'accent' : 'text-warning-emphasis'}
            >
              <i
                className={
                  'bi ' +
                  (connected ? 'bi-wifi' : status === 'Connecting…' ? 'bi-wifi-1' : 'bi-wifi-off')
                }
                aria-hidden="true"
              />
              <span className="visually-hidden">{status}</span>
            </span>
            <Theme />
            <CodexUsageSummary resource={usage} />
            <small>
              <span className="d-block">
                v{version.data?.version ?? '…'}
                {commit && (
                  <>
                    {' '}
                    · <span title={'Git commit ' + commit}>{commit.slice(0, 7)}</span>
                  </>
                )}
              </span>
              {buildTime ? (
                <time dateTime={buildTime} title={'Built ' + stamp(buildTime)}>
                  {stamp(buildTime)}
                </time>
              ) : (
                version.data && <span>Build time unavailable</span>
              )}
            </small>
          </div>
        </div>
      </header>
      <main className="container">
        <Routes>
          <Route path="/" element={<Dashboard usage={usage} />} />
          <Route path="/jobs" element={<Jobs />} />
          <Route path="/jobs/:id" element={<JobDetails />} />
          <Route path="/repositories" element={<Repositories />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route
            path="*"
            element={
              <>
                <h1>Page not found</h1>
                <Link to="/">Return to dashboard</Link>
              </>
            }
          />
        </Routes>
      </main>
      <footer className="container">
        <a href="/docs">API documentation</a> · Agent Worker Service {version.data?.version}
      </footer>
    </>
  )
}
createRoot(document.getElementById('root')!).render(
  <BrowserRouter>
    <App />
  </BrowserRouter>,
)
