import YAML from 'js-yaml';
import { TERMINAL_EVALUATION_STATUSES } from './domain.js';

export function formatBenchmarkMinutes(seconds) {
    return `${Math.max(1, Math.ceil(seconds / 60))} min`;
}

export function benchmarkTimeDisplay(run, now = Date.now()) {
    const timing = run?.timing;
    const start = Date.parse(run?.benchmark_started_at || '');
    const end = Date.parse(run?.finished_at || '');
    const terminal = TERMINAL_EVALUATION_STATUSES.has(run?.status);
    const elapsed = Number.isFinite(start) ? Math.max(0, ((terminal && Number.isFinite(end) ? end : now) - start) / 1000) : null;
    const estimated = timing?.upper_seconds > 0;
    let remaining = 'Waiting for benchmark execution';
    if (terminal) remaining = `Benchmark ${run.status}`;
    else if (!estimated) remaining = 'Remaining time unavailable';
    else if (elapsed !== null) remaining = elapsed >= timing.upper_seconds
        ? 'Taking longer than estimated'
        : `About ${formatBenchmarkMinutes(Math.max(0, timing.lower_seconds - elapsed))} to ${formatBenchmarkMinutes(timing.upper_seconds - elapsed)} remaining`;
    const phaseStart = Date.parse(run?.phase_started_at || '');
    const phaseIsExecuting = run?.phase === 'benchmark' || run?.phase === 'warmup' || /^matrix-\d+$/.test(run?.phase || '');
    const timeout = timing?.timeout_seconds ?? run?.wait_timeout_seconds;
    const deadline = !terminal && phaseIsExecuting && Number.isFinite(phaseStart) && timeout > 0
        ? Math.max(0, timeout - (now - phaseStart) / 1000) : null;
    return {
        estimate: estimated ? `${formatBenchmarkMinutes(timing.lower_seconds)} to ${formatBenchmarkMinutes(timing.upper_seconds)}` : 'Not available for this workload',
        elapsed: elapsed === null ? null : formatBenchmarkMinutes(elapsed),
        remaining,
        deadline: deadline === null ? null : deadline === 0 ? 'Execution deadline reached' : `Current phase timeout in ${formatBenchmarkMinutes(deadline)}`,
    };
}

