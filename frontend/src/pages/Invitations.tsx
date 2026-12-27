import { useState } from 'react'
import { write } from '../api/client'
import { useResource, invalidate } from '../api/live'
import type { Invitations } from '../api/types'
import { Action, Feedback, stamp, useAction } from '../components/Common'
const topic = 'configuration.changed'
export function InvitationManager({ enabled }: { enabled: boolean }) {
  const resource = useResource<Invitations>('invitations', topic)
  const { busy, error, run } = useAction()
  const [login, setLogin] = useState('')
  const data = resource.data
  return (
    <section className="card">
      <h2>Trusted inviters</h2>
      <Feedback resource={resource} />
      {data?.trusted.map((user) => (
        <div className="d-flex align-items-center gap-2 mb-2" key={user.id}>
          @{user.login}
          <Action path={'trusted-inviters/' + user.id} method="DELETE" topic={topic} secondary>
            Remove
          </Action>
        </div>
      ))}
      {!data?.trusted.length && <p>No trusted inviters.</p>}
      <form
        className="filters mb-4"
        onSubmit={(event) => {
          event.preventDefault()
          run(async () => {
            await write('trusted-inviters', { login })
            setLogin('')
            invalidate(topic)
          })
        }}
      >
        <label>
          GitHub username
          <input
            className="form-control"
            required
            value={login}
            disabled={busy}
            onChange={(event) => setLogin(event.target.value)}
          />
        </label>
        <button className="btn btn-primary" disabled={busy}>
          Add trusted inviter
        </button>
        {error}
      </form>
      <div className="between">
        <h2>Pending invitations and history</h2>
        <Action path="invitations/refresh" topic={topic}>
          Refresh invitations
        </Action>
      </div>
      <div className="table-responsive">
        <table className="table">
          <thead>
            <tr>
              {['Repository', 'Inviter', 'Permission', 'Created', 'Status', 'Actions'].map((label) => (
                <th key={label}>{label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data?.invitations.map((invite) => (
              <tr key={invite.id}>
                <td>
                  <a href={'https://github.com/' + invite.repository}>{invite.repository}</a>
                </td>
                <td>
                  {invite.inviter || 'Unknown'} · {invite.trusted ? 'Trusted' : 'Untrusted'}
                </td>
                <td>{invite.permission || 'Unknown'}</td>
                <td>{stamp(invite.created_at, 'Unknown')}</td>
                <td>
                  {invite.state} {invite.processed_at && stamp(invite.processed_at)}{' '}
                  {invite.automatic != null && (invite.automatic ? 'Automatic' : 'Manual')}{' '}
                  {invite.error}
                </td>
                <td>{invite.state === 'pending' && <Decision invite={invite} enabled={enabled} />}</td>
              </tr>
            ))}
            {data && !data.invitations.length && (
              <tr>
                <td colSpan={6}>No invitations recorded.</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  )
}
function Decision({
  invite,
  enabled,
}: {
  invite: Invitations['invitations'][number]
  enabled: boolean
}) {
  const { busy, error, run } = useAction()
  function decide(accept: boolean) {
    if (!accept && !confirm('Decline invitation to ' + invite.repository + '?')) return
    run(async () => {
      await write('invitations/' + invite.id + '/decision', { accept, confirmed: !accept })
      invalidate(topic)
    })
  }
  return (
    <>
      <button className="btn btn-primary" disabled={busy || !enabled} onClick={() => decide(true)}>
        Accept
      </button>
      <button
        className="btn btn-outline-secondary"
        disabled={busy || !enabled}
        onClick={() => decide(false)}
      >
        Decline
      </button>
      {error}
      {invite.inviter && !!invite.inviter_id && !invite.trusted && (
        <Action
          topic={topic}
          path="trusted-inviters"
          body={{ login: invite.inviter, expected_id: invite.inviter_id }}
          secondary
        >
          Trust inviter
        </Action>
      )}
    </>
  )
}
