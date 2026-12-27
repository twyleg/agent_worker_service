import { createRoot } from 'react-dom/client'
import { BrowserRouter, Link, NavLink, Route, Routes, useLocation } from 'react-router-dom'
import { useEffect, useState } from 'react'
import 'bootstrap/dist/css/bootstrap.min.css'
import 'bootstrap-icons/font/bootstrap-icons.css'
import './style.css'
import { useConnection, useResource, invalidate } from './api/live'
import { Dashboard } from './pages/Dashboard'
import { Jobs, JobDetails } from './pages/Jobs'
import { Repositories } from './pages/Repositories'
import { SettingsPage } from './pages/Settings'
function Theme() {
  const root = document.documentElement
  const [mode, set] = useState(root.dataset.preference)
  return (
    <label className="d-flex align-items-center gap-2 text-body-secondary">
      Theme
      <select
        className="form-select form-select-sm w-auto"
        value={mode}
        onChange={(event) => {
          const next = event.target.value
          set(next)
          root.dataset.preference = next
          window.dispatchEvent(new Event('themechange'))
          try {
            localStorage.setItem('agent-worker-theme', next)
          } catch {}
        }}
      >
        <option value="system">System</option>
        <option value="light">Light</option>
        <option value="dark">Dark</option>
      </select>
    </label>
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
  const version = useResource<{ version: string }>('version')
  const { pathname } = useLocation()
  useEffect(() => {
    const title =
      pages[pathname as keyof typeof pages] ??
      (pathname.startsWith('/jobs/') ? 'Job #' + pathname.slice(6) : 'Page not found')
    document.title = title + ' · Agent Worker Service'
  }, [pathname])
  return (
    <>
      <header className="border-bottom">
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
          <small role="status" className={status === 'Connected' ? 'accent' : 'text-warning-emphasis'}>
            {status} ·{' '}
            <button className="btn btn-link p-0" onClick={() => invalidate('sync')}>
              Refresh
            </button>
          </small>
          <Theme />
          <small className="ms-lg-auto">v{version.data?.version ?? '…'}</small>
        </div>
      </header>
      <main className="container">
        <Routes>
          <Route path="/" element={<Dashboard />} />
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
