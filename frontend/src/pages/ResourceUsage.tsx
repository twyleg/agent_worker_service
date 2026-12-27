import { useEffect, useRef, useState } from 'react'
import { invalidate, useResource } from '../api/live'
import type { CleanupPreview, CleanupSummary, FilesystemUsage, ResourceUsage, StorageUsage } from '../api/types'
import { write } from '../api/client'
import { Feedback, stamp, useAction } from '../components/Common'

const capacityFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 })

function formatCapacity(bytes: number, total: number) {
  const gibibyte = 1024 ** 3
  const unit = total >= gibibyte ? 'GiB' : 'MiB'
  const unitSize = unit === 'GiB' ? gibibyte : 1024 ** 2
  return capacityFormat.format(bytes / unitSize) + ' ' + unit
}

function UsageMeter({
  label,
  percent,
  detail,
}: {
  label: string
  percent: number | null
  detail?: string
}) {
  return (
    <div>
      <h3>{label}</h3>
      {percent !== null && (
        <>
          <div>{capacityFormat.format(percent)}% used</div>
          <progress aria-label={label + ' usage'} value={percent} max={100} />
        </>
      )}
      {detail && <small className="text-body-secondary">{detail}</small>}
    </div>
  )
}

export function ResourceUsagePanel() {
  const resource = useResource<ResourceUsage>('resource-usage', 'resource-usage.refresh')
  useEffect(() => {
    const timer = setInterval(() => invalidate('resource-usage.refresh'), 5000)
    return () => clearInterval(timer)
  }, [])
  const storage = useResource<StorageUsage>('storage', 'storage.changed')
  const usage = resource.data
  return (
    <section className="card" aria-labelledby="resource-usage-heading">
      <h2 id="resource-usage-heading">Resource usage</h2>
      <Feedback resource={resource} />
      {usage && (
        <div className="row row-cols-1 row-cols-sm-2 row-cols-lg-4 g-3">
          <UsageMeter
            label="CPU"
            percent={usage.cpu_percent}
            detail={usage.cpu_percent === null ? 'Unavailable' : undefined}
          />
          {(['memory', 'swap', 'disk'] as const).map((metric) => {
            const label = { memory: 'Memory', swap: 'Swap', disk: 'Service disk' }[metric]
            const capacity = metric === 'disk' && storage.data ? storage.data.checkout : usage[metric]
            if (!capacity?.total_bytes) {
              const detail = metric === 'swap' && capacity ? 'No swap configured' : 'Unavailable'
              return <UsageMeter key={metric} label={label} percent={null} detail={detail} />
            }
            const { used_bytes: used, total_bytes: total } = capacity
            return (
              <UsageMeter
                key={metric}
                label={label}
                percent={metric === 'disk' && storage.data?.checkout
                  ? storage.data.checkout.utilization
                  : (100 * used) / total}
                detail={formatCapacity(used, total) + ' of ' + formatCapacity(total, total)}
              />
            )
          })}
        </div>
      )}
      <Feedback resource={storage} />
      {storage.data && <CheckoutStorage usage={storage.data} />}
    </section>
  )
}


function bytes(value: number) {
  return formatCapacity(value, value)
}

function DiskMeter({ label, disk }: { label: string; disk: FilesystemUsage | null }) {
  return (
    <UsageMeter
      label={label}
      percent={disk?.utilization ?? null}
      detail={disk ? `${bytes(disk.available_bytes)} available · ${bytes(disk.used_bytes)} used of ${bytes(disk.total_bytes)}` : 'Unavailable'}
    />
  )
}

function CleanupDetails({ result }: { result: CleanupSummary }) {
  return (
    <>
      {result.protected_checkouts > 0 && (
        <p>{result.protected_checkouts} protected {result.protected_checkouts === 1 ? 'checkout' : 'checkouts'}</p>
      )}
      {result.skipped_targets > 0 && <p>Skipped preview items · {result.skipped_targets}</p>}
      {result.errors > 0 && (
        <p role="status" className="text-danger-emphasis">Cleanup errors · {result.errors}</p>
      )}
      {(Object.keys(result.reasons).length > 0 || result.diagnostics.length > 0) && (
        <details className="text-break">
          <summary>Protection reasons and cleanup diagnostics</summary>
          <ul className="cleanup-diagnostics overflow-auto mb-0">
            {Object.entries(result.reasons).map(([reason, count]) => <li key={reason}>{count} · {reason}</li>)}
            {result.diagnostics.map((diagnostic, index) => <li key={index}>{diagnostic}</li>)}
          </ul>
        </details>
      )}
    </>
  )
}

function CleanupDialog({
  preview,
  busy,
  error,
  blocked,
  close,
  confirm,
}: {
  preview: CleanupPreview
  busy: boolean
  error: ReturnType<typeof useAction>['error']
  blocked: boolean
  close: () => void
  confirm: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    dialog.current?.showModal()
  }, [])
  return (
    <dialog
      ref={dialog}
      className="bg-body text-body border rounded shadow p-3"
      aria-labelledby="cleanup-confirmation"
      onCancel={close}
    >
      <h3 id="cleanup-confirmation">Confirm checkout cleanup</h3>
      <p>
        Eligible for cleanup · {preview.eligible_checkouts} complete checkouts and {preview.eligible_artifacts} development
        artifact directories. Estimated space to reclaim · {bytes(preview.reclaimable_checkout_bytes + preview.reclaimable_artifact_bytes)}.
      </p>
      {preview.bypass_retention && <p className="text-warning-emphasis">This cleanup can remove eligible directories before their retention periods expire.</p>}
      <CleanupDetails result={preview} />
      {error}
      <div className="d-flex flex-wrap gap-2 mt-3">
        <button type="button" className="btn btn-secondary" autoFocus onClick={close}>Cancel</button>
        <button type="button" className="btn btn-primary" onClick={confirm} disabled={busy || blocked}>
          Confirm cleanup
        </button>
      </div>
    </dialog>
  )
}

