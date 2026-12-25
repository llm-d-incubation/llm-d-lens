import React from 'react';
import { Dices, Plus, Trash2 } from 'lucide-react';
import { SCENARIO_ARCHETYPES, applyScenarioArchetype, benchmarkSummary, generateRandomDatasetSeed } from '../../model/benchmarkSettings';
import { Badge, Button, Input, Select, Textarea, ToggleGroup } from '../../../../shared/ui';
import BenchmarkTiming from './BenchmarkTiming';

const inputClass = 'mt-1 w-full text-sm';
const selectClass = inputClass;
function Field({ label, value, onChange, min = 1, max, step = 1, hint }) {
    return <label className="block text-sm text-theme-text">{label}<Input aria-label={label} type="number" min={min} max={max} step={step} className={inputClass} value={value ?? ''} onChange={e => onChange(e.target.value === '' ? '' : Number(e.target.value))} />{hint && <span className="mt-1 block text-xs text-theme-muted">{hint}</span>}</label>;
}
function IconButton({ label, onClick }) {
    return <button type="button" aria-label={label} title={label} onClick={onClick} className="rounded-md p-2 text-cyan-300 hover:bg-cyan-500/10 focus-visible:outline-cyan-400"><Plus aria-hidden="true" className="h-4 w-4" /></button>;
}
function Section({ title, children, action }) { return <section className={/^0[123]/.test(title) ? "min-w-0 rounded-xl border border-theme-border bg-theme-card p-5" : "min-w-0 py-4"}><div className="mb-5 flex items-center justify-between gap-3"><h3 className="text-base font-semibold text-theme-text">{title}</h3>{action}</div>{children}</section>; }

const DEFAULT_DATASETS = [
    { name: 'sharegpt', scenario: 'chat', description: 'Public ShareGPT multi-domain conversations', supported_harnesses: ['inference-perf', 'aiperf'] },
    { name: 'bailian-coder', scenario: 'coding', description: 'Alibaba Bailian code-generation trace', supported_harnesses: ['aiperf'] },
    { name: 'weka-claude-code', scenario: 'coding', description: 'SemiAnalysis Claude Code agent trace', supported_harnesses: ['aiperf'] },
    { name: 'mooncake-conversation', scenario: 'chat', description: 'Mooncake FAST conversation workload', supported_harnesses: ['aiperf'] },
    { name: 'burstgpt-conversation', scenario: 'chat', description: 'BurstGPT real conversation traffic', supported_harnesses: ['aiperf'] },
    { name: 'bailian-thinking', scenario: 'reasoning', description: 'Alibaba Bailian reasoning trace', supported_harnesses: ['aiperf'] },
];

