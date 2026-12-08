import assert from 'node:assert/strict';
import test from 'node:test';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import BenchmarkFrontier from './BenchmarkFrontier.jsx';
import BenchmarkOverview from './BenchmarkOverview.jsx';
import ExperimentMap from './ExperimentMap.jsx';

const run = { id: 'r1', caseId: 'a', caseName: 'Config A', load: 4, loadKind: 'concurrency', isl: 128, osl: 64, configuration: {}, metrics: { throughput_tps: 120, latency_distributions: { ttft: { p50_ms: 11, p95_ms: 23 }, itl: { p95_ms: 4 }, tpot: { p95_ms: 7 } } } };

test('merged measurements preserve all focused latency summaries without throughput', () => {
    const latencyOnly = { ...run, metrics: { latency_distributions: run.metrics.latency_distributions } };
    const html = renderToStaticMarkup(<ExperimentMap runs={[latencyOnly]} selected={latencyOnly} details={{}} />);
    const summary = html.slice(html.indexOf('aria-label="Measurement latency percentiles"'));
    for (const value of [11, 23, 4, 7]) assert.match(summary, new RegExp(`>${value}<`));
    assert.match(summary, /—/);
    assert.doesNotMatch(renderToStaticMarkup(<BenchmarkFrontier runs={[latencyOnly]} selected={latencyOnly} onSelect={() => {}}/>), /Point latency summaries/);
});

test('merged measurements retain output throughput and independent latency values for every load kind', () => {
    const rate = { ...run, id: 'r2', loadKind: 'rate', metrics: { throughput_tps: 80, latency_distributions: { ttft: { p95_ms: 31 } } } };
    const html = renderToStaticMarkup(<ExperimentMap runs={[run, rate]} details={{}} />);
    for (const value of [120, 23, 80, 31]) assert.match(html, new RegExp(`>${value}<`));
    assert.match(html, /req\/s/);
    assert.match(html, /concurrent/);
});

test('measurement table renders throughput and latency changes against a matched baseline', () => {
    const candidate = {...run, id: 'candidate', caseId: 'b', metrics: {throughput_tps: 180, latency_distributions: {ttft: {p95_ms: 46}}}};
    const html = renderToStaticMarkup(<ExperimentMap runs={[run,candidate]} details={{}}/>);
    assert.match(html, /\+50%/);
    assert.match(html, /\+100%/);
    assert.match(html, /text-emerald-300/);
    assert.match(html, /text-rose-300/);
});

test('multi-stage overview renders stage navigator, quick-jump capsules and diagnostic charts with View data', () => {
    const ops = {
        load_axis: 'concurrency',
        unit: 'concurrency',
        slo_configured: true,
        recommended_load: 275,
        slo_met_load: 275,
        slo_boundary_located: true,
        first_breach_load: 276,
        peak_load: 512,
    };
    const stage1 = {
        ...run,
        id: 'a:stage-0',
        stage: true,
        sequence: 16,
        searchPhase: 'refine',
        load: 275,
        operatingPoints: ops,
        metrics: {
            throughput_tps: 7360,
            input_throughput_tps: 8415,
            total_throughput_tps: 15775,
            latency_distributions: {
                ttft: { mean_ms: 466, p50_ms: 410, p95_ms: 2702, p99_ms: 3453 },
                request_latency: { mean_ms: 4700, p95_ms: 6900 },
                tpot: { p95_ms: 34 },
                itl_per_chunk: { p50_ms: 31, p95_ms: 49, p99_ms: 57 },
            },
        },
    };
    const stage2 = {
        ...stage1,
        id: 'a:stage-1',
        sequence: 14,
        load: 276,
        metrics: {
            ...stage1.metrics,
            latency_distributions: {
                ...stage1.metrics.latency_distributions,
                ttft: { mean_ms: 545, p50_ms: 490, p95_ms: 2900, p99_ms: 3700 },
            },
        },
    };
    const html = renderToStaticMarkup(
        <BenchmarkOverview
            details={{ cases: [{ case: { id: 'a', sla_targets: { ttft_ms: 500, ttft_percentile: 'mean' } } }] }}
            runs={[stage1, stage2]}
            selected={stage1}
            guideType="pd-disaggregation"
            onSelect={() => {}}
        />
    );
    assert.match(html, /Stages &amp; exploration/);
    assert.match(html, /Load comparison/);
    assert.match(html, /Exploration process/);
    assert.match(html, /Highest measured SLO pass/);
    assert.match(html, /Nearest higher breach/);
    assert.match(html, /SLO boundary/);
    assert.match(html, /Latency composition/);
    assert.match(html, /Tail latency percentiles/);
    assert.match(html, /View data/);
});