export const SCENARIO_ARCHETYPES = [
    {
        id: 'chat',
        name: 'Conversational chat',
        category: 'chat',
        description: 'Multi-turn conversational traffic with realistic token length variance (ISL 512±256, OSL 256±128).',
        benchmark: {
            scenario_preset: 'chat',
            api_type: 'chat',
            ignore_eos: false,
            matrix: [{ isl: 512, isl_stdev: 256, isl_min: 64, isl_max: 2048, osl: 256, osl_stdev: 128, osl_min: 32, osl_max: 1024 }],
            concurrency_stages: [{ concurrency: 1, num_requests: 20 }, { concurrency: 8, num_requests: 64 }, { concurrency: 32, num_requests: 128 }],
        },
        sla_targets: { ttft_ms: 500, ttft_percentile: 'p95', tpot_ms: 30, tpot_percentile: 'p95', success_rate_min_percent: 99 },
        compatible_datasets: ['sharegpt', 'mooncake-conversation', 'burstgpt-conversation', 'bailian-trace-a'],
    },
    {
        id: 'coding',
        name: 'Code generation',
        category: 'coding',
        description: 'Repository-context code completion and editing (ISL 4096±1024, OSL 384±192).',
        benchmark: {
            scenario_preset: 'coding',
            api_type: 'chat',
            ignore_eos: false,
            matrix: [{ isl: 4096, isl_stdev: 1024, isl_min: 1024, isl_max: 8192, osl: 384, osl_stdev: 192, osl_min: 64, osl_max: 1024 }],
            concurrency_stages: [{ concurrency: 1, num_requests: 16 }, { concurrency: 8, num_requests: 48 }, { concurrency: 16, num_requests: 64 }],
        },
        sla_targets: { ttft_ms: 1000, ttft_percentile: 'p95', tpot_ms: 25, tpot_percentile: 'p95', success_rate_min_percent: 99 },
        compatible_datasets: ['bailian-coder', 'weka-claude-code'],
    },
    {
        id: 'coding-agent',
        name: 'Agentic coding',
        category: 'coding',
        description: 'Shared workspace system prompts (8K prefix) with rising open-loop request rates.',
        benchmark: {
            scenario_preset: 'coding-agent',
            api_type: 'chat',
            ignore_eos: false,
            shared_prefix: {
                num_groups: 16,
                num_prompts_per_group: 6,
                system_prompt_len: 8192,
                question_len: 512,
                output_len: 512,
                enable_multi_turn_chat: false,
                stages: [{ rate: 1, duration: 45 }, { rate: 4, duration: 45 }, { rate: 8, duration: 45 }],
            },
        },
        sla_targets: { ttft_ms: 1500, ttft_percentile: 'p95', tpot_ms: 35, tpot_percentile: 'p95', success_rate_min_percent: 99 },
        compatible_datasets: ['weka-claude-code', 'weka-claude-code-subagents-256k', 'bailian-coder', 'mooncake-toolagent'],
    },
    {
        id: 'rag',
        name: 'RAG & document QA',
        category: 'rag',
        description: 'Prefill-heavy long-context retrieval synthesis (ISL 8192±2048, OSL 384±128).',
        benchmark: {
            scenario_preset: 'rag',
            api_type: 'chat',
            ignore_eos: false,
            matrix: [{ isl: 8192, isl_stdev: 2048, isl_min: 4096, isl_max: 16384, osl: 384, osl_stdev: 128, osl_min: 64, osl_max: 1024 }],
            concurrency_stages: [{ concurrency: 1, num_requests: 12 }, { concurrency: 4, num_requests: 24 }, { concurrency: 16, num_requests: 48 }],
        },
        sla_targets: { ttft_ms: 2500, ttft_percentile: 'p95', tpot_ms: 40, tpot_percentile: 'p95', success_rate_min_percent: 99 },
        compatible_datasets: ['mooncake-arxiv', 'sharegpt'],
    },
    {
        id: 'reasoning',
        name: 'Deep reasoning',
        category: 'reasoning',
        description: 'Decode-heavy chain-of-thought generation (ISL 512±256, OSL 2048±768).',
        benchmark: {
            scenario_preset: 'reasoning',
            api_type: 'chat',
            ignore_eos: false,
            matrix: [{ isl: 512, isl_stdev: 256, isl_min: 128, isl_max: 2048, osl: 2048, osl_stdev: 768, osl_min: 512, osl_max: 4096 }],
            concurrency_stages: [{ concurrency: 1, num_requests: 8 }, { concurrency: 8, num_requests: 24 }, { concurrency: 16, num_requests: 32 }],
        },
        sla_targets: { ttft_ms: 1000, ttft_percentile: 'p95', tpot_ms: 45, tpot_percentile: 'p95', success_rate_min_percent: 99 },
        compatible_datasets: ['bailian-thinking'],
    },
];

export function generateRandomDatasetSeed() {
    return Math.floor(Math.random() * 2_000_000_000) + 1;
}

export function applyScenarioArchetype(archetypeId, currentBenchmark = {}, currentSlo = {}, catalogScenarios = []) {
    const source = [...catalogScenarios, ...SCENARIO_ARCHETYPES].find((item) => item.id === archetypeId);
    if (!source) return null;
    const presetBench = structuredClone(source.benchmark || {});
    const isSharedPrefix = Boolean(presetBench.shared_prefix);
    const benchmark = {
        parallelism: 1,
        wait_timeout_seconds: null,
        harness_memory_gib: 8,
        warmup_requests: 2,
        ...currentBenchmark,
        workload: 'sanity_random.yaml',
        workload_yaml: null,
        dataset_source: null,
        matrix: isSharedPrefix ? [] : (presetBench.matrix || []),
        concurrency_stages: isSharedPrefix ? [] : (presetBench.concurrency_stages || []),
        shared_prefix: isSharedPrefix ? presetBench.shared_prefix : null,
        scenario_preset: source.id,
        api_type: presetBench.api_type || 'chat',
        ignore_eos: presetBench.ignore_eos ?? false,
    };
    const slaTargets = {
        ...currentSlo,
        ...structuredClone(source.sla_targets || {}),
    };
    return {
        benchmark,
        slaTargets,
        workloadMode: isSharedPrefix ? 'shared-prefix' : 'matrix',
        name: source.name,
        description: source.description || '',
    };
}

