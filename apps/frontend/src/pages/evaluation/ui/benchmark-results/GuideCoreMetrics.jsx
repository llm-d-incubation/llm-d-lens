import { useState } from 'react';
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { GUIDE_FOCUS } from './guideFocus.js';
import { getRunSeries, readResultMetric } from './resultExplorer.js';
import { experimentPoints, metricNumber, shortCase } from './linkedExperiment.js';
import { CHART_SERIES } from '../../../../shared/ui/charts/palette.js';
import { ChartTooltip, ChartTooltipRow } from '../../../../shared/ui/charts/ChartTooltip.jsx';
import { cn } from '../../../../shared/lib/cn.js';
import GuideMetricTable from './GuideMetricTable.jsx';

const colors = [CHART_SERIES[1], CHART_SERIES[3], CHART_SERIES[2]];
const qualityLabel = {estimated:'Estimate', calculated:'Calculated'};

function Metric({metric, onInspect}) {
    return <div className="min-w-0 border-b border-theme-border py-3">
        <button type="button" onClick={() => onInspect?.(metric)} className="text-left text-xs text-theme-muted underline decoration-theme-border underline-offset-4 hover:text-theme-text" title={metric.reason || metric.source}>{metric.label}</button>
        <p className="mt-2 text-lg font-medium tabular-nums text-theme-text">{metric.value == null ? <span className="text-sm font-normal text-theme-muted">Not collected</span> : <>{metricNumber(metric.value)} <span className="text-xs font-normal text-theme-muted">{metric.unit}</span></>}</p>
        {qualityLabel[metric.quality] && <span className="mt-1 block text-[10px] text-amber-600 dark:text-amber-300">{qualityLabel[metric.quality]}</span>}
    </div>;
}

function EndpointLoads({run}) {
    const endpoints = (run.observability?.per_endpoint || []).filter(item => Number.isFinite(item.inflight_token_load?.mean));
    if (!endpoints.length) return null;
    const max = Math.max(1, ...endpoints.map(item => item.inflight_token_load.mean));
    return <section aria-label="Endpoint token load" className="mt-5 border-t border-theme-border pt-4">
        <div className="flex items-center justify-between gap-3"><h4 className="text-sm text-theme-text">Token load by instance</h4><span tabIndex={0} title="Window means per endpoint, not simultaneous load. Compare instances with the same capacity." className="text-[11px] text-theme-muted">Window mean · tokens</span></div>
        {<div className="mt-3 space-y-3">{endpoints.map(item => <div key={item.endpoint} className="grid grid-cols-[minmax(0,1fr)_minmax(60px,2fr)_auto] items-center gap-3 text-xs"><span className="break-all text-theme-muted">{item.endpoint}</span><div className="h-2 rounded bg-theme-bg"><div className="h-2 rounded bg-sky-500" style={{width:`${Math.max(0,item.inflight_token_load.mean) / max * 100}%`}}/></div><span className="tabular-nums text-sky-600 dark:text-cyan-200">{metricNumber(item.inflight_token_load.mean)} tokens</span></div>)}</div>}
    </section>;
}

function MechanismTimeline({run, profile}) {
    const data = getRunSeries(run);
    const available = profile.series.filter(([key]) => data.some(point => Number.isFinite(point[key])));
    if (!available.length) return null;
    return <section className="mt-5 border-t border-theme-border pt-4" aria-label="Guide mechanism timeline">
        <h4 className="text-sm text-theme-text">{available.map(([,label]) => label).join(' / ')} over time</h4>
        <p className="mt-1 text-xs text-theme-muted">{profile.unit}</p>
        <div className="my-3 flex flex-wrap gap-4 text-xs">{available.map(([key,label],i) => <span key={key} style={{color:colors[i]}}>{label}</span>)}</div>
        <div className="h-52"><ResponsiveContainer width="100%" height="100%" initialDimension={{width:850,height:208}}><LineChart data={data} margin={{top:8,right:16,left:8,bottom:8}}><CartesianGrid stroke="var(--border-color)" vertical={false}/><XAxis dataKey="elapsed" type="number" domain={['dataMin','dataMax']} unit="s" tick={{fill:'var(--text-muted)',fontSize:10}}/><YAxis tick={{fill:'var(--text-muted)',fontSize:10}} tickFormatter={value=>Intl.NumberFormat('en',{notation:'compact'}).format(value)}/><Tooltip content={({active,payload,label})=>active && payload?.length ? <ChartTooltip title={`${label}s`}>{payload.map(item=><ChartTooltipRow key={item.name} color={item.color} label={item.name} value={metricNumber(item.value)} unit={` ${profile.unit}`}/>)}</ChartTooltip> : null}/>{available.map(([key,label],i)=><Line key={key} dataKey={key} name={label} stroke={colors[i]} dot={false} connectNulls={false} isAnimationActive={false}/>)}</LineChart></ResponsiveContainer></div>
    </section>;
}

