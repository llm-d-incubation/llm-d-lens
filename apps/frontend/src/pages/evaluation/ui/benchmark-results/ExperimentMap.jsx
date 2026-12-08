import { Fragment, useState } from 'react';
import { experimentHierarchy, experimentPoints, caseColor, metricNumber, shortCase } from './linkedExperiment.js';
import { readResultMetric } from './resultExplorer.js';
import { overviewSlo } from './experimentOverview.js';
import { LATENCY_AXES } from './frontierData.js';
import { measurementBaseline, percentChange } from './measurementComparison.js';

const metrics = [['throughput', 'Output throughput'], ['ttft', 'TTFT'], ['ntpot', 'NTPOT'], ['itl', 'ITL'], ['tpot', 'TPOT'], ['e2e', 'End-to-end'], ['successRate', 'Success rate']];
const control = 'rounded-md border border-theme-border bg-theme-bg px-2.5 py-1.5 text-[11px] text-theme-text outline-none focus:border-sky-500';

function MetricValue({run, baseline, metric, stat}) {
    const value = readResultMetric(run, metric, stat).value;
    const change = baseline && baseline.caseId !== run.caseId ? percentChange(value, readResultMetric(baseline, metric, stat).value) : null;
    const better = metric === 'throughput' || metric === 'successRate' ? change > 0 : change < 0;
    return <><span>{metricNumber(value)}</span><span className={`mt-1 block text-[10px] ${change == null || change === 0 ? 'text-theme-muted' : better ? 'text-emerald-600 dark:text-emerald-300' : 'text-rose-600 dark:text-rose-300'}`}>{baseline?.caseId === run.caseId ? 'Baseline' : change == null ? '—' : `${change > 0 ? '+' : ''}${metricNumber(change)}%`}</span></>;
}

