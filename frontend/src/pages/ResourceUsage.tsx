import { useEffect } from 'react'
import { invalidate, useResource } from '../api/live'
import type { ResourceUsage } from '../api/types'
import { Feedback } from '../components/Common'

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
            const capacity = usage[metric]
            if (!capacity?.total_bytes) {
              const detail = metric === 'swap' && capacity ? 'No swap configured' : 'Unavailable'
              return <UsageMeter key={metric} label={label} percent={null} detail={detail} />
            }
            const { used_bytes: used, total_bytes: total } = capacity
            return (
              <UsageMeter
                key={metric}
                label={label}
                percent={(100 * used) / total}
                detail={formatCapacity(used, total) + ' of ' + formatCapacity(total, total)}
              />
            )
          })}
        </div>
      )}
    </section>
  )
}