function CheckoutStorage({ usage }: { usage: StorageUsage }) {
  const [bypass, setBypass] = useState(false)
  const [review, setReview] = useState<{ previousId?: string }>()
  const { busy, run, error } = useAction()
  const { inventory, last_result: result, operation, preview } = usage
  const confirmPreview = review && preview && preview.id !== review.previousId ? preview : undefined
  function requestPreview() {
    run(async () => {
      await write('storage/preview', { bypass_retention: bypass })
      setReview({ previousId: preview?.id })
      invalidate('storage.changed')
    })
  }
  function confirm() {
    if (!confirmPreview) return
    run(async () => {
      await write('storage/cleanup', { confirmed: true, preview_id: confirmPreview.id })
      setReview(undefined)
      invalidate('storage.changed')
    })
  }
  return (
    <>
      {usage.level !== 'normal' && (
        <div role="alert" className="alert alert-warning mt-3">
          {usage.execution_blocker || `Low disk space · ${usage.limiting_filesystem} · warning threshold ${bytes(usage.warning_bytes)}`}
          {usage.level === 'critical' && (
            <p className="mb-0 mt-1">
              {operation?.trigger === 'disk pressure'
                ? 'Garbage collection is checking for reclaimable storage.'
                : 'Free space on the affected filesystem or run checkout cleanup to resume queued executions.'}
            </p>
          )}
        </div>
      )}
      <details className="checkout-storage border-top mt-3 pt-3">
        <summary>Checkout storage{operation && <small className="text-body-secondary ms-2">Storage operation {operation.phase}</small>}</summary>
        <div className="row row-cols-1 row-cols-md-2 g-3">
          <DiskMeter label="Checkout filesystem" disk={usage.checkout} />
          {usage.state_separate && <DiskMeter label="State filesystem" disk={usage.state} />}
        </div>
        <div className="d-flex flex-wrap gap-3 align-items-start mt-3">
          <div className="flex-grow-1">
            {inventory ? (
              <dl className="mb-2">
                <dt>Total storage</dt>
                <dd>{bytes(inventory.checkout_bytes)} · {bytes(inventory.protected_bytes)} protected</dd>
                <dt>Estimated reclaimable storage</dt>
                <dd>{bytes(inventory.reclaimable_checkout_bytes)} in full checkouts · {bytes(inventory.reclaimable_artifact_bytes)} in development artifacts</dd>
              </dl>
            ) : <p className="text-body-secondary">Waiting for the first storage inventory.</p>}
          </div>
          <div>
            <button type="button" className="btn btn-outline-primary" onClick={requestPreview} disabled={busy || !!operation}>
              Run cleanup
            </button>
            <label className="form-check mt-2">
              <input
                type="checkbox"
                className="form-check-input"
                checked={bypass}
                onChange={(event) => setBypass(event.target.checked)}
                disabled={busy || !!operation}
              />
              Include checkouts and artifacts still in retention
            </label>
          </div>
        </div>
        {operation && (
          <div role="status" className="text-break">
            Storage {operation.trigger === 'preview' ? 'preview' : operation.trigger === 'inventory' ? 'inventory' : 'cleanup'} {operation.phase}.
            {' '}{operation.scanned_checkouts} checkouts inspected.
            {operation.checkout && <> Checking {operation.checkout}.</>}
            {!!(operation.removed_checkouts || operation.removed_artifacts) &&
              <> Removed {operation.removed_checkouts ?? 0} checkouts and {operation.removed_artifacts ?? 0} artifact directories.</>}
          </div>
        )}
        {result && (
          <div className="mt-2">
            <h3>Last cleanup</h3>
            <p>
              {stamp(result.finished_at)} · {result.trigger}{result.interrupted ? ' · interrupted' : ''}.
              {' '}Removed {result.removed_checkouts} {result.removed_checkouts === 1 ? 'checkout' : 'checkouts'} and{' '}
              {result.removed_artifacts} artifact {result.removed_artifacts === 1 ? 'directory' : 'directories'}.
              {' '}Estimated reclaim {bytes(result.estimated_reclaimed_bytes)}.
              {result.available_bytes !== null && <> {bytes(result.available_bytes)} available on the checkout filesystem after cleanup.</>}
              {usage.state_separate && result.state_available_bytes !== null &&
                <> {bytes(result.state_available_bytes)} available on the state filesystem after cleanup.</>}
            </p>
            <CleanupDetails result={result} />
          </div>
        )}
        {!confirmPreview && error}
      </details>
      {confirmPreview && (
        <CleanupDialog
          preview={confirmPreview}
          busy={busy}
          error={error}
          blocked={!!operation}
          close={() => setReview(undefined)}
          confirm={confirm}
        />
      )}
    </>
  )
}