export default function ExperimentMap({runs, details, metric: sharedMetric, stat: sharedStat, selected, onSelect}) {
    const [localMetric, setMetric] = useState('ttft');
    const [localStat, setStat] = useState('p95');
    const [baselineId, setBaselineId] = useState('');
    const [localSelected, setSelected] = useState(null);
    const metric = sharedMetric ?? localMetric, stat = sharedStat ?? localStat;
    const hierarchy = experimentHierarchy(runs), points = experimentPoints(runs);
    const baselineCase = hierarchy.some(group => group.id === baselineId) ? baselineId : hierarchy[0]?.id;
    const active = selected?.id ?? localSelected;
    const latency = LATENCY_AXES.some(([key]) => key === metric);
    const metricLabel = `${metrics.find(([key]) => key === metric)[1]}${latency ? ` ${stat.toUpperCase()} (ms)` : metric === 'successRate' ? ' (%)' : ' (tok/s)'}`;
    return <section aria-label="Experiment measurements" className="space-y-4 border-t border-theme-border pt-5">
        <div className="flex flex-wrap items-end justify-between gap-3">
            <div><h3 className="text-sm font-semibold text-theme-text">Results by configuration and load</h3><p className="mt-1 text-xs text-theme-muted">Each row is one measured configuration, load and input/output length combination. Changes compare matching baseline results. Select a row for all latency percentiles.</p></div>
            <div className="flex flex-wrap items-center gap-2">
                {sharedMetric == null && <><select aria-label="Measurement metric" className={control} value={metric} onChange={event => setMetric(event.target.value)}>{metrics.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select><select aria-label="Measurement statistic" className={control} value={stat} disabled={!latency} onChange={event => setStat(event.target.value)}>{['mean', 'p50', 'p90', 'p95', 'p99'].map(value => <option key={value} value={value}>{value.toUpperCase()}</option>)}</select></>}
                <label className="flex items-center gap-2 text-[11px] text-theme-muted">Baseline<select aria-label="Measurement baseline" className={control} value={baselineCase} onChange={event => setBaselineId(event.target.value)}>{hierarchy.map((group,index) => <option key={group.id} value={group.id}>C{index+1} · {shortCase(group.loads[0].runs[0])}</option>)}</select></label>
            </div>
        </div>
        <div className="overflow-x-auto rounded-xl border border-theme-border"><table className="w-full min-w-[750px] text-left text-xs"><thead className="bg-theme-bg text-[10px] text-theme-muted"><tr>{['Configuration', 'Load', 'Input / output tokens', 'Output tok/s', ...(metric === 'throughput' ? [] : [metricLabel]), 'SLO status'].map(label => <th key={label} scope="col" className="px-4 py-3 font-medium">{label}</th>)}</tr></thead><tbody className="divide-y divide-theme-border">{hierarchy.flatMap((group,index) => group.loads.flatMap(load => load.runs.map(run => {
            const slo = overviewSlo(run,details), baseline = measurementBaseline(points, run, baselineCase);
            return <Fragment key={run.id}><tr className={active === run.id ? 'bg-sky-500/10' : 'hover:bg-theme-bg/50'}>
                <th scope="row" className="px-4 py-3 font-normal"><button type="button" aria-expanded={active === run.id} aria-label={`Inspect measurement ${run.id}`} onClick={() => onSelect ? onSelect(run.id) : setSelected(active === run.id ? null : run.id)} className="text-left underline decoration-theme-border underline-offset-4 hover:text-sky-600 dark:hover:text-cyan-200"><span style={{color:caseColor(runs,group.id)}}>C{index+1}</span><span className="ml-2 text-theme-text">{shortCase(run)}</span></button></th>
                <td className="px-4 py-3 text-theme-text">{run.load ?? 'Full run'} {run.load == null ? '' : run.loadKind==='rate'?'req/s':'concurrent'}</td>
                <td className="px-4 py-3 tabular-nums text-theme-muted">{run.isl??'—'} / {run.osl??'—'}</td>
                <td className="px-4 py-3 tabular-nums text-theme-text"><MetricValue run={run} baseline={baseline} metric="throughput"/></td>
                {metric !== 'throughput' && <td className="px-4 py-3 tabular-nums text-theme-text"><MetricValue run={run} baseline={baseline} metric={metric} stat={stat}/></td>}
                <td className={`px-4 py-3 ${slo==='Not met'?'text-rose-600 dark:text-rose-300':slo==='Met'?'text-emerald-600 dark:text-emerald-300':'text-theme-muted'}`}>{slo}</td>
            </tr>{active === run.id && <tr><td colSpan={metric === 'throughput' ? 5 : 6} className="bg-theme-bg/70 px-4 py-4"><table aria-label="Measurement latency percentiles" className="w-full text-left text-[11px]"><caption className="mb-3 text-left text-xs text-theme-text">Latency percentiles · ms</caption><thead><tr>{['Metric', 'Mean', 'P50', 'P90', 'P95', 'P99'].map(label => <th scope="col" className="pb-2 font-medium text-theme-muted" key={label}>{label}</th>)}</tr></thead><tbody>{LATENCY_AXES.map(([key,label]) => <tr key={key} className="border-t border-theme-border"><th scope="row" className="py-2 font-normal text-theme-muted">{label}</th>{['mean','p50','p90','p95','p99'].map(statistic => <td className="py-2 tabular-nums text-theme-text" key={statistic}><MetricValue run={run} baseline={baseline} metric={key} stat={statistic}/></td>)}</tr>)}</tbody></table></td></tr>}</Fragment>;
        })))}</tbody></table></div>
        <p className="text-[10px] text-theme-muted">SLO status checks configured performance targets: Met = all targets passed; Not met = at least one failed; Not measured = required data is missing; Measure only = no targets configured.</p>
        <p className="text-[10px] text-theme-muted">— No unique matching baseline, missing value, or zero baseline. Green: higher throughput / success or lower latency; red: the reverse.</p>
    </section>;
}
