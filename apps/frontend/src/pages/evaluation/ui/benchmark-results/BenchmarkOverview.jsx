import React, { useEffect, useMemo, useState } from 'react';
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { AlertTriangle, ArrowLeftRight, ChevronDown, ChevronUp, RefreshCw, Send, Sparkles, Table2 } from 'lucide-react';
import GuideCoreMetrics from './GuideCoreMetrics.jsx';
import BenchmarkFrontier from './BenchmarkFrontier.jsx';
import { experimentPoints, metricNumber, shortCase } from './linkedExperiment.js';
import { readResultMetric } from './resultExplorer.js';
import { overviewSlo } from './experimentOverview.js';
import { diagnoseEvaluationWithAI, listEvaluationAIProviders } from '../../model/client.js';
import { Badge, Button, Input, Modal, Select, Spinner, ToggleGroup } from '../../../../shared/ui';
import { SideDrawer } from '../../../../shared/ui/SideDrawer.jsx';
import { ChartContainer } from '../../../../shared/ui/charts/ChartContainer.jsx';
import { ChartLegend } from '../../../../shared/ui/charts/ChartLegend.jsx';
import { ChartTooltip, ChartTooltipRow } from '../../../../shared/ui/charts/ChartTooltip.jsx';
import { CHART_SERIES } from '../../../../shared/ui/charts/palette.js';
import { cn } from '../../../../shared/lib/cn.js';

function ViewDataButton({ label, columns, rows, onOpen }) {
    return (
        <Button type="button" variant="ghost" size="xs" aria-label={`View data for ${label}`} onClick={() => onOpen({ title: label, columns, rows })}>
            <Table2 className="h-3.5 w-3.5" />
            <span>View data</span>
        </Button>
    );
}

