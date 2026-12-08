import test from 'node:test';
import assert from 'node:assert/strict';
import { buildHtmlResultReport, buildResultReport } from './resultReport.js';

const window = { start: '2026-09-09T00:00:00Z', end: '2026-09-09T00:01:00Z' };

test('report uses exact P95 statistics and never promotes flat latency or capacity goodput', () => {
    const markdown = buildResultReport({ workflow: { id: 'w', status: 'succeeded' }, cases: [{ case: { id: 'c', configuration: { guide: 'pd-disaggregation', model: 'model-a' }, metrics: { ttft_ms: 999, slo_goodput: 888, latency_distributions: { itl: { p95_ms: 20 }, tpot: { p95_ms: 30 } } } } }] }, 'pd-disaggregation');
    assert.match(markdown, /TTFT P95 \| Not recorded/);
    assert.match(markdown, /ITL P95 \| 20 ms/);
    assert.match(markdown, /TPOT P95 \| 30 ms/);
    assert.match(markdown, /Per-request SLO goodput \| Not recorded/);
    assert.doesNotMatch(markdown, /999|888/);
});

test('case telemetry and stage client metrics retain separate scopes and sources', () => {
    const markdown = buildResultReport({ cases: [{ case: { id: 'c', metrics: { observability: { window, router: { input_token_rate_tps: { mean: 100 }, cached_token_rate_tps: { mean: 60 } } } }, rate_stage_results: [{ rate: 10, metrics: { throughput_tps: 40 } }] } }] }, 'precise-prefix-cache-routing');
    assert.match(markdown, /Stage · client summary only/);
    assert.match(markdown, /Case · full run/);
    assert.match(markdown, /ROUTER ESTIMATE \| 60 % \| estimated/);
    assert.match(markdown, /EPP cached\/input token rate samples/);
    assert.match(markdown, /2026-09-09T00:00:00Z/);
    assert.match(markdown, /mean\(router cached token rate\)/);
});

test('saved configurations and artifact references are retained while live snapshots and unsafe verdicts are excluded', () => {
    const markdown = buildResultReport({ workflow: { id: 'w', model: 'model-a', configuration_artifacts: { config1: { id: 'saved-config' } } }, cases: [{ case: { id: 'c', status: 'failed', deployment_configuration: { provider_ref: 'tiered-prefix-cache', content: { model: 'model-a', manifest: 'kind: Deployment', routerValues: 'weight: 2' } }, benchmark: { workload: 'shared-prefix', seed: 42 }, resource_snapshot: { pods: [{ name: 'saved-pod' }] } }, evaluation: { output: '/results/c', workload_file: '/results/workload.yaml', metrics: { summary_path: '/results/summary.json' } }, deployment_cases: [{ resource_snapshot: { pods: [{ name: 'live-only-pod' }] } }] }], report: { verdict: 'DEFINITELY_CAUSAL' } }, 'tiered-prefix-cache');
    assert.match(markdown, /saved-pod/);
    assert.match(markdown, /kind: Deployment/);
    assert.match(markdown, /weight: 2/);
    assert.match(markdown, /shared-prefix/);
    assert.match(markdown, /\/results\/summary.json/);
    assert.match(markdown, /\/results\/workload.yaml/);
    assert.match(markdown, /saved-config/);
    assert.doesNotMatch(markdown, /live-only-pod|DEFINITELY_CAUSAL/);
    assert.match(markdown, /failed/);
});