export default function GuideCoreMetrics({details, runs, selected, guideType, onSelect, onInspect}) {
    const [stat, setStat] = useState('p95');
    const [expanded, setExpanded] = useState(false);
    if (!selected) return null;
    const guide = Object.hasOwn(GUIDE_FOCUS, guideType) ? guideType : selected.guide;
    const profile = GUIDE_FOCUS[guide];
    if (!profile) return null;
    const points = experimentPoints(runs);
    const summaries = runs.filter(run=>!points.some(point=>point.id===run.id));
    const isSummary = summaries.some(run=>run.id===selected.id);
    const collection = selected.observability?.reason ? selected.observability : selected.caseObservability;
    const collectionScope = collection === selected.caseObservability ? 'Full-run telemetry' : 'Telemetry';
    const inspectPoint = id => {onSelect?.(id); setExpanded(true);};
    return <section aria-label="Guide core metrics" className="min-w-0 rounded-xl border border-theme-border bg-theme-card p-5">
        <header className="flex flex-wrap items-start justify-between gap-3">
            <h3 className="text-base font-semibold text-theme-text">{profile.title}</h3>
            <div role="group" aria-label="Latency percentile" className="flex rounded-lg border border-theme-border bg-theme-bg p-0.5">{['p95','p99'].map(value=><button key={value} type="button" aria-pressed={stat===value} onClick={()=>setStat(value)} className={cn('rounded-md px-3 py-1.5 text-xs', stat===value?'details-percentile-active bg-sky-600 text-white dark:bg-cyan-900/70 dark:text-cyan-100':'text-theme-muted hover:text-theme-text')}>{value.toUpperCase()}</button>)}</div>
        </header>
        {collection?.reason && ['empty','unavailable','failed'].includes(collection.status) && <span tabIndex={0} title={`${collectionScope}: ${collection.reason}`} className="mt-3 inline-block rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-xs text-amber-700 dark:text-amber-200">{collectionScope} unavailable</span>}
        <GuideMetricTable details={details} points={points} profile={profile} stat={stat} selected={selected} onSelect={inspectPoint} onInspect={onInspect}/>
        {summaries.length>0 && <div className="mt-4 flex flex-wrap items-center gap-2 text-xs"><span className="text-theme-muted">Full-run evidence:</span>{summaries.map(run=><button key={run.id} type="button" aria-label={`View full-run telemetry ${run.caseId}`} onClick={()=>inspectPoint(run.id)} className="rounded border border-theme-border bg-theme-bg px-2 py-1 text-theme-muted hover:border-sky-500/50 hover:text-theme-text">{shortCase(run)}{run.isl!=null ? ` · ${run.isl} / ${run.osl} tokens` : ''}</button>)}</div>}
        <details open={expanded} onToggle={event=>setExpanded(event.currentTarget.open)} className="mt-4 border-t border-theme-border pt-4">
            <summary className="cursor-pointer text-xs text-theme-muted">
                <span className="font-medium text-theme-text">Result details</span>
                <span className="ml-3" title={shortCase(selected)}>{isSummary?'Full case':selected.load==null?'Full run':`${selected.load} ${selected.loadKind==='rate'?'req/s':'concurrent'}`}</span>
                <span title={[selected.scopeLabel, selected.window && `${selected.window.start} → ${selected.window.end}`].filter(Boolean).join(' · ')} className="ml-2 inline-block rounded border border-theme-border bg-theme-bg px-2 py-0.5 text-[10px] text-theme-text">{selected.stage?'Stage':'Full run'}</span>
            </summary>
            {['optimized-baseline','wide-ep'].includes(guide) && <EndpointLoads run={selected}/>}
            <MechanismTimeline run={selected} profile={profile}/>
            <h4 className="mt-5 text-sm font-medium text-theme-text">Request results</h4>
            <div className="grid gap-x-6 sm:grid-cols-2 xl:grid-cols-3">{['throughput','itl','tpot','e2e','inputThroughput','requestRate','requestCount','successCount','failureCount','successRate','goodput','duration'].map(key=><Metric key={key} metric={readResultMetric(selected,key,stat)} onInspect={onInspect}/>)}</div>
            <h4 className="mt-5 text-sm font-medium text-theme-text">{guide==='pd-disaggregation'?'P/D pool pressure and transfer cost':guide==='wide-ep'?'Endpoint balance and pool telemetry':guide==='tiered-prefix-cache'?'Restore cost and capacity evidence':guide==='precise-prefix-cache-routing'?'Engine reuse and index evidence':'Cache reuse evidence'}</h4>
            <div className="grid gap-x-6 sm:grid-cols-2 xl:grid-cols-3">{[...(isSummary?profile.primary:[]),...profile.supporting].map(key=><Metric key={key} metric={readResultMetric(selected,key,stat)} onInspect={onInspect}/>)}</div>
        </details>
    </section>;
}
