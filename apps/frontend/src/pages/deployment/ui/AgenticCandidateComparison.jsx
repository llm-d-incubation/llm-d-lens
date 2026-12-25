import React from 'react';
import { Panel } from '../../../shared/ui';
import { historicalBenchmarkLabel } from '../lib/agenticPresentation';
import {
    candidateLabel,
    candidateOptimizations,
    candidateTopologySummary,
} from '../api/agenticDeploymentBackend';

const TARGET_LABELS = {
    throughput_per_gpu: 'throughput per GPU',
    e2e_latency: 'end-to-end latency',
    throughput: 'throughput',
    min_gpus: 'minimum GPUs',
};

function decisionExplanation(candidate, selected, decision, sourceRejection) {
    const isSelected = candidate.id === selected?.id;
    if (sourceRejection) {
        return `${isSelected ? 'The planner selected this from the search results, but deployment configuration was rejected.' : 'Not available for deployment because configuration was rejected.'} ${sourceRejection.reason || 'The deployment configuration did not pass source validation.'}`;
    }
    if (isSelected) {
        const rationale = decision?.rationale
            ?.replace(
                /AISimulate ranked feasible joint candidates for (throughput_per_gpu|e2e_latency|throughput|min_gpus)\./g,
                (_, target) => `AISimulate ranked feasible joint-search candidates by ${TARGET_LABELS[target] || target}.`,
            )
            ?.replace('llm-d deployment SLA is not verified.', 'The LLM-D deployment SLA has not been verified.');
        return rationale || 'The planner ranked this highest among feasible candidates.';
    }
    const alternativeReason = decision?.candidate_id === selected?.id
        ? decision?.alternative_reasons?.[candidate.id]
        : undefined;
    if (alternativeReason) return alternativeReason;
    const fallback = decision?.fallback_candidate_ids?.includes(candidate.id);
    if (candidate.score_source === 'aisimulate' && selected?.score_source === 'aisimulate') {
        return `Not selected because AISimulate ranked it below the selected plan for the same objective. ${fallback ? 'The planner kept it as a fallback option.' : 'It remains available as an alternative.'}`;
    }
    return `Not selected because the planner preferred another feasible configuration.${fallback ? ' It remains a fallback option.' : ''}`;
}

function performanceStatus(candidate, hasEstimate) {
    const hasBenchmarks = Boolean(candidate.historical_benchmarks?.length);
    if (hasEstimate || hasBenchmarks) {
        return 'Performance evidence is available, but it does not verify this plan against the requested targets.';
    }
    if (candidate.score_source === 'aisimulate') {
        return 'AISimulate returned a ranking only; it did not provide predicted throughput, TTFT, or TPOT values for this plan.';
    }
    return 'No validated performance estimate or benchmark is available, so latency and throughput for this plan remain unknown.';
}

function aicEstimateSummary(candidate) {
    const source = candidate.performance_estimate_source;
    const estimate = candidate.performance_estimate || {};
    const jointSearch = source === 'aic_search' && Object.hasOwn(estimate, 'request_throughput_rps');
    const metrics = (jointSearch
        ? [
            ['P95 TTFT (ms)', 'ttft_ms'],
            ['P95 TPOT (ms)', 'tpot_ms'],
            ['P95 E2E (ms)', 'e2e_ms'],
            ['Request throughput (req/s)', 'request_throughput_rps'],
            ['Goodput (req/s)', 'goodput_request_throughput_rps'],
        ]
        : [
            ['TTFT estimate (ms)', 'ttft_ms'],
            ['TPOT estimate (ms)', 'tpot_ms'],
            ['E2E estimate (ms)', 'e2e_ms'],
            ['Throughput estimate (tokens/s)', 'throughput_tokens_per_sec'],
        ]).filter(([, field]) => Number.isFinite(estimate[field]))
            .map(([label, field]) => ({ label, field, value: estimate[field] }));
    const label = jointSearch
        ? 'AISimulate simulation results'
        : source === 'aic_search'
            ? 'AIC search estimate (not measured)'
            : source === 'aic_estimate'
                ? 'AIC topology estimate (not measured)'
                : 'AIC performance estimate';
    return { label, metrics };
}