export function applyBenchmarkPreset(preset, current = {}) {
    const matrix = preset === 'long' ? [4096, 8192, 16384].map(isl => ({ isl, osl: 256 })) : [{ isl: preset === 'quick' ? 128 : 1024, osl: preset === 'quick' ? 64 : 128 }];
    const concurrency_stages = (preset === 'throughput' ? [1, 4, 8] : [1]).map(concurrency => ({ concurrency, num_requests: preset === 'quick' ? 10 : (preset === 'throughput' ? Math.max(20, concurrency * 5) : 20) }));
    // Keep the first run short and lightweight; users can opt into larger sweeps explicitly.
    return { parallelism: 1, wait_timeout_seconds: null, harness_memory_gib: 8, warmup_requests: 1, ...current,
        harness: 'inference-perf', workload: 'sanity_random.yaml', workload_yaml: null, shared_prefix: null, matrix, concurrency_stages };
}

// Compare the request/load settings so edits immediately show as custom.
export function matchingBenchmarkPreset(benchmark, recommendedBenchmark) {
    const settings = value => JSON.stringify([
        value?.matrix || [], value?.concurrency_stages || [], value?.shared_prefix || null,
        value?.workload_yaml || null, value?.workload || '',
    ]);
    for (const id of ['quick', 'throughput', 'long', 'guide']) {
        const preset = id === 'guide' ? recommendedBenchmark : applyBenchmarkPreset(id, benchmark);
        if (preset && settings(benchmark) === settings(preset)) return id;
    }
    return '';
}

export function benchmarkScenario(benchmark, targets, options = {}) {
    return {
        id: options.id || 'benchmark',
        name: options.name || 'Configured benchmark',
        ...(options.description ? { description: options.description } : {}),
        benchmark,
        sla_targets: Object.fromEntries(Object.entries(targets || {}).filter(([,v]) => v !== '' && v != null)),
    };
}

export function benchmarkSummary(benchmark, targets) {
    const autoTune = benchmark?.auto_tune?.enabled ? benchmark.auto_tune : null;
    const stages = benchmark.shared_prefix?.stages || benchmark.concurrency_stages || [];
    const points = benchmark.matrix?.length || 1;
    const instances = Number(benchmark.parallelism || 1);
    if (autoTune) {
        const maxPoints = Number(autoTune.max_points || 12);
        return {
            points,
            stages: maxPoints,
            measurements: targets * points * maxPoints,
            autoTune: true,
            durationSeconds: autoTune.axis === 'rate' ? targets * maxPoints * Number(autoTune.stage_duration_seconds || 30) : null,
            requests: null,
        };
    }
    if (benchmark.dataset_source) {
        const ds = benchmark.dataset_source;
        const requests = ds.kind === 'sharegpt' && benchmark.harness !== 'aiperf'
            ? (ds.concurrency ? ds.num_requests ?? Math.max(20, Number(ds.concurrency) * 8) : null)
            : ds.num_requests;
        return {
            points: 1,
            stages: 1,
            measurements: targets,
            durationSeconds: requests ? null : targets * Number(ds.duration_seconds || 60),
            requests: requests ? targets * instances * Number(requests) : null,
        };
    }
    return { points, stages: stages.length, measurements: targets * points * stages.length,
        durationSeconds: benchmark.shared_prefix ? targets * stages.reduce((sum,s) => sum + Number(s.duration || 0),0) : null,
        requests: benchmark.shared_prefix
            ? targets * instances * stages.reduce((sum, stage) => sum + Math.floor(Number(stage.rate || 0) * Number(stage.duration || 0)), 0)
            : benchmark.matrix?.length ? targets * instances * points * stages.reduce((sum,s) => sum + Number(s.num_requests || 0),0) : null };
}

