async function request<T>(path: string, options: RequestInit): Promise<T> {
  const response = await fetch('/api/v1/' + path, {
    credentials: 'same-origin',
    mode: 'same-origin',
    ...options,
  })
  if (!response.ok) {
    const problem = await response.json().catch(() => null)
    throw new Error(
      typeof problem?.detail === 'string' ? problem.detail : 'Service returned HTTP ' + response.status,
    )
  }
  return response.status === 204 ? (undefined as T) : response.json()
}
export function read<T>(path: string, signal?: AbortSignal) {
  return request<T>(path, {
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(30000)]) : AbortSignal.timeout(30000),
  })
}
let session: Promise<{ csrf: string }> | undefined
export function authenticate() {
  session ??= read<{ csrf: string }>('session').finally(() => {
    session = undefined
  })
  return session
}
export async function write<T = void>(
  path: string,
  body?: unknown,
  method: 'PATCH' | 'POST' | 'DELETE' = 'POST',
) {
  // Fetch the current process token before each mutation, including after activation.
  const { csrf } = await authenticate()
  return request<T>(path, {
    method,
    headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf },
    body: JSON.stringify(body),
  })
}