function StageNavigator({ details, caseStages, selected, onSelect, onInspectResources }) {
    const [orderMode, setOrderMode] = useState('load');
    const [compareAdjacent, setCompareAdjacent] = useState(false);

    const byLoad = useMemo(
        () => [...caseStages].sort((a, b) => (Number(a.load) || 0) - (Number(b.load) || 0)),
        [caseStages],
    );
    const bySequence = useMemo(
        () => [...caseStages].sort((a, b) => (Number(a.sequence) || 0) - (Number(b.sequence) || 0)),
        [caseStages],
    );
    const displayed = orderMode === 'sequence' ? bySequence : byLoad;
    const activeStage = caseStages.find(r => r.id === selected?.id) || byLoad[0];
    const ops = activeStage?.operatingPoints || null;
    const unitLabel = activeStage?.loadKind === 'rate' ? 'req/s' : 'concurrency';

    const loadIndex = byLoad.findIndex(r => r.id === activeStage?.id);
    const adjacentStage = loadIndex > 0 ? byLoad[loadIndex - 1] : byLoad[loadIndex + 1] || null;

    const jumpLoad = loadVal => {
        const target = byLoad.find(r => Number(r.load) === Number(loadVal));
        if (target) onSelect?.(target.id);
    };

    return (
        <section aria-label="Stages and exploration" className="space-y-4 rounded-2xl border border-theme-border bg-theme-card dark:bg-slate-900/50 p-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                    <h3 className="text-sm font-semibold text-theme-text">Stages &amp; exploration</h3>
                    <p className="mt-1 text-xs text-theme-muted">
                        {shortCase(activeStage)} · {caseStages.length} measured stages ({unitLabel})
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <ToggleGroup
                        aria-label="Measurement order"
                        options={[
                            { value: 'load', label: 'Load comparison' },
                            { value: 'sequence', label: 'Exploration process' },
                        ]}
                        value={orderMode}
                        onChange={setOrderMode}
                    />
                    {adjacentStage && (
                        <Button type="button" variant={compareAdjacent ? 'primary' : 'secondary'} size="xs" onClick={() => setCompareAdjacent(v => !v)}>
                            <ArrowLeftRight className="h-3.5 w-3.5" />
                            <span>Compare adjacent load</span>
                        </Button>
                    )}
                    {onInspectResources && activeStage?.window && (
                        <Button type="button" variant="ghost" size="xs" onClick={() => onInspectResources(activeStage)}>
                            <span>Replay in Resources</span>
                        </Button>
                    )}
                </div>
            </div>

            {ops && (
                <div className="flex flex-wrap gap-2 text-xs">
                    {ops.slo_met_load != null && (
                        <button type="button" onClick={() => jumpLoad(ops.slo_met_load)} className="inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 text-emerald-300 hover:border-emerald-400">
                            <span>Highest measured SLO pass</span>
                            <strong className="font-mono">{ops.slo_met_load}</strong>
                        </button>
                    )}
                    {ops.first_breach_load != null && (
                        <button type="button" onClick={() => jumpLoad(ops.first_breach_load)} className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-1.5 text-amber-200 hover:border-amber-400">
                            <span>Nearest higher breach</span>
                            <strong className="font-mono">{ops.first_breach_load}</strong>
                        </button>
                    )}
                    {ops.peak_load != null && (
                        <button type="button" onClick={() => jumpLoad(ops.peak_load)} className="inline-flex items-center gap-1.5 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-1.5 text-sky-300 hover:border-sky-400">
                            <span>Measured throughput peak</span>
                            <strong className="font-mono">{ops.peak_load}</strong>
                        </button>
                    )}
                </div>
            )}

            <div role="group" aria-label="Measured load stages" className="grid gap-2 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4">
                {displayed.map((stage) => {
                    const isSelected = stage.id === activeStage?.id;
                    const slo = overviewSlo(stage, details);
                    const isBoundary = ops?.slo_met_load != null && Number(stage.load) === Number(ops.slo_met_load);
                    const isBreach = ops?.first_breach_load != null && Number(stage.load) === Number(ops.first_breach_load);
                    const isPeak = ops?.peak_load != null && Number(stage.load) === Number(ops.peak_load);
                    const failCount = readResultMetric(stage, 'failureCount').value;
                    const successPct = readResultMetric(stage, 'successRate').value;
                    const hasAnomaly = (failCount != null && failCount > 0) || (successPct != null && successPct < 100);
                    return (
                        <button
                            key={stage.id}
                            type="button"
                            aria-pressed={isSelected}
                            onClick={() => onSelect?.(stage.id)}
                            className={cn(
                                'flex flex-col items-start gap-1 rounded-xl border p-3 text-left text-xs transition',
                                isSelected
                                    ? 'border-cyan-400 bg-cyan-500/10 text-theme-text'
                                    : 'border-theme-border bg-theme-bg hover:border-slate-600 text-theme-muted',
                            )}
                        >
                            <div className="flex w-full items-center justify-between gap-2">
                                <span className="font-mono text-[10px] text-theme-muted">
                                    #{stage.sequence ?? '—'}{stage.searchPhase ? ` · ${stage.searchPhase}` : ''}
                                </span>
                                <div className="flex flex-wrap gap-1">
                                    {hasAnomaly && <Badge tone="danger" size="xs">! {failCount ? `${failCount} err` : `${metricNumber(100 - successPct)}% err`}</Badge>}
                                    {isBoundary && <Badge tone="success" size="xs">SLO boundary</Badge>}
                                    {isBreach && <Badge tone="warning" size="xs">Breach</Badge>}
                                    {isPeak && !isBoundary && <Badge tone="info" size="xs">Peak</Badge>}
                                </div>
                            </div>
                            <strong className="text-sm font-semibold text-theme-text tabular-nums">
                                {stage.load} <span className="text-xs font-normal text-theme-muted">{unitLabel}</span>
                            </strong>
                            <span className={cn(
                                'text-[11px]',
                                slo === 'Met' ? 'text-emerald-400' : slo === 'Not met' ? 'text-rose-300' : 'text-theme-muted',
                            )}>
                                {slo === 'Met' ? 'SLO met' : slo === 'Not met' ? 'SLO breached' : slo}
                            </span>
                        </button>
                    );
                })}
            </div>

            {compareAdjacent && adjacentStage && activeStage && (
                <div aria-label="Adjacent load comparison" className="overflow-x-auto rounded-xl border border-theme-border bg-theme-bg p-4">
                    <p className="mb-3 text-xs font-semibold text-theme-text">
                        Comparing {activeStage.load} {unitLabel} vs adjacent {adjacentStage.load} {unitLabel}
                    </p>
                    <table className="w-full text-left text-xs">
                        <thead className="text-[10px] uppercase text-theme-muted">
                            <tr>
                                <th className="pb-2">Metric</th>
                                <th className="pb-2">{adjacentStage.load} {unitLabel}</th>
                                <th className="pb-2">{activeStage.load} {unitLabel}</th>
                                <th className="pb-2">Delta</th>
                            </tr>
                        </thead>
                        <tbody className="divide-y divide-theme-border">
                            {[
                                ['throughput', null, 'Output tok/s', false],
                                ['totalThroughput', null, 'Total tok/s', false],
                                ['ttft', 'mean', 'TTFT Avg (ms)', true],
                                ['ttft', 'p95', 'TTFT P95 (ms)', true],
                                ['tpot', 'p95', 'TPOT P95 (ms)', true],
                                ['itlChunk', 'p99', 'Per-chunk ITL P99 (ms)', true],
                                ['successRate', null, 'Success rate (%)', false],
                            ].map(([key, stat, label, lowerBetter]) => {
                                const prevVal = readResultMetric(adjacentStage, key, stat || 'p95').value;
                                const currVal = readResultMetric(activeStage, key, stat || 'p95').value;
                                const delta = prevVal > 0 && currVal != null ? ((currVal - prevVal) / prevVal) * 100 : null;
                                const favorable = delta != null && (lowerBetter ? delta < 0 : delta > 0);
                                return (
                                    <tr key={label}>
                                        <td className="py-2 text-theme-muted">{label}</td>
                                        <td className="py-2 font-mono tabular-nums">{metricNumber(prevVal)}</td>
                                        <td className="py-2 font-mono font-semibold tabular-nums">{metricNumber(currVal)}</td>
                                        <td className={cn('py-2 font-mono tabular-nums', delta == null || delta === 0 ? 'text-theme-muted' : favorable ? 'text-emerald-400' : 'text-rose-300')}>
                                            {delta == null ? '—' : `${delta > 0 ? '+' : ''}${metricNumber(delta)}%`}
                                        </td>
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                </div>
            )}
        </section>
    );
}

function DetailedDiagnosticCharts({ caseStages, selected }) {
    const [showAll, setShowAll] = useState(false);
    const [tailFamily, setTailFamily] = useState('ttft');
    const [compMode, setCompMode] = useState('auto');
    const [dataModal, setDataModal] = useState(null);

    const unitLabel = selected?.loadKind === 'rate' ? 'Offered req/s' : 'Concurrency';
    const sorted = useMemo(
        () => [...caseStages].sort((a, b) => (Number(a.load) || 0) - (Number(b.load) || 0)),
        [caseStages],
    );

    const chartRows = useMemo(() => sorted.map(stage => {
        const load = stage.load != null ? Number(stage.load) : (stage.sequence ?? 1);
        const outTps = readResultMetric(stage, 'throughput').value;
        const inTps = readResultMetric(stage, 'inputThroughput').value;
        const totTps = readResultMetric(stage, 'totalThroughput').value;
        const rps = readResultMetric(stage, 'requestRate').value;
        const effConc = readResultMetric(stage, 'achievedConcurrency').value;
        const ttftAvg = readResultMetric(stage, 'ttft', 'mean').value ?? readResultMetric(stage, 'ttft', 'p50').value;
        const e2eAvg = readResultMetric(stage, 'e2e', 'mean').value ?? readResultMetric(stage, 'e2e', 'p50').value;
        const generationAvg = ttftAvg != null && e2eAvg != null && e2eAvg >= ttftAvg ? Number((e2eAvg - ttftAvg).toFixed(2)) : null;
        const achievedLoad = stage.loadKind === 'rate' ? rps : (effConc ?? (rps != null && e2eAvg != null ? Number((rps * (e2eAvg / 1000)).toFixed(2)) : null));
        const efficiency = outTps != null && load > 0 ? Number((outTps / load).toFixed(2)) : null;
        const bd = stage.metrics?.stage_latency_breakdown || stage.ownForensics?.stage_latency_breakdown || stage.metrics?.forensics?.stage_latency_breakdown || null;
        const e2eComp = bd?.e2e_components_ms || null;
        return {
            load,
            outTps,
            inTps,
            totTps,
            ttftAvg,
            generationAvg,
            e2eAvg,
            edgeOverhead: e2eComp?.edge_overhead_ms ?? null,
            vllmQueue: e2eComp?.vllm_queue_ms ?? null,
            vllmPrefill: e2eComp?.vllm_prefill_ms ?? null,
            kvTransfer: e2eComp?.kv_transfer_ms ?? null,
            vllmDecode: e2eComp?.vllm_decode_ms ?? null,
            achievedLoad,
            shortfall: achievedLoad != null ? Number(Math.max(0, load - achievedLoad).toFixed(2)) : null,
            efficiency,
            p50: readResultMetric(stage, tailFamily, 'p50').value,
            p95: readResultMetric(stage, tailFamily, 'p95').value,
            p99: readResultMetric(stage, tailFamily, 'p99').value,
        };
    }), [sorted, tailFamily]);

    const availableTailFamilies = useMemo(() => (
        [['ttft', 'TTFT'], ['tpot', 'TPOT'], ['itl', 'ITL'], ['itlChunk', 'Per-chunk ITL'], ['e2e', 'E2E']]
            .filter(([key]) => sorted.some(stage => ['p50', 'p95', 'p99'].some(stat => readResultMetric(stage, key, stat).value != null)))
    ), [sorted]);

    const hasServerComposition = chartRows.some(r => r.vllmQueue != null || r.vllmPrefill != null || r.vllmDecode != null);
    const hasClientComposition = chartRows.some(r => r.ttftAvg != null && r.generationAvg != null);
    const hasComposition = hasServerComposition || hasClientComposition;
    const useServerStages = (compMode === 'auto' ? hasServerComposition : compMode === 'server') && hasServerComposition;
    const hasSplit = chartRows.some(r => r.outTps != null || r.inTps != null);
    const hasAttainment = chartRows.some(r => r.achievedLoad != null);
    const hasEfficiency = chartRows.some(r => r.efficiency != null);
    const hasTail = chartRows.some(r => r.p50 != null || r.p95 != null || r.p99 != null);

    return (
        <section aria-label="Detailed diagnostic charts" className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                    <h3 className="text-sm font-semibold text-theme-text">Detailed diagnostic curves</h3>
                    <p className="mt-1 text-xs text-theme-muted">Latency decomposition, load attainment, throughput split, and tail percentiles across load stages</p>
                </div>
                <Button type="button" variant="secondary" size="xs" onClick={() => setShowAll(v => !v)}>
                    {showAll ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
                    <span>{showAll ? 'Show fewer charts' : 'Show all diagnostic charts'}</span>
                </Button>
            </div>

            <div className="grid gap-5 lg:grid-cols-2">
                {hasComposition && (
                    <ChartContainer
                        title="Latency composition"
                        subtitle={useServerStages ? 'Server-decomposed Gateway/EPP, vLLM Queue, Prefill, KV Transfer, and Decode (ms)' : 'Prefill + queue (TTFT) vs token generation time (ms)'}
                        actions={
                            <>
                                {hasServerComposition && hasClientComposition && (
                                    <ToggleGroup
                                        aria-label="Latency decomposition mode"
                                        options={[{ value: 'server', label: 'Server stages' }, { value: 'client', label: 'Client TTFT + Gen' }]}
                                        value={useServerStages ? 'server' : 'client'}
                                        onChange={setCompMode}
                                    />
                                )}
                                <ViewDataButton
                                    label="Latency composition"
                                    columns={useServerStages
                                        ? [['load', unitLabel], ['edgeOverhead', 'Gateway/EPP (ms)'], ['vllmQueue', 'vLLM Queue (ms)'], ['vllmPrefill', 'Prefill (ms)'], ['kvTransfer', 'KV Transfer (ms)'], ['vllmDecode', 'Decode (ms)'], ['e2eAvg', 'Total E2E (ms)']]
                                        : [['load', unitLabel], ['ttftAvg', 'TTFT (ms)'], ['generationAvg', 'Generation (ms)'], ['e2eAvg', 'Total E2E (ms)']]}
                                    rows={chartRows}
                                    onOpen={setDataModal}
                                />
                            </>
                        }
                    >
                        <div className="h-60">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 520, height: 240 }}>
                                <BarChart data={chartRows} barCategoryGap="25%" margin={{ top: 8, right: 16, left: 8, bottom: 16 }}>
                                    <CartesianGrid stroke="currentColor" className="text-slate-700/30" vertical={false} />
                                    <XAxis dataKey="load" tick={{ fontSize: 10 }} label={{ value: unitLabel, position: 'insideBottom', offset: -8, fontSize: 10 }} />
                                    <YAxis tick={{ fontSize: 10 }} unit=" ms" width={60} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${unitLabel}: ${label}`}>
                                            {payload.map(item => <ChartTooltipRow key={item.name} color={item.fill} label={item.name} value={metricNumber(item.value)} unit=" ms" />)}
                                        </ChartTooltip>
                                    ) : null} />
                                    {useServerStages ? (
                                        <>
                                            <Bar dataKey="edgeOverhead" name="Gateway / EPP" stackId="lat" fill={CHART_SERIES[3]} maxBarSize={50} isAnimationActive={false} />
                                            <Bar dataKey="vllmQueue" name="vLLM Queue" stackId="lat" fill={CHART_SERIES[2]} maxBarSize={50} isAnimationActive={false} />
                                            <Bar dataKey="vllmPrefill" name="vLLM Prefill" stackId="lat" fill={CHART_SERIES[1]} maxBarSize={50} isAnimationActive={false} />
                                            <Bar dataKey="kvTransfer" name="KV Transfer" stackId="lat" fill={CHART_SERIES[4]} maxBarSize={50} isAnimationActive={false} />
                                            <Bar dataKey="vllmDecode" name="vLLM Decode" stackId="lat" fill={CHART_SERIES[0]} radius={[6, 6, 0, 0]} maxBarSize={50} isAnimationActive={false} />
                                        </>
                                    ) : (
                                        <>
                                            <Bar dataKey="ttftAvg" name="TTFT" stackId="lat" fill={CHART_SERIES[1]} maxBarSize={50} isAnimationActive={false} />
                                            <Bar dataKey="generationAvg" name="Generation" stackId="lat" fill={CHART_SERIES[0]} radius={[6, 6, 0, 0]} maxBarSize={50} isAnimationActive={false} />
                                        </>
                                    )}
                                </BarChart>
                            </ResponsiveContainer>
                        </div>
                        <ChartLegend
                            className="mt-3"
                            entries={useServerStages
                                ? [
                                    { label: 'Gateway / EPP', color: CHART_SERIES[3] },
                                    { label: 'vLLM Queue', color: CHART_SERIES[2] },
                                    { label: 'vLLM Prefill', color: CHART_SERIES[1] },
                                    { label: 'KV Transfer', color: CHART_SERIES[4] },
                                    { label: 'vLLM Decode', color: CHART_SERIES[0] },
                                ]
                                : [{ label: 'TTFT', color: CHART_SERIES[1] }, { label: 'Generation', color: CHART_SERIES[0] }]}
                        />
                    </ChartContainer>
                )}

                {hasTail && (
                    <ChartContainer
                        title="Tail latency percentiles"
                        subtitle="P50 median vs P95 / P99 tail across load (ms)"
                        actions={
                            <>
                                {availableTailFamilies.length > 1 && (
                                    <ToggleGroup
                                        aria-label="Tail latency family"
                                        options={availableTailFamilies.map(([value, label]) => ({ value, label }))}
                                        value={tailFamily}
                                        onChange={setTailFamily}
                                    />
                                )}
                                <ViewDataButton label="Tail latency percentiles" columns={[['load', unitLabel], ['p50', 'P50 (ms)'], ['p95', 'P95 (ms)'], ['p99', 'P99 (ms)']]} rows={chartRows} onOpen={setDataModal} />
                            </>
                        }
                    >
                        <div className="h-60">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 520, height: 240 }}>
                                <LineChart data={chartRows} margin={{ top: 8, right: 16, left: 8, bottom: 16 }}>
                                    <CartesianGrid stroke="currentColor" className="text-slate-700/30" vertical={false} />
                                    <XAxis dataKey="load" type="number" domain={['dataMin', 'dataMax']} tick={{ fontSize: 10 }} label={{ value: unitLabel, position: 'insideBottom', offset: -8, fontSize: 10 }} />
                                    <YAxis tick={{ fontSize: 10 }} unit=" ms" width={60} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${unitLabel}: ${label}`}>
                                            {payload.map(item => <ChartTooltipRow key={item.name} color={item.color} label={item.name} value={metricNumber(item.value)} unit=" ms" />)}
                                        </ChartTooltip>
                                    ) : null} />
                                    <Line dataKey="p50" name="P50" stroke={CHART_SERIES[0]} strokeWidth={2} isAnimationActive={false} />
                                    <Line dataKey="p95" name="P95" stroke={CHART_SERIES[2]} strokeWidth={2} isAnimationActive={false} />
                                    <Line dataKey="p99" name="P99" stroke={CHART_SERIES[4]} strokeWidth={2} isAnimationActive={false} />
                                </LineChart>
                            </ResponsiveContainer>
                        </div>
                        <ChartLegend className="mt-3" entries={[{ label: 'P50', color: CHART_SERIES[0] }, { label: 'P95', color: CHART_SERIES[2] }, { label: 'P99', color: CHART_SERIES[4] }]} />
                    </ChartContainer>
                )}

                {showAll && hasSplit && (
                    <ChartContainer
                        title="Throughput split"
                        subtitle="Total, input (prefill), and output (decode) tokens/sec"
                        actions={<ViewDataButton label="Throughput split" columns={[['load', unitLabel], ['totTps', 'Total tok/s'], ['inTps', 'Input tok/s'], ['outTps', 'Output tok/s']]} rows={chartRows} onOpen={setDataModal} />}
                    >
                        <div className="h-60">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 520, height: 240 }}>
                                <LineChart data={chartRows} margin={{ top: 8, right: 16, left: 8, bottom: 16 }}>
                                    <CartesianGrid stroke="currentColor" className="text-slate-700/30" vertical={false} />
                                    <XAxis dataKey="load" type="number" domain={['dataMin', 'dataMax']} tick={{ fontSize: 10 }} label={{ value: unitLabel, position: 'insideBottom', offset: -8, fontSize: 10 }} />
                                    <YAxis tick={{ fontSize: 10 }} width={60} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${unitLabel}: ${label}`}>
                                            {payload.map(item => <ChartTooltipRow key={item.name} color={item.color} label={item.name} value={metricNumber(item.value)} unit=" tok/s" />)}
                                        </ChartTooltip>
                                    ) : null} />
                                    <Line dataKey="totTps" name="Total" stroke={CHART_SERIES[0]} strokeWidth={2} isAnimationActive={false} />
                                    <Line dataKey="inTps" name="Input" stroke={CHART_SERIES[1]} strokeWidth={2} isAnimationActive={false} />
                                    <Line dataKey="outTps" name="Output" stroke={CHART_SERIES[3]} strokeWidth={2} isAnimationActive={false} />
                                </LineChart>
                            </ResponsiveContainer>
                        </div>
                        <ChartLegend className="mt-3" entries={[{ label: 'Total', color: CHART_SERIES[0] }, { label: 'Input', color: CHART_SERIES[1] }, { label: 'Output', color: CHART_SERIES[3] }]} />
                    </ChartContainer>
                )}

                {showAll && hasAttainment && (
                    <ChartContainer
                        title="Load: configured vs achieved"
                        subtitle="Target offered load vs sustained achieved load"
                        actions={<ViewDataButton label="Load: configured vs achieved" columns={[['load', 'Target'], ['achievedLoad', 'Achieved'], ['shortfall', 'Shortfall']]} rows={chartRows} onOpen={setDataModal} />}
                    >
                        <div className="h-60">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 520, height: 240 }}>
                                <BarChart data={chartRows} barCategoryGap="25%" margin={{ top: 8, right: 16, left: 8, bottom: 16 }}>
                                    <CartesianGrid stroke="currentColor" className="text-slate-700/30" vertical={false} />
                                    <XAxis dataKey="load" tick={{ fontSize: 10 }} label={{ value: unitLabel, position: 'insideBottom', offset: -8, fontSize: 10 }} />
                                    <YAxis tick={{ fontSize: 10 }} width={60} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${unitLabel}: ${label}`}>
                                            {payload.map(item => <ChartTooltipRow key={item.name} color={item.fill} label={item.name} value={metricNumber(item.value)} />)}
                                        </ChartTooltip>
                                    ) : null} />
                                    <Bar dataKey="load" name="Target" fill={CHART_SERIES[1]} radius={[6, 6, 0, 0]} maxBarSize={50} isAnimationActive={false} />
                                    <Bar dataKey="achievedLoad" name="Achieved" fill={CHART_SERIES[0]} radius={[6, 6, 0, 0]} maxBarSize={50} isAnimationActive={false} />
                                </BarChart>
                            </ResponsiveContainer>
                        </div>
                        <ChartLegend className="mt-3" entries={[{ label: 'Target', color: CHART_SERIES[1] }, { label: 'Achieved', color: CHART_SERIES[0] }]} />
                    </ChartContainer>
                )}

                {showAll && hasEfficiency && (
                    <ChartContainer
                        title="Batching efficiency curve"
                        subtitle="Output tok/s per unit of configured load"
                        actions={<ViewDataButton label="Batching efficiency curve" columns={[['load', unitLabel], ['efficiency', 'Output tok/s per unit load'], ['outTps', 'Output tok/s']]} rows={chartRows} onOpen={setDataModal} />}
                    >
                        <div className="h-60">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 520, height: 240 }}>
                                <LineChart data={chartRows} margin={{ top: 8, right: 16, left: 8, bottom: 16 }}>
                                    <CartesianGrid stroke="currentColor" className="text-slate-700/30" vertical={false} />
                                    <XAxis dataKey="load" type="number" domain={['dataMin', 'dataMax']} tick={{ fontSize: 10 }} label={{ value: unitLabel, position: 'insideBottom', offset: -8, fontSize: 10 }} />
                                    <YAxis tick={{ fontSize: 10 }} width={60} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${unitLabel}: ${label}`}>
                                            {payload.map(item => <ChartTooltipRow key={item.name} color={item.color} label={item.name} value={metricNumber(item.value)} unit=" tok/s" />)}
                                        </ChartTooltip>
                                    ) : null} />
                                    <Line dataKey="efficiency" name="Output tok/s per unit load" stroke={CHART_SERIES[2]} strokeWidth={2} isAnimationActive={false} />
                                </LineChart>
                            </ResponsiveContainer>
                        </div>
                    </ChartContainer>
                )}
            </div>

            <Modal
                isOpen={Boolean(dataModal)}
                onClose={() => setDataModal(null)}
                title={dataModal?.title || 'Chart data'}
                subtitle="Recorded stage measurements plotted in this chart"
                size="lg"
                footer={<Button variant="secondary" onClick={() => setDataModal(null)}>Close</Button>}
            >
                {dataModal && (
                    <div className="overflow-x-auto">
                        <table className="w-full text-left text-xs">
                            <thead className="border-b border-theme-border text-[10px] uppercase text-theme-muted">
                                <tr>
                                    {dataModal.columns.map(([key, label]) => <th key={key} className="px-3 py-2">{label}</th>)}
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-theme-border">
                                {dataModal.rows.map((row, idx) => (
                                    <tr key={idx}>
                                        {dataModal.columns.map(([key]) => (
                                            <td key={key} className="px-3 py-2 font-mono tabular-nums text-theme-text">{metricNumber(row[key])}</td>
                                        ))}
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </Modal>
        </section>
    );
}

const SEVERITY_TONE = {
    critical: 'danger',
    warning: 'warning',
    healthy: 'success',
    info: 'info',
};

export function BottleneckForensicsPanel({ details, runs, selected, onCaseSelect, standaloneView = false }) {
    const points = useMemo(() => experimentPoints(runs), [runs]);
    const activeRun = selected || points[0] || runs?.[0] || null;
    const caseIds = useMemo(() => [...new Set((runs || []).map(r => r.caseId).filter(Boolean))], [runs]);
    const caseSummaryRun = useMemo(
        () => (runs || []).find(r => r.caseId === activeRun?.caseId && !r.stage && r.caseForensics) || activeRun,
        [runs, activeRun],
    );
    const forensics = activeRun?.ownForensics || caseSummaryRun?.caseForensics || activeRun?.forensics || null;
    const verdict = forensics?.verdict || null;
    const findings = Array.isArray(forensics?.findings) ? forensics.findings : [];
    const stageBreakdown = forensics?.stage_latency_breakdown || null;
    const stageMode = stageBreakdown?.attribution_mode || stageBreakdown?.mode || null;
    const podSkew = forensics?.pod_skew?.pools ? forensics.pod_skew : null;
    const diffComparisons = useMemo(
        () => (details?.report?.comparisons || []).filter(c => c?.differential_forensics),
        [details],
    );

    const targetId = details?.workflow?.id || details?.evaluation?.id || null;
    const targetKind = Array.isArray(details?.cases) ? 'workflow' : 'benchmark';

    const [drawerState, setDrawerState] = useState(null);
    const [providers, setProviders] = useState([]);
    const [providersLoaded, setProvidersLoaded] = useState(false);
    const [providerId, setProviderId] = useState('');
    const [aiResult, setAiResult] = useState(null);
    const [aiBusy, setAiBusy] = useState(false);
    const [aiError, setAiError] = useState('');
    const [chatTurns, setChatTurns] = useState([]);
    const [question, setQuestion] = useState('');

    useEffect(() => {
        if (!drawerState || providersLoaded) return;
        let active = true;
        listEvaluationAIProviders()
            .then(items => {
                if (!active) return;
                setProviders(items);
                if (items.length && !providerId) setProviderId(items[0].id);
            })
            .catch(() => {
                if (active) setProviders([]);
            })
            .finally(() => {
                if (active) setProvidersLoaded(true);
            });
        return () => { active = false; };
    }, [drawerState, providersLoaded, providerId]);

    const runInitialDiagnosis = async (nextDrawer, chosenProviderId, forceRefresh = false) => {
        if (!targetId || !chosenProviderId || !nextDrawer) return;
        setAiBusy(true);
        setAiError('');
        try {
            const response = await diagnoseEvaluationWithAI(
                { id: targetId, kind: targetKind },
                {
                    provider_id: chosenProviderId,
                    case_id: nextDrawer.scope === 'comparison' ? null : nextDrawer.caseId,
                    finding_id: nextDrawer.findingId || null,
                    force_refresh: forceRefresh,
                },
            );
            setAiResult(response);
            setChatTurns([]);
        } catch (err) {
            setAiError(err.message || 'AI diagnosis failed.');
        } finally {
            setAiBusy(false);
        }
    };

    useEffect(() => {
        if (drawerState && providerId && !aiResult && !aiBusy && !aiError) {
            runInitialDiagnosis(drawerState, providerId, false);
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [drawerState, providerId]);

    const openAdvisor = (nextState) => {
        setAiResult(null);
        setAiError('');
        setChatTurns([]);
        setQuestion('');
        setDrawerState(nextState);
    };

    const submitFollowUp = async (event) => {
        event.preventDefault();
        const trimmed = question.trim();
        if (!trimmed || !providerId || !targetId || !drawerState || aiBusy) return;
        const priorMessages = [
            ...(aiResult?.answer ? [{ role: 'assistant', content: aiResult.answer }] : []),
            ...chatTurns,
        ];
        setQuestion('');
        setChatTurns(prev => [...prev, { role: 'user', content: trimmed }]);
        setAiBusy(true);
        setAiError('');
        try {
            const response = await diagnoseEvaluationWithAI(
                { id: targetId, kind: targetKind },
                {
                    provider_id: providerId,
                    case_id: drawerState.scope === 'comparison' ? null : drawerState.caseId,
                    finding_id: drawerState.findingId || null,
                    messages: priorMessages.slice(-18),
                    question: trimmed,
                },
            );
            setChatTurns(prev => [...prev, { role: 'assistant', content: response.answer }]);
        } catch (err) {
            setAiError(err.message || 'Follow-up request failed.');
        } finally {
            setAiBusy(false);
        }
    };

    if (!standaloneView && !verdict && !findings.length && !diffComparisons.length) return null;
    if (standaloneView && !verdict && !findings.length && !diffComparisons.length && !targetId) return null;

    return (
        <section aria-label="Bottleneck forensics and AI advisor" className="space-y-4 rounded-2xl border border-theme-border bg-theme-card dark:bg-slate-900/50 p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <h3 className="text-sm font-semibold text-theme-text">Bottleneck forensics &amp; AI advisor</h3>
                    <p className="mt-1 text-xs text-theme-muted">
                        Deterministic stage-latency &amp; mechanism rules paired with hardware-grounded AI diagnosis
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {caseIds.length > 1 && onCaseSelect && (
                        <Select
                            aria-label="Forensics configuration"
                            className="w-auto text-xs"
                            value={activeRun?.caseId || ''}
                            onChange={e => onCaseSelect(e.target.value)}
                        >
                            {caseIds.map((id, idx) => {
                                const r = (runs || []).find(item => item.caseId === id);
                                return <option key={id} value={id}>C{idx + 1} · {shortCase(r)}</option>;
                            })}
                        </Select>
                    )}
                    {targetId && activeRun?.caseId && (
                        <Button
                            type="button"
                            variant="secondary"
                            size="xs"
                            onClick={() => openAdvisor({ scope: 'case', caseId: activeRun.caseId, title: `Diagnose ${shortCase(activeRun)}` })}
                        >
                            <Sparkles className="h-3.5 w-3.5" />
                            <span>Ask AI · Case diagnosis</span>
                        </Button>
                    )}
                    {targetId && caseIds.length > 1 && (
                        <Button
                            type="button"
                            variant="primary"
                            size="xs"
                            onClick={() => openAdvisor({ scope: 'comparison', caseId: null, title: 'Compare configurations & recommend' })}
                        >
                            <Sparkles className="h-3.5 w-3.5" />
                            <span>Ask AI · Compare &amp; select</span>
                        </Button>
                    )}
                </div>
            </div>

            {verdict && (
                <div aria-label="Primary bottleneck verdict" className="rounded-xl border border-theme-border bg-theme-bg p-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="flex flex-wrap items-center gap-2">
                            <Badge tone={SEVERITY_TONE[verdict.severity] || 'info'} size="xs">
                                {verdict.label || verdict.bottleneck?.replaceAll('_', ' ') || verdict.code?.replaceAll('_', ' ') || 'verdict'}
                            </Badge>
                            {verdict.confidence && <Badge tone="neutral" size="xs">Confidence: {verdict.confidence}</Badge>}
                            {stageMode && (
                                <Badge tone={stageMode === 'epp_bounded' ? 'success' : 'neutral'} size="xs">
                                    {stageMode === 'epp_bounded' ? 'EPP-bounded stages' : stageMode === 'unbounded_residual' ? 'Server + residual stages' : 'Client-only stages'}
                                </Badge>
                            )}
                            {stageBreakdown?.clock_alignment?.applied && (
                                <Badge tone="info" size="xs">Clock offset aligned</Badge>
                            )}
                        </div>
                    </div>
                    <p className="mt-2 text-sm font-semibold text-theme-text">{verdict.headline}</p>
                    {verdict.detail && <p className="mt-1 text-xs text-theme-muted">{verdict.detail}</p>}
                    {verdict.evidence && Object.keys(verdict.evidence).length > 0 && (
                        <div className="mt-3 flex flex-wrap gap-2">
                            {Object.entries(verdict.evidence).map(([k, v]) => (
                                <span key={k} className="rounded-md border border-theme-border bg-theme-card px-2 py-1 font-mono text-[11px] text-theme-muted">
                                    {k}: <strong className="text-theme-text">{String(v)}</strong>
                                </span>
                            ))}
                        </div>
                    )}
                </div>
            )}

            {diffComparisons.length > 0 && (
                <div aria-label="Comparative differential forensics" className="space-y-2 rounded-xl border border-theme-border bg-theme-bg p-4">
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-theme-muted">Why candidate vs baseline differed</h4>
                    <div className="grid gap-3 md:grid-cols-2">
                        {diffComparisons.map((comp, idx) => {
                            const df = comp.differential_forensics;
                            return (
                                <div key={`${comp.guide_case_id}:${comp.baseline_case_id}:${idx}`} className="rounded-lg border border-theme-border bg-theme-card p-3 text-xs">
                                    <div className="flex flex-wrap items-center justify-between gap-2">
                                        <span className="font-semibold text-theme-text">{comp.guide || comp.guide_case_id} vs {comp.baseline_type || comp.baseline_case_id}</span>
                                        <Badge tone={df.primary_driver?.includes('regression') ? 'warning' : df.bottleneck_shifted ? 'info' : 'neutral'} size="xs">
                                            {String(df.primary_driver || (df.bottleneck_shifted ? 'bottleneck_shifted' : 'comparison')).replaceAll('_', ' ')}
                                        </Badge>
                                    </div>
                                    <p className="mt-1.5 text-theme-muted">{df.summary || df.headline}</p>
                                    {df.capacity_delta_pct != null && (
                                        <p className="mt-1 font-mono text-[10px] text-theme-muted">
                                            Operating capacity delta: <strong className="text-theme-text">{df.capacity_delta_pct > 0 ? `+${df.capacity_delta_pct}%` : `${df.capacity_delta_pct}%`}</strong>
                                        </p>
                                    )}
                                    {df.mechanism_deltas && Object.keys(df.mechanism_deltas).length > 0 && (
                                        <div className="mt-2 flex flex-wrap gap-1.5 font-mono text-[10px] text-theme-muted">
                                            {Object.entries(df.mechanism_deltas).map(([k, v]) => (
                                                <span key={k} className="rounded border border-theme-border px-1.5 py-0.5">
                                                    {k.replaceAll('_', ' ')}: <strong className="text-theme-text">{v > 0 ? `+${v}` : v}</strong>
                                                </span>
                                            ))}
                                        </div>
                                    )}
                                </div>
                            );
                        })}
                    </div>
                </div>
            )}

            {podSkew && podSkew.pools && (
                <div aria-label="Role-aware pod load skew" className="rounded-xl border border-theme-border bg-theme-bg p-4">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-theme-muted">Role-isolated pod load balance</h4>
                        <span className="text-[11px] text-theme-muted">Evaluated separately per Prefill / Decode pool</span>
                    </div>
                    <div className="mt-2 grid gap-2 sm:grid-cols-3">
                        {Object.entries(podSkew.pools).map(([role, pool]) => {
                            const ratio = pool.skew_ratio ?? pool.max_to_median_ratio ?? null;
                            const skewed = pool.skew_detected ?? (ratio != null && ratio >= 1.5);
                            return (
                                <div key={role} className="rounded-lg border border-theme-border bg-theme-card p-2.5 text-xs">
                                    <div className="flex items-center justify-between">
                                        <span className="font-semibold capitalize text-theme-text">{role} pool ({pool.pod_count} pods)</span>
                                        <Badge tone={skewed ? 'warning' : 'success'} size="xs">
                                            {skewed ? 'Skewed' : 'Balanced'}
                                        </Badge>
                                    </div>
                                    <p className="mt-1 font-mono text-[11px] text-theme-muted">
                                        Skew ratio: <strong className="text-theme-text">{ratio ?? '—'}x</strong>
                                        {pool.hottest_pod ? <> · Hottest: <strong className="text-theme-text">{pool.hottest_pod}</strong></> : pool.cv != null ? <> · CV: <strong className="text-theme-text">{pool.cv}</strong></> : null}
                                    </p>
                                </div>
                            );
                        })}
                    </div>
                </div>
            )}

            {findings.length > 0 && (
                <div role="list" aria-label="Ranked deterministic findings" className="grid gap-3 md:grid-cols-2">
                    {findings.map((finding) => (
                        <article key={finding.id || finding.code} role="listitem" className="flex flex-col justify-between gap-3 rounded-xl border border-theme-border bg-theme-bg p-4 text-xs">
                            <div className="space-y-2">
                                <div className="flex flex-wrap items-center justify-between gap-2">
                                    <div className="flex items-center gap-2">
                                        <Badge tone={SEVERITY_TONE[finding.severity] || 'info'} size="xs">{finding.severity}</Badge>
                                        <span className="text-[10px] uppercase tracking-wider text-theme-muted">{finding.subsystem || finding.category}</span>
                                    </div>
                                    {targetId && (
                                        <Button
                                            type="button"
                                            variant="ghost"
                                            size="xs"
                                            aria-label={`Ask AI about ${finding.title}`}
                                            onClick={() => openAdvisor({
                                                scope: 'finding',
                                                caseId: activeRun?.caseId || null,
                                                findingId: finding.id || finding.code,
                                                title: finding.title,
                                            })}
                                        >
                                            <Sparkles className="h-3.5 w-3.5" />
                                            <span>Ask AI</span>
                                        </Button>
                                    )}
                                </div>
                                <h4 className="text-sm font-semibold text-theme-text">{finding.title}</h4>
                                <p className="text-theme-muted leading-5">{finding.root_cause || finding.summary}</p>
                                {finding.recommendation && (
                                    <p className="rounded-lg border border-theme-border bg-theme-card p-2.5 text-[11px] text-theme-text">
                                        <strong className="text-theme-muted">Tuning action: </strong>{finding.recommendation}
                                    </p>
                                )}
                            </div>
                        </article>
                    ))}
                </div>
            )}

            {drawerState && (
                <SideDrawer
                    title={drawerState.title || 'AI bottleneck & selection advisor'}
                    subtitle="Hardware-grounded Telemetry & Configuration Evidence Pack"
                    onClose={() => setDrawerState(null)}
                >
                    <div className="space-y-4 text-xs">
                        {providersLoaded && providers.length === 0 ? (
                            <div className="rounded-xl border border-amber-500/30 bg-amber-500/10 p-4 text-amber-200">
                                <p className="font-semibold">No External AI Provider configured</p>
                                <p className="mt-1 leading-5">Add an OpenAI- or Anthropic-compatible provider under Platform Management → External Providers to run hardware-grounded AI diagnosis.</p>
                            </div>
                        ) : (
                            <>
                                <div className="flex flex-wrap items-end justify-between gap-2">
                                    <label className="min-w-0 flex-1 text-[11px] text-theme-muted">
                                        AI Provider
                                        <Select
                                            aria-label="AI provider"
                                            className="mt-1 w-full text-xs"
                                            value={providerId}
                                            onChange={e => {
                                                setProviderId(e.target.value);
                                                setAiResult(null);
                                                setAiError('');
                                            }}
                                        >
                                            {providers.map(p => <option key={p.id} value={p.id}>{p.name} ({p.model})</option>)}
                                        </Select>
                                    </label>
                                    <Button
                                        type="button"
                                        variant="secondary"
                                        size="xs"
                                        disabled={aiBusy || !providerId}
                                        onClick={() => runInitialDiagnosis(drawerState, providerId, true)}
                                    >
                                        <RefreshCw className="h-3.5 w-3.5" />
                                        <span>Regenerate</span>
                                    </Button>
                                </div>

                                {aiResult && (
                                    <div className="flex flex-wrap items-center gap-2">
                                        <Badge tone={aiResult.cached ? 'neutral' : 'success'} size="xs">
                                            {aiResult.cached ? 'Cached diagnosis' : 'Fresh diagnosis'}
                                        </Badge>
                                        <Badge tone="info" size="xs">
                                            {aiResult.telemetry_scope === 'client_and_prometheus' ? 'Client + Prometheus' : 'Client-only telemetry'}
                                        </Badge>
                                        <span className="font-mono text-[10px] text-theme-muted">{aiResult.model}</span>
                                    </div>
                                )}

                                {aiError && (
                                    <div role="alert" className="flex items-start gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-rose-200">
                                        <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
                                        <span>{aiError}</span>
                                    </div>
                                )}

                                {aiBusy && !aiResult && (
                                    <div className="flex items-center gap-2 py-6 text-theme-muted">
                                        <Spinner size="sm" />
                                        <span>Analyzing stage latencies, KV hierarchy, and hardware topology…</span>
                                    </div>
                                )}

                                {aiResult?.answer && (
                                    <div aria-label="AI diagnosis response" className="whitespace-pre-wrap rounded-xl border border-theme-border bg-theme-bg p-4 leading-6 text-theme-text">
                                        {aiResult.answer}
                                    </div>
                                )}

                                {chatTurns.map((turn, idx) => (
                                    <div
                                        key={idx}
                                        className={cn(
                                            'whitespace-pre-wrap rounded-xl border p-3 leading-5',
                                            turn.role === 'user'
                                                ? 'ml-6 border-cyan-500/30 bg-cyan-500/10 text-theme-text'
                                                : 'border-theme-border bg-theme-bg text-theme-text',
                                        )}
                                    >
                                        <span className="mb-1 block text-[10px] font-semibold uppercase text-theme-muted">
                                            {turn.role === 'user' ? 'You' : 'AI Advisor'}
                                        </span>
                                        {turn.content}
                                    </div>
                                ))}

                                {aiBusy && aiResult && (
                                    <div className="flex items-center gap-2 text-theme-muted">
                                        <Spinner size="sm" />
                                        <span>Evaluating follow-up against recorded telemetry…</span>
                                    </div>
                                )}

                                <form onSubmit={submitFollowUp} className="flex items-center gap-2 pt-2">
                                    <Input
                                        aria-label="Ask a follow-up question"
                                        placeholder="Ask about vLLM flags, P/D ratio, KV cache sizing…"
                                        className="flex-1 text-xs"
                                        value={question}
                                        onChange={e => setQuestion(e.target.value)}
                                        disabled={aiBusy || !providerId}
                                    />
                                    <Button type="submit" variant="primary" size="xs" disabled={aiBusy || !question.trim() || !providerId}>
                                        <Send className="h-3.5 w-3.5" />
                                        <span>Ask</span>
                                    </Button>
                                </form>
                            </>
                        )}
                    </div>
                </SideDrawer>
            )}
        </section>
    );
}

export default function BenchmarkOverview({details,runs,onSelect,selected,guideType,onInspect,onCaseSelect,onInspectResources}) {
    const points = experimentPoints(runs);
    const run = selected || points[0];
    const caseStages = useMemo(
        () => points.filter(r => r.caseId === run?.caseId && r.stage && r.load != null && (run?.isl == null || r.isl === run.isl)),
        [points, run],
    );
    const diagnosticStages = useMemo(
        () => caseStages.length >= 2 ? caseStages : (run ? [run] : []),
        [caseStages, run],
    );
    return <div className="space-y-6">
        <div className="flex flex-wrap items-baseline justify-between gap-4"><span className="text-xs text-theme-muted">{new Set(points.map(r=>r.caseId)).size} configurations · {points.length} measured points</span></div>
        {points.length ? <>
            <GuideCoreMetrics details={details} runs={runs} selected={run} guideType={guideType} onSelect={onSelect} onInspect={onInspect}/>
            <BottleneckForensicsPanel details={details} runs={runs} selected={run} onCaseSelect={onCaseSelect} />
            <BenchmarkFrontier runs={runs} selected={run} onSelect={onSelect}/>
            {caseStages.length >= 2 && <StageNavigator details={details} caseStages={caseStages} selected={run} onSelect={onSelect} onInspectResources={onInspectResources} />}
            {diagnosticStages.length >= 1 && <DetailedDiagnosticCharts caseStages={diagnosticStages} selected={run} />}
        </> : <p className="py-16 text-center text-sm text-theme-muted">No measured results are available yet.</p>}
    </div>;
}