export function AgenticCandidateComparison({
    candidates = [],
    selectedCandidate,
    decision,
    hasLoadTarget = false,
    sourceRejections = [],
    reviewedSourceCandidates,
    disabled = false,
    onChoose,
}) {
    const rejections = Array.isArray(sourceRejections) ? sourceRejections : [];

    return <section aria-label="Candidate comparison" className="space-y-4">
        <div>
            <h3 className="text-lg font-semibold">Compare deployment plans</h3>
            <p className="mt-1 text-sm text-theme-muted">Each plan shows its serving topology, accelerator count, enabled optimizations and why the planner selected it or kept it as an alternative.</p>
        </div>
        <fieldset disabled={disabled} className="grid min-w-0 gap-4 lg:grid-cols-3">
            {candidates.map((candidate, index) => {
                const isSelected = candidate.id === selectedCandidate?.id;
                const sourceRejection = rejections.find(item => item.candidate_id === candidate.id);
                const unreviewed = reviewedSourceCandidates != null && !Object.hasOwn(reviewedSourceCandidates, candidate.id);
                const unavailable = Boolean(sourceRejection) || unreviewed;
                const selectionDisabled = disabled || isSelected || unavailable;
                const estimate = aicEstimateSummary(candidate);
                const reasonHeading = unavailable
                    ? (isSelected ? 'Selected, but unavailable' : 'Why unavailable')
                    : (isSelected ? 'Why selected' : 'Why not selected');
                const selectionControl = (
                    <label className={`inline-flex items-center gap-1.5 text-xs font-medium text-theme-muted ${selectionDisabled ? 'cursor-not-allowed opacity-70' : 'cursor-pointer'}`}>
                        <input
                            type="checkbox"
                            className="h-4 w-4 cursor-pointer accent-slate-500 disabled:cursor-not-allowed"
                            checked={isSelected}
                            disabled={selectionDisabled}
                            aria-label={isSelected ? `Plan ${index + 1} selected` : unavailable ? `Plan ${index + 1} unavailable` : `Select plan ${index + 1}`}
                            onChange={() => { if (!selectionDisabled) onChoose?.(candidate.id); }}
                        />
                        <span>{isSelected ? 'Selected' : unavailable ? 'Unavailable' : 'Select'}</span>
                    </label>
                );
                return <Panel key={candidate.id} title={`Plan ${index + 1}`} className="flex min-w-0 flex-col shadow-none" actions={selectionControl}>
                    <h4 className="text-base font-semibold">{candidateLabel(candidate)}</h4>
                    <dl className="my-4 space-y-2 text-sm">
                        <div><dt className="font-medium">Topology</dt><dd className="text-theme-muted">{candidateTopologySummary(candidate)}</dd></div>
                    </dl>
                    <div className="mb-4">
                        <h5 className="text-sm font-medium">Optimizations</h5>
                        <ul className="mt-1 space-y-2 text-sm">
                            {candidateOptimizations(candidate).map(item => <li key={item.label}>
                                <span className="font-medium">{item.label}: {item.value}</span>
                                <span className="block text-xs text-theme-muted">{item.description}</span>
                            </li>)}
                        </ul>
                    </div>
                    <p className="mb-4 text-sm" aria-label={reasonHeading}>
                        <strong>{reasonHeading}: </strong>{unreviewed && !sourceRejection
                            ? 'This plan has no reviewed source resources. Compose it before selection.'
                            : decisionExplanation(candidate, selectedCandidate, decision, sourceRejection)}
                    </p>
                    <div className="mb-4 rounded-md border border-theme-border bg-theme-bg/50 p-3 text-sm" aria-label="AIC performance estimate">
                        <strong>{estimate.label}</strong>
                        {estimate.metrics.length > 0
                            ? <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">{estimate.metrics.map(({ label, field, value }) =>
                                <div key={field}><dt className="inline text-theme-muted">{label}: </dt><dd className="inline">{value.toFixed(2)}</dd></div>)}</dl>
                            : <p className="mt-1 text-xs text-theme-muted">{hasLoadTarget
                                ? 'No AIC estimate is available at the requested load.'
                                : 'No AIC search result or topology estimate is available for this candidate.'}</p>}
                        {candidate.performance_estimate_source === 'aic_estimate' && candidate.prefix_routing === true
                            && <p className="mt-2 text-xs text-theme-muted">This topology estimate does not model prefix-routing behavior.</p>}
                    </div>
                    <p className="mb-4 text-sm text-theme-muted">{candidate.slo_status === 'satisfied'
                        ? 'Targets are supported by prediction or history, but are not verified for this deployment.'
                        : candidate.slo_status === 'not_satisfied'
                            ? 'Available evidence does not meet your targets.'
                            : performanceStatus(candidate, estimate.metrics.length > 0)}</p>
                    <details className="text-sm">
                        <summary className="cursor-pointer text-theme-muted">Technical details and evidence</summary>
                        <p className="mt-3 break-all">{candidate.provider_ref || 'Provider not recorded.'}</p>
                        {candidate.historical_benchmarks?.length > 0 && <ul aria-label="Historical measurements" className="mt-3 space-y-2">{candidate.historical_benchmarks.map(sample => <li key={sample.benchmark_id}>{historicalBenchmarkLabel(sample)}</li>)}</ul>}
                    </details>
                </Panel>;
            })}
        </fieldset>
    </section>;
}
