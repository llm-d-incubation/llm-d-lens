import React, { useEffect, useMemo, useState } from 'react';
import { Activity, AlertTriangle, BarChart3, Check, Copy, FileCode2, Sparkles, X } from 'lucide-react';
import { Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { buildExplorerRuns, getRunSeries, resolveExplorerGuide, GUIDE_EXPLORER_PROFILES, readResultMetric } from './resultExplorer.js';
import LinkedComparison from './LinkedComparison.jsx';
import BenchmarkOverview, { BottleneckForensicsPanel } from './BenchmarkOverview.jsx';
import BenchmarkScenario from './BenchmarkScenario.jsx';
import ResourceExplorer from './ResourceExplorer.jsx';
import HistoricalTimeRange from './HistoricalTimeRange.jsx';
import { AllCaseTelemetry } from './AllCaseMechanism.jsx';
import { experimentPoints, metricNumber, shortCase } from './linkedExperiment.js';
import { getEvaluationRunArtifact, listEvaluationRunArtifacts } from '../../model/client.js';
import { Badge, Button, EmptyState, Spinner, ToggleGroup } from '../../../../shared/ui';
import { SideDrawer } from '../../../../shared/ui/SideDrawer.jsx';
import { ChartContainer } from '../../../../shared/ui/charts/ChartContainer.jsx';
import { ChartLegend } from '../../../../shared/ui/charts/ChartLegend.jsx';
import { ChartTooltip, ChartTooltipRow } from '../../../../shared/ui/charts/ChartTooltip.jsx';
import { CHART_SERIES } from '../../../../shared/ui/charts/palette.js';
import { cn } from '../../../../shared/lib/cn.js';

const VIEWS = [
    ['overview', 'Benchmark results', Activity],
    ['requests', 'Requests', BarChart3],
    ['bottlenecks', 'Bottlenecks & AI', Sparkles],
    ['compare', 'Compare', Activity],
    ['config', 'Run snapshot', FileCode2],
];
const CONTROL = 'rounded-md border border-theme-border bg-theme-bg px-3 py-2 text-xs text-theme-text outline-none focus:border-sky-500';
const finite = (v) => typeof v === 'number' && Number.isFinite(v);

function MetricInspector({ metric, onClose }) {
    if (!metric) return null;
    return (
        <SideDrawer title={metric.label} subtitle="Metric evidence" onClose={onClose}>
            <p className="text-3xl text-sky-600 dark:text-cyan-200">
                {metricNumber(metric.value)} <small className="text-xs text-theme-muted">{metric.value != null ? metric.unit : 'Not collected'}</small>
            </p>
            <dl className="mt-6 space-y-4 text-xs leading-5">
                {[
                    ['Meaning', metric.definition],
                    ['Source', metric.source],
                    ['Field', metric.field],
                    ['Scope', typeof metric.scope === 'object' ? JSON.stringify(metric.scope) : metric.scope],
                    ['Window', metric.window ? `${metric.window.start} → ${metric.window.end}` : null],
                    ['Collection note', metric.reason],
                    ['Calculation', metric.formula],
                ].filter(([, value]) => value).map(([label, value]) => (
                    <div key={label}>
                        <dt className="text-theme-muted">{label}</dt>
                        <dd className="mt-1 break-words text-theme-text">{value}</dd>
                    </div>
                ))}
            </dl>
        </SideDrawer>
    );
}

function resolveBenchmarkRunId(details, caseId) {
    if (Array.isArray(details?.cases)) {
        const entry = details.cases.find((item) => String(item.case?.id) === String(caseId)) || details.cases[0];
        return entry?.evaluation?.id || entry?.case?.benchmark_run_id || entry?.case?.evaluate_run_id || null;
    }
    return details?.evaluation?.id || details?.workflow?.id || null;
}

function parsePerRequestRows(rawRows) {
    if (!Array.isArray(rawRows)) return [];
    const parsed = [];
    let minStart = Infinity;
    for (const row of rawRows) {
        if (!row || typeof row !== 'object') continue;
        const start = finite(row.start_time) ? row.start_time : null;
        if (start != null && start < minStart) minStart = start;
    }
    for (const row of rawRows) {
        if (!row || typeof row !== 'object') continue;
        if (row.stage_id === -1) continue;
        const start = finite(row.start_time) ? row.start_time : null;
        const end = finite(row.end_time) ? row.end_time : null;
        const info = row.info && typeof row.info === 'object' ? row.info : {};
        const resp = info.response_metrics && typeof info.response_metrics === 'object' ? info.response_metrics : {};
        const times = Array.isArray(resp.output_token_times) ? resp.output_token_times.filter(finite) : [];
        const outputTokens = finite(resp.output_tokens) ? resp.output_tokens : finite(info.output_tokens) ? info.output_tokens : times.length || null;
        const e2e = start != null && end != null && end >= start ? (end - start) * 1000 : null;
        const ttft = start != null && times.length > 0 && times[0] >= start ? (times[0] - start) * 1000 : null;
        const tpot = ttft != null && end != null && outputTokens != null && outputTokens > 1 ? ((end - times[0]) * 1000) / (outputTokens - 1) : null;
        const itl = times.length >= 2 ? ((times[times.length - 1] - times[0]) * 1000) / (times.length - 1) : null;
        parsed.push({
            elapsed: start != null && Number.isFinite(minStart) ? start - minStart : null,
            stageId: row.stage_id ?? null,
            error: row.error ? (typeof row.error === 'string' ? row.error : row.error.message || JSON.stringify(row.error)) : null,
            ttft,
            tpot,
            itl,
            e2e,
            outputTokens,
        });
    }
    return parsed;
}

function buildLatencyCdf(values) {
    const sorted = values.filter(finite).sort((a, b) => a - b);
    if (!sorted.length) return [];
    const steps = Math.min(48, sorted.length);
    const points = [];
    for (let i = 0; i < steps; i++) {
        const idx = steps === 1 ? 0 : Math.round((i / (steps - 1)) * (sorted.length - 1));
        points.push({
            ms: Number(sorted[idx].toFixed(2)),
            pct: Number((((idx + 1) / sorted.length) * 100).toFixed(1)),
        });
    }
    return points;
}

function buildHeatmapGrid(rows, metricKey, timeBins = 16, valBins = 10) {
    const valid = rows.filter((r) => !r.error && finite(r.elapsed) && finite(r[metricKey]));
    if (valid.length < 2) return null;
    const minT = Math.min(...valid.map((r) => r.elapsed));
    const maxT = Math.max(...valid.map((r) => r.elapsed));
    const minV = Math.min(...valid.map((r) => r[metricKey]));
    const maxV = Math.max(...valid.map((r) => r[metricKey]));
    const spanT = Math.max(0.001, maxT - minT);
    const spanV = Math.max(0.001, maxV - minV);
    const counts = Array.from({ length: valBins }, () => Array(timeBins).fill(0));
    let maxCount = 0;
    for (const r of valid) {
        const tx = Math.min(timeBins - 1, Math.floor(((r.elapsed - minT) / spanT) * timeBins));
        const vy = Math.min(valBins - 1, Math.floor(((r[metricKey] - minV) / spanV) * valBins));
        counts[vy][tx] += 1;
        if (counts[vy][tx] > maxCount) maxCount = counts[vy][tx];
    }
    return { counts, maxCount, minT, maxT, minV, maxV, spanT, spanV, timeBins, valBins, total: valid.length };
}

function RequestsAnalysisView({ details, run }) {
    const [metricKey, setMetricKey] = useState('ttft');
    const [loading, setLoading] = useState(false);
    const [rawRows, setRawRows] = useState(null);
    const [loadNote, setLoadNote] = useState('');
    const [hoveredCell, setHoveredCell] = useState(null);

    const benchmarkRunId = useMemo(() => resolveBenchmarkRunId(details, run?.caseId), [details, run?.caseId]);

    useEffect(() => {
        if (!benchmarkRunId) {
            setRawRows(null);
            setLoadNote('No standalone benchmark run ID is linked to this case for per-request artifact loading.');
            return;
        }
        let cancelled = false;
        setLoading(true);
        setLoadNote('');
        listEvaluationRunArtifacts(benchmarkRunId)
            .then(async (payload) => {
                if (cancelled) return;
                const items = Array.isArray(payload?.items) ? payload.items : [];
                const perReqArtifact = items.find((item) => /per_request_lifecycle_metrics\.json$/i.test(item.name));
                const targetName = perReqArtifact?.name || 'per_request_lifecycle_metrics.json';
                const data = await getEvaluationRunArtifact(benchmarkRunId, targetName);
                if (cancelled) return;
                const rows = Array.isArray(data) ? data : Array.isArray(data?.requests) ? data.requests : [];
                setRawRows(rows);
                if (!rows.length) setLoadNote('Per-request artifact is empty.');
            })
            .catch(() => {
                if (!cancelled) {
                    setRawRows(null);
                    setLoadNote('Per-request lifecycle records were not saved for this run; showing recorded percentile summaries below.');
                }
            })
            .finally(() => {
                if (!cancelled) setLoading(false);
            });
        return () => { cancelled = true; };
    }, [benchmarkRunId]);

    const parsedRows = useMemo(() => parsePerRequestRows(rawRows), [rawRows]);
    const succeededRows = useMemo(() => parsedRows.filter((r) => !r.error), [parsedRows]);
    const failedRows = useMemo(() => parsedRows.filter((r) => r.error), [parsedRows]);
    const cdfData = useMemo(() => buildLatencyCdf(succeededRows.map((r) => r[metricKey])), [succeededRows, metricKey]);
    const heatmap = useMemo(() => buildHeatmapGrid(parsedRows, metricKey), [parsedRows, metricKey]);
    const errorGroups = useMemo(() => {
        const map = new Map();
        for (const r of failedRows) {
            const key = r.error || 'Unknown error';
            map.set(key, (map.get(key) || 0) + 1);
        }
        return [...map.entries()].sort((a, b) => b[1] - a[1]);
    }, [failedRows]);

    const summaryBars = useMemo(() => (
        [['ttft', 'TTFT'], ['tpot', 'TPOT'], ['itl', 'ITL'], ['e2e', 'E2E']]
            .map(([key, label]) => ({
                name: label,
                p50: readResultMetric(run, key, 'p50').value,
                p90: readResultMetric(run, key, 'p90').value,
                p95: readResultMetric(run, key, 'p95').value,
                p99: readResultMetric(run, key, 'p99').value,
            }))
            .filter((row) => finite(row.p50) || finite(row.p90) || finite(row.p95) || finite(row.p99))
    ), [run]);

    const reqCount = parsedRows.length || readResultMetric(run, 'requestCount').value;
    const succCount = parsedRows.length ? succeededRows.length : readResultMetric(run, 'successCount').value;
    const failCount = parsedRows.length ? failedRows.length : readResultMetric(run, 'failureCount').value;
    const successRate = parsedRows.length
        ? (succeededRows.length / parsedRows.length) * 100
        : readResultMetric(run, 'successRate').value;

    const metricLabel = { ttft: 'TTFT', tpot: 'TPOT', itl: 'ITL', e2e: 'E2E' }[metricKey] || 'TTFT';

    return (
        <section aria-label="Request-level analysis" className="space-y-5">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-theme-border bg-theme-card p-4">
                <div>
                    <h3 className="text-sm font-semibold text-theme-text">Request-level latency &amp; error analysis</h3>
                    <p className="mt-1 text-xs text-theme-muted">
                        {shortCase(run)} · {parsedRows.length ? `${parsedRows.length.toLocaleString()} individual requests loaded` : 'Summary percentile evidence'}
                    </p>
                </div>
                <ToggleGroup
                    aria-label="Request latency metric"
                    options={[
                        { value: 'ttft', label: 'TTFT' },
                        { value: 'tpot', label: 'TPOT' },
                        { value: 'itl', label: 'ITL' },
                        { value: 'e2e', label: 'E2E' },
                    ]}
                    value={metricKey}
                    onChange={setMetricKey}
                />
            </div>

            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                {[
                    ['Total requests', metricNumber(reqCount), ''],
                    ['Succeeded', metricNumber(succCount), ''],
                    ['Failed', metricNumber(failCount), failCount > 0 ? 'text-rose-600 dark:text-rose-300' : ''],
                    ['Success rate', successRate != null ? `${metricNumber(successRate)}%` : '—', successRate != null && successRate < 99 ? 'text-amber-600 dark:text-amber-300' : 'text-emerald-600 dark:text-emerald-300'],
                ].map(([label, val, toneClass]) => (
                    <div key={label} className="rounded-xl border border-theme-border bg-theme-card p-4">
                        <p className="text-xs text-theme-muted">{label}</p>
                        <p className={cn('mt-2 text-2xl font-semibold tabular-nums text-theme-text', toneClass)}>{val}</p>
                    </div>
                ))}
            </div>

            {loading && (
                <div className="flex items-center gap-2 rounded-xl border border-theme-border bg-theme-card p-5 text-xs text-theme-muted">
                    <Spinner size="sm" />
                    <span>Loading per-request lifecycle records…</span>
                </div>
            )}

            {!loading && heatmap && (
                <div className="grid gap-5 lg:grid-cols-2">
                    <ChartContainer
                        title={`${metricLabel} heatmap over elapsed time`}
                        subtitle="Density of completed requests across elapsed time and latency bins (ms)"
                    >
                        <div className="relative overflow-x-auto">
                            <svg
                                viewBox="0 0 420 220"
                                className="h-56 w-full"
                                role="img"
                                aria-label={`${metricLabel} latency heatmap`}
                                onMouseLeave={() => setHoveredCell(null)}
                            >
                                {heatmap.counts.map((rowArr, vy) => {
                                    const yIdx = heatmap.valBins - 1 - vy;
                                    const cellW = 350 / heatmap.timeBins;
                                    const cellH = 175 / heatmap.valBins;
                                    return rowArr.map((count, tx) => {
                                        const intensity = heatmap.maxCount > 0 ? count / heatmap.maxCount : 0;
                                        const t0 = heatmap.minT + (tx / heatmap.timeBins) * heatmap.spanT;
                                        const t1 = heatmap.minT + ((tx + 1) / heatmap.timeBins) * heatmap.spanT;
                                        const v0 = heatmap.minV + (vy / heatmap.valBins) * heatmap.spanV;
                                        const v1 = heatmap.minV + ((vy + 1) / heatmap.valBins) * heatmap.spanV;
                                        return (
                                            <rect
                                                key={`${vy}-${tx}`}
                                                x={55 + tx * cellW}
                                                y={12 + yIdx * cellH}
                                                width={Math.max(1, cellW - 1.5)}
                                                height={Math.max(1, cellH - 1.5)}
                                                rx={2}
                                                fill={count === 0 ? 'var(--bg-secondary)' : CHART_SERIES[1]}
                                                fillOpacity={count === 0 ? 0.35 : Math.max(0.18, intensity)}
                                                onMouseEnter={() => setHoveredCell({ count, t0, t1, v0, v1 })}
                                            />
                                        );
                                    });
                                })}
                                <text x="50" y="20" textAnchor="end" fontSize="9" fill="var(--text-muted)">{metricNumber(heatmap.maxV)} ms</text>
                                <text x="50" y="185" textAnchor="end" fontSize="9" fill="var(--text-muted)">{metricNumber(heatmap.minV)} ms</text>
                                <text x="55" y="205" textAnchor="start" fontSize="9" fill="var(--text-muted)">{metricNumber(heatmap.minT)}s</text>
                                <text x="405" y="205" textAnchor="end" fontSize="9" fill="var(--text-muted)">{metricNumber(heatmap.maxT)}s</text>
                            </svg>
                            {hoveredCell && (
                                <div className="mt-2 rounded-lg border border-theme-border bg-theme-bg px-3 py-2 text-xs text-theme-text">
                                    <strong className="font-mono">{hoveredCell.count}</strong> requests ({metricNumber((hoveredCell.count / heatmap.total) * 100)}%) ·
                                    {' '}{metricNumber(hoveredCell.t0)}–{metricNumber(hoveredCell.t1)}s ·
                                    {' '}{metricNumber(hoveredCell.v0)}–{metricNumber(hoveredCell.v1)} ms
                                </div>
                            )}
                        </div>
                    </ChartContainer>

                    <ChartContainer
                        title={`${metricLabel} cumulative distribution (CDF)`}
                        subtitle="Share of succeeded requests completing at or below each latency (ms)"
                    >
                        <div className="h-56">
                            <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 480, height: 224 }}>
                                <LineChart data={cdfData} margin={{ top: 10, right: 16, left: 8, bottom: 14 }}>
                                    <CartesianGrid stroke="var(--border-color)" vertical={false} />
                                    <XAxis dataKey="ms" type="number" domain={['dataMin', 'dataMax']} tick={{ fill: 'var(--text-muted)', fontSize: 10 }} unit=" ms" />
                                    <YAxis domain={[0, 100]} tick={{ fill: 'var(--text-muted)', fontSize: 10 }} unit="%" width={44} />
                                    <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                        <ChartTooltip title={`${metricNumber(label)} ms`}>
                                            <ChartTooltipRow color={CHART_SERIES[0]} label="Cumulative share" value={metricNumber(payload[0].value)} unit="%" />
                                        </ChartTooltip>
                                    ) : null} />
                                    <Line dataKey="pct" name="CDF" stroke={CHART_SERIES[0]} strokeWidth={2} dot={false} isAnimationActive={false} />
                                </LineChart>
                            </ResponsiveContainer>
                        </div>
                    </ChartContainer>
                </div>
            )}

            {!loading && !heatmap && summaryBars.length > 0 && (
                <ChartContainer
                    title="Recorded latency percentiles across metrics"
                    subtitle={loadNote || 'P50 / P90 / P95 / P99 summary from recorded client lifecycle metrics (ms)'}
                >
                    <div className="h-64">
                        <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 720, height: 256 }}>
                            <BarChart data={summaryBars} margin={{ top: 10, right: 16, left: 8, bottom: 12 }}>
                                <CartesianGrid stroke="var(--border-color)" vertical={false} />
                                <XAxis dataKey="name" tick={{ fill: 'var(--text-muted)', fontSize: 11 }} />
                                <YAxis tick={{ fill: 'var(--text-muted)', fontSize: 10 }} unit=" ms" width={60} />
                                <Tooltip content={({ active, payload, label }) => active && payload?.length ? (
                                    <ChartTooltip title={label}>
                                        {payload.map((item) => <ChartTooltipRow key={item.name} color={item.fill} label={item.name} value={metricNumber(item.value)} unit=" ms" />)}
                                    </ChartTooltip>
                                ) : null} />
                                <Bar dataKey="p50" name="P50" fill={CHART_SERIES[0]} radius={[4, 4, 0, 0]} isAnimationActive={false} />
                                <Bar dataKey="p90" name="P90" fill={CHART_SERIES[1]} radius={[4, 4, 0, 0]} isAnimationActive={false} />
                                <Bar dataKey="p95" name="P95" fill={CHART_SERIES[2]} radius={[4, 4, 0, 0]} isAnimationActive={false} />
                                <Bar dataKey="p99" name="P99" fill={CHART_SERIES[4]} radius={[4, 4, 0, 0]} isAnimationActive={false} />
                            </BarChart>
                        </ResponsiveContainer>
                    </div>
                    <ChartLegend className="mt-3" entries={[{ label: 'P50', color: CHART_SERIES[0] }, { label: 'P90', color: CHART_SERIES[1] }, { label: 'P95', color: CHART_SERIES[2] }, { label: 'P99', color: CHART_SERIES[4] }]} />
                </ChartContainer>
            )}

            {!loading && !heatmap && !summaryBars.length && (
                <EmptyState icon={<BarChart3 />} title="No request latency data yet" message={loadNote || 'Wait for the benchmark to finish or collect per-request lifecycle metrics.'} />
            )}

            {errorGroups.length > 0 && (
                <section aria-label="Request error distribution" className="rounded-xl border border-theme-border bg-theme-card p-4">
                    <h4 className="flex items-center gap-2 text-xs font-semibold text-theme-text">
                        <AlertTriangle className="h-4 w-4 text-rose-500" />
                        Error distribution ({failedRows.length} failed requests)
                    </h4>
                    <div className="mt-3 overflow-x-auto">
                        <table className="w-full text-left text-xs">
                            <thead className="border-b border-theme-border text-[10px] uppercase text-theme-muted">
                                <tr>
                                    <th className="py-2 pr-4">Error</th>
                                    <th className="py-2 pr-4 text-right">Count</th>
                                    <th className="py-2 text-right">Share</th>
                                </tr>
                            </thead>
                            <tbody className="divide-y divide-theme-border">
                                {errorGroups.map(([msg, count]) => (
                                    <tr key={msg}>
                                        <td className="py-2 pr-4 font-mono text-rose-600 dark:text-rose-300 break-all">{msg}</td>
                                        <td className="py-2 pr-4 text-right font-mono tabular-nums text-theme-text">{count}</td>
                                        <td className="py-2 text-right font-mono tabular-nums text-theme-muted">{metricNumber((count / parsedRows.length) * 100)}%</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                </section>
            )}
        </section>
    );
}

function ConfigSnapshotView({ details, run }) {
    const [copied, setCopied] = useState(false);
    const config = run?.configuration || {};
    const benchmark = config.benchmark || {};
    const decode = config.decode || config.serving || {};
    const prefill = config.prefill || {};
    const targets = run?.slaTargets || {};
    const targetMode = details?.workflow?.deployment_ownership === 'existing-endpoint'
        ? 'Existing endpoint (route / model service)'
        : 'Managed deployment (deploy + benchmark)';

    const snapshotPayload = useMemo(() => ({
        workflow_id: details?.workflow?.id || null,
        case_id: run?.caseId || null,
        target_mode: targetMode,
        endpoint_used: details?.workflow?.endpoint_used || null,
        guide: run?.guide || null,
        configuration: config,
        sla_targets: targets,
    }), [details, run, targetMode, config, targets]);

    const copyJson = async () => {
        try {
            await navigator.clipboard.writeText(JSON.stringify(snapshotPayload, null, 2));
            setCopied(true);
            setTimeout(() => setCopied(false), 1800);
        } catch {
            // Clipboard unavailable in headless environments
        }
    };

    const kvRows = (items) => (
        <dl className="grid gap-3 sm:grid-cols-2">
            {items.map(([label, val]) => (
                <div key={label} className="rounded-lg border border-theme-border bg-theme-bg p-3">
                    <dt className="text-[10px] uppercase tracking-wider text-theme-muted">{label}</dt>
                    <dd className="mt-1 break-all font-mono text-xs text-theme-text">{val == null || val === '' ? '—' : String(val)}</dd>
                </div>
            ))}
        </dl>
    );

    return (
        <section aria-label="Frozen configuration snapshot" className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-theme-border bg-theme-card p-4">
                <div>
                    <h3 className="text-sm font-semibold text-theme-text">Frozen run configuration snapshot</h3>
                    <p className="mt-1 text-xs text-theme-muted">
                        Immutable runtime settings, serving topology, workload definition, and SLO targets recorded for {shortCase(run)}.
                    </p>
                </div>
                <Button type="button" variant="secondary" size="xs" onClick={copyJson}>
                    {copied ? <Check className="h-3.5 w-3.5 text-emerald-500" /> : <Copy className="h-3.5 w-3.5" />}
                    <span>{copied ? 'Copied JSON' : 'Copy snapshot JSON'}</span>
                </Button>
            </div>

            <div className="grid gap-4 lg:grid-cols-2">
                <div className="space-y-3 rounded-xl border border-theme-border bg-theme-card p-4">
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-theme-muted">Target &amp; Engine</h4>
                    {kvRows([
                        ['Target mode', targetMode],
                        ['Endpoint used', details?.workflow?.endpoint_used],
                        ['Model', typeof config.model === 'string' ? config.model : config.model?.name],
                        ['Guide / Optimization', run?.guide],
                        ['Runtime image', config.runtime?.image || config.image],
                        ['Model server', config.runtime?.modelServer || config.runtime?.model_server || 'vllm'],
                        ['Decode replicas / TP', `${decode.replicaCount ?? config.decode_replicas ?? config.replicas ?? '—'} × TP ${decode.tensorParallelSize ?? config.decode_tensor_parallel_size ?? config.tensor_parallel_size ?? '—'}`],
                        ['Prefill replicas / TP', prefill.replicaCount != null || config.prefill_replicas != null ? `${prefill.replicaCount ?? config.prefill_replicas} × TP ${prefill.tensorParallelSize ?? config.prefill_tensor_parallel_size ?? '—'}` : 'Combined (no P/D split)'],
                        ['Max model len', decode.maxModelLen ?? decode.max_model_len],
                        ['Max num seqs', decode.maxNumSeqs ?? decode.max_num_seqs],
                    ])}
                </div>

                <div className="space-y-3 rounded-xl border border-theme-border bg-theme-card p-4">
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-theme-muted">Workload &amp; SLO Targets</h4>
                    {kvRows([
                        ['Harness', benchmark.harness || 'inference-perf'],
                        ['Workload', benchmark.workload || (benchmark.matrix?.length ? 'Token-length matrix' : benchmark.shared_prefix ? 'Shared prefix' : '—')],
                        ['Traffic workers (parallelism)', benchmark.parallelism ?? 1],
                        ['Warmup requests', benchmark.warmup_requests],
                        ['TTFT SLO', targets.ttft_ms ? `≤ ${targets.ttft_ms} ms (${targets.ttft_percentile || 'p99'})` : 'Not configured'],
                        ['TPOT SLO', targets.tpot_ms ? `≤ ${targets.tpot_ms} ms (${targets.tpot_percentile || 'p99'})` : 'Not configured'],
                        ['Min throughput SLO', targets.throughput_min_tps != null ? `≥ ${targets.throughput_min_tps} tok/s` : 'Not configured'],
                        ['Min success rate SLO', targets.success_rate_min_percent != null ? `≥ ${targets.success_rate_min_percent}%` : 'Not configured'],
                    ])}
                </div>
            </div>

            <details className="rounded-xl border border-theme-border bg-theme-card p-4">
                <summary className="cursor-pointer text-xs font-semibold text-theme-text">Raw recorded configuration JSON</summary>
                <pre className="mt-3 max-h-80 overflow-auto rounded-lg border border-theme-border bg-theme-bg p-3 text-[11px] leading-5 text-theme-text">
                    {JSON.stringify(snapshotPayload, null, 2)}
                </pre>
            </details>
        </section>
    );
}

export default function GuideResultExplorer({ details, guideType, view: controlledView, onViewChange }) {
    const runs = useMemo(() => buildExplorerRuns(details), [details]);
    const hasResources = runs.some((r) => getRunSeries(r).length > 0 || r.resources);
    const points = useMemo(() => experimentPoints(runs), [runs]);
    const [selectedId, setSelectedId] = useState('');
    const [localView, setLocalView] = useState('overview');
    const [range, setRange] = useState(null);
    const [timeMode, setTimeMode] = useState('elapsed');
    const [inspected, setInspected] = useState(null);
    const [focusedCase, setFocusedCase] = useState(null);
    const requestedView = controlledView ?? localView;
    const visibleViews = VIEWS;
    const view = ['resources', 'compare', 'bottlenecks', 'requests', 'config'].includes(requestedView) ? requestedView : 'overview';
    const setView = (value) => {
        const next = value === 'performance' ? 'overview' : value;
        if (onViewChange) onViewChange(next);
        else setLocalView(next);
    };
    const run = runs.find((r) => r.id === selectedId) || points.find((r) => r.kind !== 'baseline') || points[0];
    const candidateGuide = runs.find((r) => r.kind !== 'baseline' && Object.hasOwn(GUIDE_EXPLORER_PROFILES, r.guide))?.guide || guideType || resolveExplorerGuide(details);
    const effectiveGuide = run?.kind === 'baseline' ? candidateGuide : Object.hasOwn(GUIDE_EXPLORER_PROFILES, run?.guide) ? run.guide : guideType;
    const profile = GUIDE_EXPLORER_PROFILES[effectiveGuide] || GUIDE_EXPLORER_PROFILES['optimized-baseline'];
    const select = (id) => {
        setSelectedId(id);
        setRange(null);
        setInspected(null);
        const r = runs.find((item) => item.id === id);
        if (r) setFocusedCase(r.caseId);
    };
    const focusCase = (id) => {
        setFocusedCase(id);
        const r = points.find((item) => item.caseId === id && item.load === run?.load && item.loadKind === run?.loadKind && item.isl === run?.isl && item.osl === run?.osl) || points.find((item) => item.caseId === id);
        if (r) {
            setSelectedId(r.id);
            setRange(null);
            setInspected(null);
        }
    };
    const resourceRun = run && (getRunSeries(run).length ? run : runs.find((r) => r.caseId === run.caseId && !r.stage) || run);
    const series = useMemo(() => (resourceRun ? getRunSeries(resourceRun) : []), [resourceRun]);

    const stageWindows = useMemo(() => {
        if (!resourceRun || !series.length) return [];
        const origin = Date.parse(series[0].timestamp) - series[0].elapsed * 1000;
        const stages = points
            .filter((p) => p.caseId === resourceRun.caseId && p.stage && p.load != null)
            .sort((a, b) => (Number(a.sequence) || Number(a.load) || 0) - (Number(b.sequence) || Number(b.load) || 0));
        return stages.map((st) => {
            const winStart = st.window?.start ? Date.parse(st.window.start) : NaN;
            const winEnd = st.window?.end ? Date.parse(st.window.end) : NaN;
            const hasTimes = Number.isFinite(winStart) && Number.isFinite(winEnd) && winEnd > winStart && Number.isFinite(origin);
            return {
                id: st.id,
                label: `${st.load} ${st.loadKind === 'rate' ? 'req/s' : 'conc.'}`,
                startElapsed: hasTimes ? Math.max(0, (winStart - origin) / 1000) : null,
                endElapsed: hasTimes ? Math.max(0, (winEnd - origin) / 1000) : null,
            };
        });
    }, [resourceRun, series, points]);

    const inspectStageInResources = (stage) => {
        if (!stage) return;
        select(stage.id);
        const win = stageWindows.find((w) => w.id === stage.id);
        if (win && win.startElapsed != null && win.endElapsed != null) {
            setRange([win.startElapsed, win.endElapsed]);
        }
        setView('resources');
    };

    const overviewProps = {
        details,
        runs,
        guideType: effectiveGuide,
        selected: run,
        onSelect: select,
        onNavigate: setView,
        onInspect: setInspected,
        focusedCase,
        onCaseSelect: focusCase,
        onClear: () => setFocusedCase(null),
        range,
        onRange: setRange,
        onInspectResources: hasResources ? inspectStageInResources : null,
    };

    return (
        <div className="min-w-0 space-y-5 text-theme-text">
            {view === 'overview' && <h2 title={profile.question} className="text-xs font-medium text-theme-muted">{profile.title}</h2>}
            {view === 'overview' && <BenchmarkScenario details={details} runs={runs} selected={run} onCaseSelect={focusCase} onSelect={select} onNavigate={setView} />}

            {controlledView == null && (
                <nav aria-label="Result analysis views" className="flex gap-2 overflow-x-auto border-b border-theme-border">
                    {visibleViews.map(([key, label, Icon]) => (
                        <button
                            type="button"
                            key={key}
                            aria-current={view === key ? 'page' : undefined}
                            onClick={() => setView(key)}
                            className={cn(
                                'inline-flex shrink-0 items-center gap-2 border-b-2 px-3 pb-3 pt-1 text-[11px] transition',
                                view === key ? 'border-sky-500 text-sky-600 dark:border-cyan-400 dark:text-cyan-200' : 'border-transparent text-theme-muted hover:text-theme-text',
                            )}
                        >
                            {React.createElement(Icon, { size: 14 })}
                            {label}
                        </button>
                    ))}
                </nav>
            )}

            {view === 'compare' ? (
                <LinkedComparison runs={runs} details={details} selected={run} onSelect={select} initialAxis="load" />
            ) : view === 'bottlenecks' ? (
                <BottleneckForensicsPanel standaloneView details={details} runs={runs} selected={run} onCaseSelect={focusCase} />
            ) : view === 'requests' ? (
                run ? <RequestsAnalysisView details={details} run={run} /> : <EmptyState icon={<BarChart3 />} title="No measured results yet" message="Run a benchmark to inspect per-request latency distributions." />
            ) : view === 'config' ? (
                run ? <ConfigSnapshotView details={details} run={run} /> : <EmptyState icon={<FileCode2 />} title="No configuration recorded" message="Configuration snapshot will appear once the evaluation is initialized." />
            ) : view === 'overview' || !run ? (
                <BenchmarkOverview {...overviewProps} />
            ) : (
                <>
                    <section aria-label="Resource controls" className="space-y-4 rounded-xl border border-theme-border bg-theme-card p-4">
                        <div className="grid items-end gap-3 sm:grid-cols-2 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)_minmax(0,1fr)_auto]">
                            <label className="min-w-0 text-[10px] text-theme-muted">
                                Configuration
                                <select aria-label="Selected configuration" className={`${CONTROL} mt-1 block w-full`} value={run.caseId} onChange={(e) => focusCase(e.target.value)}>
                                    {[...new Set(points.map((r) => r.caseId))].map((id, i) => (
                                        <option key={id} value={id}>C{i + 1} · {shortCase(points.find((r) => r.caseId === id))}</option>
                                    ))}
                                </select>
                            </label>
                            <label className="text-[10px] text-theme-muted">
                                Input / output tokens
                                <select
                                    aria-label="Selected workload lengths"
                                    className={`${CONTROL} mt-1 block w-full`}
                                    value={`${run.isl}:${run.osl}`}
                                    onChange={(e) => {
                                        const candidates = points.filter((r) => r.caseId === run.caseId && `${r.isl}:${r.osl}` === e.target.value);
                                        select((candidates.find((r) => r.load === run.load && r.loadKind === run.loadKind) || candidates[0]).id);
                                    }}
                                >
                                    {[...new Map(points.filter((r) => r.caseId === run.caseId).map((r) => [`${r.isl}:${r.osl}`, r])).values()].map((r) => (
                                        <option key={`${r.isl}:${r.osl}`} value={`${r.isl}:${r.osl}`}>{r.isl ?? '—'} / {r.osl ?? '—'}</option>
                                    ))}
                                </select>
                            </label>
                            <label className="text-[10px] text-theme-muted">
                                Load point
                                <select aria-label="Selected load point" className={`${CONTROL} mt-1 block w-full`} value={run.id} onChange={(e) => select(e.target.value)}>
                                    {points.filter((r) => r.caseId === run.caseId && r.isl === run.isl && r.osl === run.osl).map((r) => (
                                        <option key={r.id} value={r.id}>{r.load ?? 'Full run'} {r.load == null ? '' : r.loadKind === 'rate' ? 'req/s' : 'concurrent requests'}</option>
                                    ))}
                                </select>
                            </label>
                            <button onClick={() => setView('overview')} className="ml-auto inline-flex items-center gap-1 py-2 text-[10px] text-theme-muted hover:text-theme-text">All results</button>
                        </div>
                        {view === 'resources' && hasResources && series.length > 0 && (
                            <HistoricalTimeRange compact key={resourceRun.id} data={series} range={range} onRange={setRange} timeMode={timeMode} onTimeMode={setTimeMode} />
                        )}
                    </section>
                    {view === 'resources' && hasResources && (
                        <>
                            <ResourceExplorer
                                hideHeader
                                key={resourceRun.id}
                                run={resourceRun}
                                range={range}
                                onRange={setRange}
                                timeMode={timeMode}
                                stageWindows={stageWindows}
                                activeStageId={run.stage ? run.id : null}
                                onSelectStage={(stageId) => { if (stageId) setSelectedId(stageId); }}
                            />
                            <section className="border-t border-theme-border pt-4">
                                <h3 className="mb-4 text-sm font-medium text-theme-text">Compare full-run resource telemetry across configurations</h3>
                                <AllCaseTelemetry runs={runs} selected={run} onSelect={(id) => { const r = runs.find((item) => item.id === id); if (r) focusCase(r.caseId); }} resource />
                            </section>
                        </>
                    )}
                </>
            )}
            {focusedCase && view !== 'overview' && (
                <button type="button" onClick={() => { setFocusedCase(null); setView('overview'); }} className="inline-flex items-center gap-2 text-[10px] text-theme-muted hover:text-theme-text">
                    <X size={11} />
                    Return to all experiments
                </button>
            )}
            {inspected && <MetricInspector metric={inspected} onClose={() => setInspected(null)} />}
        </div>
    );
}