test('overview renders anomaly ! badge, 5-stage server latency decomposition, ranked forensics, role pod skew, and Ask AI advisor actions', () => {
    const forensics = {
        schema_version: 1,
        verdict: {
            bottleneck: 'queue_saturation',
            severity: 'warning',
            confidence: 'high',
            headline: 'Queue Saturation — vLLM scheduler queue averaged 140.0 ms',
            detail: 'Requests waited in the engine queue before prefill execution.',
            evidence: { vllm_queue_ms: 140.0 },
        },
        stage_latency_breakdown: {
            mode: 'epp_bounded',
            clock_alignment: { applied: true, offset_seconds: 1.2 },
            e2e_components_ms: {
                edge_overhead_ms: 12.0,
                vllm_queue_ms: 140.0,
                vllm_prefill_ms: 75.0,
                kv_transfer_ms: 48.0,
                vllm_decode_ms: 810.0,
            },
        },
        pod_skew: {
            status: 'measured',
            skew_detected: false,
            pools: {
                prefill: { pod_count: 2, cv: 0.04, max_to_median_ratio: 1.03, skew_detected: false },
                decode: { pod_count: 2, cv: 0.05, max_to_median_ratio: 1.04, skew_detected: false },
            },
        },
        findings: [
            {
                id: 'queue_saturation',
                code: 'queue_saturation',
                severity: 'warning',
                category: 'vLLM Scheduler Queue',
                title: 'vLLM scheduler queue wait dominates TTFT',
                summary: 'Mean engine queue wait reached 140.0 ms (50.0% of TTFT).',
                recommendation: 'Scale replicas or tune --max-num-seqs.',
            },
        ],
    };
    const stageA = {
        ...run,
        id: 'a:stage-0',
        stage: true,
        sequence: 1,
        load: 64,
        ownForensics: forensics,
        forensics,
        caseForensics: forensics,
        metrics: {
            throughput_tps: 3200,
            success_rate: 100,
            failure_count: 0,
            forensics,
            latency_distributions: {
                ttft: { mean_ms: 220, p95_ms: 350 },
                request_latency: { mean_ms: 1085, p95_ms: 1500 },
            },
        },
    };
    const stageB = {
        ...stageA,
        id: 'a:stage-1',
        sequence: 2,
        load: 128,
        metrics: {
            ...stageA.metrics,
            success_rate: 96.5,
            failure_count: 4,
        },
    };
    const baselinePoint = { ...run, id: 'b:stage-0', caseId: 'b', caseName: 'Baseline vLLM', stage: true, load: 64 };
    const details = {
        workflow: { id: 'wf-161', status: 'succeeded' },
        cases: [{ case: { id: 'a' } }, { case: { id: 'b', kind: 'baseline' } }],
        report: {
            comparisons: [{
                guide_case_id: 'a',
                baseline_case_id: 'b',
                guide: 'pd-disaggregation',
                baseline_type: 'direct-vllm',
                differential_forensics: {
                    schema_version: 1,
                    primary_driver: 'prefix_cache_locality_gain',
                    headline: 'Higher prefix-cache reuse (+38.0% engine hit rate) drove the performance gain.',
                    mechanism_deltas: { prefix_cache_hit_delta_pct: 38.0 },
                },
            }],
        },
    };
    const html = renderToStaticMarkup(
        <BenchmarkOverview
            details={details}
            runs={[stageA, stageB, baselinePoint]}
            selected={stageA}
            guideType="pd-disaggregation"
            onSelect={() => {}}
            onCaseSelect={() => {}}
        />
    );
    assert.match(html, /! 4 err/);
    assert.match(html, /Bottleneck forensics &amp; AI advisor/);
    assert.match(html, /EPP-bounded stages/);
    assert.match(html, /Clock offset aligned/);
    assert.match(html, /Why candidate vs baseline differed/);
    assert.match(html, /Role-isolated pod load balance/);
    assert.match(html, /Ask AI · Case diagnosis/);
    assert.match(html, /Ask AI · Compare &amp; select/);
    assert.match(html, /Gateway \/ EPP/);
    assert.match(html, /vLLM Queue/);
    assert.match(html, /Server stages/);
});