export default function BenchmarkInputs({
    benchmark, setBenchmark, workloadMode, selectWorkloadMode, slaTargets, setSlaTargets,
    targetCount, issues = [], recommendedBenchmark, fullBenchmark, sliceSweep = false,
    scenarioCatalog = null, suiteScenarios = [], onAddSuiteScenario, onRemoveSuiteScenario,
}) {
    const patch = values => setBenchmark(current => ({ ...(current || benchmark), ...values }));
    const prefix = benchmark.shared_prefix || {};
    const prefixPatch = values => patch({ shared_prefix: { ...prefix, ...values } });
    const dataset = benchmark.dataset_source || { kind: 'sharegpt', dataset_name: 'sharegpt', duration_seconds: 60, concurrency: 4 };
    const shareGptChat = workloadMode === 'dataset' && dataset.kind === 'sharegpt' && benchmark.harness !== 'aiperf';
    const datasetPatch = values => {
        const next = { ...dataset, ...values };
        const nextHarness = next.kind === 'registered_trace' ? 'aiperf' : benchmark.harness;
        patch({ dataset_source: next, harness: nextHarness });
    };
    const autoTune = benchmark.auto_tune || null;
    const autoTuneEnabled = Boolean(autoTune?.enabled);
    const editList = (key,index,field,value) => patch({ [key]: benchmark[key].map((row,i) => i === index ? {...row,[field]:value} : row) });
    const rateEdit = (index,field,value) => prefixPatch({stages:prefix.stages.map((s,i)=>i===index?{...s,[field]:value}:s)});
    const counts = benchmarkSummary(benchmark,targetCount);
    const showPrefixReuse = sliceSweep || Boolean(recommendedBenchmark?.shared_prefix) || workloadMode === 'shared-prefix';
    const workloadTypes = [
        ['custom', 'Customize'],
        ['matrix', 'Fixed input / output lengths'],
        ['dataset', 'Real dataset'],
        ...(showPrefixReuse ? [['shared-prefix', 'Prefix cache reuse']] : []),
    ];
    const hasLoadStages = workloadMode === 'matrix' || workloadMode === 'shared-prefix';
    const archetypes = scenarioCatalog?.scenarios?.length ? scenarioCatalog.scenarios : SCENARIO_ARCHETYPES;
    const datasets = scenarioCatalog?.datasets?.length ? scenarioCatalog.datasets : DEFAULT_DATASETS;
    const hasDistribution = (benchmark.matrix || []).some(p => Number(p.isl_stdev) > 0 || Number(p.osl_stdev) > 0 || p.isl_min != null || p.osl_min != null);

    const handleArchetypeChange = (event) => {
        const id = event.target.value;
        if (!id) {
            patch({ scenario_preset: null });
            return;
        }
        const applied = applyScenarioArchetype(id, benchmark, slaTargets, archetypes);
        if (!applied) return;
        selectWorkloadMode(applied.workloadMode, applied.benchmark);
        setBenchmark(() => applied.benchmark);
        setSlaTargets(() => applied.slaTargets);
    };

    const setLoadScheduleMode = (mode) => {
        if (mode === 'auto-tune') {
            const axis = workloadMode === 'shared-prefix' ? 'rate' : 'concurrency';
            patch({
                auto_tune: {
                    enabled: true,
                    axis,
                    lower_bound: axis === 'rate' ? 1 : 4,
                    upper_bound: axis === 'rate' ? 128 : 512,
                    max_points: 12,
                    max_total_seconds: 3600,
                    stage_duration_seconds: 30,
                    requests_per_unit: 10,
                    min_requests: 16,
                    stop_on_saturation: true,
                },
            });
        } else {
            patch({ auto_tune: null });
        }
    };

    return <div className="space-y-5 text-theme-text">
        <div className="flex flex-wrap items-start justify-between gap-3">
            <div><h2 className="text-xl font-bold">Benchmark settings</h2><p className="mt-1 text-sm text-theme-muted">The same request data, load stages and performance targets apply to every selected target.</p></div>
            {onAddSuiteScenario && <Button type="button" variant="secondary" size="sm" onClick={() => onAddSuiteScenario()}><Plus className="h-3.5 w-3.5" />Add to suite</Button>}
        </div>
        {suiteScenarios.length > 0 && <section aria-label="Benchmark suite scenarios" className="rounded-xl border border-theme-border bg-theme-card p-4">
            <div className="flex items-center justify-between gap-2"><h3 className="text-xs font-semibold uppercase tracking-wider text-theme-muted">Queued suite scenarios ({suiteScenarios.length})</h3><span className="text-xs text-theme-muted">Reuses each deployed target without redeploying</span></div>
            <div className="mt-3 flex flex-wrap gap-2">{suiteScenarios.map((item) => <span key={item.id} className="inline-flex items-center gap-2 rounded-lg border border-theme-border bg-theme-bg px-3 py-1.5 text-xs"><Badge tone="info" size="xs">{item.benchmark?.harness || 'inference-perf'}</Badge><span className="font-medium text-theme-text">{item.name}</span>{onRemoveSuiteScenario && <button type="button" aria-label={`Remove scenario ${item.name}`} onClick={() => onRemoveSuiteScenario(item.id)} className="text-red-400 hover:text-red-300"><Trash2 className="h-3.5 w-3.5" /></button>}</span>)}</div>
        </section>}
        <div className="space-y-5"><Section title="01 · Request workload" action={workloadMode === 'matrix' && <IconButton label="Add length combination" onClick={()=>patch({matrix:[...benchmark.matrix,{isl:1024,osl:128}]})} />}>
            <div className="mb-4 grid gap-3 sm:grid-cols-2">
                <label className="block text-xs text-theme-muted">Scenario archetype
                    <Select aria-label="Scenario archetype" className={selectClass} value={benchmark.scenario_preset || ''} onChange={handleArchetypeChange}>
                        <option value="">Custom parameters</option>
                        {archetypes.map(item => <option key={item.id} value={item.id}>{item.name} ({item.category})</option>)}
                    </Select>
                </label>
                <div className="self-end text-xs text-theme-muted">
                    {benchmark.scenario_preset ? archetypes.find(item => item.id === benchmark.scenario_preset)?.description : 'Select a domain archetype (chat, coding, RAG, reasoning) to prefill realistic token distributions and SLOs.'}
                </div>
            </div>
            <p className="mb-2 text-xs text-theme-muted">Choose a workload type and edit its parameters, or use Customize for your own workload.</p>
            <ToggleGroup aria-label="Request source" options={workloadTypes.map(([value, label]) => ({ value, label }))} value={['profile', 'yaml'].includes(workloadMode) ? 'custom' : workloadMode} onChange={mode => selectWorkloadMode(mode === 'custom' ? (['profile', 'yaml'].includes(workloadMode) ? workloadMode : 'yaml') : mode)} />

            {workloadMode === 'matrix' && <div className="mt-4 space-y-3">{(benchmark.matrix || []).map((p,i)=><div key={i} className="space-y-2 rounded-lg border border-theme-border/60 p-3"><div className="grid grid-cols-[1fr_1fr_auto] items-end gap-3"><Field label={`Input tokens ${i+1}`} value={p.isl} onChange={v=>editList('matrix',i,'isl',v === '' ? '' : v)} /><Field label={`Output tokens ${i+1}`} value={p.osl} onChange={v=>editList('matrix',i,'osl',v === '' ? '' : v)} /><button type="button" aria-label={`Remove length ${i+1}`} title={`Remove length ${i+1}`} disabled={benchmark.matrix.length===1} onClick={()=>patch({matrix:benchmark.matrix.filter((_,j)=>j!==i)})} className="p-2 text-sm text-red-400 hover:text-red-300 disabled:opacity-30"><Trash2 aria-hidden="true" className="h-4 w-4" /></button></div><details className="text-xs text-theme-muted"><summary className="cursor-pointer select-none hover:text-theme-text">Token length distribution (stdev / min / max)</summary><div className="mt-2 grid gap-3 sm:grid-cols-3"><Field label={`Input stdev ${i+1}`} min={0} value={p.isl_stdev ?? ''} onChange={v=>editList('matrix',i,'isl_stdev',v === '' ? null : v)} /><Field label={`Input min ${i+1}`} min={1} value={p.isl_min ?? ''} onChange={v=>editList('matrix',i,'isl_min',v === '' ? null : v)} /><Field label={`Input max ${i+1}`} min={1} value={p.isl_max ?? ''} onChange={v=>editList('matrix',i,'isl_max',v === '' ? null : v)} /><Field label={`Output stdev ${i+1}`} min={0} value={p.osl_stdev ?? ''} onChange={v=>editList('matrix',i,'osl_stdev',v === '' ? null : v)} /><Field label={`Output min ${i+1}`} min={1} value={p.osl_min ?? ''} onChange={v=>editList('matrix',i,'osl_min',v === '' ? null : v)} /><Field label={`Output max ${i+1}`} min={1} value={p.osl_max ?? ''} onChange={v=>editList('matrix',i,'osl_max',v === '' ? null : v)} /></div></details></div>)}<p className="text-xs text-theme-muted">{hasDistribution ? 'Synthetic requests sampled from bounded token distributions around target lengths.' : 'Synthetic requests with fixed token lengths; not a real conversation dataset.'}</p></div>}
            {workloadMode === 'dataset' && <div className="mt-4 space-y-4">
                <div className="grid gap-3 sm:grid-cols-2">
                    <label className="block text-sm text-theme-text">Dataset
                        <Select aria-label="Dataset" className={selectClass} value={dataset.kind === 'sharegpt' ? 'sharegpt' : (dataset.dataset_name || '')} onChange={event => {
                            const val = event.target.value;
                            if (val === 'sharegpt') datasetPatch({ kind: 'sharegpt', dataset_name: 'sharegpt' });
                            else datasetPatch({ kind: 'registered_trace', dataset_name: val });
                        }}>
                            {datasets.map(item => <option key={item.name} value={item.name}>{item.name} ({item.scenario || 'trace'})</option>)}
                        </Select>
                    </label>
                    {shareGptChat && dataset.concurrency && !autoTuneEnabled
                        ? <Field label="Dataset requests" min={1} max={100000} value={dataset.num_requests ?? Math.max(20, Number(dataset.concurrency) * 8)} onChange={v => datasetPatch({ num_requests: v === '' ? null : v })} />
                        : <Field label="Traffic duration (seconds)" min={1} max={14400} value={dataset.duration_seconds ?? 60} onChange={v => datasetPatch({ duration_seconds: v })} />}
                </div>
                <div className="grid gap-3 sm:grid-cols-3">
                    <Field label="Dataset concurrency" min={1} max={4096} value={dataset.concurrency ?? ''} onChange={v => datasetPatch({ concurrency: v === '' ? null : v })} hint="Optional closed-loop session concurrency." />
                    <Field label="Max input tokens" min={1} max={1000000} value={dataset.max_input_tokens ?? ''} onChange={v => datasetPatch({ max_input_tokens: v === '' ? null : v })} />
                    <Field label="Max output tokens" min={1} max={1000000} value={dataset.max_output_tokens ?? ''} onChange={v => datasetPatch({ max_output_tokens: v === '' ? null : v })} />
                </div>
                {dataset.kind === 'registered_trace' && (
                    <details className="text-xs text-theme-muted">
                        <summary className="cursor-pointer select-none hover:text-theme-text">Agent trajectory start window (AIPerf 0.14.0)</summary>
                        <div className="mt-2 grid gap-3 sm:grid-cols-2">
                            <Field label="Trajectory start min ratio" min={0} max={1} step={0.05} value={dataset.trajectory_start_min_ratio ?? ''} onChange={v => datasetPatch({ trajectory_start_min_ratio: v === '' ? null : v })} hint="Optional lower turn offset ratio (0.0–1.0) to warm mid-conversation prefix state." />
                            <Field label="Trajectory start max ratio" min={0} max={1} step={0.05} value={dataset.trajectory_start_max_ratio ?? ''} onChange={v => datasetPatch({ trajectory_start_max_ratio: v === '' ? null : v })} hint="Optional upper turn offset ratio (0.0–1.0)." />
                        </div>
                    </details>
                )}
                <div className="rounded-lg border border-theme-border/60 p-3 space-y-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-xs font-medium text-theme-text">Dataset concurrency schedule</span>
                        <ToggleGroup aria-label="Dataset load schedule" options={[{ value: 'manual', label: 'Single concurrency' }, { value: 'auto-tune', label: 'Auto-tune search' }]} value={autoTuneEnabled ? 'auto-tune' : 'manual'} onChange={setLoadScheduleMode} />
                    </div>
                    {autoTuneEnabled && (
                        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                            <Field label="Concurrency floor" min={1} step={1} value={autoTune.lower_bound} onChange={v => patch({ auto_tune: { ...autoTune, lower_bound: v } })} />
                            <Field label="Concurrency ceiling" min={2} step={1} value={autoTune.upper_bound} onChange={v => patch({ auto_tune: { ...autoTune, upper_bound: v } })} />
                            <Field label="Max test points" min={3} max={50} value={autoTune.max_points} onChange={v => patch({ auto_tune: { ...autoTune, max_points: v } })} />
                            <Field label="Max total duration (s)" min={60} max={14400} value={autoTune.max_total_seconds} onChange={v => patch({ auto_tune: { ...autoTune, max_total_seconds: v } })} />
                        </div>
                    )}
                </div>
                <p className="text-xs text-theme-muted">{datasets.find(d => d.name === (dataset.kind === 'sharegpt' ? 'sharegpt' : dataset.dataset_name))?.description || 'Replays real prompts and empirical token distributions.'}{dataset.kind === 'registered_trace' ? ' Uses AIPerf 0.14.0 in-cluster trace execution.' : ''}</p>
            </div>}
            {workloadMode === 'shared-prefix' && <p className="mt-3 text-xs text-theme-muted">Requests in each group share the same opening text, such as a system prompt or document. This workload measures prefix cache reuse as request rate increases.</p>}
            {workloadMode === 'shared-prefix' && fullBenchmark && <label className="mt-3 block text-sm text-theme-muted">Traffic preset<Select aria-label="Traffic preset" value={JSON.stringify(prefix) === JSON.stringify(recommendedBenchmark?.shared_prefix) ? 'quick' : JSON.stringify(prefix) === JSON.stringify(fullBenchmark) ? 'full' : 'custom'} onChange={event => { if (event.target.value !== 'custom') patch({ shared_prefix: structuredClone(event.target.value === 'full' ? fullBenchmark : recommendedBenchmark.shared_prefix) }); }}><option value="quick">Lightweight check</option><option value="full">Full routing workload</option><option value="custom">Custom</option></Select></label>}
            {workloadMode === 'shared-prefix' && <div className="mt-4 grid gap-3 sm:grid-cols-3">{[['num_groups','Distinct prefix groups'],['num_prompts_per_group','Prompt samples per group'],['system_prompt_len','Shared prefix tokens'],['question_len','Unique input tokens'],['output_len','Output tokens']].map(([key,label])=><Field key={key} label={label} value={prefix[key]} onChange={v=>prefixPatch({[key]:v})} />)}</div>}
            {['profile', 'yaml'].includes(workloadMode) && <p className="mt-3 text-xs text-theme-muted">Define your own dataset, token-length distributions, request rates and load stages using workload YAML or a file in the benchmark repository.</p>}
            {['profile', 'yaml'].includes(workloadMode) && <label className="mt-4 block text-sm text-theme-text">YAML source<Select aria-label="YAML source" className={selectClass} value={workloadMode} onChange={event => selectWorkloadMode(event.target.value)}><option value="yaml">Inline YAML</option><option value="profile">File in benchmark repository</option></Select></label>}
            {workloadMode === 'profile' && <label className="mt-4 block text-sm text-theme-text">Repository workload filename<Input className={inputClass} value={benchmark.workload || ''} onChange={e=>patch({workload:e.target.value})} /></label>}
            {workloadMode === 'yaml' && <label className="mt-4 block text-sm text-theme-text">Workload YAML<Textarea aria-label="Workload YAML" className={`${inputClass} h-60 font-mono`} value={benchmark.workload_yaml || ''} onChange={e=>patch({workload_yaml:e.target.value})} /><span className="text-xs text-theme-muted">Requires load, api and data mappings. Use this for custom datasets or request-rate tests without shared prefixes.</span></label>}
        </Section>
        {hasLoadStages && <Section title="02 · Load stages" action={!autoTuneEnabled ? (workloadMode === 'matrix' ? <IconButton label="Add concurrency stage" onClick={()=>patch({concurrency_stages:[...benchmark.concurrency_stages,{concurrency:4,num_requests:20}]})} /> : workloadMode === 'shared-prefix' ? <IconButton label="Add rate stage" onClick={()=>prefixPatch({stages:[...prefix.stages,{rate:Math.max(1,Number(prefix.stages.at(-1)?.rate || 1)*2),duration:60}]})} /> : null) : null}>
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
                <ToggleGroup aria-label="Load schedule mode" options={[{ value: 'manual', label: 'Manual stages' }, { value: 'auto-tune', label: 'Auto-tune search' }]} value={autoTuneEnabled ? 'auto-tune' : 'manual'} onChange={setLoadScheduleMode} />
                {autoTuneEnabled && <span className="text-xs text-theme-muted">Geometric doubling + binary search pinpoints the SLO boundary or peak throughput</span>}
            </div>
            {autoTuneEnabled ? <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                <Field label={autoTune.axis === 'rate' ? 'Rate floor (req/s)' : 'Concurrency floor'} min={autoTune.axis === 'rate' ? 0.1 : 1} step={autoTune.axis === 'rate' ? 0.1 : 1} value={autoTune.lower_bound} onChange={v => patch({ auto_tune: { ...autoTune, lower_bound: v } })} />
                <Field label={autoTune.axis === 'rate' ? 'Rate ceiling (req/s)' : 'Concurrency ceiling'} min={autoTune.axis === 'rate' ? 0.2 : 2} step={autoTune.axis === 'rate' ? 0.1 : 1} value={autoTune.upper_bound} onChange={v => patch({ auto_tune: { ...autoTune, upper_bound: v } })} />
                <Field label="Max test points" min={3} max={50} value={autoTune.max_points} onChange={v => patch({ auto_tune: { ...autoTune, max_points: v } })} />
                <Field label="Max total duration (s)" min={60} max={14400} value={autoTune.max_total_seconds} onChange={v => patch({ auto_tune: { ...autoTune, max_total_seconds: v } })} />
            </div> : workloadMode === 'matrix' ? <><p className="mb-3 text-sm text-theme-muted">Closed-loop: concurrency controls how many requests run at the same time. Every length combination runs every stage below.</p>{(benchmark.concurrency_stages || []).map((s,i)=><div key={i} className="mb-3 grid grid-cols-[1fr_1fr_auto] items-end gap-3"><Field label={`Concurrency ${i+1}`} value={s.concurrency} onChange={v=>editList('concurrency_stages',i,'concurrency',v)} /><Field label={`Requests ${i+1}`} value={s.num_requests} onChange={v=>editList('concurrency_stages',i,'num_requests',v)} /><button type="button" aria-label={`Remove concurrency stage ${i+1}`} title={`Remove concurrency stage ${i+1}`} disabled={benchmark.concurrency_stages.length===1} onClick={()=>patch({concurrency_stages:benchmark.concurrency_stages.filter((_,j)=>j!==i)})} className="p-2 text-sm text-red-400 hover:text-red-300 disabled:opacity-30"><Trash2 aria-hidden="true" className="h-4 w-4" /></button></div>)}</> : workloadMode === 'shared-prefix' ? <><p className="mb-3 text-sm text-theme-muted">Open-loop: rate controls how many requests are sent per second, without waiting for earlier requests to finish. Arrivals follow a Poisson process; stages run in the order shown.</p>{(prefix.stages || []).map((s,i)=><div key={i} className="mb-3 grid grid-cols-[1fr_1fr_auto] items-end gap-3"><Field label={`Rate ${i+1} (req/s)`} value={s.rate} min={0.1} step={0.1} onChange={v=>rateEdit(i,'rate',v)} /><Field label={`Duration ${i+1} (seconds)`} value={s.duration} onChange={v=>rateEdit(i,'duration',v)} /><button type="button" aria-label={`Remove rate stage ${i+1}`} title={`Remove rate stage ${i+1}`} disabled={prefix.stages.length===1} onClick={()=>prefixPatch({stages:prefix.stages.filter((_,j)=>j!==i)})} className="p-2 text-sm text-red-400 hover:text-red-300 disabled:opacity-30"><Trash2 aria-hidden="true" className="h-4 w-4" /></button></div>)}{prefix.stages?.length===1 && <p className="mt-3 text-sm text-amber-200">One load point measures performance at that rate. Add stages to explore capacity.</p>}</> : null}
        </Section>}
        </div><div><Section title={`${hasLoadStages ? '03' : '02'} · Performance targets`}><div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4"><Field label="Minimum success rate (%)" min={0} max={100} step={0.1} value={slaTargets.success_rate_min_percent} onChange={v=>setSlaTargets(c=>({...c,success_rate_min_percent:v}))} />{['ttft','tpot','e2e'].map(key=><div key={key}><Field label={`${key.toUpperCase()} limit (ms, optional)`} min={0.1} step={0.1} value={slaTargets[`${key}_ms`]} onChange={v=>setSlaTargets(c=>({...c,[`${key}_ms`]:v}))} /><label className="mt-2 block text-xs text-theme-muted">Percentile<Select aria-label={`${key.toUpperCase()} percentile`} className={selectClass} value={slaTargets[`${key}_percentile`] || 'p99'} onChange={e=>setSlaTargets(c=>({...c,[`${key}_percentile`]:e.target.value}))}>{['mean','p50','p90','p95','p99'].map(p=><option key={p} value={p}>{p === 'mean' ? 'Mean (Avg)' : p.toUpperCase()}</option>)}</Select></label></div>)}</div><p className="mt-3 text-xs text-theme-muted">Blank latency limits mean measure only. Missing measurements cannot prove a configured SLO passed.</p></Section>
        </div><details className="border-t border-theme-border py-5"><summary className="cursor-pointer text-sm font-semibold">Advanced execution settings</summary><div className="mt-4 grid gap-4 sm:grid-cols-3"><div><label className="block text-sm text-theme-muted">Benchmark harness<Select aria-label="Benchmark harness" value={benchmark.harness || 'inference-perf'} onChange={event => patch({ harness: event.target.value })}><option value="inference-perf">inference-perf (llm-d-benchmark)</option><option value="aiperf">AIPerf (Dynamo / trace &amp; distribution)</option></Select></label></div><div><label className="block text-sm text-theme-muted">API endpoint<Select aria-label="API endpoint" disabled={shareGptChat} value={shareGptChat ? 'chat' : benchmark.api_type || 'completion'} onChange={event => patch({ api_type: event.target.value })}><option value="completion">Completions (/v1/completions)</option><option value="chat">Chat completions (/v1/chat/completions)</option></Select></label><label className="mt-2 flex items-center gap-2 text-xs text-theme-muted"><input type="checkbox" checked={benchmark.ignore_eos !== false} onChange={event => patch({ ignore_eos: event.target.checked })} />Ignore EOS token</label></div><div><div className="flex items-end gap-2"><div className="flex-1"><Field label="Random seed (optional)" min={1} max={2147483647} value={benchmark.dataset_seed ?? ''} onChange={v => patch({ dataset_seed: v === '' ? null : v })} /></div><Button type="button" variant="secondary" size="sm" aria-label="Roll random seed" onClick={() => patch({ dataset_seed: generateRandomDatasetSeed() })}><Dices className="h-4 w-4" /></Button></div><label className="mt-2 flex items-center gap-2 text-xs text-theme-muted"><input type="checkbox" checked={benchmark.dataset_seed_increment !== false} onChange={event => patch({ dataset_seed_increment: event.target.checked })} />Increment seed per stage (prevent cache replay)</label></div><div><label className="block text-sm text-theme-muted">Timeout mode<Select aria-label="Timeout mode" value={benchmark.wait_timeout_seconds == null ? 'auto' : 'manual'} onChange={event=>patch({wait_timeout_seconds:event.target.value === 'auto' ? null : 1800})}><option value="auto">Automatic (workload-based)</option><option value="manual">Manual limit</option></Select></label>{benchmark.wait_timeout_seconds != null && <Field label="Timeout (seconds)" max={14400} value={benchmark.wait_timeout_seconds} onChange={v=>patch({wait_timeout_seconds:v})} />}</div><Field label="Load generator memory (GiB)" max={512} value={benchmark.harness_memory_gib ?? 32} onChange={v=>patch({harness_memory_gib:v})} hint="Host memory reserved per worker, separate from model GPU memory. Increase for large datasets or high request rates. Default: 8 GiB." /><Field label="Parallel benchmark instances" max={32} value={benchmark.parallelism} onChange={v=>patch({parallelism:v})} hint="Each instance runs the same workload independently, multiplying total traffic. Default: 1." />{workloadMode === 'matrix' && <Field label="Warm-up requests" min={0} max={50} value={benchmark.warmup_requests} onChange={v=>patch({warmup_requests:v})} hint="Used only for fixed-length tests: uncounted, once before the sweep. 0 disables warm-up." />}{workloadMode==='shared-prefix' && <><label className="self-center text-sm text-theme-muted"><input type="checkbox" checked={Boolean(prefix.enable_multi_turn_chat)} onChange={e=>prefixPatch({enable_multi_turn_chat:e.target.checked})} /> Reuse conversation history<span className="mt-1 block text-xs text-theme-muted">Append previous turns when a session is reused. Leave off to test shared prefixes with independent requests.</span></label></>}</div><p className="mt-2 text-xs text-theme-muted">Cache is retained between stages and same-pod comparisons.</p></details>
        <BenchmarkTiming benchmark={benchmark} enabled={!issues.length} />
        <div className="border-t border-cyan-800/40"><Section title="Execution summary"><p className="text-sm text-cyan-200">{counts.autoTune ? `${targetCount} targets × up to ${counts.stages} adaptive search points (${counts.measurements} max measurements)` : workloadMode==='matrix' ? `${targetCount} targets × ${counts.points} length combinations × ${counts.stages} stages = ${counts.measurements} measured combinations` : workloadMode==='shared-prefix' ? `${targetCount} targets × ${counts.stages} rate stages = ${counts.measurements} measured stages` : `${targetCount} targets × one configured workload`}</p>{counts.requests!=null && <p className="mt-2 text-sm text-theme-muted">{counts.requests} measured requests in total, excluding warm-up.</p>}{counts.durationSeconds!=null && <p className="mt-2 text-sm text-theme-muted">{counts.durationSeconds} seconds of configured traffic across all targets, excluding deployment and request drain time.</p>}{issues.length>0 && <ul role="alert" className="mt-3 space-y-1 text-sm text-rose-300">{issues.map(issue=><li key={issue}>{issue}</li>)}</ul>}</Section></div>
    </div>;
}
