// Run before CSS loads, including on bookmarked routes under /jobs.
{
  let preference
  try {
    preference = localStorage.getItem('agent-worker-theme')
  } catch {}
  const root = document.documentElement
  root.dataset.preference = ['dark', 'light'].includes(preference) ? preference : 'system'
  const scheme = matchMedia('(prefers-color-scheme: dark)')
  function applyTheme() {
    const mode = root.dataset.preference
    root.dataset.bsTheme = mode === 'system' ? (scheme.matches ? 'dark' : 'light') : mode
  }
  applyTheme()
  scheme.addEventListener('change', applyTheme)
  window.addEventListener('themechange', applyTheme)
}
