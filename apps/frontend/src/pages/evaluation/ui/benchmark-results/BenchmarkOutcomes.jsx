import { Badge } from '../../../../shared/ui/Badge';
import { Select } from '../../../../shared/ui/FormControls';
import { cn } from '../../../../shared/lib/cn';
import { useState } from 'react';
import { formatValidityWarning, readResultMetric } from './resultExplorer.js';
import { matchingRuns, metricNumber, shortCase } from './linkedExperiment.js';

export default function BenchmarkOutcomes({ runs, selected, onSelect }) {
    const [referenceId, setReferenceId] = useState('');
    const knownConditions = selected?.load != null && selected?.isl != null && selected?.osl != null;
    const peers = knownConditions ? matchingRuns(runs, selected).filter(run => run.caseId !== selected?.caseId) : [];
    const reference = peers.find(run => run.id === referenceId) || peers[0];
    if (!selected) return null;

    const ops = selected.operatingPoints || null;
    const validity = selected.validity || null;
    const caseStages = ops ? runs.filter(r => r.caseId === selected.caseId && r.stage && r.load != null) : [];
    const jumpToLoad = targetLoad => {
        if (!onSelect || targetLoad == null) return;
        const match = caseStages.find(r => Number(r.load) === Number(targetLoad) && (selected.isl == null || r.isl === selected.isl));
        if (match) onSelect(match.id);
    };

    return <section aria-label="Benchmark outcomes" className="border-y border-theme-border py-5 space-y-5">
        {ops && <div aria-label="Operating point summary" className="rounded-xl border border-theme-border bg-theme-bg p-4 space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                    <p className="text-xs font-medium text-theme-muted">
                        {ops.slo_configured ? `Highest measured ${ops.unit} meeting SLO` : `Peak throughput load (${ops.unit})`}
                    </p>
                    <div className="mt-1 flex flex-wrap items-baseline gap-3">
                        {ops.recommended_load != null ? (
                            <button
                                type="button"
                                onClick={() => jumpToLoad(ops.recommended_load)}
                                className="text-3xl font-bold tabular-nums text-emerald-400 hover:underline focus-visible:outline-2 focus-visible:outline-cyan-400"
                            >
                                {metricNumber(ops.recommended_load)} <span className="text-sm font-normal text-theme-muted">{ops.unit}</span>
                            </button>
                        ) : (
                            <span className="text-xl font-semibold text-rose-300">No stage met SLO</span>
                        )}
                        {ops.slo_configured && (
                            ops.slo_met_load == null
                                ? <Badge tone="danger" size="xs">SLO never met</Badge>
                                : ops.slo_boundary_located
                                    ? <Badge tone="success" size="xs">Boundary located</Badge>
                                    : <Badge tone="warning" size="xs">Lower bound only</Badge>
                        )}
                        {!ops.slo_configured && validity?.sufficient === true && <Badge tone="success" size="xs">Coverage OK</Badge>}
                    </div>
                </div>
                <div className="flex flex-wrap gap-6 text-xs">
                    {ops.peak_load != null && <div>
                        <span className="block text-theme-muted">Measured throughput peak</span>
                        <button type="button" onClick={() => jumpToLoad(ops.peak_load)} className="mt-1 font-mono text-sm font-semibold text-sky-400 hover:underline">
                            {metricNumber(ops.peak_total_tps ?? ops.peak_output_tps)} tok/s @ {ops.peak_load} {ops.unit}
                        </button>
                    </div>}
                    {ops.first_breach_load != null && <div>
                        <span className="block text-theme-muted">First failing load</span>
                        <button type="button" onClick={() => jumpToLoad(ops.first_breach_load)} className="mt-1 font-mono text-sm font-semibold text-amber-300 hover:underline">
                            {ops.first_breach_load} {ops.unit}
                        </button>
                    </div>}
                </div>
            </div>
            {ops.first_breach_load != null && ops.first_breach_reasons?.length > 0 && (
                <p className="rounded-lg border border-amber-500/25 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
                    <strong className="mr-2 font-semibold">SLO boundary:</strong>
                    First breach at {ops.first_breach_load} {ops.unit} — {ops.first_breach_reasons.join(' · ')}
                </p>
            )}
            {validity?.warnings?.length > 0 && (
                <ul className="space-y-1 text-xs text-amber-300">
                    {validity.warnings.map((w, idx) => <li key={`${w.code}-${idx}`}>{formatValidityWarning(w)}</li>)}
                </ul>
            )}
        </div>}
        <div className="flex flex-wrap items-center justify-between gap-3"><div><h3 className="text-sm font-medium text-theme-text">Selected result</h3><p className="mt-1 text-xs text-theme-muted">{shortCase(selected)} · {selected.load == null ? 'Full run' : `${selected.load} ${selected.loadKind === 'rate' ? 'req/s' : 'concurrent'}`} · Input {selected.isl ?? '—'} / Output {selected.osl ?? '—'}</p></div>{reference && <label className="text-xs text-theme-muted">Reference <Select aria-label="Outcome reference" value={reference.id} onChange={e => setReferenceId(e.target.value)} className="ml-2 w-auto max-w-full text-xs">{peers.map(run => <option key={run.id} value={run.id}>{shortCase(run)}</option>)}</Select></label>}</div>
        <div className="mt-5 grid gap-5 sm:grid-cols-3">{[['throughput', 'Output throughput', false], ['ttft', 'Time to first token · P95', true], ['tpot', 'Time per output token · P95', true]].map(([key, label, lowerBetter]) => {
            const metric = readResultMetric(selected, key, 'p95');
            const before = reference ? readResultMetric(reference, key, 'p95').value : null;
            const change = before > 0 && metric.value != null ? (metric.value - before) / before * 100 : null;
            const favorable = change != null && (lowerBetter ? change < 0 : change > 0);
            return <div key={key}><p className="text-xs text-theme-muted">{label}</p><p className="mt-2 text-2xl font-medium tabular-nums text-theme-text">{metricNumber(metric.value)} <span className="text-xs font-normal text-theme-muted">{metric.value != null ? metric.unit : 'Not recorded'}</span></p>{reference && <p className={cn('mt-1 text-sm', change == null || change === 0 ? 'text-theme-muted' : favorable ? 'text-emerald-600 dark:text-emerald-400' : 'text-amber-600 dark:text-amber-300')}>{change == null ? 'Change unavailable' : `${change > 0 ? '+' : ''}${metricNumber(change)}%`} <span className="text-xs text-theme-muted">{before != null ? `vs. ${metricNumber(before)} ${metric.unit}` : 'Reference not recorded'}</span></p>}</div>;
        })}</div>
    </section>;
}