// Wide-EP can set the context in the LeaderWorkerSet without an editor override.
function leaderWorkerContextLimits(manifest) {
    if (typeof manifest !== 'string' || !manifest.includes('leaderWorkerTemplate') || !manifest.includes('--max-model-len')) return {};
    let documents;
    try {
        documents = YAML.loadAll(manifest);
    } catch {
        return {}; // Invalid YAML is reported by the configuration editor.
    }
    const limits = {};
    for (const doc of documents) {
        if (doc?.kind !== 'LeaderWorkerSet') continue;
        const role = doc.metadata?.labels?.['llm-d.ai/role'];
        if (!['prefill', 'decode'].includes(role)) continue;
        const containers = doc.spec?.leaderWorkerTemplate?.workerTemplate?.spec?.containers;
        if (!Array.isArray(containers)) continue;
        for (const container of containers) {
            const command = [container?.command, container?.args].flat().join(' ');
            const value = command.match(/(?:^|\s)--max-model-len(?:=|\s+)(\d+|\$\{MAX_MODEL_LEN\})(?=\s|$)/)?.[1];
            const limit = Number(value === '${MAX_MODEL_LEN}' ? container.env?.find?.(e => e?.name === 'MAX_MODEL_LEN')?.value : value);
            if (Number.isSafeInteger(limit) && limit > 0) limits[role] = Math.min(limits[role] ?? limit, limit);
        }
    }
    return limits;
}

export function configurationContextLimit(artifacts) {
    const limits = artifacts.map(a => {
        const c = a.deployable_configuration?.content || {};
        const defaults = leaderWorkerContextLimits(c.officialGuide?.renderedManifest);
        const params = c.customParameters || c.custom_parameters || [];
        const roles = c.prefill ? ['prefill', 'decode'] : ['decode'];
        const roleLimits = roles.map(role => {
            const own = params.findLast(p => p.name === 'max-model-len' && p.target === role);
            const shared = params.findLast(p => p.name === 'max-model-len' && p.target === 'both');
            const config = c[role] || c.serving || {};
            return Number(own?.value || shared?.value || config.maxModelLen || config.max_model_len || c.model?.maxModelLen || defaults[role] || 0);
        }).filter(v => v > 0);
        return roleLimits.length ? Math.min(...roleLimits) : 0;
    }).filter(v => v > 0);
    return limits.length ? Math.min(...limits) : 0;
}

export function fitRecommendedLengths(benchmark, limit) {
    const point = benchmark.matrix?.[0];
    if (!limit || benchmark.matrix?.length !== 1 || !point || Number(point.isl) + Number(point.osl) <= limit) return benchmark;
    const { matrix } = applyBenchmarkPreset('quick');
    return matrix[0].isl + matrix[0].osl <= limit ? { ...benchmark, matrix } : benchmark;
}

// Defaults applied when a Slice sweep is benchmarked: rising open-loop rates and a moderate interactive SLO.
export const SLICE_SWEEP_SHARED_PREFIX = {
    num_groups: 16, num_prompts_per_group: 4, system_prompt_len: 1024, question_len: 256, output_len: 256,
    enable_multi_turn_chat: false, stages: [1, 2, 4, 8, 16, 32].map(rate => ({ rate, duration: 60 })),
};
export const SLICE_SWEEP_SLO = { ttft_ms: 500, tpot_ms: 30 };

// A Slice sweep is only comparable by SLO-stable rate, which requires open-loop rate stages and a latency SLO.
export function sliceSweepIssues(artifacts, benchmark, slo = {}) {
    if (!artifacts.some(artifact => artifact.deployable_configuration?.provenance?.slice_sweep)) return [];
    const issues = [];
    if ((benchmark?.shared_prefix?.stages || []).length < 2) issues.push('Slice sweep: choose the "Prefix cache reuse" workload with at least two request-rate stages, so each Slice count gets a maximum stable request rate.');
    if (![slo.ttft_ms, slo.tpot_ms].some(value => value !== '' && value != null)) issues.push('Slice sweep: set a TTFT or TPOT target under Performance targets; the stable rate is measured against it.');
    return issues;
}