test('markdown text is escaped and JSON cannot close its containing fence', () => {
    const markdown = buildResultReport({ workflow: { name: '<script>x</script><SCRIPT>y</SCRIPT>\n# injected | title' }, cases: [{ case: { id: 'c', configuration: { model: '```\n# fenced payload' }, metrics: { throughput_tps: Infinity } } }] });
    assert.doesNotMatch(markdown, /<script\b|\n# injected/i);
    assert.match(markdown, /&lt;script&gt;/);
    assert.match(markdown, /&lt;SCRIPT&gt;/);
    assert.match(markdown, /````json/);
    assert.match(markdown, /Output throughput \| Not recorded/);
    assert.doesNotMatch(markdown, /Infinity/);
});

test('HTML report escapes user titles and renders operating-point conclusions and per-chunk ITL', () => {
    const html = buildHtmlResultReport({
        workflow: { id: 'w-html', name: 'Qwen <script>alert(1)</script>', status: 'succeeded' },
        cases: [{
            case: {
                id: 'c1',
                configuration: { guide: 'pd-disaggregation', model: 'Qwen/Qwen3-0.6B' },
                metrics: {
                    operating_points: { unit: 'concurrency', recommended_load: 275, slo_configured: true, slo_boundary_located: true, first_breach_load: 276, peak_load: 512, peak_total_tps: 15180 },
                },
                matrix_results: [{
                    isl: 128,
                    osl: 128,
                    stage_metrics: [{
                        concurrency: 275,
                        metrics: {
                            throughput_tps: 7360,
                            total_throughput_tps: 15180,
                            latency_distributions: { ttft: { p95_ms: 2702 }, tpot: { p95_ms: 34 }, itl_per_chunk: { p95_ms: 49 } },
                        },
                    }],
                }],
            },
        }],
    }, 'pd-disaggregation');
    assert.doesNotMatch(html, /<script>alert/i);
    assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
    assert.match(html, /275 concurrency/);
    assert.match(html, /Located \(Edge\)/);
    assert.match(html, /49 ms/);
});

test('Markdown and HTML reports include schema-versioned forensics, differential forensics, and cached AI diagnoses', () => {
    const details = {
        workflow: {
            id: 'wf-forensics',
            name: 'Forensics Report',
            status: 'succeeded',
            ai_diagnoses: {
                'prov-1:c1:case': {
                    model: 'deepseek-r1',
                    answer: 'Scale prefill replicas from 1 to 2.',
                },
            },
        },
        cases: [{
            case: {
                id: 'c1',
                configuration: { guide: 'pd-disaggregation', model: 'Qwen/Qwen3-8B' },
                metrics: {
                    throughput_tps: 4100,
                    forensics: {
                        schema_version: 1,
                        verdict: {
                            bottleneck: 'queue_saturation',
                            severity: 'warning',
                            headline: 'Queue Saturation at 128 concurrency',
                        },
                        stage_latency_breakdown: {
                            mode: 'epp_bounded',
                            e2e_components_ms: { vllm_queue_ms: 140, vllm_prefill_ms: 80, vllm_decode_ms: 700 },
                        },
                        findings: [{
                            id: 'queue_saturation',
                            severity: 'warning',
                            title: 'vLLM scheduler queue wait dominates TTFT',
                            summary: 'Queue wait reached 140 ms.',
                            recommendation: 'Increase --max-num-seqs.',
                        }],
                    },
                },
            },
        }],
        report: {
            verdict: 'LEGACY_UNSAFE_VERDICT',
            comparisons: [{
                guide_case_id: 'c1',
                baseline_case_id: 'b1',
                guide: 'pd-disaggregation',
                baseline_type: 'direct-vllm',
                differential_forensics: {
                    schema_version: 1,
                    primary_driver: 'scheduler_queue_relief',
                    headline: 'Reduced vLLM queue wait (-95 ms) drove the gain.',
                },
            }],
        },
    };
    const md = buildResultReport(details, 'pd-disaggregation');
    assert.match(md, /Deterministic bottleneck forensics/);
    assert.match(md, /Queue Saturation at 128 concurrency/);
    assert.match(md, /Comparative differential forensics/);
    assert.match(md, /Cached AI diagnoses/);
    assert.match(md, /Scale prefill replicas from 1 to 2/);
    assert.doesNotMatch(md, /LEGACY_UNSAFE_VERDICT/);

    const html = buildHtmlResultReport(details, 'pd-disaggregation');
    assert.match(html, /Queue Saturation at 128 concurrency/);
    assert.match(html, /Queue wait reached 140 ms/);
});