export function benchmarkIssues(b, slo = {}, context = 0) {
    const issues = [];
    const number = (value, min, max, label, integer = true) => {
        if (value === '' || value == null || !Number.isFinite(Number(value)) || Number(value) < min || Number(value) > max || (integer && !Number.isInteger(Number(value)))) issues.push(`${label} must be ${integer ? 'an integer' : 'a number'} between ${min} and ${max}.`);
    };
    number(b.parallelism,1,32,'Parallel benchmark instances');
    if (b.wait_timeout_seconds !== null && b.wait_timeout_seconds !== undefined) number(b.wait_timeout_seconds,1,14400,'Timeout');
    if (!/^[A-Za-z0-9._-]+$/.test(b.workload || '')) issues.push('Enter a repository workload filename.');
    number(b.harness_memory_gib ?? 32,1,512,'Load generator memory (GiB)');
    number(b.warmup_requests ?? 2,0,50,'Warm-up requests');
    if (b.dataset_seed != null && b.dataset_seed !== '') number(b.dataset_seed, 1, 2147483647, 'Random seed');
    const autoTune = b.auto_tune?.enabled ? b.auto_tune : null;
    if (autoTune) {
        const isConc = autoTune.axis !== 'rate';
        number(autoTune.lower_bound, isConc ? 1 : 0.1, 10000, 'Auto-tune lower bound', isConc);
        number(autoTune.upper_bound, isConc ? 2 : 0.2, 10000, 'Auto-tune upper bound', isConc);
        if (Number(autoTune.lower_bound) >= Number(autoTune.upper_bound)) issues.push('Auto-tune lower bound must be less than upper bound.');
        number(autoTune.max_points ?? 12, 3, 50, 'Max test points');
        number(autoTune.max_total_seconds ?? 3600, 60, 14400, 'Max total duration');
    }
    if (b.matrix?.length) {
        if (b.matrix.length > 50) issues.push('At most 50 input/output points are supported.');
        b.matrix.forEach(p => {
            number(p.isl,1,1000000,'Input tokens');
            number(p.osl,1,1000000,'Output tokens');
            if (p.isl_stdev != null && p.isl_stdev !== '') number(p.isl_stdev, 0, 1000000, 'Input token stdev');
            if (p.osl_stdev != null && p.osl_stdev !== '') number(p.osl_stdev, 0, 1000000, 'Output token stdev');
            if (p.isl_min != null && p.isl_min !== '') number(p.isl_min, 1, 1000000, 'Minimum input tokens');
            if (p.isl_max != null && p.isl_max !== '') number(p.isl_max, 1, 1000000, 'Maximum input tokens');
            if (p.osl_min != null && p.osl_min !== '') number(p.osl_min, 1, 1000000, 'Minimum output tokens');
            if (p.osl_max != null && p.osl_max !== '') number(p.osl_max, 1, 1000000, 'Maximum output tokens');
            if (p.isl_min != null && p.isl_max != null && Number(p.isl_min) > Number(p.isl_max)) issues.push('Minimum input tokens must not exceed maximum input tokens.');
            if (p.osl_min != null && p.osl_max != null && Number(p.osl_min) > Number(p.osl_max)) issues.push('Minimum output tokens must not exceed maximum output tokens.');
            const maxIn = p.isl_max != null && p.isl_max !== '' ? Number(p.isl_max) : Number(p.isl);
            const maxOut = p.osl_max != null && p.osl_max !== '' ? Number(p.osl_max) : Number(p.osl);
            if(context && maxIn+maxOut>context) issues.push(`Input + output exceeds the smallest configured context limit (${context} tokens).`);
        });
        if (!autoTune) {
            if (!b.concurrency_stages?.length) issues.push('Add at least one concurrency stage.');
            if (b.concurrency_stages?.length > 20) issues.push('At most 20 concurrency stages are supported.');
            b.concurrency_stages?.forEach(s => { number(s.concurrency,1,4096,'Concurrency'); number(s.num_requests,1,100000,'Requests'); });
        }
    } else if (b.shared_prefix) {
        const p=b.shared_prefix;
        [['num_groups',100000],['num_prompts_per_group',10000],['system_prompt_len',1000000],['question_len',1000000],['output_len',1000000]].forEach(([key,max])=>number(p[key],1,max,key.replaceAll('_',' ')));
        if(context && Number(p.system_prompt_len)+Number(p.question_len)+Number(p.output_len)>context) issues.push(`Request exceeds the smallest configured context limit (${context} tokens).`);
        if(!p.stages?.length) issues.push('Add at least one rate stage.');
        if(p.stages?.length>50) issues.push('At most 50 rate stages are supported.');
        p.stages?.forEach(s=>{number(s.rate,0.001,10000,'Request rate',false);number(s.duration,1,86400,'Stage duration');});
    } else if (b.dataset_source) {
        const ds = b.dataset_source;
        if (ds.kind === 'sharegpt' && b.harness !== 'aiperf') {
            if (ds.max_input_tokens != null) number(ds.max_input_tokens, 1, 1000000, 'Max input tokens');
            if (ds.max_output_tokens != null) number(ds.max_output_tokens, 1, 1000000, 'Max output tokens');
            if (context && Number(ds.max_input_tokens || 0) + Number(ds.max_output_tokens || 0) > context) {
                issues.push(`Input + output exceeds the smallest configured context limit (${context} tokens).`);
            }
        }
        if (ds.kind === 'registered_trace') {
            if (!ds.dataset_name) issues.push('Select a registered trace dataset.');
            if (b.harness !== 'aiperf') issues.push('Registered trace datasets require the AIPerf benchmark harness.');
        }
        if (ds.duration_seconds != null && ds.duration_seconds !== '') number(ds.duration_seconds, 1, 14400, 'Dataset duration');
        if (ds.concurrency != null && ds.concurrency !== '') number(ds.concurrency, 1, 4096, 'Dataset concurrency');
        if (ds.trajectory_start_min_ratio != null && ds.trajectory_start_min_ratio !== '') number(ds.trajectory_start_min_ratio, 0, 1, 'Trajectory start min ratio', false);
        if (ds.trajectory_start_max_ratio != null && ds.trajectory_start_max_ratio !== '') number(ds.trajectory_start_max_ratio, 0, 1, 'Trajectory start max ratio', false);
        if (ds.trajectory_start_min_ratio != null && ds.trajectory_start_min_ratio !== '' && ds.trajectory_start_max_ratio != null && ds.trajectory_start_max_ratio !== '' && Number(ds.trajectory_start_min_ratio) > Number(ds.trajectory_start_max_ratio)) {
            issues.push('Trajectory start min ratio must not exceed trajectory start max ratio.');
        }
    } else if (b.workload_yaml != null) {
        try { const doc=YAML.load(b.workload_yaml); if(!['load','api','data'].every(k=>doc?.[k] && typeof doc[k]==='object' && !Array.isArray(doc[k]))) issues.push('YAML requires load, api and data mappings.'); else if(!doc.load.stages?.length && !doc.load.sweep) issues.push('YAML requires load stages or a sweep.'); } catch { issues.push('Workload YAML is invalid.'); }
    }
    if(slo.success_rate_min_percent != null && slo.success_rate_min_percent !== '') number(slo.success_rate_min_percent,0,100,'Minimum success rate',false);
    for(const key of ['ttft','tpot','e2e']) if(slo[`${key}_ms`] !== '' && slo[`${key}_ms`] != null) number(slo[`${key}_ms`],0.001,3600000,key.toUpperCase(),false);
    for(const key of ['slo_avg_ttft_ms','slo_p95_ttft_ms','slo_p99_ttft_ms','slo_avg_tpot_ms','slo_p95_tpot_ms','slo_p99_tpot_ms','slo_avg_e2e_ms','slo_p95_e2e_ms','slo_p99_e2e_ms']) {
        if(slo[key] !== '' && slo[key] != null) number(slo[key],0.001,3600000,key.replaceAll('_',' ').toUpperCase(),false);
    }
    return [...new Set(issues)];
}
